"""0.10.0 · #124 —— 可移植 cron 模板：版本化导出 / 导入、批量提案、本地接管。

设计：docs/design/scheduling.md §10.8（模板 / 提案 / 接管）

覆盖 · Coverage:
  - 导出白名单：不含 owner / created_by / delivery_target / origin / 运行态 / until / 审批；
    含 #123 策略字段；revision 可重算且确定性；
  - 凭据不泄漏：command / prompt / steps body 命中疑似凭据 ⇒ 导出拒绝且不产文件、
    预览 `sensitive_content_detected`、接管拒绝；
  - 预览零副作用：缺 skill / flow / assignee / owner、未选 target、未授权 target、
    步骤上限、策略非法 ⇒ 对应错误码且 `cron_jobs` 行数不变；
  - 分发不启动：只写提案；`cron_jobs` / `cron_run_log` / `agent_runs` 零新增；
    同 bundle 重发幂等（同 batch_id 不增行）；
  - 幂等 / 孤儿 / 冲突：同修订重 adopt ⇒ `already_adopted`；任务被删 ⇒
    `orphaned_application`，`--recreate` 才重建；同 template_id 新修订且旧任务 active ⇒
    `revision_conflict`，旧任务停用后才接管并把旧记录标 `superseded`；
  - 归属：显式 owner / delivery_target / --map-assignee 生效且不沿用源 owner；
  - SelfGuard：拦 `shepherd cron template adopt`；只读 export / preview / proposals 不拦；
  - 迁移 042 可重放、与 `cron/storage.py::ensure_schema()` 同构；
  - cron agent tool 不新增 export / import / adopt / distribute 动作。
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import shepherd.cli as cli
import shepherd.flow.db as flow_db
from shepherd.cron import executor as _executor
from shepherd.cron import scheduler as S
from shepherd.cron import templates as T
from shepherd.migration_runner import Migration, MigrationRunner
from shepherd.security.self_guard import check_command
from shepherd.tools import cron_tool as C

FRAMEWORK_ROOT = Path(S.__file__).resolve().parents[3]
RUNTIME_MIGRATIONS = FRAMEWORK_ROOT / "src" / "shepherd" / "migrations-runtime"
MIGRATION_042 = RUNTIME_MIGRATIONS / "042_cron_templates.sql"

CALLER = "test-owner"
OTHER = "other-owner"
MAPPED = "local-worker"
CONTRACT = "0 3 * * *"
ALLOWED_CHAT = "feishu:oc_allowed"
TEMPLATE_ID = "nightly-backup"


# ── fixtures ──────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    runtime = tmp_path / "runtime.db"
    memory = tmp_path / "memory.db"
    flow = tmp_path / "flow.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(memory))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow))
    monkeypatch.setenv("SHEPHERD_PROFILE", CALLER)
    monkeypatch.delenv("SHEPHERD_ORIGIN", raising=False)
    monkeypatch.delenv(_executor.CRON_CONTEXT_ENV, raising=False)
    _make_profile(tmp_path, CALLER, chat_id="oc_owner", allowlist=[ALLOWED_CHAT],
                  skills=["known-skill"])
    _make_profile(tmp_path, OTHER, chat_id="oc_other", skills=["known-skill"])
    _make_profile(tmp_path, MAPPED, chat_id="oc_mapped")
    flow_db.ensure_schema(str(flow))
    S.ensure_schema()
    yield {"home": tmp_path, "runtime": runtime, "flow": flow}
    monkeypatch.undo()


def _make_profile(home, profile_id: str, *, chat_id: str = "",
                  allowlist: list[str] | None = None,
                  skills: list[str] | None = None,
                  env_text: str | None = None) -> Path:
    pdir = Path(home) / "profiles" / profile_id
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    (pdir / "home").mkdir(exist_ok=True)
    cfg: dict = {"deployment": {}, "model": {"default": f"{profile_id}-model"}}
    if chat_id:
        cfg["deployment"]["home_channel"] = {"feishu_chat_id": chat_id}
    if allowlist:
        cfg["deployment"]["delivery_allowlist"] = list(allowlist)
    (pdir / "profile.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (pdir / "profile.env").write_text(
        env_text if env_text is not None else f"FAKE_API_KEY=key-for-{profile_id}\n",
        encoding="utf-8",
    )
    for name in skills or []:
        sdir = pdir / "skills" / name
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(f"# {name}\n", encoding="utf-8")
    return pdir


def _count(table: str) -> int:
    with S._tx() as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _flow_table_count(table: str, flow_db_path: Path) -> int:
    conn = sqlite3.connect(str(flow_db_path))
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


def _create_job(job_id: str = "job-source", **kwargs) -> dict:
    params = dict(
        job_id=job_id,
        name="Nightly report",
        schedule=CONTRACT,
        job_type="script",
        owner=CALLER,
        created_by=f"agent:{CALLER}",
        command="/bin/true",
        delivery_target="home",
        reaction="on_failure",
        max_runs=10,
        timeout_seconds=120,
        reason="test fixture",
    )
    params.update(kwargs)
    return S.create_job(**params)


def _bundle(definition: dict, *, template_id: str = TEMPLATE_ID) -> dict:
    """按 bundle 契约组装单模板文件（revision 由规范 JSON 现算）。"""
    return {
        "format": T.BUNDLE_FORMAT,
        "schema_version": T.SCHEMA_VERSION,
        "templates": [
            {
                "template_id": template_id,
                "revision": T.compute_revision(definition),
                "definition": definition,
            }
        ],
    }


def _multi_bundle(*definitions: dict) -> dict:
    """多模板 bundle（template_id 依次 ``<TEMPLATE_ID>-1`` / ``-2`` …；revision 现算）。"""
    return {
        "format": T.BUNDLE_FORMAT,
        "schema_version": T.SCHEMA_VERSION,
        "templates": [
            {
                "template_id": f"{TEMPLATE_ID}-{idx}",
                "revision": T.compute_revision(definition),
                "definition": definition,
            }
            for idx, definition in enumerate(definitions, start=1)
        ],
    }


def _base_definition(**overrides) -> dict:
    """可移植定义的合法基线（脚本任务）；``overrides`` 覆盖任意字段。"""
    defn: dict = {
        "name": "Nightly report",
        "schedule": CONTRACT,
        "job_type": "script",
        "participation": "script",
        "story_binding": "none",
        "reaction": "on_failure",
        "command": "/bin/true",
        "timeout_seconds": 120,
    }
    defn.update(overrides)
    return defn


def _agent_definition(**overrides) -> dict:
    """带技能 / 步骤 / Story 声明的智能体任务定义（本地可全部解析）。"""
    defn = _base_definition(
        name="Agent sweep",
        job_type="agent",
        participation="agent",
        agent_segment="after script",
        prompt="summarize the run",
        skills="known-skill",
        steps=[{"title": "Step A", "assignee": MAPPED, "body": "first"}],
    )
    defn.pop("command", None)
    defn.update(overrides)
    return defn


def _run_cli(monkeypatch, capsys, *argv: str) -> tuple[int, str]:
    monkeypatch.setattr(sys, "argv", ["shepherd", *argv])
    args = cli._parse_args()
    rc = cli._handle_subcommand(args)
    assert rc is not None, f"子命令没接上 dispatch：{argv!r}"
    return rc, capsys.readouterr().out


def _write_bundle(tmp_path: Path, bundle: dict, name: str = "bundle.json") -> str:
    path = tmp_path / name
    path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
    return str(path)


# ── 1. 导出白名单与修订号 ────────────────────────────────────


class TestExportWhitelist:

    def test_definition_only_portable_fields(self):
        job = _create_job(
            "job-export",
            misfire_policy="skip",
            max_lateness_seconds=300,
            overlap_policy="skip",
            max_jitter_seconds=30,
            resource_locks="gpu,db",
            until="2999-01-01",
        )
        bundle = T.build_bundle_from_job(S.get_job(job["id"]), template_id=TEMPLATE_ID)
        assert bundle["format"] == T.BUNDLE_FORMAT
        assert bundle["schema_version"] == T.SCHEMA_VERSION
        tpl = bundle["templates"][0]
        defn = tpl["definition"]
        assert set(defn) <= set(T.PORTABLE_FIELDS)
        # 本机绑定 / 运行态 / 时间上限结构上不进模板
        for forbidden in (
            "id", "owner", "created_by", "delivery_target", "origin", "status",
            "next_run_at", "next_run_jitter_seconds", "run_count", "last_run_at",
            "attention_required", "until", "base_until", "running_since",
            "fail_count", "stop_reason", "created_at", "updated_at",
        ):
            assert forbidden not in defn, forbidden
        # #123 策略字段随模板迁移
        assert defn["misfire_policy"] == "skip"
        assert defn["max_lateness_seconds"] == 300
        assert defn["overlap_policy"] == "skip"
        assert defn["max_jitter_seconds"] == 30
        assert defn["resource_locks"] == ["db", "gpu"]
        # 导出物文本里不出现源归属与投递目标
        text = json.dumps(bundle, ensure_ascii=False)
        assert CALLER not in text
        assert '"delivery_target"' not in text and "oc_owner" not in text

    def test_revision_is_recomputable_and_deterministic(self):
        job = _create_job("job-det")
        first = T.build_bundle_from_job(S.get_job(job["id"]), template_id=TEMPLATE_ID)
        second = T.build_bundle_from_job(S.get_job(job["id"]), template_id=TEMPLATE_ID)
        tpl = first["templates"][0]
        assert tpl["revision"] == T.compute_revision(tpl["definition"])
        assert tpl["revision"] == second["templates"][0]["revision"]
        assert len(tpl["revision"]) == T.REVISION_LEN
        # 定义变了一个字段 ⇒ 修订号改变
        changed = dict(tpl["definition"])
        changed["timeout_seconds"] = 121
        assert T.compute_revision(changed) != tpl["revision"]

    def test_default_template_id_derives_from_job_id(self, capsys, monkeypatch, tmp_path):
        job = _create_job("job-xyz")
        rc, out = _run_cli(monkeypatch, capsys, "cron", "template", "export", job["id"])
        assert rc == 0
        bundle = json.loads(out)
        assert bundle["templates"][0]["template_id"] == "job-job-xyz"
        assert bundle["templates"][0]["revision"] == T.compute_revision(
            bundle["templates"][0]["definition"]
        )

    def test_export_unknown_job_exit_1(self, monkeypatch, capsys):
        rc, _ = _run_cli(monkeypatch, capsys, "cron", "template", "export", "job-nope")
        assert rc == 1

    def test_export_does_not_write_db(self):
        job = _create_job("job-readonly")
        before = (_count("cron_jobs"), _count("cron_job_audit"))
        T.build_bundle_from_job(S.get_job(job["id"]), template_id=TEMPLATE_ID)
        assert (_count("cron_jobs"), _count("cron_job_audit")) == before

    def test_export_out_writes_file_and_marks_public(self, monkeypatch, capsys, tmp_path):
        job = _create_job("job-out")
        out_path = tmp_path / "exported.json"
        rc, out = _run_cli(
            monkeypatch, capsys, "cron", "template", "export", job["id"], "--out", str(out_path)
        )
        assert rc == 0
        payload = json.loads(out)
        assert payload["ok"] is True
        assert payload["public_export"] is True
        assert len(payload["templates"]) == 1
        assert payload["templates"][0]["template_id"] == "job-job-out"
        assert out_path.exists()
        written = json.loads(out_path.read_text(encoding="utf-8"))
        assert written["format"] == T.BUNDLE_FORMAT
        assert CALLER not in out_path.read_text(encoding="utf-8")

    def test_export_out_refuses_and_leaves_no_file_when_sensitive(
        self, monkeypatch, capsys, tmp_path
    ):
        job = _create_job("job-out-secret", prompt="token = " + TestSensitiveContent.SECRET)
        out_path = tmp_path / "never.json"
        rc, _ = _run_cli(
            monkeypatch, capsys, "cron", "template", "export", job["id"], "--out", str(out_path)
        )
        assert rc == 2
        assert not out_path.exists()


# ── 2. 凭据不泄漏 ────────────────────────────────────────────


class TestSensitiveContent:

    # 运行时拼出（避免仓库文本出现凭据形态被红线扫描误伤）
    SECRET = "zz" + "9f3a7c4d2e" + "qq"

    @pytest.mark.parametrize(
        "field",
        ["command", "prompt"],
    )
    def test_export_refuses_secret_and_writes_no_file(self, monkeypatch, capsys, tmp_path, field):
        job = _create_job(
            f"job-secret-{field}",
            command="curl -H 'Authorization: " + "Bear" + "er " + self.SECRET + "' https://example.invalid",
            prompt="use " + "api_" + "key=" + self.SECRET + " when calling",
        )
        out_path = tmp_path / f"secret-{field}.json"
        rc, out = _run_cli(
            monkeypatch, capsys, "cron", "template", "export", job["id"], "--out", str(out_path)
        )
        assert rc == 2
        assert not out_path.exists()
        payload = json.loads(out)
        codes = {(e["code"], e["field"]) for e in payload["errors"]}
        assert ("sensitive_content_detected", field) in codes
        assert self.SECRET not in out  # 只报字段路径，不回显值

    def test_steps_body_secret_detected_with_path(self):
        defn = _agent_definition(
            steps=[{"title": "Step A", "assignee": MAPPED,
                    "body": "pass" + "word=" + self.SECRET}]
        )
        scan = T.scan_sensitive(defn)
        assert scan["errors"]
        assert scan["errors"][0]["code"] == "sensitive_content_detected"
        assert scan["errors"][0]["field"] == "steps[0].body"
        assert self.SECRET not in json.dumps(scan, ensure_ascii=False)

    def test_preview_reports_sensitive_error(self):
        defn = _agent_definition(prompt=f"token={self.SECRET}")
        result = T.preview_bundle(
            _bundle(defn), owner=CALLER, delivery_target=ALLOWED_CHAT
        )
        assert result["ok"] is False
        assert any(e["code"] == "sensitive_content_detected" for e in result["errors"])
        assert self.SECRET not in json.dumps(result, ensure_ascii=False)

    def test_adopt_refuses_sensitive_template(self):
        defn = _base_definition(
            command="curl -H 'Authorization: " + "Bear" + "er " + self.SECRET + "' https://example.invalid"
        )
        before = _count("cron_jobs")
        result = T.adopt_bundle(
            _bundle(defn), owner=CALLER, delivery_target=ALLOWED_CHAT, applied_by="cli:test"
        )
        assert result["status"] == "rejected"
        assert any(e["code"] == "sensitive_content_detected" for e in result["errors"])
        assert _count("cron_jobs") == before
        assert _count("cron_template_applications") == 0

    def test_absolute_path_is_only_a_warning(self):
        # 绝对路径只提醒不改写；放进 prompt（command 走 preflight 可执行文件解析）
        fake_home = "/" + "home" + "/someone"
        defn = _agent_definition(prompt=f"run {fake_home}/scripts/backup.sh --daily")
        result = T.preview_bundle(_bundle(defn), owner=CALLER, delivery_target=ALLOWED_CHAT)
        assert result["ok"] is True, result["errors"]
        assert any(w["code"] == "non_portable_path" for w in result["warnings"])
        assert any(w["field"] == "prompt" for w in result["warnings"])


# ── 3. 预览：零副作用 + 稳定错误码 ────────────────────────────


class TestPreview:

    def _codes(self, result: dict) -> set[str]:
        return {e["code"] for e in result["errors"]}

    def test_happy_path_resolves_everything(self):
        result = T.preview_bundle(
            _bundle(_agent_definition()), owner=CALLER, delivery_target=ALLOWED_CHAT
        )
        assert result["ok"] is True, result["errors"]
        resolved = result["resolved"]
        assert resolved["owner"] == CALLER
        assert resolved["delivery_target"] == ALLOWED_CHAT
        assert resolved["skills"] == [{"name": "known-skill", "found": True}]
        assert resolved["steps"][0]["assignee"] == MAPPED
        assert resolved["next_runs"], "preflight next_runs 应随预览返回"
        assert resolved["effective_policy"]["misfire_policy"] == "catch_up_once"

    def test_skill_missing(self):
        result = T.preview_bundle(
            _bundle(_agent_definition(skills="ghost-skill")),
            owner=CALLER,
            delivery_target=ALLOWED_CHAT,
        )
        assert result["ok"] is False
        assert "skill_missing" in self._codes(result)

    def test_flow_missing(self):
        result = T.preview_bundle(
            _bundle(_agent_definition(flow="no-such-flow", story_binding="singleton")),
            owner=CALLER,
            delivery_target=ALLOWED_CHAT,
        )
        assert result["ok"] is False
        assert "flow_missing" in self._codes(result)

    def test_assignee_unresolved_without_mapping(self):
        defn = _agent_definition(
            steps=[{"title": "Step A", "assignee": "remote-owner", "body": "x"}]
        )
        result = T.preview_bundle(_bundle(defn), owner=CALLER, delivery_target=ALLOWED_CHAT)
        assert result["ok"] is False
        assert "assignee_unresolved" in self._codes(result)
        mapped = T.preview_bundle(
            _bundle(defn),
            owner=CALLER,
            delivery_target=ALLOWED_CHAT,
            map_assignee={"remote-owner": MAPPED},
        )
        assert mapped["ok"] is True, mapped["errors"]
        assert mapped["resolved"]["steps"][0]["assignee"] == MAPPED
        # 映射到本机不存在的 profile 仍然不算解析
        bad_map = T.preview_bundle(
            _bundle(defn),
            owner=CALLER,
            delivery_target=ALLOWED_CHAT,
            map_assignee={"remote-owner": "ghost-local"},
        )
        assert bad_map["ok"] is False
        assert "assignee_unresolved" in self._codes(bad_map)

    def test_owner_missing_and_not_found(self):
        bundle = _bundle(_base_definition())
        missing = T.preview_bundle(bundle, owner="", delivery_target=ALLOWED_CHAT)
        assert "owner_missing" in self._codes(missing)
        ghost = T.preview_bundle(bundle, owner="ghost-owner", delivery_target=ALLOWED_CHAT)
        assert "owner_not_found" in self._codes(ghost)

    def test_delivery_target_required_and_not_allowed(self):
        bundle = _bundle(_base_definition())
        no_target = T.preview_bundle(bundle, owner=CALLER, delivery_target="")
        assert "delivery_target_required" in self._codes(no_target)
        denied = T.preview_bundle(bundle, owner=CALLER, delivery_target="feishu:oc_denied")
        assert "delivery_target_not_allowed" in self._codes(denied)

    def test_step_limit_exceeded(self):
        steps = [{"title": f"S{i}", "assignee": MAPPED, "body": "x"} for i in range(13)]
        result = T.preview_bundle(
            _bundle(_agent_definition(steps=steps)),
            owner=CALLER,
            delivery_target=ALLOWED_CHAT,
        )
        assert result["ok"] is False
        assert "step_limit_exceeded" in self._codes(result)

    def test_policy_invalid(self):
        result = T.preview_bundle(
            _bundle(_base_definition(misfire_policy="bogus")),
            owner=CALLER,
            delivery_target=ALLOWED_CHAT,
        )
        assert result["ok"] is False
        assert "policy_invalid" in self._codes(result)

    def test_revision_mismatch_and_non_portable_field(self):
        bundle = _bundle(_base_definition())
        bundle["templates"][0]["revision"] = "deadbeefdeadbeef"
        mismatch = T.preview_bundle(bundle, owner=CALLER, delivery_target=ALLOWED_CHAT)
        assert "revision_mismatch" in self._codes(mismatch)

        tainted = _bundle(_base_definition(owner=OTHER))
        bad = T.preview_bundle(tainted, owner=CALLER, delivery_target=ALLOWED_CHAT)
        assert "non_portable_field" in self._codes(bad)

    def test_preview_cli_is_read_only(self, monkeypatch, capsys, tmp_path):
        path = _write_bundle(tmp_path, _bundle(_agent_definition()))
        before = (_count("cron_jobs"), _count("cron_template_proposals"),
                  _count("cron_template_applications"), _count("cron_job_audit"))
        rc, out = _run_cli(
            monkeypatch, capsys, "cron", "template", "preview", "--file", path,
            "--owner", CALLER, "--delivery-target", ALLOWED_CHAT,
        )
        assert rc == 0
        payload = json.loads(out)
        assert payload["ok"] is True
        assert (_count("cron_jobs"), _count("cron_template_proposals"),
                _count("cron_template_applications"), _count("cron_job_audit")) == before

    def test_preview_cli_error_exit_2(self, monkeypatch, capsys, tmp_path):
        path = _write_bundle(tmp_path, _bundle(_agent_definition(skills="ghost-skill")))
        rc, out = _run_cli(
            monkeypatch, capsys, "cron", "template", "preview", "--file", path,
            "--owner", CALLER, "--delivery-target", ALLOWED_CHAT,
        )
        assert rc == 2
        payload = json.loads(out)
        assert payload["ok"] is False
        assert any(e["code"] == "skill_missing" for e in payload["errors"])


# ── 4. 批量提案（distribute）─────────────────────────────────


class TestDistribute:

    def test_distribute_writes_only_proposals(self, tmp_path):
        bundle = _bundle(_agent_definition())
        bundle_path = _write_bundle(tmp_path, bundle)
        before_jobs = _count("cron_jobs")
        result = T.distribute_bundle(
            bundle, [OTHER, MAPPED], note="try this", proposed_by="cli:test"
        )
        assert result["ok"] is True
        assert result["created"] == 2 and result["existing"] == 0
        assert result["batch_id"].startswith("batch-")
        assert _count("cron_template_proposals") == 2
        assert _count("cron_jobs") == before_jobs == 0
        assert _count("cron_run_log") == 0
        assert _flow_table_count("agent_runs", tmp_path / "flow.db") == 0
        rows = T.list_proposals(OTHER)
        assert len(rows) == 1
        assert rows[0]["status"] == "proposed"
        assert rows[0]["batch_id"] == result["batch_id"]
        assert rows[0]["note"] == "try this"
        assert json.loads(rows[0]["definition_json"]) == bundle["templates"][0]["definition"]
        assert bundle_path  # 分发走 bundle 本身，与路径无关

    def test_resend_same_bundle_is_idempotent(self):
        bundle = _bundle(_agent_definition())
        first = T.distribute_bundle(bundle, [OTHER], proposed_by="cli:test")
        second = T.distribute_bundle(bundle, [OTHER], proposed_by="cli:test")
        assert first["batch_id"] == second["batch_id"]
        assert second["created"] == 0 and second["existing"] == 1
        assert _count("cron_template_proposals") == 1
        assert _count("cron_jobs") == 0

    def test_explicit_batch_id_creates_new_proposals(self):
        bundle = _bundle(_agent_definition())
        T.distribute_bundle(bundle, [OTHER], batch_id="batch-one", proposed_by="cli:test")
        T.distribute_bundle(bundle, [OTHER], batch_id="batch-two", proposed_by="cli:test")
        assert _count("cron_template_proposals") == 2

    def test_distribute_refuses_sensitive_bundle(self):
        defn = _base_definition(prompt=f"token={TestSensitiveContent.SECRET}")
        with pytest.raises(T.TemplateError) as exc:
            T.distribute_bundle(_bundle(defn), [OTHER], proposed_by="cli:test")
        assert exc.value.code == "sensitive_content_detected"
        assert _count("cron_template_proposals") == 0

    def test_distribute_refuses_invalid_recipient(self):
        with pytest.raises(T.TemplateError) as exc:
            T.distribute_bundle(_bundle(_base_definition()), ["../bad", OTHER], proposed_by="cli:test")
        assert exc.value.code == "owner_invalid"
        assert _count("cron_template_proposals") == 0

    def test_multi_template_bundle_distributes_every_template(self):
        bundle = _multi_bundle(
            _agent_definition(name="Agent sweep A", prompt="summarize A"),
            _base_definition(name="Script sweep B"),
        )
        result = T.distribute_bundle(bundle, [OTHER, MAPPED], proposed_by="cli:test")
        assert result["ok"] is True
        assert result["created"] == 4 and result["existing"] == 0
        assert [t["template_id"] for t in result["templates"]] == [
            f"{TEMPLATE_ID}-1",
            f"{TEMPLATE_ID}-2",
        ]
        assert _count("cron_template_proposals") == 4
        assert _count("cron_jobs") == 0
        assert _count("cron_run_log") == 0
        for recipient in (OTHER, MAPPED):
            rows = T.list_proposals(recipient)
            assert len(rows) == 2
            assert {r["template_id"] for r in rows} == {
                f"{TEMPLATE_ID}-1",
                f"{TEMPLATE_ID}-2",
            }
            assert all(r["batch_id"] == result["batch_id"] for r in rows)

    def test_multi_template_bundle_resend_is_idempotent(self):
        bundle = _multi_bundle(
            _agent_definition(name="Agent sweep A", prompt="summarize A"),
            _base_definition(name="Script sweep B"),
        )
        first = T.distribute_bundle(bundle, [OTHER, MAPPED], proposed_by="cli:test")
        second = T.distribute_bundle(bundle, [OTHER, MAPPED], proposed_by="cli:test")
        assert first["batch_id"] == second["batch_id"]
        assert second["created"] == 0 and second["existing"] == 4
        assert _count("cron_template_proposals") == 4
        assert _count("cron_jobs") == 0

    def test_explicit_template_id_distributes_only_that_template(self):
        bundle = _multi_bundle(
            _agent_definition(name="Agent sweep A", prompt="summarize A"),
            _base_definition(name="Script sweep B"),
        )
        result = T.distribute_bundle(
            bundle, [OTHER, MAPPED], template_id=f"{TEMPLATE_ID}-2", proposed_by="cli:test"
        )
        assert result["created"] == 2
        assert [t["template_id"] for t in result["templates"]] == [f"{TEMPLATE_ID}-2"]
        assert _count("cron_template_proposals") == 2
        assert {r["template_id"] for r in T.list_proposals(OTHER)} == {f"{TEMPLATE_ID}-2"}

    def test_unknown_template_id_still_rejected(self):
        bundle = _multi_bundle(
            _agent_definition(name="Agent sweep A", prompt="summarize A"),
            _base_definition(name="Script sweep B"),
        )
        with pytest.raises(T.TemplateError) as exc:
            T.distribute_bundle(bundle, [OTHER], template_id="no-such-template",
                                proposed_by="cli:test")
        assert exc.value.code == "template_not_found"
        assert _count("cron_template_proposals") == 0

    def test_multi_template_distribute_via_cli(self, monkeypatch, capsys, tmp_path):
        bundle = _multi_bundle(
            _agent_definition(name="Agent sweep A", prompt="summarize A"),
            _base_definition(name="Script sweep B"),
        )
        path = _write_bundle(tmp_path, bundle)
        rc, out = _run_cli(
            monkeypatch, capsys, "cron", "template", "distribute", path,
            "--to", f"{OTHER},{MAPPED}",
        )
        assert rc == 0
        payload = json.loads(out)
        assert payload["ok"] is True and payload["created"] == 4
        assert _count("cron_jobs") == 0

        rc, out = _run_cli(
            monkeypatch, capsys, "cron", "template", "distribute", path,
            "--to", OTHER, "--template-id", f"{TEMPLATE_ID}-1",
        )
        assert rc == 0
        assert json.loads(out)["templates"] == [
            {"template_id": f"{TEMPLATE_ID}-1", "revision": bundle["templates"][0]["revision"]}
        ]

    def test_distribute_cli_and_proposals_cli(self, monkeypatch, capsys, tmp_path):
        path = _write_bundle(tmp_path, _bundle(_agent_definition()))
        rc, out = _run_cli(
            monkeypatch, capsys, "cron", "template", "distribute", path,
            "--to", f"{OTHER},{MAPPED}", "--note", "batch note",
        )
        assert rc == 0
        payload = json.loads(out)
        assert payload["ok"] is True and payload["created"] == 2
        assert _count("cron_jobs") == 0

        rc, out = _run_cli(monkeypatch, capsys, "cron", "template", "proposals", "--owner", OTHER)
        assert rc == 0
        assert TEMPLATE_ID in out and "proposed" in out and "batch note" in out


class TestDistributeDoesNotSchedule:

    async def test_scheduler_tick_ignores_proposals(self):
        bundle = _bundle(_agent_definition())
        T.distribute_bundle(bundle, [OTHER], proposed_by="cli:test")
        assert _count("cron_jobs") == 0
        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 0
        assert _count("cron_jobs") == 0
        assert _count("cron_run_log") == 0
        assert _count("cron_template_proposals") == 1


# ── 5. 本地接管（adopt）──────────────────────────────────────


class TestAdopt:

    def test_adopt_creates_job_with_explicit_local_identity(self):
        defn = _agent_definition(
            steps=[{"title": "Step A", "assignee": "remote-owner", "body": "first"}]
        )
        result = T.adopt_bundle(
            _bundle(defn),
            owner=CALLER,
            delivery_target=ALLOWED_CHAT,
            map_assignee={"remote-owner": MAPPED},
            applied_by="cli:tester",
        )
        assert result["status"] == "adopted", result["errors"]
        job = S.get_job(result["job_id"])
        assert job is not None
        assert job["owner"] == CALLER
        assert job["delivery_target"] == ALLOWED_CHAT
        assert job["created_by"] == "cli:tester"
        steps = json.loads(job["steps"])
        assert steps[0]["assignee"] == MAPPED
        assert job["skills"] == "known-skill"

        rows = T._application_rows(TEMPLATE_ID, CALLER)
        assert len(rows) == 1
        assert rows[0]["revision"] == result["revision"]
        assert rows[0]["status"] == "active"
        assert rows[0]["job_id"] == job["id"]

        audit = S.audit_trail(job["id"])
        tpl_rows = [a for a in audit if a["field"] == "template"]
        assert len(tpl_rows) == 1
        assert tpl_rows[0]["new_value"] == f"{TEMPLATE_ID}@{result['revision']}"
        assert tpl_rows[0]["reason"] == "adopted via cli"

    def test_adopt_is_idempotent_for_same_revision(self):
        bundle = _bundle(_agent_definition())
        first = T.adopt_bundle(
            bundle, owner=CALLER, delivery_target=ALLOWED_CHAT, applied_by="cli:test"
        )
        assert first["status"] == "adopted"
        again = T.adopt_bundle(
            bundle, owner=CALLER, delivery_target=ALLOWED_CHAT, applied_by="cli:test"
        )
        assert again["status"] == "already_adopted"
        assert again["job_id"] == first["job_id"]
        assert _count("cron_jobs") == 1
        assert _count("cron_template_applications") == 1

    def test_orphaned_application_requires_recreate(self):
        bundle = _bundle(_agent_definition())
        first = T.adopt_bundle(
            bundle, owner=CALLER, delivery_target=ALLOWED_CHAT, applied_by="cli:test"
        )
        S.remove_job(first["job_id"], changed_by="cli:test")

        orphaned = T.adopt_bundle(
            bundle, owner=CALLER, delivery_target=ALLOWED_CHAT, applied_by="cli:test"
        )
        assert orphaned["status"] == "orphaned_application"
        assert _count("cron_jobs") == 0
        assert T._application_rows(TEMPLATE_ID, CALLER)[0]["status"] == "orphaned"

        recreated = T.adopt_bundle(
            bundle, owner=CALLER, delivery_target=ALLOWED_CHAT, applied_by="cli:test",
            recreate=True,
        )
        assert recreated["status"] == "adopted"
        assert _count("cron_jobs") == 1
        assert S.get_job(recreated["job_id"]) is not None
        rows = T._application_rows(TEMPLATE_ID, CALLER)
        assert len(rows) == 1 and rows[0]["status"] == "active"
        assert rows[0]["revision"] == recreated["revision"]

    def test_new_revision_conflicts_until_old_job_disabled(self):
        rev1 = _bundle(_agent_definition())
        first = T.adopt_bundle(
            rev1, owner=CALLER, delivery_target=ALLOWED_CHAT, applied_by="cli:test"
        )
        assert first["status"] == "adopted"

        rev2 = _bundle(_agent_definition(name="Agent sweep v2"))
        assert rev2["templates"][0]["revision"] != rev1["templates"][0]["revision"]

        conflict = T.adopt_bundle(
            rev2, owner=CALLER, delivery_target=ALLOWED_CHAT, applied_by="cli:test"
        )
        assert conflict["status"] == "revision_conflict"
        assert conflict["conflicting_job_id"] == first["job_id"]
        assert _count("cron_jobs") == 1

        S.set_job_status(first["job_id"], "disabled", changed_by="cli:test")
        adopted = T.adopt_bundle(
            rev2, owner=CALLER, delivery_target=ALLOWED_CHAT, applied_by="cli:test"
        )
        assert adopted["status"] == "adopted"
        assert adopted["job_id"] != first["job_id"]
        rows = {r["revision"]: r for r in T._application_rows(TEMPLATE_ID, CALLER)}
        assert rows[rev1["templates"][0]["revision"]]["status"] == "superseded"
        assert rows[adopted["revision"]]["status"] == "active"
        assert _count("cron_jobs") == 2
        active = [j for j in S.list_jobs() if j["status"] == "active"]
        assert len(active) == 1 and active[0]["id"] == adopted["job_id"]

    def test_adopt_from_proposal_marks_it_adopted(self):
        bundle = _bundle(_agent_definition())
        T.distribute_bundle(bundle, [OTHER], proposed_by="cli:test")
        proposal = T.list_proposals(OTHER)[0]

        result = T.adopt_proposal(
            int(proposal["id"]),
            owner=OTHER,
            delivery_target="home",
            applied_by="cli:test",
        )
        assert result["status"] == "adopted", result["errors"]
        job = S.get_job(result["job_id"])
        assert job["owner"] == OTHER
        updated = T.get_proposal(int(proposal["id"]))
        assert updated["status"] == "adopted"
        assert updated["resolved_job_id"] == result["job_id"]
        assert updated["resolved_at"]

    def test_adopt_rejected_leaves_no_application(self):
        result = T.adopt_bundle(
            _bundle(_agent_definition(skills="ghost-skill")),
            owner=CALLER,
            delivery_target=ALLOWED_CHAT,
            applied_by="cli:test",
        )
        assert result["status"] == "rejected"
        assert any(e["code"] == "skill_missing" for e in result["errors"])
        assert _count("cron_template_applications") == 0
        assert _count("cron_jobs") == 0

    def test_create_failure_removes_pending_application(self, monkeypatch):
        bundle = _bundle(_agent_definition())

        def _boom(**kwargs):
            raise S.CronError("simulated create failure")

        monkeypatch.setattr(S, "create_job", _boom)
        result = T.adopt_bundle(
            bundle, owner=CALLER, delivery_target=ALLOWED_CHAT, applied_by="cli:test"
        )
        assert result["status"] == "rejected"
        assert result["errors"][0]["code"] == "create_failed"
        assert _count("cron_template_applications") == 0
        assert _count("cron_jobs") == 0

    def test_cli_adopt_exit_codes(self, monkeypatch, capsys, tmp_path):
        path = _write_bundle(tmp_path, _bundle(_agent_definition()))
        rc, out = _run_cli(
            monkeypatch, capsys, "cron", "template", "adopt", "--file", path,
            "--owner", CALLER, "--delivery-target", ALLOWED_CHAT,
        )
        assert rc == 0
        payload = json.loads(out)
        assert payload["status"] == "adopted"
        job_id = payload["job_id"]

        # 同修订重 adopt ⇒ already_adopted（exit 0，不新建）
        rc, out = _run_cli(
            monkeypatch, capsys, "cron", "template", "adopt", "--file", path,
            "--owner", CALLER, "--delivery-target", ALLOWED_CHAT,
        )
        assert rc == 0
        assert json.loads(out)["status"] == "already_adopted"
        assert json.loads(out)["job_id"] == job_id
        assert _count("cron_jobs") == 1

        # 缺投递目标 ⇒ 退出码 2（不默认 home），不建任务
        rc, out = _run_cli(
            monkeypatch, capsys, "cron", "template", "adopt", "--file", path, "--owner", CALLER,
        )
        assert rc == 2
        assert any(e["code"] == "delivery_target_required" for e in json.loads(out)["errors"])
        assert _count("cron_jobs") == 1

    def test_cli_preview_proposal_is_read_only(self, monkeypatch, capsys):
        bundle = _bundle(_agent_definition())
        T.distribute_bundle(bundle, [OTHER], proposed_by="cli:test")
        proposal_id = str(T.list_proposals(OTHER)[0]["id"])
        before = (_count("cron_jobs"), _count("cron_template_applications"))
        rc, out = _run_cli(
            monkeypatch, capsys, "cron", "template", "preview", "--proposal", proposal_id,
            "--owner", OTHER, "--delivery-target", "home",
        )
        assert rc == 0, out
        payload = json.loads(out)
        assert payload["ok"] is True
        assert payload["template_id"] == TEMPLATE_ID
        assert payload["resolved"]["owner"] == OTHER
        assert (_count("cron_jobs"), _count("cron_template_applications")) == before

    def test_cli_adopt_proposal(self, monkeypatch, capsys, tmp_path):
        path = _write_bundle(tmp_path, _bundle(_agent_definition()))
        rc, out = _run_cli(
            monkeypatch, capsys, "cron", "template", "distribute", path, "--to", OTHER
        )
        assert rc == 0
        proposal_id = str(T.list_proposals(OTHER)[0]["id"])
        rc, out = _run_cli(
            monkeypatch, capsys, "cron", "template", "adopt", "--proposal", proposal_id,
            "--owner", OTHER, "--delivery-target", "home",
        )
        assert rc == 0
        assert json.loads(out)["status"] == "adopted"
        assert S.get_job(json.loads(out)["job_id"])["owner"] == OTHER


# ── 6. SelfGuard：拦 template adopt，只读放行 ─────────────────


class TestSelfGuardTemplateAdopt:

    @pytest.mark.parametrize("cmd", [
        "shepherd cron template adopt --file b.json --owner alice --delivery-target home",
        "python -m shepherd cron template adopt --proposal 3 --owner alice --delivery-target home",
        "python3 -m shepherd cron template adopt --file b.json",
        "bash -c 'shepherd cron template adopt --file b.json --owner alice'",
        "echo 'shepherd cron template adopt --file b.json' | bash",
        "sudo shepherd cron template adopt --file b.json",
    ])
    def test_adopt_blocked(self, cmd):
        result = check_command(cmd)
        assert result.blocked is True
        assert result.category == "cron_bypass"
        assert result.decision == "deny"

    @pytest.mark.parametrize("cmd", [
        "shepherd cron template preview --file b.json --owner alice --delivery-target home",
        "shepherd cron template export job-1 --out /tmp/x.json",
        "shepherd cron template proposals --owner alice",
        "shepherd cron template distribute b.json --to alice",
        "grep -rn 'shepherd cron template adopt' docs/",
        "echo 'use shepherd cron template adopt to finish'",
    ])
    def test_read_only_and_narrative_forms_allowed(self, cmd):
        assert check_command(cmd).blocked is False


# ── 7. 迁移 042 + 自愈同构 ───────────────────────────────────


def _table_shape(conn: sqlite3.Connection, table: str) -> list[tuple]:
    return [(r[1], r[2], r[3], r[5]) for r in conn.execute(f"PRAGMA table_info({table})")]


class TestMigration042:

    def test_migration_declares_runtime_carrier_and_is_additive(self):
        assert MIGRATION_042.exists()
        text = MIGRATION_042.read_text(encoding="utf-8")
        assert "carrier-db: runtime" in text
        assert "requires-table: cron_jobs" in text
        assert "UPDATE " not in text.upper().replace("UPDATES", "")
        assert "ALTER TABLE" not in text.upper()

    def test_migration_is_idempotent_and_matches_selfheal(self, tmp_path):
        legacy = tmp_path / "legacy-runtime.db"
        conn = sqlite3.connect(str(legacy))
        try:
            conn.executescript(
                "CREATE TABLE cron_jobs (id TEXT PRIMARY KEY, name TEXT NOT NULL, "
                "schedule TEXT NOT NULL, job_type TEXT NOT NULL, owner TEXT);"
            )
            conn.commit()
        finally:
            conn.close()

        runner = MigrationRunner(str(legacy), migrations_dir=str(RUNTIME_MIGRATIONS))
        runner.ensure_schema_version_table()
        migration = Migration(
            version=42, name=MIGRATION_042.stem, path=str(MIGRATION_042),
            description="042_cron_templates",
        )
        assert MigrationRunner._declared_carrier(migration) == "runtime"
        runner.apply(migration)
        conn = sqlite3.connect(str(legacy))
        try:
            conn.execute("DELETE FROM schema_version WHERE version = 42")
            conn.commit()
        finally:
            conn.close()
        runner.apply(migration)

        conn = sqlite3.connect(str(legacy))
        conn.row_factory = sqlite3.Row
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert {"cron_template_proposals", "cron_template_applications"} <= tables
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            assert {"idx_ctp_owner", "idx_cta_owner", "idx_cta_job"} <= indexes
            migrated = {t: _table_shape(conn, t) for t in ("cron_template_proposals",
                                                           "cron_template_applications")}
        finally:
            conn.close()

        # 自愈 DDL 同构：全新库 ensure_schema() 与迁移后的老库逐列一致
        fresh = tmp_path / "fresh-runtime.db"
        os.environ["SHEPHERD_RUNTIME_DB_PATH"] = str(fresh)
        try:
            S.ensure_schema()
            conn = sqlite3.connect(str(fresh))
            try:
                healed = {t: _table_shape(conn, t) for t in ("cron_template_proposals",
                                                             "cron_template_applications")}
            finally:
                conn.close()
        finally:
            os.environ["SHEPHERD_RUNTIME_DB_PATH"] = str(tmp_path / "runtime.db")
        assert healed == migrated

    def test_unique_keys_are_enforced(self):
        S.ensure_schema()
        now = "2027-01-02 00:00:00"
        with S._tx() as conn:
            conn.execute(
                """INSERT INTO cron_template_proposals
                   (batch_id, template_id, revision, definition_json, recipient_owner, proposed_at)
                   VALUES ('b1', 'nightly-backup', 'rev1', '{}', 'alice', ?)""", (now,)
            )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    """INSERT INTO cron_template_proposals
                       (batch_id, template_id, revision, definition_json, recipient_owner)
                       VALUES ('b1', 'nightly-backup', 'rev1', '{}', 'alice')"""
                )
            conn.execute(
                """INSERT INTO cron_template_applications
                   (template_id, revision, owner, job_id, status) VALUES ('nightly-backup', 'rev1', 'alice', 'job-1', 'active')"""
            )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    """INSERT INTO cron_template_applications
                       (template_id, revision, owner, job_id, status) VALUES ('nightly-backup', 'rev1', 'alice', 'job-2', 'active')"""
                )


# ── 8. agent cron tool 不新增模板动作 ────────────────────────


def test_cron_tool_has_no_template_actions():
    for action in ("export", "import", "adopt", "distribute", "template"):
        assert action not in C.ACTIONS
    assert "template" not in C.MUTATING_ACTIONS
