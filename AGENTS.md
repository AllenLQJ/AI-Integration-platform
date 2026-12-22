# AGENTS.md — Agent Hub 开发索引

本文件面向 AI 执行器与开发者，提供仓库结构、核心不变量、常用命令与审核要求的精简索引（≤100 行，以当前源码与文档为准）。

## 1. 项目架构与模块职责（`src/agent_hub/`）

- `src/agent_hub/service.py`：核心任务编排服务（提交、续接、切换执行器、状态机与受控写入口）
- `src/agent_hub/store.py`：SQLite 持久化层（任务/事件/工作项/租约存储、重启恢复 `recover` 与写序列化）
- `src/agent_hub/scheduler.py`：后台调度器与看门狗（并发槽位、工作区互斥/只读共享、卡死告警与取消）
- `src/agent_hub/verification.py`：独立验收与主控租约（`claim` / `epoch` 围栏、锁重解析、验收报告）
- `src/agent_hub/work_items.py`：工作项聚合与谱系关联（成员绑定、跨工作项冲突拦截）
- `src/agent_hub/workspaces.py`：Git worktree 隔离与宿主侧安全 git 包装（diff 收集、合并检查、防注入）
- `src/agent_hub/workspace_integrity.py`：分支引用完整性校验（基线快照比对、`ref_integrity` 与 `merge_blocked`）
- `src/agent_hub/gateway.py`：HubGateway v1 协议契约、参数校验、脱敏与结果投影
- `src/agent_hub/daemon.py`：后台守护进程管理（PID/锁、启动/停止/状态、自动拉起）
- `src/agent_hub/mcp_server.py`：MCP stdio 服务端（唯一允许 `import mcp` 的模块，20 个工具与 `StrictInt` 校验）
- `src/agent_hub/client.py`：本地/SSH RPC 客户端与 CLI 命令分发（`src/agent_hub/__main__.py` 入口）
- `src/agent_hub/adapters/`：执行器适配器（`codex`、`claude`、`antigravity`、`muse`、`remote`、`command` 等）
- `src/agent_hub/dashboard.py`、`src/agent_hub/dashboard_http.py`、`src/agent_hub/dashboard_live.py`、`src/agent_hub/dashboard_chains.py`、`src/agent_hub/dashboard_timeline.py`：本机只读看板后端与 HTTP API（静态资源在 `src/agent_hub/dashboard_static/`）
- `src/agent_hub/processes.py`、`src/agent_hub/seatbelt.py`、`src/agent_hub/plugins.py`、`src/agent_hub/prune.py`、`src/agent_hub/quarantine.py`：进程生命周期（含凭据环境变量剔除）、macOS 沙箱、插件加载白名单、清理与工作区隔离
- `src/agent_hub/git_guard.py`（git PATH shim，尽力而为）、`src/agent_hub/container.py`（可选容器隔离，默认关）、`src/agent_hub/quick_check.py`（编辑任务收尾快检，仅报告）、`src/agent_hub/quota.py`（派发前订阅额度读取、缓存与可选 Antigravity 账号切换，默认关）

## 2. 核心不变量与禁止事项

- **宿主侧 Git 安全包装**：宿主侧所有 git 调用必须经 `src/agent_hub/workspaces.py` 的安全包装，禁止裸拼命令。
- **MCP 依赖隔离**：整个 `src/agent_hub/` 中仅 `src/agent_hub/mcp_server.py` 可 `import mcp`。
- **终态不可逆**：`TERMINAL` 终态不可被普通更新改变；唯一受控特例是 `reconcile_task` 核实完整远端证据后经 `apply_reconcile` 将 `interrupted` / `delivery_unknown` 转为 `succeeded`。
- **主控租约与 epoch 围栏**：受控写操作必须通过工作项主控租约与整型 `epoch`（`StrictInt`）校验，旧 `epoch` 一律拦截（`CONTROLLER_STALE`）。
- **分支与仓库纪律**：执行器只能在各自任务分支提交，禁止推送（`git push`）、禁止修改 `main` 及其他任务分支。
- **测试隔离与工作区洁净**：测试必须使用临时目录，严禁读写真实 `~/.agent-hub`；跑完测试后 `git status --porcelain` 必须为空。
- **改动边界**：除非任务明确允许，不新增第三方依赖；不做无关重构或大规模格式化。

