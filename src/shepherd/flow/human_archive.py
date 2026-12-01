"""人类显式归档（含门禁覆盖）· Human archive with explicit gate override.

契约：``docs/contracts/release-gate.md`` §5（人类 override 不是绕过）。

三条路径的差别只有一处 —— **谁承担后果**：

- 智能体发起（``story_archive`` 工具）：不通过 ⇒ ``blocked``，**没有覆盖口子**
- 自动归档（交付后 / 待收口超时）：不通过 ⇒ 不动，待收口改记「待人工处理」
- **人类显式命令（飞书 ``/archive``）**：不通过 ⇒ 回报 blockers；带上原因再发一次
  ⇒ 签发带 ``override_reason`` 的 token、写审计、归档，原因**永久留在 Story 上**

本模块只做第 3 条的编排，判定与发证仍全部在 :mod:`shepherd.flow.gate`：
不是第二套判据，只是「检查 → 人类确认原因 → 覆盖 → 归档」这一条固定顺序的实现点。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from shepherd.flow import db as flow_db
from shepherd.flow import gate

STATUS_ARCHIVED = "archived"
STATUS_ARCHIVED_OVERRIDE = "archived_override"
STATUS_BLOCKED = "blocked"
STATUS_NOT_FOUND = "not_found"
STATUS_ALREADY = "already_archived"
STATUS_FAILED = "failed"


@dataclass(frozen=True)
class HumanArchiveResult:
    """人类归档结果。``blockers`` 只在 ``blocked`` / ``archived_override`` 时有值。"""

    status: str
    story_id: str
    story_title: str = ""
    blockers: tuple[gate.Blocker, ...] = ()
    token: str = ""
    override_reason: str = ""
    error: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in (STATUS_ARCHIVED, STATUS_ARCHIVED_OVERRIDE)

    @property
    def blocker_codes(self) -> tuple[str, ...]:
        return tuple(b.code for b in self.blockers)

    @property
    def overrode(self) -> bool:
        return self.status == STATUS_ARCHIVED_OVERRIDE

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "story_id": self.story_id,
            "story_title": self.story_title,
            "blocker_codes": list(self.blocker_codes),
            "blockers": [b.to_dict() for b in self.blockers],
            "override": self.overrode,
            "override_reason": self.override_reason,
            "error": self.error,
            "detail": dict(self.detail),
        }


def archive_as_human(
    story_id: str,
    *,
    reason: str = "",
    issued_by: str = "",
    surface: str = "gateway.feishu.archive",
) -> HumanArchiveResult:
    """人类显式归档一条 Story（门禁不通过时**用 reason 覆盖**）。

    Args:
        story_id: Story id
        reason: 人类给出的覆盖原因。**空 = 不覆盖**（只回报 blockers）
        issued_by: 发起人（进 ``gate_tokens.issued_by`` / ``domain_events.actor_agent``）
        surface: 归档发起面（进日志/审计）

    Returns:
        :class:`HumanArchiveResult`。``blocked`` 时 ``blockers`` 有值、状态未变。

    Raises:
        不会抛：判定异常与覆盖异常都收敛成 ``failed`` / ``blocked``（人类命令不许炸网关）。
    """
    sid = str(story_id or "").strip()
    if not sid:
        return HumanArchiveResult(STATUS_NOT_FOUND, sid, error="story_id_required")

    story = flow_db.get_issue_opt(sid)
    if story is None:
        return HumanArchiveResult(STATUS_NOT_FOUND, sid, error="story_not_found")
    title = str(getattr(story, "title", "") or "")
    if str(getattr(story, "status", "") or "") == "archived":
        return HumanArchiveResult(STATUS_ALREADY, sid, title)

    why = str(reason or "").strip()
    try:
        archived = flow_db.archive_story(
            sid, surface=surface, reason=why, archived_by=str(issued_by or "")
        )
        return HumanArchiveResult(
            STATUS_ARCHIVED if archived else STATUS_NOT_FOUND,
            sid,
            title,
            error="" if archived else "story_not_found",
        )
    except gate.GateBlocked as blocked:
        result = blocked.result
        if not why:
            # 不覆盖：把清单原样交回给人类（含「可以覆盖」这一事实）
            return HumanArchiveResult(
                STATUS_BLOCKED,
                sid,
                title,
                blockers=result.blockers,
                detail={"can_override": bool(result.can_override)},
            )
        try:
            override = gate.override_gate(
                sid, gate.ACTION_ARCHIVE, reason=why, issued_by=issued_by
            )
            archived = flow_db.archive_story(
                sid,
                surface=f"{surface}.override",
                gate_token=override.token,
                reason=why,
                archived_by=str(issued_by or ""),
            )
        except Exception as exc:  # noqa: BLE001 - 人类命令不炸网关，失败要说清楚
            return HumanArchiveResult(
                STATUS_FAILED, sid, title, blockers=result.blockers, error=str(exc)
            )
        return HumanArchiveResult(
            STATUS_ARCHIVED_OVERRIDE if archived else STATUS_FAILED,
            sid,
            title,
            blockers=result.blockers,
            token=override.token,
            override_reason=why,
            error="" if archived else "archive_failed_after_override",
        )
    except Exception as exc:  # noqa: BLE001
        return HumanArchiveResult(STATUS_FAILED, sid, title, error=str(exc))


__all__ = [
    "HumanArchiveResult",
    "STATUS_ALREADY",
    "STATUS_ARCHIVED",
    "STATUS_ARCHIVED_OVERRIDE",
    "STATUS_BLOCKED",
    "STATUS_FAILED",
    "STATUS_NOT_FOUND",
    "archive_as_human",
]
