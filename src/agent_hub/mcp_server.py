import asyncio
import functools
import json
import os
import sys
import threading
from pathlib import Path
from pydantic import StrictBool, StrictFloat, StrictInt
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from .client import Client
from .models import HubError

mcp = FastMCP('agent-hub')
client = Client()
# Code this MCP server loaded; set by run(). get_capabilities compares it with the checkout.
MCP_BUILD = None


def invoke(name, arguments):
    try: return client.call(name, arguments)
    except HubError as error: return {'error': error.payload()}


def default_controller():
    """Label for tasks this MCP session submits: AGENT_HUB_CONTROLLER, else the session's
    working-directory name (an Orca worktree such as mini-03). Dashboards filter by it."""
    from .orca_board import default_controller as label
    return label(Path.cwd())


_board_started = threading.Event()
_board_attempts = [0]
BOARD_ATTEMPTS = 3


def auto_board(controller):
    """Once per MCP session, open this controller's live dashboard in the Orca pane (background)."""
    if _board_started.is_set() or not isinstance(client, Client):
        return
    if os.environ.get('AGENT_HUB_ORCA_BOARD', '').lower() in {'0', 'off', 'false', 'no'}:
        return
    from .orca_board import ensure_board, orca_cli
    if not orca_cli() or _board_attempts[0] >= BOARD_ATTEMPTS:
        return
    _board_started.set()
    _board_attempts[0] += 1

    def run():
        try:
            from .config import data_dir, orca_options
            if not orca_options(data_dir())['auto_board']:
                return
            ensure_board(client, Path.cwd(), controller)
        except Exception as error:  # stdout is the MCP stream; report on stderr only
            print('agent-hub: 自动打开看板失败: %s' % type(error).__name__, file=sys.stderr)
            _board_started.clear()  # the next dispatch tries again, up to BOARD_ATTEMPTS
    threading.Thread(target=run, name='agent-hub-orca-board', daemon=True).start()


def hub_tool(**options):
    """Register a blocking Hub tool so its HTTP round-trip runs off the event loop.

    FastMCP calls a plain `def` tool inline on the event loop, so one slow call
    (daemon start-up, a large result) stalled every other tool call of the
    session. The module keeps the sync function for direct callers and tests.
    """
    def register(fn):
        @functools.wraps(fn)
        async def threaded(*args, **kwargs):
            return await asyncio.to_thread(fn, *args, **kwargs)
        mcp.tool(**options)(threaded)
        return fn
    return register


@hub_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def list_agents(verbose: bool = False) -> dict:
    """列出本机执行器、版本和能力；不发送模型任务。verbose=true 时附带各模式的权限说明 scope_note。"""
    return invoke('list_agents', {'verbose': verbose})


@hub_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def create_work_item(request_id: str, title: str = '工作项', acceptance: dict | None = None) -> dict:
    """创建稳定协作工作项容器（work_item_id），独立于验收 attempt / Verification.root_id。

    可选 acceptance：软件看板可用 software_dashboard（tests/ui/review 三条 required content_review），
    普通对话可用 {'policy':'no_extra'}。开发/返修派发默认继承；审核任务不继承。
    公开派发开发、审核、返修前须先创建并携带同一 work_item_id。刷新 MCP 工具列表后可见本工具。
    """
    args = {k: v for k, v in locals().items() if v is not None}
    return invoke('create_work_item', args)


