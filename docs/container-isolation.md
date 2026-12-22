# 容器隔离执行后端（Container Isolation）

容器隔离为 Agent Hub 的 CLI 执行器（`codex`、`claude`、`antigravity`）提供可选的 Docker 容器包装。**默认关闭**（省略 `isolation` 或 `"isolation": {"kind": "host"}` 时保持宿主机执行）。

## 1. 配置方式

在 `~/.agent-hub/config.json` 的单个执行器下配置 `isolation` 对象：

```json
{
  "agents": {
    "codex_container": {
      "enabled": false,
      "kind": "codex",
      "executable": "codex",
      "isolation": {
        "kind": "container",
        "runtime": "docker",
        "image": "your-registry/agent-hub-codex:latest",
        "network": "none",
        "memory": "4g",
        "cpus": 2,
        "pids_limit": 256,
        "extra_ro_mounts": [
          "/Users/your-name/.codex"
        ]
      }
    }
  }
}
```

### 字段说明

| 字段 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `kind` | 是 | — | `"host"`（等同省略，宿主机执行）或 `"container"`（启用容器包装） |
| `runtime` | 否 | `"docker"` | 容器运行时，目前仅支持 `"docker"` |
| `image` | `container` 时必填 | — | 容器镜像名（不允许空白、控制字符或前导 `-`） |
| `network` | 否 | `"none"` | `"none"`（完全断网）或 `"bridge"`（放开网络访问） |
| `memory` | 否 | `"4g"` | 内存上限（Docker `--memory` 格式，如 `"512m"`、`"4g"`） |
| `cpus` | 否 | `2` | CPU 上限（`(0, 128]` 数值） |
| `pids_limit` | 否 | `256` | 容器内进程数上限（`16–65536` 整数） |
| `extra_ro_mounts` | 否 | `[]` | 额外只读挂载的绝对路径列表（用于挂载执行器认证目录等） |

> 仅 CLI 执行器（`codex`、`claude`、`antigravity`）支持 `isolation.kind="container"`；`plugin`、`command`、`remote`、`muse` 配置为容器模式会直接报 `INVALID_CONFIG`。

## 2. 最小放行与加固参数

容器启动时固定注入以下参数（见 `src/agent_hub/container.py`）：

- **根文件系统只读与临时目录**：`--read-only` + `--tmpfs /tmp:rw,nosuid,nodev`（容器内固定 `TMPDIR=/tmp`，仅内存临时盘可写、退出即销毁，防止跨任务持久化；**不创建也不挂载宿主机任务独占 `TMPDIR`**，与宿主机 Codex 沙箱的独占 `TMPDIR` 相互独立）。
- **权限收敛**：`--cap-drop ALL`、`--security-opt no-new-privileges`、`--user <uid>:<gid>`、`--pids-limit`、`--memory`、`--cpus`。
- **生命周期清理与失败隔离**：`--rm`、含任务 ID 的 `--name agent-hub-<task_id>-<nonce>` 以及身份标签 `--label agent-hub.managed=true`、`--label agent-hub.task-id=<task_id>`、`--label agent-hub.instance=<name>`；任务取消或超时时先终止本地进程树，再按容器名 + label 校验容器身份后执行 `docker kill` 与 `docker rm -f`（最多重试 3 次，每次后以 `docker inspect` 确认容器已不存在）；若身份不匹配或重试耗尽仍无法确认容器退出，则记录 `error` 事件（`container_cleanup_failed`）并标记工作区隔离（沿用现有 `workspace_quarantined` 机制），阻止后续任务复用该工作区。
- **工作区与 Git 挂载（严格仅使用宿主侧已验证元数据）**：
  - 容器挂载仅信任 Hub 宿主侧已验证的 `task.workspace_gitdir` 与 `task.workspace_commondir`，**绝不读取工作区内 `.git` 或 `commondir` 指针**；缺少已验证元数据时（包含 `edit_worktree` 缺失元数据，或 `read_only` 工作区含 `.git` 指针/符号链接却无已验证元数据）直接报 `CONTAINER_UNAVAILABLE` 失败关闭。
  - `edit_worktree`：工作区按相同绝对路径 `rw` 挂载；外部 `git common dir` 以 `rw` 挂载，但将 `<common>/hooks`、`<common>/config`、`<common>/info`、`<common>/worktrees` 以只读（`readonly`）嵌套 bind mount 覆盖，再将本任务独占的 `gitdir` 以 `rw` 挂回（沿用 R7-03a `hub_ws` 口径；嵌套只读覆盖已于 2026-12-21 在 macOS Docker Desktop 29.9.2 上用探针镜像实测生效）。
  - `read_only` / 其他只读模式：工作区及宿主侧已验证的外部 `gitdir` / `git common dir` 均以 `readonly` 挂载。
