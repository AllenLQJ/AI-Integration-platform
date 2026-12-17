# Optional local diagnostics

The Hub reads per-device configuration from `AGENT_HUB_DATA_DIR` or `~/.agent-hub`; executors and proxies are configured by the user.

## Archived feasibility probes

`docs/probes/preflight.py` uses `codex` and `claude` on PATH, or `CODEX_EXECUTABLE` / `CLAUDE_EXECUTABLE`. This is an opt-in live probe: it can submit messages, create sessions, and overwrite historical result files. Do not run it as an offline regression test or publish its output without reviewing it for personal information.

中文说明：诊断工具使用当前环境或显式配置的程序路径，不依赖某个用户的目录；历史探针会访问真实服务，不属于离线测试。