@hub_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def submit_task(request_id: str, agent: str, prompt: str, cwd: str,
                mode: str, timeout_seconds: int = 1800, context: dict | None = None, acceptance: dict | None = None,
                node_id: str | None = None, work_item_id: str | None = None,
                relation: str | None = None, related_task_id: str | None = None,
                controller: str | None = None, base_ref: str | None = None,
                controller_id: str | None = None, controller_epoch: StrictInt | None = None,
                force_quota: StrictBool = False) -> dict:
    """提交后台任务并立即返回 ID。同一个 request_id 和内容幂等。

    必须提供 work_item_id（先 create_work_item）。缺失返回 WORK_ITEM_REQUIRED，不会静默创建根任务。
    审核用 relation=review，related_task_id 指向被审任务；初审没有 Hub 任务的提交时可省略。
    复审用同一 work_item_id，related_task_id 必须指向原未通过的审核任务 ID，修复版本写入 prompt。
    返修须 relation=rework 与同一工作项内的 related_task_id。
    Claude: text_only/read_only/edit_worktree；Codex: read_only/edit_worktree；Antigravity: read_only/edit_worktree/delegate。
    Muse 仅 delegate，Hub 不保证其只读，权限由远端/客户端决定。
    插件与 command 执行器名称可由配置定义；提交前用 list_agents 检查 modes/permissions。
    permissions 返回限制执行方及允许写入等信息。
    content_review 条件由总控审核后经管理 CLI/RPC 的 record_verification 登记。
    纯内容审核没有其他产物时，可核对 get_result.answer 后引用本轮验证记录中的回答 artifact_id。
    自动审核已移除，acceptance.review 会被拒绝。
    迁移：刷新 MCP 工具列表；旧历史任务仍可读，可用 link_task 补关联。
    controller 为看板分组用的主控标签；省略时取 AGENT_HUB_CONTROLLER 或本会话工作目录名（如 Orca 工作区 mini-03）。
    controller_id / controller_epoch：当 work_item_id 已有工作项租约时须提供匹配值，否则报 CONTROLLER_STALE 且不创建任务；
    同一 request_id 且内容相同的重放直接返回原任务（不查租约，且 controller_id/epoch 不进入幂等摘要）。
    base_ref：edit_worktree 可选，指定建工作区的基线 ref 或 SHA，默认 HEAD；其他模式、远程节点，以及不在本机 Hub worktree 执行的执行器（远程 Hub、workspace=remote_machine 的插件）传入会报 INVALID_ARGUMENT。
    force_quota：可选布尔值（默认 false）；为 true 时跳过订阅额度用尽拦截（不触发账号切换），不进入幂等摘要；false 时不发送以兼容旧 Hub。"""
    arguments = dict(locals())
    for optional_key in ('base_ref', 'controller_id', 'controller_epoch'):
        if arguments[optional_key] is None:
            arguments.pop(optional_key)  # Unset: keep the request identical to older Hubs.
    if not arguments['force_quota']:
        arguments.pop('force_quota')  # Default false: omit for older Hubs.
    automatic = controller is None
    if automatic:
        arguments['controller'] = default_controller()
    if arguments['controller'] is None:
        arguments.pop('controller')
    result = invoke('submit_task', arguments)
    error = result.get('error') if isinstance(result, dict) else None
    if (automatic and 'controller' in arguments and isinstance(error, dict)
            and error.get('code') == 'INVALID_ARGUMENT' and '内部任务字段' in str(error.get('message'))):
        # An older Hub rejects the unknown field before creating anything; resend unlabeled.
        arguments.pop('controller')
        result = invoke('submit_task', arguments)
    if isinstance(result, dict) and isinstance(result.get('id'), str):
        auto_board(arguments.get('controller'))
    return result


@hub_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def get_task(task_id: str) -> dict:
    """获取任务状态；不等待执行完成。"""
    return invoke('get_task', locals())


# One get_events page: at most this many bytes of event JSON (tool output alone reached ~280 KB).
EVENTS_PAGE_BYTES = 32 * 1024


def budget_events(page, budget=EVENTS_PAGE_BYTES):
    """Cut an event page at `budget` bytes; next_seq resumes after the last event kept.

    The first event is always kept so the cursor advances.
    """
    events = page.get('events') if isinstance(page, dict) else None
    if not isinstance(events, list):
        return page
    kept, used = [], 0
    for event in events:
        size = len(json.dumps(event, ensure_ascii=False).encode('utf-8'))
        if kept and used + size > budget:
            break
        kept.append(event)
        used += size
    if len(kept) == len(events):
        return page
    return dict(page, events=kept, next_seq=kept[-1]['seq'], has_more=True, truncated_by_size=True)