- **家目录与 `extra_ro_mounts` 拒绝表**：
  - 默认**不挂载**宿主机家目录。
  - `extra_ro_mounts` 只接受绝对路径（拒绝相对路径与 `~` 简写），经 `os.path.realpath`、`casefold()`、macOS `/private` 别名比对以及 `os.stat` `(st_dev, st_ino)` 文件系统身份校验（防御大小写不敏感文件系统上的 `.SSH` 变体、别名、符号链接及指向敏感文件的硬链接），拒绝 `/`、家目录本身、`~/.ssh`、`~/.aws`、`~/.gnupg`、`~/.config/gh`、`~/.config/gcloud`、`~/.kube`、`~/.docker`、`~/.netrc`、`~/.npmrc`、`~/.pypirc`、`~/.git-credentials`、`~/.agent-hub`、`~/Library/Keychains`、`/etc/shadow`、`/etc/sudoers`、`/var/run/docker.sock`、`/proc`、`/sys`、`/dev` 等路径，以及会顺带暴露上述路径的任何父目录（如 `~/.config`、`/etc`、`/Users`）。
- **环境变量透传（凭据不进 argv）**：复用 `processes.environment()` 凭据剔除逻辑（默认剔除 `*_API_KEY`、`*_TOKEN`、`*_SECRET`、`AWS_*`、`GH_*`、`GITHUB_*`、`SSH_AUTH_SOCK` 等，仅 `env_passthrough` 显式列出的变量放行），`docker run` 命令行一律仅传 `-e KEY`（**不含任何环境变量值**，避免进程列表泄露），过滤后的对应值仅通过 `docker` 子进程的受控环境变量字典注入，且**不写入 `--env-file` 落盘**。
- **失败关闭（Fail-Closed）**：运行前预检 `docker` CLI、`docker info`（带超时）与 `docker image inspect <image>`；任一失败即抛出 `CONTAINER_UNAVAILABLE`，**绝不静默降级回宿主机执行**。预检结果带短期缓存（默认 30s TTL）避免重复探测。

## 3. 威胁模型与 OS 沙箱的关系

| 维度 | 宿主机 OS 沙箱（Codex sandbox / macOS Seatbelt） | 容器隔离（Docker） |
| --- | --- | --- |
| 文件系统可见范围 | 默认可读宿主机大部分路径（仅显式拒绝 `~/.ssh` 等） | 根文件系统为独立镜像，宿主机路径默认完全不可见，仅显式挂载的目录可见 |
| 进程/资源隔离 | 共享宿主机 PID 命名空间，无内存/CPU/PID 硬限 | 独立 PID/mount/UTS/IPC 命名空间 + 内存/CPU/PIDs 硬限 |
| 网络隔离 | 取决于执行器（Seatbelt 默认允许网络） | 默认 `network=none` 完全断网，或显式 `network=bridge` |
| 依赖与运维成本 | 零额外常驻服务（macOS 自带） | 依赖 Docker daemon 与预构建含执行器 CLI 的 Linux 镜像 |

- 容器隔离与宿主机 OS 沙箱是**替代关系**而非嵌套关系：在容器模式下，Hub 不会再对 `docker run` 套用 macOS Seatbelt（`antigravity` 未显式指定 `os_sandbox` 时自动置为 `off`；若显式同时配置 `isolation.kind="container"` 与 `os_sandbox="seatbelt"` 则直接报 `INVALID_CONFIG`），`permission_policy` 如实报告 `enforced_by="container"` 并注明宿主机 `git_guard` shim 与 Seatbelt 均停用。
- 无论宿主机还是容器模式，Hub 宿主侧的 `ref_integrity` 事后分支完整性校验与安全 git 包装（`workspaces.py`）始终生效。

## 4. 已知限制（如实标注）

1. **`network=none` 与云端模型 API 冲突**：大多数 CLI 执行器（Codex / Claude / Antigravity）需要联网访问模型 API，在默认 `network=none` 下**无法工作**。用户必须明确权衡：要么将 `network` 设为 `"bridge"` 并接受容器出网（当前不做域名级白名单），要么不对该执行器启用容器模式。
2. **`edit_worktree` 共享 Git 对象库与 refs**：linked worktree 模式下 `git common dir` 必须 `rw` 挂载，Hub 通过嵌套只读 bind mount 保护 `<common>/{hooks,config,info,worktrees}`（仅将本任务 `gitdir` 挂回 `rw`），该嵌套挂载已在 macOS Docker Desktop 29.9.2 上用探针命令实测（hooks/config 写入被拒，提交正常；尚未用真实模型 CLI 镜像验证）；但 `<common>/objects` 与 `<common>/refs` 仍可写，该风险由 Hub 宿主侧 `ref_integrity` 事后校验与工作区隔离（quarantine）兜底。
3. **镜像内二进制与认证兼容性**：容器内运行的是 Linux 环境，宿主机 macOS 二进制无法直接在容器内执行，镜像需预装对应 Linux 版 CLI；依赖 macOS Keychain 的认证方式无法通过目录挂载在 Linux 容器内复用。Claude 适配器生成的临时 `mcp-empty.json` 等宿主机路径在容器内尚未验证兼容性。
4. **宿主机 `git_guard` shim 不跨容器生效**：宿主机生成的 `bin/git` shim 依赖宿主机路径与 Python，容器模式不挂载该目录，安全边界由容器挂载范围与事后 `ref_integrity` 承担。

