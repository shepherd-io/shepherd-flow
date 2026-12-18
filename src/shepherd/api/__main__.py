"""``python -m shepherd.api`` —— 启动接口服务（读侧 + claims 三个写操作）。

两种用法：

- ``python -m shepherd.api --check``：只做就绪自检（不开端口、不写库），退出码
  0/1 —— 给 systemd 的 ``ExecStartPre`` 用，起服务前先证明「库读得到、迁移已应用」。
- ``python -m shepherd.api``：监听并服务。默认 ``127.0.0.1:8767``，对外由 nginx 终结。

环境变量（都只在没有命令行参数时生效）：

- ``SHEPHERD_API_HOST`` / ``SHEPHERD_API_PORT``
- ``SHEPHERD_API_AUDIENCE``（凭据受众，必须与铸凭据时的 ``aud`` 逐字相等）
- ``SHEPHERD_CURSOR_HMAC_KEY``（不配则退化为进程内临时密钥 ⇒ 重启后旧游标作废）
- ``SHEPHERD_API_AUDIT_DB``（拒绝审计库路径）

日志只写 stderr。**读请求不写库**（连接以 ``mode=ro`` 打开）；写请求（批次 B 起的
claims 三个操作）由 :mod:`shepherd.flow.commands` 在自开的 ``BEGIN IMMEDIATE``
事务里落库 —— 起服务前仍需 :func:`_readiness` 证明库可读、迁移已应用。
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from collections.abc import Sequence

from shepherd import schema_baseline
from shepherd.api import db as db_access
from shepherd.api.app import SERVICE_VERSION, ApiApp, Config, contract_coverage
from shepherd.api.server import DEFAULT_HOST, DEFAULT_PORT, serve


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shepherd.api",
        description="Shepherd 只读 API（health / ready / projects / stories / events / flow）",
    )
    parser.add_argument("--host", default=_env("SHEPHERD_API_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=_env_int("SHEPHERD_API_PORT", DEFAULT_PORT))
    parser.add_argument("--db", default="", help="flow.db 路径（默认走 SHEPHERD_HOME 解析）")
    parser.add_argument("--audience", default="", help="凭据受众（默认 SHEPHERD_API_AUDIENCE）")
    parser.add_argument("--audit-db", default="", help="拒绝审计库路径（默认走数据目录）")
    parser.add_argument(
        "--check",
        action="store_true",
        help="只做就绪自检后退出（不监听端口）",
    )
    parser.add_argument("--quiet", action="store_true", help="不输出访问日志")
    parser.add_argument("--version", action="version", version=f"shepherd-api {SERVICE_VERSION}")
    return parser


def _probe_db_error(path: str) -> str:
    """库打不开时给一句**能修**的原因（区分「没有库」/「权限」/「WAL 辅助文件」）。"""
    import sqlite3

    if not os.path.exists(path):
        return f"flow.db 不存在：{path}"
    for uri in (f"file:{path}?mode=ro", f"file:{path}?mode=ro&immutable=1"):
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            try:
                conn.execute("SELECT 1").fetchone()
                return f"只读打开可用但常规连接失败（检查目录写权限 / -wal -shm）：{path}"
            finally:
                conn.close()
        except sqlite3.Error as exc:
            last = str(exc)
    return f"{last}（{path}；常见原因：目录不可写导致 -shm/-wal 无法建立）"


def _readiness(config: Config) -> dict:
    conn, readonly = db_access.connect_readonly(config.resolved_db_path())
    try:
        report = db_access.readiness(
            conn, strict_readonly=readonly,
            error="" if conn is not None else _probe_db_error(config.resolved_db_path()),
            db_path=config.resolved_db_path(),
        )
    finally:
        db_access.close_quietly(conn)
    report["contract_covered"] = _contract_covered()
    report.update({"service": config.service, "version": SERVICE_VERSION})
    return report


def _contract_covered() -> str:
    """契约覆盖度（**由 yaml 与路由表算出**，不是常量）。

    契约文件缺失/不可解析**不得**让就绪探针判死：``ready`` 讲的是「库读得到、
    迁移跑完了」，契约文档是仓库资产（打包安装时可能没带）—— 这里如实降级成
    ``unknown`` 并附原因，不假装覆盖住了。
    """
    try:
        return str(contract_coverage()["contract_covered"])
    except Exception as exc:  # noqa: BLE001 - 文档缺失不是服务故障
        return f"unknown({type(exc).__name__})"


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = Config(
        db_path=args.db or None,
        audience=args.audience or None,
        audit_path=args.audit_db or None,
    )

    if args.check:
        report = _readiness(config)
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        return 0 if report.get("ready") else 1

    preflight = _readiness(config)
    if preflight.get("error_code") == schema_baseline.CODE_SCHEMA_UNSUPPORTED:
        # flow.db 低于支持基线 / 无法判定 ⇒ 拒绝起服务（不能静默监听后再 /ready 503）。
        from shepherd.api import errors

        envelope = errors.schema_unsupported(preflight.get("details") or {}).envelope(
            "api-startup"
        )
        print(json.dumps(envelope, ensure_ascii=False, sort_keys=True), file=sys.stderr, flush=True)
        return 1

    log_sink = None if args.quiet else (lambda line: print(line, file=sys.stderr, flush=True))
    server = serve(ApiApp(config), host=args.host, port=args.port, log_sink=log_sink)
    host, port = server.server_address[:2]

    def _stop(_signum: int, _frame: object) -> None:
        # shutdown() 必须由另一个线程调用（serve_forever 占着主线程）。
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):  # 非主线程 / 不支持的平台
            pass

    print(
        f"shepherd-api {SERVICE_VERSION} listening on {host}:{port} "
        f"db={config.resolved_db_path()} audience={config.resolved_audience()}",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
