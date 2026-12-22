# 批次条目的验收、送审与合入（`agent-hub deliver`）

一条由主控放后台跑的命令，把一个批次条目从“任务结束”带到“合入 stage”：等任务结束 → 核对候选 → 接到 stage 头 → 沙箱验收 → 核心条目送审 → 快进 stage → 输出一页结论。不经过 daemon，不加数据库表和 MCP 工具；命令停了就停，重跑同一条命令从断点继续。仅支持 macOS（依赖 `sandbox-exec`），其他系统一律判验收失败。

```bash
python -m agent_hub deliver init <清单.json> [--replace]     # 派发前冻结清单
python -m agent_hub deliver run <批次> <条目> (--task <ID> | --commit <40 位 SHA>) [--land] \
    [--timeout 秒] [--controller-id <ID> --controller-epoch <N>] [--json]
```

退出码：0 完成；1 未通过（验收失败或审核 FAIL）；2 超时，重跑会继续；3 要主控处理（越界、冲突、结论无效等）。不加 `--land` 只出结论，不动 stage。

## 清单

```json
{"batch": "b1", "repo": "/abs/repo", "stage": "stage/b1", "work_item_id": "<工作项 ID>",
 "items": [{"id": "i1", "base": "<40 位 SHA>", "allow": ["src/"], "checks": ["npm test"],
            "protect": ["package.json"], "links": {"node_modules": "/abs/repo/node_modules"},
            "core": true, "reviewers": ["codex"], "goal": "…", "review_focus": "…"}]}
```

| 字段 | 说明 |
| :-- | :-- |
| `base` | 冻结清单时的 stage 头，候选和 stage 都须包含它。之后 stage 前进再派发也可以，候选的改动从它与 stage 的分叉点算起 |
| `allow` / `protect` | 允许改动的路径 / 命中就停下的路径（验收脚本、依赖锁文件）。以 `/` 结尾表示目录，否则须完全一致 |
| `checks` | 至少一条，任意 shell 命令，在同一份检出里依次执行，任一非零即失败 |
| `check_timeout` | 单条命令的秒数，默认 1800 |
| `network` | `none`（默认）或 `loopback`（只能连本机端口） |
| `read` | 额外可读的绝对路径，如用户目录下的工具链 |
| `links` | 仓库内路径 → 绝对路径，验收前建软链，只读。用来在断网时提供依赖 |
| `env` | 额外环境变量。默认只有 `PATH`、`LANG` 和指向临时目录的 `HOME`、`TMPDIR` |
| `core` | 是否送审，默认 `false`。为 `true` 时 `reviewers` 和 `work_item_id` 必填 |
| `authors` | 不经 Hub 写代码的模型家族（`gemini`、`claude`、`gpt`）；用 `--commit` 的核心条目必填 |

`init` 把清单复制到 Hub 数据目录，之后只认这份副本，执行器改不到。`--replace` 换新版后，内容有变的条目旧记录失效。

## 规则

- **只认提交号**：验收和审核记录按 40 位 SHA 存，并绑定条目内容的摘要。合入时只看记录，不运行仓库代码和 hook；没有通过的记录、SHA 不符、清单变过，都拒绝。
- **stage 已前进**：用 `git merge-tree` 把改动接到 stage 头，得到一个新提交，重新验收、重新送审。提交内容由输入唯一决定，重跑得到同一个 SHA，并由 `review/<批次>/` 分支引用。有冲突、含合并提交、配置了 merge 驱动、stage 是符号引用或正被检出时，停下交主控。
- **审核方须与作者不同家族**：作者取整条任务链加 `authors`；按任务实际运行时记录的模型判断，审核任务也一样，判断不出就停（没有模型记录的旧任务只认 Codex 和 Claude CLI）。审核在固定 SHA 的独立检出里只读进行，回复须有 `VERDICT: PASS|FAIL <SHA>` 一行，缺失、互相矛盾或 SHA 不符都不算通过。
- **审核方没额度**：放开 stage 等恢复，期间其他条目可以合入，一直等到 `--timeout`；不算失败，也不跳过审核。
- **重放**：通过的验收和已有的审核结论直接复用；派发审核前先存请求，重放用同一请求键；已合入的只报告。同一条目同时只有一个 `run` 在推进，同一 stage 的条目依次验收、送审和合入。

状态在 `~/.agent-hub/deliveries/<批次>/`：`manifest.json`、`item-<条目>.json`、每个提交的验收日志。

## 沙箱

默认拒绝。可写：检出和专用临时目录。可读：系统目录、`/opt`、`/usr/local` 等处的工具链、仓库对象库、`read` 和 `links`；其余（整个 `/Users`、其他临时文件、外接卷）都看不到。`.ssh`、各家 CLI 凭据与会话目录、Hub 数据等即使写进清单也会被拒，用 `CODEX_HOME` 等环境变量移到别处的也算。装在用户目录下的工具链（nvm、uv）要写进 `read`。不能联网，不能向沙箱外的进程发信号，不能访问钥匙串和启动其他应用。每次验收前先用同一策略跑探测命令，没有按策略拦住就判失败；没有无沙箱的退路。

## 已知限制

- `loopback` 能连到本机的一切端口，包括代理；本机开着代理时等于可以联网。
- 被测代码和验收命令在同一沙箱里，恶意代码能让测试假通过，靠 `protect` 和审核兜底。
- 没有沙箱的执行器（Antigravity）与 Hub 同一系统用户，理论上能改状态目录，和 Hub 数据库一样靠护栏与主控核对。
- 沙箱里不能再套 `sandbox-exec`，也不能跑 `ps`。本仓库中测试沙箱和进程管理的模块因此只能在宿主上跑：条目的 `checks` 写相关模块，全量用 `scripts/check.py` 在批末跑。
