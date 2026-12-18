# scripts/

除下述维护脚本外，本目录主要是手动运行的验收与探针脚本，**不属于自动测试**，CI 不会执行这些探针。大多数探针使用真实执行器账号，会消耗额度，并且各自在独立的私有数据目录里运行；运行前先读脚本开头的说明。

## Skill 维护与交接初始化（无需账号）

只修改 `skills/` 下的规范主文件（如 `skills/agent-hub-orchestrator/SKILL.md` 与 `skills/plan-code-review-workflow/`），然后运行 `python scripts/sync_skills.py` 同步项目技能入口和包内副本。`python scripts/sync_skills.py --check` 只检查一致性，不写文件；退出码 0 表示一致，1 表示缺失、过期或存在冗余副本文件，2 表示文件读取或写入错误。CI 会执行此检查。脚本按自身位置定位仓库，可通过绝对路径从其他目录调用，仅依赖 Python 标准库。

`init_pcr_handoff.py` 根据 `skills/plan-code-review-workflow/templates/` 初始化 `SPEC.md` 与 `docs/plan.md`（例如 `python scripts/init_pcr_handoff.py --feature "<name>"`），默认不覆盖已存在文件，显式传 `--force` 才覆盖。

`install_user_skills.py` 把仓库里的 skill 以符号链接装到用户级目录。Hub 启动时也会自动链接，但会跳过已存在的链接；需要预览或修复错误链接时手动运行：`python scripts/install_user_skills.py --dry-run` 只预览，`--force` 替换指向错误位置的链接。

自动测试在 `tests/`：`PYTHONPATH=src python -m unittest discover -s tests`。

`check.py` 是总控的本机代跑检查：`.venv/bin/python scripts/check.py <SHA>` 在仓库外建 detached 检出，核对 `git rev-parse HEAD` 后依次跑 skill 同步检查、unittest 全量与前端 `node --test`，每步只打印结尾几行并带上完整 SHA，结束后删除检出（`--keep` 保留）。退出码 0 全部通过，1 有步骤失败，2 准备失败。

## 通用

| 脚本 | 用途 |
|---|---|
| `acceptance.py` | 使用一次性私有 Git 仓库的真实账号验收 |
| `synthetic_collaboration_timeline.py` | 生成隔离的合成双模型协作时间线，用于预览看板 |

## 本机 Token 统计（无需账号）

在仓库根目录运行 `python3 scripts/token_usage.py`。默认读取 `AGENT_HUB_DATA_DIR` 或 `~/.agent-hub` 下的任务数据库和 stdout 日志，不启动 Hub、不派发任务。可用 `--data-dir` 指定其他数据目录。

- `python3 scripts/token_usage.py --agent codex --details` 显示 Codex 各任务的用量和状态。
- `python3 scripts/token_usage.py --json` 输出按执行器汇总的 JSON。可叠加 `--details`。

覆盖数指有有效用量事件的任务数，分母包含所有状态。脚本累加 Codex 的 `turn.completed` 和 Cursor 的 `result` 事件中报告的 usage。日志被清理、未输出用量、记录不完整都可能导致统计不全。缺失值显示为 `-`，JSON 中缺失的指标省略，缺失的整条用量为 `null`。缓存、推理与输入输出可能重叠。历史执行器名不代表特定模型版本，Token 数不能直接换算订阅余额。
