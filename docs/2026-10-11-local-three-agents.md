# Claude、Codex、Grok Build 双向接入

执行侧使用 Hub 的 `claude`、`codex`、`grok_build`。在 `~/.agent-hub/config.json` 配置实际 CLI 路径。总控通过用户级 MCP 配置接入 Hub，Hub 的执行任务不加载总控 MCP，以免递归派发。

```json
{"agents":{"grok_build":{"executable":"cursor-agent","sandbox":"enabled"}}}
```

统一版安装可能继续提供 `cursor-agent` 兼容命令，使用 `--version` 确认其实际运行 Grok Build。旧 `cursor_cli` 配置可兼容读取。查看 [历史 CLI 和 Grok Bot 验证记录](validation/2026-10-11-cursor-grokbot-validation.md)。
