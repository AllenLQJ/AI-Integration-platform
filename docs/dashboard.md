# 本机只读看板

历史任务链首页采用单栏列表，点击「统计总览」进入原有的三栏工作空间。前端是独立静态模块，使用版本化 HTTP 展示 API，不直接访问数据库或执行器。安装包包含静态资源，运行时无需 Node.js。

## 打开

```sh
agent-hub dashboard                       # 实时视图，按当前目录名（如 Orca 工作区 mini-03）筛选主控
agent-hub dashboard --controller mini-03  # 指定主控标签；--controller "" 查看全部
agent-hub dashboard --history             # 原任务链视图
agent-hub dashboard --print-url           # 只输出一次性登录地址（60 秒内有效），用于在 Orca 等内嵌浏览器打开
agent-hub dashboard --orca                # 在当前 Orca 工作区的浏览器面板打开或复用本主控的实时看板
```

<a id="orca-launcher"></a>

### Orca 本机快捷入口

在 macOS 上，先将仓库克隆到 `~/Projects/agent-hub`，并在仓库的 `.venv` 中安装 Agent Hub。确保 `~/.local/bin` 在 PATH 中。如果已经有同名跨机启动器，请保留它。下面的命令只在目标不存在时建立链接。

```sh
mkdir -p "$HOME/.local/bin"
ln -s "$HOME/Projects/agent-hub/scripts/orca-agent-hub" "$HOME/.local/bin/agent-hub"
```

在 Orca 工作区终端运行 `agent-hub`，等待实时看板连接后切到该标签。重复运行复用已连接页面。默认按 `AGENT_HUB_CONTROLLER` 或 Orca 工作区名筛选（含子目录，其他路径取当前目录名）。从历史页返回时沿用该标签页的主控选择。重新从工作区启动时以启动参数为准。`agent-hub --controller ""` 查看全部。工作区位于 `~/orca/workspaces/Orca/mini-NN` 时，可用 `agent-hub mini-02` 指定本机工作区。这个入口只操作运行命令的机器。其他子命令如 `agent-hub status` 和 `agent-hub mcp` 直接转给原生 CLI。

若激活虚拟环境后同名命令被覆盖，用 `~/.local/bin/agent-hub` 或原生 `agent-hub dashboard --orca`。看板显示旧版本时用 `agent-hub status` 核对源码和服务摘要，确认任务空闲后再执行 `agent-hub restart`。

### macOS 本机常驻（可选）

使用已安装 Agent Hub 的虚拟环境，先确认运行、排队和验收都为空。执行 `agent-hub stop --drain`，再用同一环境的 `python -I -m agent_hub.launch_agent` 安装。每个数据目录有独立的用户级 LaunchAgent，仅在安装的机器生效。配置存在 `~/Library/LaunchAgents/<安装时输出的标签>.plist`。服务沿用原有的端口、会话和日志设置。切换代码分支或移动虚拟环境前先核对服务使用的路径。

登录时自动启动，进程被强制结束或以非零状态退出后由 launchd 恢复。正常停止会保持停止，直到下次登录或客户端请求启动。`agent-hub status` 也会按需启动。仅检查进程可用 `launchctl print gui/$(id -u)/<标签>`。更新用 `agent-hub restart`，它等待任务和验收结束。恢复服务不保证被中断的任务自动续跑，需核对任务结果。

撤销托管时先安全停止，再用 `launchctl bootout gui/$(id -u)/<标签>` 注销对应作业，将该 plist 移出 LaunchAgents 目录。下次访问会恢复按需启动。

### 在 Orca 中自动打开

在 Orca 会话中（Orca 会导出 `ORCA_CLI_COMMAND`），MCP 会话**第一次成功派发任务**时，Hub 会在该工作区右侧分屏打开本主控的实时看板（不抢焦点）。已有看板标签会被复用：同一主控且已连接时不做任何操作；其他实时页、旧任务链页（含旧随机端口）会被切换为本主控实时页；没有看板时才新建，不会重复开窗。`agent-hub dashboard --orca` 可随时手动执行同一操作。关闭方式：`config.json` 中 `{"orca": {"auto_board": false}}`，或环境变量 `AGENT_HUB_ORCA_BOARD=0`。通过 `--ssh-host` 连接远端 Hub 的 MCP 会话不会自动开窗（远端回环地址在本机浏览器不可达）。

嵌入方判断页面状态时读取根元素的 `data-hub-*` 属性，不要解析界面文字：`data-hub-view`（`live` / `history`）、`data-hub-state`（`connecting` / `connected` / `error` / `expired`）、`data-hub-agents`（执行器数量），实时页另有 `data-hub-controller`。管理端 `POST /dashboard/ticket` 可传 `{"view": "live", "controller": "<标签>"}` 直接取得实时页一次性地址；不传时仍返回任务链页地址。

