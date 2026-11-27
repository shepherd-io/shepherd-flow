"""工具面：一个工具 = 一个已存在的内核操作。

- 不做「万能 HTTP 转发」（那等于把整个接口面暴露给模型，还丢掉裁剪能力）。
- 写工具一律透传 ``idempotency_key`` 与 ``expected_revision``：
  模型侧的调用会重试，没有幂等键就会重复领取 / 重复交付。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Callable

from shepherd.mcp.kernel import KernelClient, ToolError


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict
    handler: Callable[[KernelClient, dict], Any]


def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {
        "type": "object",
        "properties": props,
        "required": required or [],
        "additionalProperties": True,
    }


_STR = {"type": "string"}
_INT = {"type": "integer"}


def _idempotency(args: dict) -> str:
    return str(args.get("idempotency_key") or f"mcp-{uuid.uuid4().hex}")


def _find_task(node: Any, task_id: str, depth: int = 0) -> dict | None:
    """在 story 详情里定位任务（结构可能嵌套，按 id 深搜更稳）。"""
    if depth > 6:
        return None
    if isinstance(node, dict):
        if str(node.get("id") or node.get("task_id") or "") == task_id:
            return node
        for value in node.values():
            hit = _find_task(value, task_id, depth + 1)
            if hit:
                return hit
    elif isinstance(node, list):
        for item in node:
            hit = _find_task(item, task_id, depth + 1)
            if hit:
                return hit
    return None


# ── 读 ───────────────────────────────────────────────────────────────
def _whoami(client: KernelClient, args: dict) -> dict:
    session = client.session
    return {
        "kernel_uid": session.uid,
        "handle": session.handle,
        "flute_uid": session.flute_uid,
        "api_url": session.api_url,
    }


def _list_projects(client: KernelClient, args: dict) -> dict:
    return client.get("/v1/projects")


def _list_stories(client: KernelClient, args: dict) -> dict:
    return client.get(f"/v1/projects/{args['project_id']}/stories")


def _get_story(client: KernelClient, args: dict) -> dict:
    return client.get(f"/v1/stories/{args['story_id']}")


def _get_story_flow(client: KernelClient, args: dict) -> dict:
    return client.get(f"/v1/stories/{args['story_id']}/flow")


def _get_story_events(client: KernelClient, args: dict) -> dict:
    return client.get(f"/v1/stories/{args['story_id']}/events")


def _get_operation(client: KernelClient, args: dict) -> dict:
    return client.get(f"/v1/operations/{args['key']}")


def _status_semantics(client: KernelClient, args: dict) -> dict:
    return client.get("/v1/meta/status-semantics")


def _get_task_context(client: KernelClient, args: dict) -> dict:
    story_id = args["story_id"]
    task_id = args["task_id"]
    detail = client.get(f"/v1/stories/{story_id}")
    task = _find_task(detail, task_id)
    if task is None:
        raise ToolError(
            "not_found", f"故事 {story_id} 里没有任务 {task_id}", detail={"story_id": story_id}
        )
    return {"story_id": story_id, "task": task, "story": detail}


# ── 写 ───────────────────────────────────────────────────────────────
def _claim(client: KernelClient, args: dict) -> dict:
    body = {"lease_seconds": int(args.get("lease_seconds", 3600))}
    if args.get("assignee_uid"):
        body["assignee_uid"] = args["assignee_uid"]
    return client.post(
        f"/v1/tasks/{args['task_id']}/claims",
        body,
        if_match=str(args.get("expected_revision", "0")),
        idempotency_key=_idempotency(args),
    )


def _release(client: KernelClient, args: dict) -> dict:
    body = {"reason": args.get("reason", "released")}
    return client.delete(
        f"/v1/claims/{args['claim_id']}",
        body,
        if_match=str(args.get("expected_revision", "0")),
    )


def _start_run(client: KernelClient, args: dict) -> dict:
    return client.post(
        f"/v1/claims/{args['claim_id']}/runs",
        args.get("body") or {},
        if_match=str(args.get("expected_revision", "0")),
        idempotency_key=_idempotency(args),
    )


def _heartbeat(client: KernelClient, args: dict) -> dict:
    return client.post(f"/v1/runs/{args['run_id']}/heartbeat", args.get("body") or {})


def _block(client: KernelClient, args: dict) -> dict:
    return client.post(f"/v1/runs/{args['run_id']}/block", args.get("body") or {})


def _stop_request(client: KernelClient, args: dict) -> dict:
    return client.post(f"/v1/runs/{args['run_id']}/stop-request")


def _stop_confirm(client: KernelClient, args: dict) -> dict:
    return client.post(f"/v1/runs/{args['run_id']}/stop-confirm", args.get("body") or {})


def _deliver(client: KernelClient, args: dict) -> dict:
    body = dict(args.get("body") or {})
    return client.post(
        f"/v1/tasks/{args['task_id']}/deliveries",
        body,
        if_match=str(args["expected_revision"]) if args.get("expected_revision") is not None else None,
        idempotency_key=_idempotency(args),
    )


def _create_acceptance(client: KernelClient, args: dict) -> dict:
    return client.post(
        f"/v1/deliveries/{args['delivery_id']}/acceptances",
        args.get("body") or {},
        idempotency_key=_idempotency(args),
    )


def _verdict(client: KernelClient, args: dict) -> dict:
    body: dict = {"verdict": args["verdict"]}
    if args.get("reason"):
        body["reason"] = args["reason"]
    return client.post(
        f"/v1/acceptances/{args['acceptance_id']}/verdict",
        body,
        if_match=str(args["expected_revision"]) if args.get("expected_revision") is not None else None,
        idempotency_key=_idempotency(args),
    )


def _reassign(client: KernelClient, args: dict) -> dict:
    body = {"assignee_uid": args["assignee_uid"]}
    if args.get("reason"):
        body["reason"] = args["reason"]
    return client.post(f"/v1/tasks/{args['task_id']}/reassign", body)


def _decline(client: KernelClient, args: dict) -> dict:
    return client.post(f"/v1/tasks/{args['task_id']}/decline", {"reason": args.get("reason", "")})


TOOLS: tuple[Tool, ...] = (
    Tool("whoami", "确认这次调用对应哪个内核身份、哪个牧笛账号。排障第一步。",
         _obj({}), _whoami),
    Tool("list_projects", "列出我能看到的项目。", _obj({}), _list_projects),
    Tool("list_issues", "列出一个项目下的故事。", _obj({"project_id": _STR}, ["project_id"]),
         _list_stories),
    Tool("get_issue", "取工作项详情（含任务、验收标准、状态）。", _obj({"story_id": _STR}, ["story_id"]),
         _get_story),
    # deprecated 别名：老客户端仍叫 get_story；下个大版本删
    Tool("get_story", "（已废弃，用 get_issue）取工作项详情。", _obj({"story_id": _STR}, ["story_id"]),
         _get_story),
    Tool("get_story_flow", "取故事的生命周期流转记录。", _obj({"story_id": _STR}, ["story_id"]),
         _get_story_flow),
    Tool("get_story_events", "取故事的事件流（审计用）。", _obj({"story_id": _STR}, ["story_id"]),
         _get_story_events),
    Tool("get_task_context", "一次拿到某个任务及其所属故事上下文（替代多次往返）。",
         _obj({"story_id": _STR, "task_id": _STR}, ["story_id", "task_id"]), _get_task_context),
    Tool("get_operation", "按幂等键查一次写操作的结果（重试前先查，别重复写）。",
         _obj({"key": _STR}, ["key"]), _get_operation),
    Tool("status_semantics", "取状态语义表（状态与原因的对应关系）。", _obj({}), _status_semantics),
    Tool("claim_task", "领取任务。expected_revision 用来让「有人先到」成为可判定的冲突。",
         _obj({"task_id": _STR, "lease_seconds": _INT, "expected_revision": _STR,
               "assignee_uid": _STR, "idempotency_key": _STR}, ["task_id"]), _claim),
    Tool("release_claim", "释放领取（reason 是契约语义，不只是备注）。",
         _obj({"claim_id": _STR, "reason": _STR, "expected_revision": _STR}, ["claim_id"]), _release),
    Tool("start_run", "在领取下开一次执行。",
         _obj({"claim_id": _STR, "body": {"type": "object"}, "expected_revision": _STR,
               "idempotency_key": _STR}, ["claim_id"]), _start_run),
    Tool("heartbeat_run", "续租（长任务必须定期调用，否则租约到期）。",
         _obj({"run_id": _STR, "body": {"type": "object"}}, ["run_id"]), _heartbeat),
    Tool("block_run", "把执行置为阻塞并说明原因。",
         _obj({"run_id": _STR, "body": {"type": "object"}}, ["run_id"]), _block),
    Tool("stop_request_run", "请求停止（通知，不改状态）。", _obj({"run_id": _STR}, ["run_id"]),
         _stop_request),
    Tool("stop_confirm_run", "确认停止。", _obj({"run_id": _STR, "body": {"type": "object"}}, ["run_id"]),
         _stop_confirm),
    Tool("submit_delivery", "提交交付物。body 按契约传（产物清单、说明等）。",
         _obj({"task_id": _STR, "body": {"type": "object"}, "expected_revision": _STR,
               "idempotency_key": _STR}, ["task_id"]), _deliver),
    Tool("create_acceptance", "为一次交付建独立验收（验收人不能是交付人）。",
         _obj({"delivery_id": _STR, "body": {"type": "object"}, "idempotency_key": _STR},
              ["delivery_id"]), _create_acceptance),
    Tool("record_verdict", "落验收结论：pass / fail。",
         _obj({"acceptance_id": _STR, "verdict": _STR, "reason": _STR,
               "expected_revision": _STR, "idempotency_key": _STR},
              ["acceptance_id", "verdict"]), _verdict),
    Tool("reassign_task", "把任务改派给另一个内核 uid。",
         _obj({"task_id": _STR, "assignee_uid": _STR, "reason": _STR},
              ["task_id", "assignee_uid"]), _reassign),
    Tool("decline_task", "拒绝指派（指派三态的第三态）。",
         _obj({"task_id": _STR, "reason": _STR}, ["task_id"]), _decline),
)

_BY_NAME = {tool.name: tool for tool in TOOLS}


def tool_specs() -> list[dict]:
    """MCP ``tools/list`` 的返回体。"""
    return [
        {"name": t.name, "description": t.description, "inputSchema": t.input_schema}
        for t in TOOLS
    ]


def call_tool(client: KernelClient, name: str, args: dict | None = None) -> Any:
    tool = _BY_NAME.get(name)
    if tool is None:
        raise ToolError("invalid", f"未知工具：{name}")
    return tool.handler(client, args or {})