## 3. 常用开发与验证命令

- 相关单元测试：`PYTHONPATH=src python -m unittest discover -s tests -p '<pattern>'`
- 静态检查：`python -m ruff check src scripts tests`（架构约束见 `tests/test_architecture.py`：宿主 git 与动态命令须走白名单/登记）
- 完整 CI 等价验证：`python scripts/check.py <SHA>`（在仓库外建 detached worktree 核对 SHA，依次执行 `scripts/sync_skills.py --check`、`ruff check`、`unittest` 全量、`node --test tests/frontend/*.mjs` 并检查检出干净）
- Skill 同步：`python scripts/sync_skills.py`（修改 `skills/` 后必须运行；`python scripts/sync_skills.py --check` 仅校验）
- 批次推进助手：`python scripts/batch.py`（提供 `candidate` 候选验收与 `land` CAS 快进 `stage` 分支，标准库实现）
- 代码导航与影响面：`python scripts/codemap.py defs|refs|deps|impact|outline`（`impact --git <BASE>` 给出相关测试命令）
- 只读度量与复盘：`scripts/route_metrics.py`（路由效果）、`scripts/retro.py`（批次复盘建议）、`scripts/inspect_repo.py`（工程巡检）
- 默认关闭的工具：`scripts/overnight.py`（前台过夜队列）、`scripts/event_intake.py`（模拟外部事件闭环，见 `docs/event-intake.md` 已知限制）
- 实测探针（不在 CI）：`scripts/probe_codex_sandbox.py --sandbox-only`、`scripts/probe_exec_guard.py --run`；可选 hook：`scripts/install_hooks.py`

## 4. 文档入口

- `README.zh-CN.md`：项目总览、安装、远端 SSH、看板与总控接入说明
- `docs/architecture/`：核心架构索引（`docs/architecture/README.md`、`docs/architecture/task-state-machine.md`、`docs/architecture/controller-lease.md`、`docs/architecture/batch-flow.md`）
- `docs/runtime-hardening.md`：运行时环境变量、SQLite 并发、插件白名单、进程/Git 加固
- `docs/dashboard.md`：本机只读看板使用、Orca 自动打开与实时/任务链视图说明
- `docs/container-isolation.md`、`docs/overnight.md`、`docs/event-intake.md`、`docs/retro.md`、`docs/quota.md`：容器隔离、过夜队列、事件接入、复盘与订阅额度预检
- `skills/plan-code-review-workflow/`：多模型协作流程（含 `skills/plan-code-review-workflow/SKILL.md`、`skills/plan-code-review-workflow/references/executors.md`、`skills/plan-code-review-workflow/references/batch-mode.md`）

## 5. 核心模块的审核要求

- **核心模块范围**：`src/agent_hub/store.py`、`src/agent_hub/service.py`、`src/agent_hub/verification.py`、`src/agent_hub/workspaces.py`、`src/agent_hub/processes.py`、`src/agent_hub/seatbelt.py`、`src/agent_hub/git_guard.py`、`src/agent_hub/container.py`、`src/agent_hub/quick_check.py` 及鉴权/权限/沙箱/密钥相关改动。
- **验证与终审**：涉及核心模块的改动，合并前必须完成本机完整全量验证（`scripts/check.py`），并由与作者不同的模型家族完整审一次（默认 `codex`（Astra）；它是作者时换其他家族），之后只复审修复部分；未解决的 `P0`/`P1` 阻塞合并。流程见 `skills/plan-code-review-workflow/SKILL.md`。