### 实时视图（默认）

审核任务续接或切换执行器后，实时页与历史页都会沿父任务识别审核身份。即使原审核已超出所选时段，续接结果明确为 `FAIL` 时仍会进入「需处理」。显式返工（`rework`）从该次起按开发处理。普通续接或切换执行器返回的 `PASS` 只说明本次审核通过。要解除原失败提醒，请发起明确指向该失败任务的复审。

`/dashboard/live.html` 面向「左边主控聊天、右边看板」的固定用法：一页显示该主控派发的全部任务，不按工作项分页。顺序为：需处理（失败、超时、中断、审核未通过、合并被阻断、需人工介入）、运行中（当前步骤、最近 6 步、最新发言、分支与改动统计、无事件超过 5 分钟提示）、排队中（附排队原因）、最近完成。「全局槽位」默认展开，点击可收起，自动刷新保留当前开合状态。按执行器分组显示模型、调用名和并发槽位，额度窗口与距重置时间放在右侧。全局占用按执行器分色，超过 16 个槽位时按比例显示。配置与容量包括全局并行上限与占用、每个执行器的并行上限/占用/排队、模型、模式与是否开沙箱；启用额度检查时（见 [quota.md](quota.md)）还显示所用订阅的已用百分比、重置时间与读数时间。复审时在同一工作项内用 `relation=review` 和 `related_task_id=原未通过审核的任务 ID` 派发。新任务只有在原审核结束后创建的关联复审执行成功且明确返回 PASS 时，才自动解除对应提醒。对北京时间 2026-12-24 23:02:51 前已结束、未关联的旧审核，同一工作项、主控和执行器仅有一次未处理失败，且后续审核标题明确为复审并通过时，看板显示「复审通过」，详情注明「历史自动补判」。补判不改写原任务。返工、同链其他审核和历史页的「复核」标签均不触发自动解除。看板只读缓存并在后台刷新，不等待额度查询。页面每 3 秒刷新，标签页隐藏时暂停。

主控标签：MCP `submit_task` 未传 `controller` 时自动使用环境变量 `AGENT_HUB_CONTROLLER`，否则取 MCP 会话的工作目录名；经 CLI 或 `agent-hub deliver` 派发时取租约的 `controller_id`；续接与换执行器继承父任务标签。标签只用于展示筛选，不参与请求幂等。更早派发的任务没有标签，需切到「全部主控」查看。

运行中编辑任务的改动统计由 Hub 在其工作区以加固的只读 git（`diff --numstat <baseline>`、`rev-list --count`）计算，每任务缓存 10 秒；已隔离的工作区不读取。Antigravity 以 `--output-format stream-json` 运行，因此也有逐步的工具、命令与发言事件。

可通过已有 `--data-dir` 参数或 `AGENT_HUB_DATA_DIR` 环境变量选择数据目录。命令连接该目录的后台服务并打开默认浏览器。代码升级后，旧后台进程仍运行旧代码；请在已有任务结束后按正常维护流程重启 Hub，再打开看板。

命令为本机浏览器签发一次性、60 秒有效的票据，交换为 7 天有效的只读会话；页面持续使用时，签发超过一天的会话会在接口响应中自动续期，因此常开的面板不会过期。会话是带过期时间的 HMAC 签名 cookie，密钥保存在数据目录 `dashboard_session.key`（权限 0600），因此同一 Hub 重启后会话仍然有效，不同数据目录的 Hub 互不认可。票据使用 URL fragment 传递，页面立即清除它；浏览器不会接收 Hub 的管理令牌。不要分享登录链接或将真实数据放入源码。

可以用不同 `--data-dir` 分别打开多个本机 Hub 看板；只读会话按服务端口区分。若希望内嵌看板在 Hub 重启后自动恢复，在 `config.json` 设置固定端口 `{"daemon": {"port": 47821}}`（0 表示随机，默认）；端口被占用时 Hub 记录警告并改用随机端口，此时需重新运行打开命令。

## 阅读任务链

历史首页 `/dashboard/` 默认展示近 14 天更新的任务链。可切换今天、近 7 天、近 14 天或全部时间。先按条件筛选整条链，再按更新时间排序和分页。顶部执行次数按匹配链内的提交日期统计，成功率仅计算其中已结束的执行。待处理按最近主执行的异常、等待人工、待审核或返工状态统计。卡片内的执行次数和显式返工次数覆盖整条链。

展开任务链可查看主执行结果和关键节点。最后一次审核直接关联最新主执行且有明确结论时，卡片会显示审核结论。点「全部执行」查看已载入的记录，点节点定位对话。「统计总览」保留全局统计和原版侧栏，也可通过 `/dashboard/?view=overview` 直接进入。点击「← 任务链」返回原列表。

