// Live view for a side pane next to the controller chat: one page, no per-chain navigation.
import {createAPI, consumeTicket, APIError} from './api.mjs';
import {prefersReducedMotion} from './motion.mjs';
import {stateLabel, verificationLabel} from './status_labels.mjs';

export const POLL_MS = 3000, POLL_IDLE_MS = 15000, POLL_ERROR_MS = 5000, STALL_SECONDS = 300;
const RELATIONS = {development: '开发', review: '审核', rework: '返工', continuation: '续接', switch: '换执行器', linked: '关联'};
const MODES = {edit_worktree: '编辑', read_only: '只读', delegate: '委托', text_only: '纯文本'};
const FAILING_VERDICTS = new Set(['REVISION_REQUIRED', 'REJECT', 'REJECTED', 'FAIL', 'FAILED']);

export function duration(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return '–';
  const s = Math.floor(seconds), h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return h ? `${h}:${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}` : `${m}:${String(r).padStart(2, '0')}`;
}
export const relationLabel = value => RELATIONS[value] || value || '';
export const shortId = value => (typeof value === 'string' ? value.slice(0, 8) : '');
export function stepText(step) {
  if (!step) return '';
  const target = step.target && step.target !== step.tool ? ` ${step.target}` : '';
  const exit = Number.isInteger(step.exit_code) && step.exit_code !== 0 ? ` → exit ${step.exit_code}` : '';
  return `${step.tool || step.kind || ''}${target}${exit}`;
}
export function counts(data) {
  return {running: data.running?.length || 0, queued: data.queued?.length || 0, attention: data.attention?.length || 0};
}
export function isStalled(card, now) {
  const last = card.last_event_at || card.created;
  return Number.isFinite(last) && now - last > STALL_SECONDS;
}
// A problem that left 需处理: closed by the controller's note, or followed up by another task.
export function resolutionLabel(resolution) {
  if (!resolution || typeof resolution !== 'object') return null;
  if (resolution.by === 'controller') return {text: '已处理', hint: resolution.note || '总控已登记处理结论'};
  if (resolution.by === 'rereview') return {text: '复审通过', hint: `${resolution.inferred ? '历史自动补判 · ' : ''}复审任务 ${shortId(resolution.task_id)}`};
  if (resolution.by === 'followup') return {text: '已跟进', hint: `后续任务 ${shortId(resolution.task_id)}`};
  return null;
}

// Subscription quota of the pool an executor draws from. The reading belongs to the account, not to this Hub.
export function quotaLabel(quota, now = Date.now()) {
  if (!quota || typeof quota !== 'object') return null;
  if (!['normal', 'tight', 'exhausted'].includes(quota.state) || !Number.isFinite(quota.used_percent)) {
    return {text: quota.reason === 'stale' ? '额度更新中' : '额度未知', level: 'unknown'};
  }
  const parts = [`额度已用 ${Math.round(quota.used_percent)}%`];
  const resets = new Date(quota.resets_at || NaN);
  if (!Number.isNaN(resets.getTime())) {
    const two = n => String(n).padStart(2, '0');
    parts.push(`${two(resets.getMonth() + 1)}-${two(resets.getDate())} ${two(resets.getHours())}:${two(resets.getMinutes())} 重置`);
  }
  if (quota.account) parts.push(quota.account);
  const age = Math.floor((now - new Date(quota.updated_at || NaN).getTime()) / 60000);
  if (age >= 5) parts.push(`${age} 分钟前的读数`);
  const prefix = {tight: '紧张 · ', exhausted: '已拦截 · '}[quota.state] || '';
  return {text: prefix + parts.join(' · '), level: quota.state};
}

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value == null || value === false) continue;
    if (key === 'class') el.className = value; else el.setAttribute(key, value === true ? '' : String(value));
  }
  for (const child of children.flat()) if (child != null && child !== false) el.append(child instanceof Node ? child : String(child));
  return el;
}

