"""UsageTracker — flow/skill 命中统计 sidecar（.usage.json）。

L2 命中统计地基规格：

- 字段模型继承既有 .usage.json 模式（use/view/patch/last_used/state…），
  Shepherd 扩展 hit_count / miss_count / last_hit_at / chosen_over；
  flow 与技能可合并同文件，用 ``type`` 字段区分。
- 文件锁：``<path>.lock``（fcntl.flock）read-modify-write 串行化。
- 静默降级：锁超时 / 读写失败一律不抛异常——统计是附加数据，绝不能阻塞主流程。
- 批量更新：一次消息只调一次 record_hits，不要在每次命中都写盘。

字段语义：
- hit_count/view_count：scan 命中的原始次数（不管是否采纳）
- use_count：最终进入执行的次数（唯一命中 or 多命中被选）
- load_count：**隐式加载**次数 —— 框架把技能正文注入上下文（流程/清单注入）。
  与 hit_count 的区别：命中只是出现在候选里，加载是真的读入了正文。
- miss_count：候选但没被选（多命中时用户选了别的）——最有价值的纠偏数据
- chosen_over：map 记录「我赢过谁」（本 flow 被采纳时其他候选）
- 隐含反向 beaten_by 可从对方 chosen_over 推导，不冗余存储

Usage::

    tracker = UsageTracker()                       # 默认 $SHEPHERD_HOME/skills/.usage.json
    tracker.record_hits(["coding-flow", "ops-flow"])
    tracker.record_use("coding-flow", beaten=["ops-flow"])
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
from pathlib import Path

from ..paths import get_user_skills_dir


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


# 单次写锁等待上限 · Lock acquisition deadline（秒）
_LOCK_TIMEOUT = 1.0

# 写频率节流：两次真实写盘的最小间隔（秒）——批量合并高频调用
_WRITE_THROTTLE = 1.0


def _default_entry(kind: str, created_at: str) -> dict:
    """新条目骨架 · Fresh usage entry."""
    return {
        "type": kind,               # flow | skill
        "state": "active",
        "use_count": 0,             # 命中且进入执行
        "view_count": 0,            # 命中（含未采纳）
        "hit_count": 0,             # scan 命中次数（与 view_count 同义，明确命名）
        "miss_count": 0,            # 候选但未被采纳
        "load_count": 0,            # **隐式加载**：框架把技能正文注入上下文
        "last_used_at": "",
        "last_hit_at": "",
        "last_miss_at": "",
        "last_loaded_at": "",
        "chosen_over": {},          # 本 flow 被选时击败的候选 {name: count}
        "created_at": created_at,
        "updated_at": created_at,
        "pinned": False,
    }


class UsageTracker:
    """线程/进程安全的 .usage.json 读写器（失败静默）。

    所有 public 写方法：
    - 内部加文件锁 + read-modify-write + 原子替换（tmp + os.replace）
    - 任何异常都吞掉（记录到 logging.debug），调用方无感知
    - 短时间内的连续写入合并（_WRITE_THROTTLE 节流，尽力而为）
    """

    def __init__(
        self,
        path: str | None = None,
        *,
        lock_timeout: float = _LOCK_TIMEOUT,
        throttle: float = _WRITE_THROTTLE,
    ) -> None:
        """path 缺省 → ``$SHEPHERD_HOME/skills/.usage.json``（L2 共享技能根）。

        throttle: 两次真实写盘的最小间隔（秒），用于把 gateway 高频埋点批量合并；
        单测/需要精确计数的调用方传 0 关闭。
        """
        if path is None:
            root = get_user_skills_dir()
            Path(root).mkdir(parents=True, exist_ok=True)
            path = os.path.join(root, ".usage.json")
        self._path = Path(path)
        self._lock_path = Path(str(path) + ".lock")
        self._lock_timeout = lock_timeout
        self._throttle = max(0.0, throttle)
        self._last_write_at: float = 0.0

    # ── Public API ──────────────────────────────────────────

    def record_hits(self, names: list[str], *, kind: str = "flow") -> None:
        """埋点 1 · scan 命中：每个命中 flow hit_count += 1 + last_hit_at。

        一次消息批量调用一次（不要把循环里的每次命中都写盘）。
        """
        if not names:
            return
        self._update(
            lambda data: [
                self._bump_hit(data, n, kind) for n in names
            ]
        )

    def record_use(self, name: str, *, beaten: list[str] | None = None, kind: str = "flow") -> None:
        """埋点 2/3 · 采纳：use_count += 1；beaten 候选 miss_count += 1。

        唯一命中采纳：record_use(name)。
        多命中纠偏（用户选定 X 击败 Y）：record_use("X", beaten=["Y"]) →
        X.use_count += 1 + chosen_over[Y] += 1；Y.miss_count += 1 + last_miss_at。
        """
        if not name:
            return
        beaten = list(dict.fromkeys(beaten or []))  # 去重保序

        def _apply(data: dict) -> None:
            entry = self._ensure(data, name, kind)
            entry["use_count"] = int(entry.get("use_count", 0)) + 1
            entry["last_used_at"] = _now()
            entry["updated_at"] = _now()
            for loser in beaten:
                if loser == name:
                    continue
                loser_entry = self._ensure(data, loser, kind)
                loser_entry["miss_count"] = int(loser_entry.get("miss_count", 0)) + 1
                loser_entry["last_miss_at"] = _now()
                loser_entry["updated_at"] = _now()
                co = entry["chosen_over"]
                co[loser] = int(co.get(loser, 0)) + 1

        self._update(_apply)

    def ensure_entries(self, names: list[str], *, kind: str = "flow") -> None:
        """usage 记录初始化：条目缺失才补默认值（不覆盖已有计数）。"""
        if not names:
            return
        self._update(
            lambda data: [self._ensure(data, n, kind) for n in names]
        )

    def record_load(self, names: list[str], *, kind: str = "flow") -> None:
        """埋点 4 · **隐式加载**：框架把技能**正文**注入上下文。

        与 :meth:`record_hits` 的区别（口径边界，不可混用）：

        - ``record_hits`` = scan 命中（出现在候选/清单里），**未注入也算** ——
          用于观测「哪个弱 pattern 在过度触发」。
        - ``record_load`` = 框架**真的把 SKILL.md 正文读进了上下文**（流程步骤
          注入、领域清单注入）。仅仅被列进候选清单、或被触发词扫到，都**不算
          加载**（用户的裁决：列清单 ≠ 加载）。

        两者分别累加到 ``hit_count`` / ``load_count``，互不覆盖 —— 复盘判闲置时
        只认「真的被用过」，所以只应采信 ``load_count``（隐式）与
        ``skill(action="view")``（显式）之和，而不是 ``hit_count``。
        """
        if not names:
            return

        def _apply(data: dict) -> None:
            now = _now()
            for n in names:
                entry = self._ensure(data, n, kind)
                entry["load_count"] = int(entry.get("load_count", 0)) + 1
                entry["last_loaded_at"] = now
                entry["updated_at"] = now

        self._update(_apply)

    def load(self) -> dict:
        """读取当前全部数据（无锁——供查询/测试；写走 _update 加锁）。"""
        try:
            if not self._path.is_file():
                return {}
            with open(self._path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def get(self, name: str) -> dict | None:
        return self.load().get(name)

    # ── Internal ────────────────────────────────────────────

    @staticmethod
    def _bump_hit(data: dict, name: str, kind: str) -> None:
        entry = UsageTracker._ensure(data, name, kind)
        now = _now()
        entry["hit_count"] = int(entry.get("hit_count", 0)) + 1
        entry["view_count"] = entry["hit_count"]
        entry["last_hit_at"] = now
        entry["updated_at"] = now

    @staticmethod
    def _ensure(data: dict, name: str, kind: str) -> dict:
        if name not in data or not isinstance(data[name], dict):
            data[name] = _default_entry(kind, _now())
        return data[name]

    def _update(self, apply) -> None:
        """锁内 read-modify-write；任何失败静默跳过（统计不阻塞主流程）。"""
        try:
            # 写频率节流：与上次真实写盘间隔过近 → 跳过（gateway 高频埋点批量合并）
            if self._throttle > 0 and self._path.is_file():
                if time.monotonic() - self._last_write_at < self._throttle:
                    return

            fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o644)
            try:
                deadline = time.monotonic() + self._lock_timeout
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except (BlockingIOError, OSError):
                        if time.monotonic() >= deadline:
                            return  # 锁超时 → 静默跳过
                        time.sleep(0.01)

                try:
                    data = self.load()
                    apply(data)
                    self._write_atomic(data)
                    self._last_write_at = time.monotonic()
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        except Exception:
            # 静默降级 · Silent degradation
            pass

    def _write_atomic(self, data: dict) -> None:
        """tmp + os.replace 原子写，避免半截文件。"""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            return
        fd_tmp, tmp_name = tempfile.mkstemp(
            prefix=self._path.name + ".", suffix=".tmp", dir=str(self._path.parent)
        )
        try:
            with os.fdopen(fd_tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self._path)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except Exception:
                    pass