- 左侧每项是一条协作工作链。优先按显式 `work_item_id` 成员聚合；同时兼容旧 `parent_id`（续接/切换）与 `review_of.task_id`（审查）连线。独立提交且未关联的任务保持独立，不根据相似标题、cwd 或 session 猜测。
- 关键词可匹配工作项标题、任务编号或指令；执行器和执行状态仍须共同匹配链中的同一次执行。列表返回该执行所在的整条工作链，分页单位是工作链。工作项标题沿用看板脱敏规则。
- 图中每个节点代表一次执行。审核/返修连线清晰；可横向滚动、缩放与复位，点击节点定位协作对话并查看该次执行的详情。
- 中栏统一时间线按真实时间混排模型消息与已观测/已上报的读文件、命令、测试、变更等操作。`timeline: []` 为空数组时权威，不回退 messages。每条完整卡片可展开/折叠；顶部「全部展开/全部折叠（已载入）」只作用于当前链已载入记录。
- 短消息（≤420 字符）默认展开；长消息与操作详情默认折叠。刷新、内容更新、开始→结束状态替换会保留折叠选择；操作卡片 ID 由 task+真实 operation_id 稳定，不因事件窗口裁掉 started 而改名。
- 每条记录标明 provenance：执行器观测 / 总控上报 / 兼容摘要。仅有总控上报消息不会伪装成 CLI 工具观测；缺 ID 工具不会因存在其它 activity 而丢失。
- 兼容旧 `messages` 字段；新服务同时返回 `timeline` 与 `capture_coverage`。
- 执行事件属于当前选中的节点。
- 详情区展示综合状态标签（`workStatusLabel`）：按 `work_status` 区分执行中、等待验收、已完成、连接中断等，与单独的执行状态/验收状态并列；`succeeded` 只表示执行结束。
- 工作项标题/统计/最近主执行状态来自非审核实施节点，不被审核失败覆盖。`interrupted` / `delivery_unknown` 显示为「连接中断／远端状态未知」，不是「执行失败/已停止」。只读看板不会代为 reconcile；管理端沿原 task 调用 `reconcile_task`。
- 图和时间线会自动刷新，新续接记录无需重新打开页面。

## 工作项与派发

公开 MCP：先 `create_work_item`（默认标题「工作项」），再 `submit_task(work_item_id=…)`；审核/返修还须 `related_task_id`。缺失 `work_item_id` 返回 `WORK_ITEM_REQUIRED`，不会静默建根。历史任务用管理认证 `link_task` 补关联（只改分组元数据）。Python `Client.work_item(id)` 可绑定后自动携带。`work_item_id` 独立于 Verification.root_id / acceptance attempt。已打开的 MCP 客户端需刷新工具列表。

可选 `create_work_item.acceptance`：`Client.software_dashboard_acceptance()`（tests/ui/review 三条 required `content_review`，由总控以已登记产物写 `record_external_verification`）或 `Client.conversation_acceptance()`（`policy=no_extra`）。开发/返修默认继承；审核任务不继承。`continue_task.acceptance` 仅覆盖新子任务。看板：`not_requested` 显示为「未设置额外验收」；`no_extra` 为「已完成／无需额外验收」；无规则为「未配置验收」。执行成功≠独立验收通过；缺证据不伪造历史 passed。旧事件缺 role 时标题为「Cursor · 任务消息」一类友好标题（非认证角色）。

## 外部活动上报

总控或执行桥可通过本机管理认证调用 MCP/CLI `record_activity`（只追加活动，不执行命令、不改任务状态/updated/验收）。若工作项已有 controller 租约，须提供匹配的 `controller_id`/`controller_epoch`。浏览器只读 cookie 不能调用。请求按独立收据表原子幂等；相同键不同内容冲突。活动 JSON ≤64KiB，输出摘录合计 ≤16KiB（先脱敏再按 UTF-8 合计限额），路径为工作区相对显示。

上报入口本身不会自动截获 Codex 桌面或 Grok/Muse 未公开的内部工具参数；那些来源需要总控/hook/桥接实际调用上报，或上游已提供结构化事件。

## 数据与限制

没有明确记录的 Agent 派发关系不做推测。看板只读：不提供派发、取消、总控接管或任意文件下载。管理端 `link_task` / `reconcile_task` 不在浏览器 cookie 会话中开放。command v1 仍禁止把任意 stdout 解析为管理事件。

每条链的图最多展示 200 次执行；时间线（消息+操作，含嵌套操作字段）最多 500 条、合计 100 万显示字符。达到上限、缺失关联或出现循环记录时，页面提示数据不完整；不会补造缺失节点或完整聊天历史。「全部」仅指已载入记录。

选中执行的事件默认读取最近 200 条，实时窗口最多保留 1,000 条、合计约 2 MiB 序列化数据；对应旧 DOM 也会移除。可用「更早事件」逐页查看旧记录，用「返回最新」恢复实时事件；浏览历史页时，右侧任务详情仍会更新。单条过大的事件显示摘要，完整持久化记录可通过管理端 `get_events` 读取。