@hub_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def get_events(task_id: str, after_seq: int = 0, limit: int = 50) -> dict:
    """按游标读取任务事件：每页最多 200 条且约 32KB；超出时 truncated_by_size=true，用 next_seq 续读。"""
    return budget_events(invoke('get_events', locals()))


LAST_MESSAGE_CHARS = 500


def compact_wait(snapshot):
    """Drop event bodies from a wait page: state, cursor and the latest message only.

    A Codex run stores ~100 KiB of tool/activity events; returning them on every
    poll put all of it in the controller context. The dashboard keeps the detail.
    """
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get('events'), list):
        return snapshot
    events = snapshot['events']
    result = {k: v for k, v in snapshot.items() if k != 'events'}
    result['event_count'] = len(events)
    last = next((e for e in reversed(events) if isinstance(e, dict) and e.get('kind') == 'message'), None)
    data = last.get('data') if isinstance(last, dict) else None
    message = data.get('message') if isinstance(data, dict) else None
    result['last_message'] = message[:LAST_MESSAGE_CHARS] if isinstance(message, str) else None
    return result


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
async def wait_for_task(task_id: str, after_seq: StrictInt = 0, timeout_seconds: StrictFloat = 10,
                        include_events: bool = False) -> dict:
    """等待终态、waiting_for_user 或单次超时（0–10 秒）；超时不取消任务。

    默认只返回 state/next_seq/needs_user/intervention、event_count 与 last_message，不含事件正文；
    需要事件明细时传 include_events=true（或用 get_events）。用 next_seq 续接；响应丢失按 seq 去重。
    长任务优先在后台 shell 运行 `agent-hub wait <task_id,...>`，等待期间不消耗上下文。
    终态后调用 get_result 获取回答。needs_user=true 时停止轮询并提示用户接管 Muse；
    用户确认处理完成后调用 resume_task，保留原任务，不能重复提交或调用 continue_task。
    """
    arguments = {'task_id': task_id, 'after_seq': after_seq, 'timeout_seconds': timeout_seconds}
    snapshot = await asyncio.to_thread(invoke, 'wait_for_task', arguments)
    return snapshot if include_events else compact_wait(snapshot)


def compact_result(result):
    """Replace artifacts.diff with a per-file diffstat; the full diff stays in the worktree.

    edit_worktree diffs run to hundreds of KiB, and the controller merges with git
    rather than reading them; include_diff=true restores the full text.
    """
    artifacts = result.get('artifacts') if isinstance(result, dict) else None
    if not isinstance(artifacts, dict) or not isinstance(artifacts.get('diff'), str):
        return result
    from .workspaces import diff_stat
    compact = {k: v for k, v in artifacts.items() if k != 'diff'}
    compact['diff_stat'] = diff_stat(artifacts['diff'])
    compact['diff_omitted'] = 'include_diff=true 返回完整 diff；或在 workspace 中 git diff <baseline>'
    return dict(result, artifacts=compact)


@hub_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def get_result(task_id: str, include_diff: bool = False) -> dict:
    """获取完成结果；未完成返回 ready=false。

    默认用 artifacts.diff_stat（每个文件的增删行数与 diff 字节数）代替完整 diff，
    需要全文时传 include_diff=true，或在 artifacts.workspace 中对 baseline 执行 git diff。
    """
    result = invoke('get_result', {'task_id': task_id})
    return result if include_diff else compact_result(result)


