# ADR-A070: 空环境变量按「未设置」处理 —— 工作区锚点不再静默落到进程 CWD

- **ID**：ADR-A070
- **Date**：2026-12-11
- **Status**：accepted
- **Context**：`SHEPHERD_WORKSPACE` 在老实例里被骨架写成 `SHEPHERD_WORKSPACE=`（存在且为空）。`paths.get_workspace_path()` 与 read_file / write_file / terminal 各自复制了一份 `os.environ.get(k, default)`，而 `get(k, default)` 对空串返回空串 ⇒ `Path("") == Path(".")` ⇒ 工作区锚点变成进程 CWD（systemd unit 的 `WorkingDirectory=`，即框架 checkout）。文件写进源码树、升级时被 `git clean` 删掉，全程无报错。备选方案：只改渲染器（不写空行）、只改读取端、两者都改。
- **Decision**：两层都改。读取端统一走 `paths.get_workspace_path()`，空串 / 纯空白按未设置处理，默认 `$SHEPHERD_HOME/workspaces/<profile>`；三个工具删掉各自复制的解析逻辑。渲染器新增 `KeySpec.comment_only`，`SHEPHERD_WORKSPACE` 只写 `# SHEPHERD_WORKSPACE=` 注释占位，不写生效空行；`plan()` 把已存在的注释占位视为已补齐，保持幂等。
- **Consequences**：工具在空 env 下的默认落点从 `/tmp/shepherd_ws` 变为 `$SHEPHERD_HOME/workspaces/<profile>`；依赖 `/tmp` 落点的脚本需改。其余可选键仍写生效空行（它们的消费者已把空值当未设置），避免改变 `env_skeleton` 的「新键可见性」语义。
- **Related**：[configuration.md](../design/configuration.md) §路径解析 / §7.1、`src/shepherd/paths.py`、`src/shepherd/deploy/env_skeleton.py`、`src/shepherd/tools/{read_file,write_file,terminal}.py`