结果文件缺失、损坏或不是 JSON 对象时，仅对应执行显示结果不可用提示，其他节点及事件继续展示；已记录的执行和验收状态保持原值。管理接口 `get_result` 返回 `result_available=false` 与 `result_error_code=RESULT_UNAVAILABLE`，不会据此推断远端执行失败。

远端停止未确认的任务结束后，Hub 会在释放调度槽位前隔离其工作区，同目录已排队任务和新任务均会被阻止。看板只展示这一状态；需要管理端核对旧执行，后续任务可使用新的工作区。

过程消息可能被执行器截断；自定义插件或命令执行器可能只返回结果。执行完成不等于独立验收通过。不保存完整读取文件内容、环境变量或凭据。

## 接口与边界

展示接口位于 `/dashboard/api/v1/`：

- `chains?limit=30&offset=0&q=&state=&agent=`：分页任务链列表。
- `chains/{member_id}`：链概要、执行节点、类型化连线、`messages`（兼容）、`timeline`、`capture_coverage` 和截断/异常提示；可用链内任一任务编号查询。
- `tasks`、`agents`、`tasks/{id}`、`tasks/{id}/events`：保留原有单次执行接口；单任务详情同样含 `timeline`。
- `live?controller=&hours=2`：实时视图的一次性快照（`attention`、`running`、`queued`、`recent`、`controllers`、`capacity`、`hub`）；`controller` 为空表示全部，`hours` 为 1–48。不做条件缓存。
- `tasks/{id}/events?before_seq=…`：读取严格早于游标的最近 200 条事件，按时间顺序返回，并带 `has_more`；首次读取最新页使用 `before_seq=9223372036854775807`。与 `after_seq` 互斥。

接口使用独立只读会话，不接受该会话调用管理 RPC。服务仅监听回环地址。

任务链及任务列表/详情支持 `ETag` / `If-None-Match` 条件读取。ETag 由响应内容计算：数据库没有新写入时直接返回 304，不重建投影；有写入（包括验收、任务关联和活动，即使没有新事件或任务更新时间变化）时重新计算，结果与客户端缓存一致仍返回 304，因此其他任务的写入不会让这条任务链或任务的缓存失效。结果文件的删除、恢复、替换或修改也会使相关详情缓存失效。所有条件请求仍先校验只读会话。浏览器仅使用有界内存缓存，认证失败或重新交换会话时清空，不写入持久化存储。

服务端按 SQLite `data_version` 缓存任务链图扫描结果：同一数据版本下，任务链列表、任务链详情和多个标签页共用一次扫描（按筛选条件区分，最多 8 份）；任何数据库写入都会使其失效，旧版本条目随即丢弃。任务摘要、消息与结果文件仍按请求读取。

页面轮询节奏：任务链列表每 5 秒；任务链与选中执行在有成员执行中或验收未完成（`pending`、`awaiting_verification`、`verifying`）时每 2.5 秒，全部结束且验收已定后降为每 15 秒，出现新执行或重新进入验收时恢复。标签页隐藏时不再安排新的轮询，重新可见时立即刷新列表、任务链和选中执行，再按上述节奏继续。选中执行的实时轮询为一次请求：`tasks/{id}?after_seq=N` 在详情中附带 `live_events`（该游标之后的事件页）；首次载入和查看历史页仍分别读取。任务链返回 304 时不重新渲染关系图与标题。页面跟随系统深色模式，样式中的颜色均来自 `:root` 调色板，深色值由亮度反转推导。

前端 `api.mjs` 处理传输和会话，`state.mjs` 处理请求序列与事件游标，`graph.mjs` 处理关系图，`timeline.mjs` 处理折叠状态，页面与样式分别放在 `app.mjs`、`style.css`。后端 `dashboard_timeline.py` / `dashboard_chains.py` 生成投影。

合成演示（非真实抓取）：`python scripts/synthetic_collaboration_timeline.py`。

## 开发检查

```sh
python -m unittest discover -s tests -p test_activity.py -v
python -m unittest discover -s tests -p test_stream_events.py -v
python -m unittest discover -s tests -p test_dashboard_timeline.py -v
python -m unittest discover -s tests -p 'test_dashboard*.py' -v
python -m unittest discover -s tests -p test_orca_board.py -v
python -m unittest discover -s tests -p test_muse_timeline.py -v
node --test tests/frontend/*.mjs
python -m unittest discover -s tests
python -m pip wheel . --no-deps
```

前端不依赖第三方 CDN、字体、构建工具或品牌固定名单。修改展示契约时同步检查 API 与页面测试；打包时确认静态文件（含 `timeline.mjs`）包含在 wheel 内。