@hub_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def continue_task(request_id: str, task_id: str, prompt: str, timeout_seconds: int = 1800,
                  acceptance: dict | None = None, controller_id: str | None = None,
                  controller_epoch: StrictInt | None = None, force_quota: StrictBool = False) -> dict:
    """续接原生会话并创建子任务，保留旧结果和同一工作区；已被续接的验收尝试返回 ATTEMPT_SUPERSEDED。

    可选 acceptance 仅作用于新子任务（不追改旧 attempt）；省略则继承父任务验收。
    可选 force_quota（默认 false）：为 true 时跳过订阅额度用尽拦截（不触发账号切换），不进入幂等摘要；false 时不发送以兼容旧 Hub。
    需刷新 MCP／新客户端后可见本参数。安全原生验收写入口不暴露给模型 MCP。
    """
    args = {k: v for k, v in locals().items() if v is not None and (k != 'force_quota' or v)}
    return invoke('continue_task', args)


@hub_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def cancel_task(task_id: str, reason: str = '用户取消', controller_id: str | None = None, controller_epoch: StrictInt | None = None) -> dict:
    """请求取消；get_result 确认 remote_cancelled。
    Muse 尝试原会话中断；SSH 执行器取消原目标机任务。已发生操作不自动回滚。
    """
    return invoke('cancel_task', locals())


def run(connection=None):
    global client, MCP_BUILD
    if connection is not None:
        client = connection
    from .build_info import capture
    MCP_BUILD = capture()
    from .user_skills import ensure_user_skills_linked

    ensure_user_skills_linked()
    mcp.run(transport='stdio')


@hub_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def get_capabilities() -> dict:
    """查询 HubGateway v1 能力、实际模型与验收证据，不发送模型任务。

    runtime 对比源码与正在运行的 daemon / 本 MCP 进程；runtime.stale 非空表示需要重启或重连。
    """
    result = invoke('get_capabilities', {})
    if isinstance(result, dict) and 'error' not in result and isinstance(client, Client):
        from .build_info import compare
        try:
            result['runtime'] = compare(daemon=result.get('service_build') or {}, mcp=MCP_BUILD)
        except Exception as error:  # never fail the capability query over version reporting
            result['runtime'] = {'error': type(error).__name__}
    return result


@hub_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def get_artifact(artifact_id: str, target_host_id: str | None = None, target_node_id: str | None = None) -> dict:
    """返回已登记媒体附件的授权取回描述；仅支持同主机 local_file。"""
    return invoke('get_artifact', locals())


@hub_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def resume_task(request_id: str, task_id: str, intervention_id: str,
                controller_id: str | None = None, controller_epoch: StrictInt | None = None) -> dict:
    """仅在用户明确确认人工验证/登录/审批已处理后调用；恢复原 Muse 任务。

    intervention_id 来自 get_task/wait_for_task 的 intervention；同一介入只恢复一次。
    若所属工作项（或任务根）已有 controller 租约，须提供匹配的 controller_id 与 controller_epoch。
    不代替用户完成验证，不创建新任务；确认后继续查询原 task_id。
    """
    args = {k: v for k, v in locals().items() if v is not None}
    return invoke('resume_task', args)


@hub_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def verify_task(request_id: str, task_id: str, controller_id: str | None = None, controller_epoch: StrictInt | None = None) -> dict:
    """由 Hub 重新检查当前执行尝试；相同请求键只检查一次；非 succeeded 任务返回 INVALID_STATE。"""
    return invoke('verify_task', locals())


# Re-exported for backwards compatibility (e.g. tests/test_wait_mcp.py).
from .work_item_view import (
    DETAIL_EVENT_KINDS as DETAIL_EVENT_KINDS,
    WORK_ITEM_MESSAGE_CHARS as WORK_ITEM_MESSAGE_CHARS,
    compact_work_item as compact_work_item,
)


@hub_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def get_work_item(task_id: str, include_events: bool = False) -> dict:
    """读取根任务及所有尝试、验收历史、产物和待处理动作。

    默认不含工具调用与活动事件正文（只给条数 events_omitted），消息截到 1000 字；需要时传 include_events=true。
    """
    return invoke('get_work_item', {'task_id': task_id, 'include_events': include_events})