## 5. 真实验收步骤（需用户授权启动 Docker Desktop 后由总控执行）

> 注意：启动 Docker Desktop 属于启用系统级常驻服务，须先获得用户明确授权后再执行以下清单。

```bash
# 1. 确认 Docker daemon 已就绪，并准备一个最小测试镜像（如 alpine:3.20）
docker info >/dev/null && docker pull alpine:3.20

# 2. 验证「该成功的成功」：read_only / edit_worktree 挂载、只读根文件系统、uid/gid 与无凭据泄露
PY=/Users/allen/Projects/AI-Integration-platform/.venv/bin/python
TMP_WS=$(mktemp -d /tmp/hub-container-accept-XXXXXX)
git -C "$TMP_WS" init -q && echo "hi" > "$TMP_WS/a.txt"

PYTHONPATH=src $PY - <<PY
import os, threading, time
from pathlib import Path
from agent_hub.adapters.base import CLI
from agent_hub.container import ContainerConfig

class ProbeCLI(CLI):
    def command(self, task):
        return ['sh', '-c', task['prompt']]
    def parse(self, output):
        return {'answer': output.strip()}

cfg = ContainerConfig(runtime='docker', image='alpine:3.20', network='none', memory='256m', cpus=1)
cli = ProbeCLI('sh', container_isolation=cfg)
log_dir = Path('$TMP_WS') / '.logs'
os.environ['OPENAI_API_KEY'] = 'sk-should-never-enter-container'

# 2a. edit_worktree 写入工作区应成功，写根文件系统应失败，且凭据环境变量不可见
res = cli.run({
    'id': 'accept-edit',
    'mode': 'edit_worktree',
    'workspace': '$TMP_WS',
    'prompt': 'echo ok > "$TMP_WS/written.txt" && (touch /root-deny 2>/dev/null && echo ROOT_WRITABLE || echo ROOT_RO) && echo KEY=\${OPENAI_API_KEY:-EMPTY}',
    'deadline': time.time() + 30,
    'log_dir': str(log_dir / 'edit'),
}, threading.Event(), lambda *_: None)
print('EDIT:', res['answer'])

# 2b. read_only 写入工作区应失败（Read-only file system）
res_ro = cli.run({
    'id': 'accept-ro',
    'mode': 'read_only',
    'workspace': '$TMP_WS',
    'prompt': 'touch "$TMP_WS/should-fail" 2>&1 || echo RO_ENFORCED',
    'deadline': time.time() + 30,
    'log_dir': str(log_dir / 'ro'),
}, threading.Event(), lambda *_: None)
print('RO:', res_ro['answer'])
PY

# 3. 验证「该失败的失败」：不存在的镜像必须报 CONTAINER_UNAVAILABLE，绝不退回宿主
PYTHONPATH=src $PY - <<'PY'
import tempfile, threading, time
from agent_hub.adapters.base import CLI
from agent_hub.container import ContainerConfig
from agent_hub.models import HubError

class ProbeCLI(CLI):
    def command(self, task): return ['sh', '-c', 'echo host-leak']
    def parse(self, output): return {'answer': output}

with tempfile.TemporaryDirectory() as td:
    cli = ProbeCLI('sh', container_isolation=ContainerConfig(runtime='docker', image='nonexistent-agent-hub-image:0.0.0'))
    try:
        cli.run({'id': 'accept-fail', 'mode': 'read_only', 'workspace': td, 'prompt': '', 'deadline': time.time() + 30, 'log_dir': td}, threading.Event(), lambda *_: None)
        raise SystemExit('UNEXPECTED SUCCESS')
    except HubError as err:
        assert err.code == 'CONTAINER_UNAVAILABLE', err.code
        print('FAIL_CLOSED_OK:', err.code, err)
PY

# 4. 验证取消清理：长耗时容器被 cancel 后无残留容器（docker ps -a 应无 agent-hub-accept-cancel-*）
PYTHONPATH=src $PY - <<'PY'
import tempfile, threading, time
from agent_hub.adapters.base import CLI
from agent_hub.container import ContainerConfig
from agent_hub.models import HubError

class ProbeCLI(CLI):
    def command(self, task): return ['sleep', '60']
    def parse(self, output): return {'answer': output}

with tempfile.TemporaryDirectory() as td:
    cli = ProbeCLI('sleep', container_isolation=ContainerConfig(runtime='docker', image='alpine:3.20'))
    cancel = threading.Event()
    threading.Timer(1.0, cancel.set).start()
    try:
        cli.run({'id': 'accept-cancel', 'mode': 'read_only', 'workspace': td, 'prompt': '', 'deadline': time.time() + 30, 'log_dir': td}, cancel, lambda *_: None)
    except HubError as err:
        assert err.code == 'CANCELLED', err.code
        print('CANCEL_OK:', err.code)
PY
docker ps -a --filter "name=agent-hub-accept-cancel-" --format "{{.Names}}"

# 5. 清理临时目录
rm -rf "$TMP_WS"
```
