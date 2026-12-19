# 记录方式与角色切换提示（`plan-code-review-workflow` §9、§10）

## §9 记录方式

- **`SPEC.md`** 是静态契约：编码中发现假设不成立，先在 §9 登记并让总控确认，再改代码。
- **`docs/plan.md` 只维护任务表**（状态、角色、文件范围、SHA）。过程记录（谁派发、谁审核、几轮、结论）用 Hub 的 `record_activity` 和事件流，不再手填交接日志。
- **提交署名**（可选，大功能才需要）：执行器自行提交，或代跑检查代为提交时，标题只写改动本身，需要统计时才在尾注写执行者和审核者（角色名 + 执行器，模型名只出现在 `references/roles.md`）。日常的用量统计以后由 Hub 记录，不靠尾注：
  ```
  fix: 入库时识别 GBK 编码

  Executed-by: 普通编码 (antigravity_hydrogen)
  Reviewed-by: 普通审核 (antigravity_claude)
  Task: T2.4
  ```
  统计命令：`git log --format='%(trailers:key=Executed-by,valueonly)' | sort | uniq -c`

## §10 切换角色时的提示格式

阶段结束或需要升级时，输出：

```markdown
> **[角色切换]**
> - **已完成**：<阶段与任务编号>
> - **下一步交给**：<角色名>（<执行器>）
> - **必带材料**：`SPEC.md`、`docs/plan.md` 的 Task #N、待审 SHA 或 diff[、错误日志]
> - **启动指令**：请先阅读 `SPEC.md` 与 Task #N，只改任务列出的文件范围……
```