@hub_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def claim_controller(request_id: str, task_id: str, controller_id: str) -> dict:
    """取得或接管主控租约，返回递增 controller_epoch；相同 request_id 返回原租约收据。

    task_id 可传 work_item_id（直接覆盖整个工作项），或传属于某工作项的成员任务 ID（落到其所属工作项），
    或传不属于任何工作项的历史任务 ID（保持旧按根行为，返回 work_item_id=null）。
    返回 root_task_id、work_item_id、controller_id、controller_epoch。
    """
    return invoke('claim_controller', locals())


@hub_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def switch_executor(request_id: str, task_id: str, agent: str, mode: str, prompt: str,
                    controller_id: str | None = None, controller_epoch: StrictInt | None = None,
                    force_quota: StrictBool = False) -> dict:
    """从当前已终止尝试交接到新执行器，不复用原生 session_id。

    可选 force_quota（默认 false）：为 true 时跳过订阅额度用尽拦截（不触发账号切换），不进入幂等摘要；false 时不发送以兼容旧 Hub。
    """
    args = dict(locals())
    if not args['force_quota']:
        args.pop('force_quota')
    return invoke('switch_executor', args)


@hub_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def list_nodes() -> dict:
    """读取节点声明；SSH 配置不代表已连通。"""
    return invoke('list_nodes', {})


@hub_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def record_activity(request_id: str, task_id: str, event_id: str, activity: dict,
                    controller_id: str | None = None, controller_epoch: StrictInt | None = None) -> dict:
    """向任务时间线追加一条活动记录（消息/读文件/命令/测试/变更/系统），不执行命令也不改任务状态。

    需要本机管理认证。若工作项已有 controller 租约，必须提供匹配的 controller_id/epoch。
    相同 request_id 与相同内容幂等返回原收据；相同键不同内容报冲突。
    activity 严格白名单，JSON 不超过 64KiB；operation 内全部保留输出与 metadata 共享 UTF-8 16KiB 预算。路径按工作区相对显示。
    可在终态后补记，但不会复活执行、改 updated 或影响验收。浏览器只读会话不能调用。
    上报方填写的模型名称仅为显示标签，前端标明“总控上报”，不冒充执行器观测。
    """
    return invoke('record_activity', locals())


@hub_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def link_task(request_id: str, work_item_id: str, task_id: str, relation: str = 'linked',
              related_task_id: str | None = None, controller_id: str | None = None,
              controller_epoch: StrictInt | None = None) -> dict:
    """显式将历史任务补关联到工作项：只改分组元数据，不重发、不改执行结果/验收。

    需要管理认证与（若有）任务自身及目标工作项的 controller 租约。拒绝跨工作项、未知 task、自环，以及伪造内部 review 字段。
    不靠相似提示词/cwd/session 猜测关系。"""
    args = {k: v for k, v in locals().items() if v is not None}
    return invoke('link_task', args)


@hub_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def reconcile_task(request_id: str, task_id: str, controller_id: str | None = None,
                   controller_epoch: StrictInt | None = None) -> dict:
    """仅限实现 reconcile 的适配器，核对已 accepted 但本地观测中断的远端任务。

    内置 Muse 和 SSH Remote 不支持此操作。请保留原任务 ID，人工核对远端状态，勿重发。

    仅使用已持久化 session/baseline/marker 做有界 GET；禁止 POST 新消息/新会话/interrupt/重复派发。
    远端仍忙则记录“远端仍在运行”；仅有归属正确、baseline 之后、匹配本任务结束标记且稳定 idle 才回收结果。
    不复活用户已取消的执行，不覆盖新 attempt 验收。只读看板不能调用；客户端应沿原 task_id 重试本工具。
    """
    args = {k: v for k, v in locals().items() if v is not None}
    return invoke('reconcile_task', args)