const AGENTS = {codex: 'Codex', antigravity: 'Antigravity', claude: 'Claude', muse: 'Muse', grok: 'Grok'};
const nameOf = card => AGENTS[card.agent] || card.agent || '未记录';
// Keep the original prompt available on hover and in the detail sheet.
function titleOf(card) {
  const title = card.title || shortId(card.id) || '未命名任务';
  return title.replace(/^(?:#{1,6}|[-*])\s+/, '').replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/`([^`]+)`/g, '$1').trim() || title;
}
const elapsed = seconds => duration(seconds).replace(/^(\d):(\d\d)$/, '0$1:$2');
function clock(at, seconds = true) {
  if (!Number.isFinite(at)) return '–';
  const date = new Date(at * 1000);
  return [date.getHours(), date.getMinutes(), ...(seconds ? [date.getSeconds()] : [])]
    .map(value => String(value).padStart(2, '0')).join(':');
}

function icon(name, cls = '') {
  const svg = tag => document.createElementNS('http://www.w3.org/2000/svg', tag);
  const el = svg('svg'), use = svg('use');
  el.setAttribute('class', 'lv-icon ' + cls);
  el.setAttribute('aria-hidden', 'true');
  use.setAttribute('href', '#i-' + name);
  el.append(use);
  return el;
}

function action(id, cls, click, ...children) {
  const button = h('button', {id, class: cls, type: 'button'}, ...children);
  button.addEventListener('click', click);
  return button;
}

function toggle(id, open, label, click) {
  const button = action(id, 'lv-link', click, label, icon('chevron', open ? 'up' : ''));
  button.setAttribute('aria-expanded', String(open));
  return button;
}

function status(card) {
  const resolution = resolutionLabel(card.resolution);
  if (resolution) return {...resolution, tone: 'run'};
  if (card.state === 'waiting_for_user') return {text: '待介入', tone: 'warn'};
  if (card.state === 'failed') return {text: '执行失败', tone: 'warn'};
  if (card.state === 'timed_out') return {text: '已超时', tone: 'warn'};
  if (card.state === 'interrupted') return {text: '已中断', tone: 'warn'};
  if (card.state === 'delivery_unknown') return {text: '投递未确认', tone: 'warn'};
  if (card.merge_blocked) return {text: '合并受阻', tone: 'warn'};
  if (FAILING_VERDICTS.has(card.verdict)) return {text: '未通过', tone: 'warn'};
  if (card.state === 'succeeded') return {text: card.verdict === 'PASS' ? '通过' : '完成', tone: 'ok'};
  return {text: card.state === 'cancelling' ? '取消中' : stateLabel(card), tone: 'muted'};
}

function summary(card, extra, sub, model) {
  return h('span', {class: 'lv-summary'}, h('span', {class: 'lv-title', title: card.title}, titleOf(card)),
    extra && h('span', {class: 'lv-who', title: model || extra}, extra), sub && h('span', {class: 'lv-sub', title: sub}, sub));
}

function taskRow(card, group, show) {
  const {text, tone, hint} = status(card);
  const row = (...children) => action(group + '-' + card.id, 'lv-row lv-' + group, () => show(card), ...children);
  const pill = h('span', {class: 'lv-pill ' + tone, title: hint || card.attention || card.verdict}, text);
  if (group === 'alert') {
    const reason = card.error || card.message?.text || card.answer_head || card.error_code || card.attention;
    const sub = [card.blocking_findings && `${card.blocking_findings} 条 P0/P1`, reason].filter(Boolean).join(' · ');
    return row(icon('alert', 'lv-mark warn'), summary(card, null, sub), pill, icon('chevron', 'lv-arrow'));
  }
  if (group === 'queued') {
    return row(icon('clock', 'lv-mark muted'), summary(card, nameOf(card)),
      h('span', {class: 'lv-reason', title: card.queue_reason},
        card.queue_reason === '等待同目录的任务释放' ? '等待工作区' : card.queue_reason),
      h('span', {class: 'lv-time', title: '已等待'}, elapsed(card.waiting)));
  }
  const ok = card.state === 'succeeded' && tone !== 'warn';
  return row(icon(ok ? 'check' : 'alert', 'lv-mark ' + (ok ? 'ok' : 'warn')), summary(card, nameOf(card)), pill,
    h('span', {class: 'lv-time', title: '用时 ' + duration(card.duration)}, clock(card.updated, false)));
}

function branchLine(branch) {
  if (!branch?.name) return null;
  const name = branch.name.replace(/^(hub\/)([0-9a-f]{8})[0-9a-f]{24}$/, '$1$2');
  return h('div', {class: 'lv-branch'},
    h('span', {class: 'lv-code', title: branch.name}, icon('branch'), name),
    Number.isInteger(branch.files) && `${branch.files} 个文件`,
    Number.isInteger(branch.insertions) && h('span', {class: 'add'}, '+' + branch.insertions),
    Number.isInteger(branch.deletions) && h('span', {class: 'del'}, '−' + branch.deletions));
}

function fields(...pairs) {
  const items = pairs.filter(([, value]) => value != null && value !== false && value !== '');
  return items.length ? h('dl', {class: 'lv-fields'}, ...items.flatMap(([label, value]) => [
    h('dt', {}, label), h('dd', {class: typeof value === 'string' ? 'lv-value' : null}, value)])) : null;
}

function progress(card) {
  const step = card.current || card.steps?.at(-1);
  return fields([card.current ? '当前步骤' : '最近步骤', stepText(step)],
    ['最近进展', card.message?.text], ['代码改动', branchLine(card.branch)]);
}

function stepsList(steps = [], full = false) {
  if (!steps.length) return null;
  return h('ul', {class: 'lv-steps' + (full ? ' full' : '')}, (full ? steps : steps.slice(-2)).map(step => {
    const [mark, tone, label] = {
      started: ['circle', 'run', '执行中'], completed: ['check', 'ok', '已完成'], failed: ['alert', 'bad', '失败'],
    }[step.status] || ['circle', 'muted', '状态未知'];
    const text = stepText(step);
    return h('li', {class: 'lv-step'}, icon(mark, tone), h('time', {}, clock(step.at)),
      h('span', {class: 'lv-activity', title: label + ' · ' + text}, h('span', {class: 'sr-only'}, label), text));
  }));
}

export function runningCard(card, models, now, ui = {open: card.id}) {
  const open = ui.open === card.id, full = ui.steps === card.id, stalled = isStalled(card, now);
  const timing = [elapsed(card.elapsed), card.timeout_seconds > 0 && elapsed(card.timeout_seconds)].filter(Boolean).join(' / ');
  const who = [nameOf(card), relationLabel(card.relation) || MODES[card.mode], card.state === 'cancelling' && '取消中']
    .filter(Boolean).join(' · ');
  const header = action('run-' + card.id, 'lv-row', () => ui.expand?.(open ? null : card.id),
    icon(stalled ? 'alert' : 'play', 'lv-mark ' + (stalled ? 'warn' : 'run')), summary(card, who, open ? null : stepText(card.current || card.steps?.at(-1)) || card.message?.text, models.get(card.agent)),
    activity(card, now),
    h('span', {class: 'lv-time', title: '已用时间 / 超时上限'}, timing), icon('chevron', 'lv-arrow ' + (open ? 'up' : 'down')));
  header.setAttribute('aria-expanded', String(open));
  const el = h('article', {class: 'lv-card' + (open ? ' open' : '') + (stalled ? ' stalled' : '')}, header);
  if (!open) return el;
  const count = card.steps?.length || 0;
  el.append(h('div', {class: 'lv-body'}, progress(card),
    !count && !card.current && !card.message?.text && h('div', {class: 'lv-dim'}, '尚未上报过程事件'),
    stalled && h('div', {class: 'lv-warnline'}, `已 ${duration(now - (card.last_event_at || card.created))} 无新事件`),
    stepsList(card.steps, full),
    h('div', {class: 'lv-actions'},
      count > 2 && toggle('steps-' + card.id, full, full ? '收起步骤' : `最近 ${count} 步`, () => ui.more?.(full ? null : card.id)),
      action('detail-' + card.id, 'lv-link', () => ui.show?.(card), '查看详情', icon('chevron')))));
  return el;
}

function section(title, items, render, more = null, limit = items.length) {
  if (!items.length) return null;
  return h('section', {}, h('div', {class: 'lv-heading'}, h('h2', {}, title, h('span', {class: 'n'}, items.length)), more),
    h('div', {class: 'lv-list'}, items.slice(0, limit).map(render)));
}

export function resetLabel(at, now = Date.now()) {
  const mins = Math.ceil((new Date(at || NaN).getTime() - now) / 60000);
  if (!Number.isFinite(mins)) return '—';
  if (mins <= 0) return '等待更新';
  const hours = Math.floor(mins / 60);
  const parts = hours >= 24 ? [Math.floor(hours / 24) + ' 天', hours % 24 && hours % 24 + ' 小时']
    : [hours && hours + ' 小时', mins % 60 && mins % 60 + ' 分钟'];
  return parts.filter(Boolean).join(' ') + '后重置';
}

function quotaRows(quota) {
  const label = {antigravity_gemini: 'Gemini', antigravity_claude_gpt: 'Claude/GPT'}[quota.pool] || '共享额度';
  const summary = quotaLabel(quota);
  if (summary.level === 'unknown' && !quota.windows?.length) return [h('div', {class: 'lv-quota-unknown'}, label + ' · ' + summary.text)];
  const windows = quota.windows?.length ? quota.windows : [quota];
  return windows.map(w => {
    const minutes = w.window_minutes;
    const period = minutes === 10080 ? '周' : minutes === 1440 ? '日'
      : !minutes ? '' : minutes % 60 ? minutes + 'm' : minutes / 60 + 'h';
    const meter = h('div', {class: 'lv-meter', 'aria-hidden': 'true'}, h('i'));
    meter.firstChild.style.width = Math.min(100, Math.max(0, w.used_percent)) + '%';
    const warning = {tight: '紧张', exhausted: '已拦截'}[w.state] || '';
    const reset = resetLabel(w.resets_at);
    const compact = reset.replace('后重置', '').replace(' 天', 'd').replace(' 小时', 'h').replace(' 分钟', 'm');
    return h('div', {class: 'lv-quota ' + w.state, title: quotaLabel({...quota, ...w}).text},
      h('span', {}, label + ' ' + period), meter,
      h('b', {}, warning && h('span', {class: 'sr-only'}, warning), Math.round(w.used_percent) + '%'),
      h('time', {title: reset === '—' ? '暂无重置时间' : reset}, compact));
  });
}

function overview(data, dial, trend) {
  const {used, limit, queued} = data.capacity.global;
  const gauge = slotBar(data.capacity.global, data.capacity.agents);
  const count = gauge.children.length;
  Array.from(gauge.children).forEach((item, i) => {
    item.style.transform = 'rotate(' + ((i + .5) * 270 / count - 135) + 'deg)';
  });
  dial.replaceChildren(gauge, h('b', {}, used, h('small', {}, ' / ' + limit)),
    h('small', {}, '全局槽位' + (queued ? ' +' + queued : '')));
  dial.title = '全局槽位 ' + used + '/' + limit + ' · 排队 ' + (queued || 0);
  trend.title = '当前筛选范围内各时段的并发峰值，包含仍占用槽位的人工等待时间';
  const values = data.peaks;
  if (!values?.length) { trend.textContent = '暂无并发记录'; return; }
  const peak = Math.max(...values);
  const line = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  line.setAttribute('viewBox', '0 0 480 50');
  line.setAttribute('preserveAspectRatio', 'none');
  const path = document.createElementNS(line.namespaceURI, 'path');
  const y = x => 47 - 44 * x / Math.max(peak, 1);
  const d = 'M0 ' + y(values[0]) + values.map((v,i) =>
    ' C' + (i*10+1) + ' ' + y(values[i-1] ?? v) + ' ' + (i*10+1) + ' ' + y(v) + ' ' + (i*10+5) + ' ' + y(v)).join('') + ' H480';
  path.setAttribute('d', d);
  const fill = document.createElementNS(line.namespaceURI, 'path');
  fill.setAttribute('d', d + ' V50 H0 Z');
  fill.setAttribute('class', 'lv-shade');
  line.append(fill, path);
  trend.replaceChildren(h('div', {}, h('b', {}, '槽位并发'),
    (data.peaks_limited ? '部分记录 · ' : '') + '近 ' + data.hours + ' 小时　峰值 ' + peak), line,
    h('div', {}, [0,1,2,3,4].map(i => h('span', {}, clock(data.generated_at - (4-i)*900*data.hours, false)))));
}

function providers(agents) {
  const groups = new Map();
  for (const agent of agents) {
    const key = agent.provider || agent.name;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(agent);
  }
  return Array.from(groups, ([key, group]) => {
    const total = prop => group.reduce((n, a) => n + a[prop], 0);
    const used = total('used'), limit = total('limit');
    const weekly = group.map(a => a.quota).flatMap(q => q?.windows || [q])
      .filter(w => w?.window_minutes === 10080 && Number.isFinite(w.used_percent));
    const left = weekly.length ? Math.max(0, Math.round(100 - Math.max(...weekly.map(w => w.used_percent)))) + '%' : '未提供';
    const label = key === 'antigravity' && group.some(a => a.quota?.pool === 'antigravity_claude_gpt')
      ? '最低周剩余' : '本周剩余';
    return h('div', {class:'lv-provider-tile', 'data-provider':key, title:'模型槽位合计，实际并发受全局上限限制'},
      h('div', {}, ['antigravity','codex','muse'].includes(key) && icon(key,'lv-brand'),
        h('strong', {}, Object.hasOwn(AGENTS,key) ? AGENTS[key] : key), h('b', {}, used + ' / ' + limit)),
      slotBar({used,limit}), h('div', {}, label, h('b', {}, left)));
  });
}

function activity(card, now) {
  const buckets = Array(24).fill(0);
  for (const step of card.steps || []) {
    const i = Math.floor((step.at - now + 120) / 5);
    if (i >= 0 && i < 24) buckets[i]++;
  }
  const max = Math.max(...buckets, 1);
  return h('span', {class:'lv-spark', 'data-provider':card.agent.split('_')[0], title:'近两分钟已上报步骤 · 每格 5 秒'},
    buckets.map(n => {
      const bar = h('i');
      bar.style.height = (n ? 4 + 17*n/max : 2) + 'px';
      return bar;
    }));
}

function capacityPanel(capacity) {
  const groups = new Map();
  for (const agent of capacity.agents) {
    const key = agent.provider || agent.name;
    if (!groups.has(key)) groups.set(key, {rows: [], pools: new Map()});
    const {rows, pools} = groups.get(key);
    if (agent.quota) pools.set(agent.quota.pool || agent.name, agent.quota);
    const modes = agent.modes.map(m => MODES[m] || m).join(' · ') +
      (typeof agent.os_sandbox === 'boolean' ? ` · ${agent.os_sandbox ? '沙箱开' : '无沙箱'}` : '');
    rows.push(h('div', {class: 'lv-cap-row', title: [agent.model, agent.name, modes].filter(Boolean).join(' · ')},
      h('span', {class: 'lv-model'}, agent.model || ''),
      h('span', {class: 'lv-alias'}, agent.name, h('span', {class: 'sr-only'}, modes)),
      h('span', {class: 'lv-units'}, slotBar(agent),
        h('strong', {class: agent.used ? 'occupied' : null}, agent.used, h('small', {}, '/' + agent.limit),
          agent.queued ? h('small', {title: '排队'}, ' +' + agent.queued) : null))));
  }
  if (!groups.size) return [];
  const heading = h('div', {class: 'lv-cap-heading'}, h('span', {}, '执行器'),
    h('div', {class: 'lv-cap-row'}, h('span', {}, '模型'), h('span', {}, '调用名'), h('span', {}, '并发槽位')),
    h('div', {class: 'lv-pools'}, '额度已用', h('span', {}, '距重置')));
  return [heading, ...Array.from(groups, ([key, {rows, pools}]) =>
    h('div', {class: 'lv-provider', 'data-provider': key},
      h('h3', {}, ['antigravity', 'codex', 'muse'].includes(key) && icon(key, 'lv-brand'),
        Object.hasOwn(AGENTS, key) ? AGENTS[key] : key),
      h('div', {class: 'lv-models'}, rows),
      h('div', {class: 'lv-pools'}, Array.from(pools.values()).flatMap(quotaRows))))];
}

function slotBar({used, limit}, agents = []) {
  // A segment represents an individual slot only when the pool fits the display.
  const n = Math.max(0, Math.min(limit, 16));
  const busy = limit > 0 ? Math.round(used / limit * n) : 0;
  const providers = [];
  if (limit === n) {
    for (const agent of agents) {
      for (let i = 0; i < agent.used && providers.length < busy; i++) providers.push(agent.provider || agent.name);
    }
  }
  return h('span', {class: 'lv-slots', 'aria-hidden': 'true'},
    Array.from({length: n}, (_, i) => h('i', {class: i < busy ? 'used' : null, 'data-provider': providers[i]})));
}

function detailCard(card, model) {
  const branch = card.branch;
  const meta = [nameOf(card), model, relationLabel(card.relation), MODES[card.mode] || card.mode].filter(Boolean);
  const resolution = resolutionLabel(card.resolution);
  const stamp = value => Number.isFinite(value) && new Date(value * 1000).toLocaleString('zh-CN', {hour12: false});
  return [
    h('h3', {}, titleOf(card)),
    fields(['执行器', meta.join(' · ')], ['主控', card.controller],
      ['执行状态', card.state === 'cancelling' ? '取消中' : stateLabel(card)],
      ['需处理', card.attention], ['排队原因', card.queue_reason],
      ['审核结果', [card.verdict, card.blocking_findings && `${card.blocking_findings} 条 P0/P1`].filter(Boolean).join(' · ')],
      ['处理记录', resolution && resolution.text + ' · ' + resolution.hint],
      ['风险提示', [card.merge_blocked && '合并被阻断', card.quarantined && '工作区已隔离'].filter(Boolean).join(' · ')],
      ['错误信息', [card.error_code, card.error].filter(Boolean).join(' · ')], ['结果摘要', card.answer_head],
      ['创建时间', stamp(card.created)], ['更新时间', stamp(card.updated)],
      [card.waiting != null ? '已等候' : '耗时', elapsed(card.waiting ?? card.elapsed ?? card.duration)],
      ['超时上限', card.timeout_seconds > 0 && elapsed(card.timeout_seconds)],
      ['关联任务', card.related_task_id], ['工作项', card.work_item_id]),
    progress(card),
    fields(['分支基线', branch?.baseline], ['提交次数', branch?.commits],
      ['新增文件', branch?.new_files], ['文件示例', branch?.file_names?.join('、')]),
    stepsList(card.steps, true),
  ].filter(Boolean);
}

function report({task, messages}) {
  const content = [fields(['工作区', task.workspace_label], ['验收状态', verificationLabel(task)])];
  for (const [key, label] of [['task.result.error', '错误详情'], ['task.result', '执行结果'], ['task.prompt', '任务指令']]) {
    const message = messages.find(m => m.source === key);
    if (message?.text) content.push(h('details', {open: key !== 'task.prompt'},
      h('summary', {}, label + (message.completeness === 'truncated' ? '（已截断）' : '')), h('p', {}, message.text)));
  }
  return content.filter(Boolean);
}

export function start({api = createAPI(), win = window} = {}) {
  const doc = win.document, $ = id => doc.getElementById(id);
  const params = new URLSearchParams(win.location.search);
  const state = {controller: params.get('controller') || '', hours: params.get('hours') || '2'};
  // A fresh launcher ticket always wins, including explicit all-controller launches.
  // History and graph links return without query parameters. Keep tabs independent.
  const storageKey = 'agentHub.live.controller';
  function rememberController() {
    try { win.sessionStorage?.setItem(storageKey, state.controller); } catch { /* storage disabled */ }
  }
  if (params.has('controller') || win.location.hash?.startsWith('#ticket=')) {
    rememberController();
  } else {
    try {
      const saved = win.sessionStorage?.getItem(storageKey);
      if (saved && /^[A-Za-z0-9._-]{1,64}$/.test(saved)) state.controller = saved;
    } catch { /* storage disabled */ }
  }
  let timer, pending, ready = false, expired = false, lastUpdate = -Infinity;
  if (!['1', '2', '6', '24'].includes(state.hours)) state.hours = '2';
  $('lv-hours').value = state.hours;
  const models = new Map();

  const motion = () => !prefersReducedMotion(win.matchMedia?.bind(win));
  function reveal(node) {
    if (motion()) node?.animate?.([{opacity: .45, transform: 'translateY(4px)'}, {opacity: 1, transform: 'none'}],
      {duration: 170, easing: 'ease-out'});
  }
  function resize(node, from, to) {
    if (!node?.animate || !motion() || from === to) return;
    return node.animate([{height: from + 'px', overflow: 'clip'}, {height: to + 'px', overflow: 'clip'}],
      {duration: 200, easing: 'cubic-bezier(.22,.75,.25,1)'});
  }

  function syncURL() {
    const next = new URLSearchParams();
    if (state.controller) next.set('controller', state.controller);
    if (state.hours !== '2') next.set('hours', state.hours);
    const query = next.toString();
    win.history.replaceState(null, '', `${win.location.pathname}${query ? `?${query}` : ''}`);
  }
  let optionsKey, countsKey, poolKey, listKey, snapshot;
  const dialog = $('lv-detail');
  let selected, origin, detailRequest;
  const ui = {
    open: undefined, steps: null, all: false,
    expand(id) { ui.open = id; ui.steps = null; drawList(true); },
    more(id) { ui.steps = id; drawList(true); },
    show(card) {
      origin = doc.activeElement?.id;
      $('lv-task-id').textContent = card.id;
      $('lv-copy').textContent = '复制编号';
      updateDetail(card);
      dialog.showModal();
      $('lv-detail-card').parentElement.scrollTop = 0;
    },
  };

  // Only an explicit open reads the transcript. Reuse the live snapshot for progress,
  // and fetch the final answer once if the task finishes while the dialog is open.
  async function updateDetail(card) {
    const previous = selected;
    selected = card;
    $('lv-detail-card').replaceChildren(...detailCard(card, models.get(card.agent)));
    if (previous && previous.id === card.id && previous.state === card.state) return;
    detailRequest?.abort();
    const request = detailRequest = new AbortController();
    const extra = $('lv-detail-extra');
    extra.textContent = '正在读取任务记录…';
    try {
      const detail = await api.detail(card.id, request.signal);
      if (!request.signal.aborted) {
        extra.replaceChildren(...report(detail));
        reveal(extra);
      }
    } catch (error) {
      if (!request.signal.aborted) extra.textContent = error.message || '无法读取任务记录';
    }
  }
  let closing;
  function closeDetail() {
    if (closing) return;
    if (!motion() || !dialog.animate) return dialog.close();
    detailRequest?.abort();
    dialog.classList.add('closing');
    closing = dialog.animate([{opacity: 1}, {opacity: 0, transform: 'translateY(6px) scale(.99)'}], 130);
    closing.onfinish = () => dialog.close();
  }
  $('lv-close').addEventListener('click', closeDetail);
  dialog.addEventListener('cancel', event => { event.preventDefault(); closeDetail(); });
  dialog.addEventListener('click', event => { if (event.target === dialog) closeDetail(); });
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    closing = null;
    dialog.classList?.remove('closing');
    detailRequest?.abort();
    selected = null;
    $('lv-task-id').textContent = '';
    $('lv-detail-extra').replaceChildren();
    $('lv-detail-card').replaceChildren();
    if (origin) $(origin)?.focus({preventScroll: true});
  });
  $('lv-copy').addEventListener('click', async () => {
    const id = selected?.id;
    if (!id) return;
    try {
      await win.navigator.clipboard.writeText(id);
      if (selected?.id === id) $('lv-copy').textContent = '已复制';
    } catch {
      if (selected?.id === id) $('lv-copy').textContent = '请手动复制';
    }
  });

  function controllerOptions(list) {
    const select = $('lv-controller'), wanted = state.controller;
    const options = [...new Set([...(list || []), ...(wanted ? [wanted] : [])])].sort();
    const key = JSON.stringify(options);
    if (key !== optionsKey) {
      select.replaceChildren(h('option', {value: ''}, '全部主控'), ...options.map(c => h('option', {value: c}, '主控 ' + c)));
      optionsKey = key;
    }
    select.value = wanted;
    select.title = wanted || '全部主控';
  }
  function hubState(value, extra = {}) {
    // Machine-readable state for embedders (e.g. Orca side panes): never parse the UI text.
    const root = doc.documentElement?.dataset;
    if (!root) return;
    root.hubView = 'live'; root.hubState = value; root.hubController = state.controller;
    for (const [key, item] of Object.entries(extra)) root[key] = String(item);
  }
  hubState('connecting');

  // Preserve unchanged sections and their focus/selection across live updates.
  const cache = new Map();
  function drawList(interactive = false) {
    const {attention, running, queued, recent} = snapshot;
    const now = Date.now() / 1000;
    // Keep the compact list collapsed until an explicit selection.
    if (!running.length || (ui.open !== null && !running.some(card => card.id === ui.open))) {
      ui.open = null;
      ui.steps = null;
    }
    // Reserve the header, capacity, footer and section headings before fitting rows.
    const compact = win.innerWidth <= 570;
    const fixed = (compact ? 455 : 376) + (running.length ? 35 : 0) + (queued.length ? 35 : 0);
    const remaining = (win.innerHeight || 760) - fixed - (compact ? 70 : 51) * running.length
      - 40 * queued.length - (attention.length === 1 && !compact ? 44 : attention.length ? 35 + 52 * attention.length : 0);
    const preview = Math.max(3, Math.min(20, Math.floor(remaining / (compact ? 49 : 39))));
    const more = recent.length > preview && toggle('lv-all', ui.all, ui.all ? '收起' : '另有 ' + (recent.length - preview) + ' 项', () => {
      ui.all = !ui.all; drawList(true);
    });
    const main = $('lv-main');
    const sections = [];
    const changes = [];
    function add(title, items, row, control, limit, extra) {
      if (!items.length) { cache.delete(title); return; }
      const key = JSON.stringify([items, extra]);
      const previous = cache.get(title);
      if (previous?.key === key) {
        sections.push(previous.node);
        return;
      }
      const node = section(title, items, row, control, limit);
      const height = previous?.node.lastElementChild?.getBoundingClientRect().height;
      changes.push({node, height});
      cache.set(title, {node, key});
      sections.push(node);
    }
    add('需处理', attention, card => taskRow(card, 'alert', ui.show));
    add('运行中', running, card => runningCard(card, models, now, ui), null, running.length,
      [ui.open, ui.steps, Math.floor(now/5), [...models], running.map(card => isStalled(card, now))]);
    add('排队中', queued, card => taskRow(card, 'queued', ui.show));
    add('最近完成', recent, card => taskRow(card, 'done', ui.show), more, ui.all ? recent.length : preview, [ui.all, preview]);
    if (!sections.length) sections.push(h('div', {class: 'lv-empty'}, state.controller
      ? `主控 ${state.controller} 在近 ${state.hours} 小时内没有任务。切到「全部主控」可查看其他会话。`
      : `近 ${state.hours} 小时内没有任务。`));
    const focus = doc.activeElement?.id;
    if (main.insertBefore) {
      const keep = new Set(sections);
      for (const child of [...main.children]) if (!keep.has(child)) child.remove();
      sections.forEach((node, index) => {
        if (main.children[index] !== node) main.insertBefore(node, main.children[index] || null);
      });
      for (const {node, height} of changes) {
        const list = node.lastElementChild;
        if (interactive && height) resize(list, height, list.offsetHeight);
        else if (!height && listKey) reveal(list);
      }
    } else main.replaceChildren(...sections);
    if (focus && focus !== doc.activeElement?.id) $(focus)?.focus({preventScroll: true});
  }

  function render(data, delay) {
    const {capacity, attention, running, queued, recent} = data;
    snapshot = data;
    hubState('connected', {hubAgents: capacity.agents.length});
    $('lv-dot').dataset.state = 'ok';
    $('lv-hub').title = '已连接 ' + (data.hub?.commit || data.hub?.package || '');
    overview(data, $('lv-dial'), $('lv-trend'));
    const c = {...counts(data), recent: recent.length}, countKey = JSON.stringify(c);
    if (countKey !== countsKey) {
      $('lv-counts').replaceChildren(...[['running', '运行中'], ['queued', '排队'], ['recent', '最近完成'], ['attention', '需处理']]
        .map(([key, title]) => h('span', {class: key}, title, h('b', {}, c[key]))));
      if (countsKey) {
        const previous = JSON.parse(countsKey);
        for (const key of Object.keys(c)) {
          if (previous[key] !== c[key]) reveal($('lv-counts').querySelector?.('.' + key + ' b'));
        }
      }
      countsKey = countKey;
    }
    // Quota age changes even if the server sends the same cached reading.
    const capacityKey = JSON.stringify([capacity, Math.floor(Date.now() / 60000)]);
    if (poolKey !== capacityKey) {
      models.clear();
      for (const agent of capacity.agents) if (agent.model) models.set(agent.name, agent.model);
      $('lv-providers').replaceChildren(...providers(capacity.agents));
      $('lv-capacity-btn').replaceChildren('模型与额度',
        icon('chevron', 'lv-arrow'));
      $('lv-capacity').replaceChildren(...capacityPanel(capacity));
      poolKey = capacityKey;
    }
    controllerOptions(data.controllers);
    const key = JSON.stringify([attention, running, queued, recent, running.length && Math.floor(Date.now()/5000), [...models]]);
    if (key !== listKey) {
      drawList();
      if ($('lv-main').inert) {
        $('lv-main').style.minHeight = '';
        $('lv-main').inert = false;
        reveal($('lv-main'));
      }
      listKey = key;
      if (selected) {
        const next = [...attention, ...running, ...queued, ...recent].find(card => card.id === selected.id);
        if (next && JSON.stringify(next) !== JSON.stringify(selected)) updateDetail(next);
      }
    }
    $('lv-updated').textContent = `每 ${delay / 1000} 秒刷新 · 更新于 ${clock(Date.now() / 1000)}`;
  }
  function pause() {
    win.clearTimeout(timer);
    pending?.abort();
    $('lv-refresh').setAttribute('aria-busy', 'false');
    pending = null;
  }
  async function tick() {
    if (!ready || expired || pending || doc.visibilityState === 'hidden') return;
    win.clearTimeout(timer);
    const request = new AbortController();
    pending = request;
    $('lv-refresh').setAttribute('aria-busy', 'true');
    let delay;
    try {
      const data = await api.live({...state}, request.signal);
      if (request.signal.aborted) return;
      delay = data.running.length || data.queued.length ? POLL_MS : POLL_IDLE_MS;
      $('lv-notice').hidden = true;
      render(data, delay);
    } catch (error) {
      if (request.signal.aborted) return;
      if ($('lv-main').inert) {
        $('lv-main').replaceChildren();
        $('lv-main').style.minHeight = '';
        $('lv-main').inert = false;
      }
      delay = POLL_ERROR_MS;
      $('lv-dot').dataset.state = 'error';
      expired = error instanceof APIError && (error.status === 401 || error.status === 403);
      hubState(expired ? 'expired' : 'error');
      $('lv-notice').textContent = expired
        ? `会话已失效：在本机运行 agent-hub dashboard${state.controller ? ` --controller ${state.controller}` : ''} 重新打开。`
        : `${error.message || '无法连接 Hub'}（${POLL_ERROR_MS / 1000} 秒后自动重试）`;
      $('lv-notice').hidden = false;
    } finally {
      if (pending === request) {
        pending = null;
        $('lv-refresh').setAttribute('aria-busy', 'false');
        $('lv-refresh').disabled = expired;
        lastUpdate = win.performance.now();
        if (!expired && doc.visibilityState !== 'hidden') timer = win.setTimeout(tick, delay);
      }
    }
  }
  win.addEventListener('resize', () => {
    if (snapshot && listKey) drawList();
  });
  $('lv-refresh').addEventListener('click', tick);
  let capacityMotion;
  $('lv-capacity-btn').addEventListener('click', () => {
    const panel = $('lv-capacity');
    const opening = panel.hidden || !!capacityMotion?.closing;
    const from = panel.hidden ? 0 : panel.offsetHeight;
    capacityMotion?.cancel();
    panel.hidden = false;
    $('lv-capacity-btn').setAttribute('aria-expanded', String(opening));
    capacityMotion = resize(panel, from, opening ? panel.offsetHeight : 0);
    if (!capacityMotion) panel.hidden = !opening;
    else {
      capacityMotion.closing = !opening;
      capacityMotion.onfinish = () => { panel.hidden = !opening; capacityMotion = null; };
    }
  });
  for (const key of ['controller', 'hours']) {
    $('lv-' + key).addEventListener('change', event => {
      if (expired) return;
      pause();
      state[key] = event.target.value;
      if (key === 'controller') rememberController();
      ui.open = undefined; ui.steps = null; ui.all = false;
      countsKey = listKey = null;
      // Hide previous controller data immediately without collapsing the layout.
      const main = $('lv-main');
      main.style.minHeight = main.offsetHeight + 'px';
      main.replaceChildren();
      main.inert = true;
      cache.clear();
      $('lv-trend').replaceChildren();
      $('lv-counts').textContent = '正在读取';
      $('lv-dot').dataset.state = 'connecting';
      $('lv-updated').textContent = '';
      hubState('connecting');
      syncURL();
      tick();
    });
  }
  doc.addEventListener('visibilitychange', () => doc.visibilityState === 'hidden' ? pause() : tick());
  // An embedded tab can return without visibilitychange. Merge wake events
  // from the same interaction; do not poll on pointer movement within the page.
  function wake() {
    if (win.performance.now() - lastUpdate >= 1000) tick();
  }
  win.addEventListener('focus', wake);
  doc.addEventListener('pointerenter', wake);
  return consumeTicket(api, win.location, win.history).catch(() => {}).then(() => {
    if (state.controller && !params.has('controller')) syncURL();
    ready = true;
    return tick();
  });
}

if (typeof window !== 'undefined' && window.document?.getElementById('lv-main')) start();
