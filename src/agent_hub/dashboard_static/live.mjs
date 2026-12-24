// Live view for a side pane next to the controller chat: one page, no per-chain navigation.
import {createAPI, consumeTicket, APIError} from './api.mjs';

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
  return `${step.tool || step.kind}${target}${exit}`;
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
    parts.push(`${two(resets.getMonth() + 1)}-${two(resets.getDate())} ${two(resets.getHours())}:${two(resets.getMinutes())} 恢复`);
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

function header(card, models) {
  const model = models.get(card.agent);
  return h('div', {class: 'lv-row'},
    h('span', {class: 'lv-who'}, card.agent),
    model ? h('span', {class: 'lv-tag'}, model) : null,
    card.relation ? h('span', {class: `lv-tag ${card.relation === 'review' ? 'review' : 'dev'}`}, relationLabel(card.relation)) : null,
    h('span', {class: 'lv-tag'}, MODES[card.mode] || card.mode),
    card.related_task_id ? h('span', {class: 'lv-tag'}, `← ${shortId(card.related_task_id)}`) : null,
    h('span', {class: 'lv-time mono'}, `${duration(card.elapsed)} / ${duration(card.timeout_seconds)}`));
}

function branchLine(branch) {
  if (!branch) return null;
  const name = String(branch.name).replace(/^(hub\/)([0-9a-f]{8})[0-9a-f]{24}$/, '$1$2');
  const parts = [`⎇ ${name}`];
  if (branch.baseline) parts.push(`← ${branch.baseline}`);
  if (Number.isInteger(branch.commits)) parts.push(`${branch.commits} commit`);
  const line = h('div', {class: 'lv-branch'}, parts.join(' · '));
  if (Number.isInteger(branch.files)) {
    line.append(' · ', h('span', {class: 'add'}, `+${branch.insertions}`), ' ', h('span', {class: 'del'}, `−${branch.deletions}`),
      ` · ${branch.files} files${branch.new_files ? `（${branch.new_files} 个新文件）` : ''}`,
      branch.file_names?.length ? ` (${branch.file_names.join(', ')})` : '');
  }
  return line;
}

export function runningCard(card, models, now) {
  const stalled = isStalled(card, now);
  const el = h('article', {class: `lv-card${card.relation === 'review' ? ' review' : ''}${stalled ? ' stalled' : ''}`}, header(card, models));
  const progress = h('div', {class: 'lv-progress'}, h('i'));
  if (card.timeout_seconds > 0) progress.firstChild.style.width = `${Math.min(100, (card.elapsed / card.timeout_seconds) * 100)}%`;
  el.append(progress, h('div', {class: 'lv-title'}, card.title));
  const step = card.current || card.steps?.at(-1);
  if (step) {
    el.append(h('div', {class: 'lv-now'}, h('span', {class: 'tool'}, card.current ? '● 正在' : '✓ 最近'),
      h('span', {}, stepText(step))));
  }
  if (card.message?.text) el.append(h('div', {class: 'lv-say'}, h('span', {class: 'lbl'}, '最新发言'), card.message.text));
  if (!step && !card.message) el.append(h('div', {class: 'lv-warnline lv-faint'}, '该执行器尚未上报过程事件'));
  const branch = branchLine(card.branch);
  if (branch) el.append(branch);
  if (stalled) el.append(h('div', {class: 'lv-warnline'}, `⚠ 已 ${duration(now - (card.last_event_at || card.created))} 无新事件`));
  if (card.steps?.length > 1) {
    el.append(h('details', {}, h('summary', {}, `最近 ${card.steps.length} 步`),
      h('ul', {class: 'lv-steps'}, card.steps.map(s => h('li', {class: 'lv-step'},
        h('span', {class: s.status === 'started' ? 's-run' : s.status === 'failed' ? 's-bad' : 's-ok'},
          s.status === 'started' ? '●' : s.status === 'failed' ? '✗' : '✓'), stepText(s))))));
  }
  return el;
}

function attentionRow(card) {
  const detail = [card.verdict ? `${card.verdict}${card.blocking_findings ? ` · ${card.blocking_findings} 条 P0/P1` : ''}` : null,
    card.error_code, card.error || card.answer_head].filter(Boolean).join(' · ');
  return h('div', {class: 'lv-alert'}, h('span', {class: 'icon'}, '⚠'),
    h('div', {class: 'body'}, h('b', {}, card.attention), ` · ${card.agent} · ${relationLabel(card.relation)} · `, card.title,
      detail ? h('div', {class: 'lv-dim'}, detail) : null),
    h('span', {class: 'lv-faint mono'}, shortId(card.id)));
}

function recentRow(card) {
  const failing = FAILING_VERDICTS.has(card.verdict);
  const resolved = resolutionLabel(card.resolution);
  const hint = [card.answer_head, card.error, resolved?.hint].filter(Boolean).join(' · ');
  return h('div', {class: 'lv-done', title: hint || null}, h('span', {class: card.state === 'succeeded' ? 'ok' : 'warn'}, card.state === 'succeeded' ? '✓' : '•'),
    h('b', {}, card.agent), h('span', {class: 'lv-tag'}, relationLabel(card.relation) || MODES[card.mode] || card.mode),
    h('span', {class: 't'}, card.title),
    card.verdict ? h('span', {class: failing ? 'bad' : 'ok'}, card.verdict) : null,
    resolved ? h('span', {class: 'lv-tag resolved', title: resolved.hint}, resolved.text) : null,
    h('span', {class: 'meta mono'}, `${duration(card.duration)} · ${new Date(card.updated * 1000).toLocaleTimeString('zh-CN', {hour: '2-digit', minute: '2-digit'})}`));
}

function section(title, items, render) {
  if (!items.length) return null;
  return h('section', {}, h('h2', {}, title, h('span', {class: 'n'}, items.length)), items.map(render));
}

function capacityPanel(capacity) {
  const head = h('div', {class: 'lv-cap-head'},
    h('span', {}, '全局并行 ', h('b', {}, `${capacity.global.used}/${capacity.global.limit}`)),
    h('span', {}, '排队 ', h('b', {}, capacity.global.queued)));
  const rows = capacity.agents.map(agent => {
    const meter = h('div', {class: `lv-meter${agent.used >= agent.limit ? ' full' : ''}`}, h('i'));
    const quota = quotaLabel(agent.quota);
    meter.firstChild.style.width = `${agent.limit ? Math.min(100, (agent.used / agent.limit) * 100) : 0}%`;
    return h('div', {class: 'lv-cap-row'},
      h('div', {}, h('b', {}, agent.name), agent.model ? h('div', {class: 'lv-faint mono'}, agent.model) : null),
      meter,
      h('span', {class: 'mono'}, `${agent.used}/${agent.limit}${agent.queued ? ` +${agent.queued}` : ''}`),
      h('span', {class: 'lv-dim'}, agent.modes.map(m => MODES[m] || m).join(' · '),
        typeof agent.os_sandbox === 'boolean' ? ` · ${agent.os_sandbox ? '沙箱开' : '无沙箱'}` : ''),
      quota ? h('div', {class: `lv-quota ${quota.level}`}, quota.text) : null);
  });
  return [head, ...rows];
}

export function start({api = createAPI(), win = window} = {}) {
  const doc = win.document, $ = id => doc.getElementById(id);
  const params = new URLSearchParams(win.location.search);
  const state = {controller: params.get('controller') || '', hours: params.get('hours') || '2'};
  let timer, pending, ready = false, expired = false, lastUpdate = -Infinity;
  $('lv-hours').value = ['1', '2', '6', '24'].includes(state.hours) ? state.hours : '2';
  const models = new Map();

  function syncURL() {
    const next = new URLSearchParams();
    if (state.controller) next.set('controller', state.controller);
    if (state.hours !== '2') next.set('hours', state.hours);
    const query = next.toString();
    win.history.replaceState(null, '', `${win.location.pathname}${query ? `?${query}` : ''}`);
  }
  function controllerOptions(list) {
    const select = $('lv-controller'), wanted = state.controller;
    const options = [...new Set([...(list || []), ...(wanted ? [wanted] : [])])].sort();
    select.replaceChildren(h('option', {value: ''}, '全部主控'), ...options.map(c => h('option', {value: c}, `主控：${c}`)));
    select.value = wanted;
  }
  function hubState(value, extra = {}) {
    // Machine-readable state for embedders (e.g. Orca side panes): never parse the UI text.
    const root = doc.documentElement?.dataset;
    if (!root) return;
    root.hubView = 'live'; root.hubState = value; root.hubController = state.controller;
    for (const [key, item] of Object.entries(extra)) root[key] = String(item);
  }
  hubState('connecting');
  function render(data, delay) {
    const now = Date.now() / 1000;
    hubState('connected', {hubAgents: data.capacity?.agents?.length ?? 0});
    models.clear();
    for (const agent of data.capacity?.agents || []) if (agent.model) models.set(agent.name, agent.model);
    const c = counts(data);
    $('lv-dot').dataset.state = 'ok';
    $('lv-hub').replaceChildren(h('b', {}, 'Agent Hub'), ` ${data.hub?.commit || data.hub?.package || ''}`);
    $('lv-counts').replaceChildren(...[h('span', {}, h('b', {}, c.running), ' 运行中'), h('span', {}, h('b', {}, c.queued), ' 排队'),
      c.attention ? h('span', {class: 'warn'}, h('b', {}, c.attention), ' 需处理') : null].filter(Boolean));
    $('lv-capacity-btn').textContent = `槽位 ${data.capacity.global.used}/${data.capacity.global.limit}`;
    $('lv-capacity').replaceChildren(...capacityPanel(data.capacity));
    controllerOptions(data.controllers);
    const main = [
      section('需处理', data.attention, attentionRow),
      section('运行中', data.running, card => runningCard(card, models, now)),
      section('排队中', data.queued, card => h('div', {class: 'lv-queued'}, h('b', {}, card.agent),
        ` · ${relationLabel(card.relation)} · ${card.title}`, h('span', {class: 'lv-time'}, `${card.queue_reason} · 已等 ${duration(card.waiting)}`))),
    ].filter(Boolean);
    if (data.recent.length) {
      main.push(h('section', {}, h('h2', {}, '最近完成', h('span', {class: 'n'}, data.recent.length)),
        h('div', {class: 'lv-list'}, data.recent.map(recentRow))));
    }
    if (!main.length) {
      main.push(h('div', {class: 'lv-empty'}, state.controller
        ? `主控 ${state.controller} 在近 ${state.hours} 小时内没有任务。切到「全部主控」可查看其他会话。`
        : `近 ${state.hours} 小时内没有任务。`));
    }
    $('lv-main').replaceChildren(...main);
    $('lv-updated').textContent = `每 ${delay / 1000} 秒刷新 · 更新于 ${new Date().toLocaleTimeString('zh-CN')}`;
  }
  function pause() {
    win.clearTimeout(timer);
    pending?.abort();
    pending = null;
  }
  async function tick() {
    if (!ready || expired || pending || doc.visibilityState === 'hidden') return;
    win.clearTimeout(timer);
    const request = new AbortController();
    pending = request;
    let delay;
    try {
      const data = await api.live({...state}, request.signal);
      if (request.signal.aborted) return;
      delay = data.running.length || data.queued.length ? POLL_MS : POLL_IDLE_MS;
      $('lv-notice').hidden = true;
      render(data, delay);
    } catch (error) {
      if (request.signal.aborted) return;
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
        lastUpdate = win.performance.now();
        if (!expired && doc.visibilityState !== 'hidden') timer = win.setTimeout(tick, delay);
      }
    }
  }
  $('lv-capacity-btn').addEventListener('click', () => {
    const panel = $('lv-capacity'), open = panel.hidden;
    panel.hidden = !open; $('lv-capacity-btn').setAttribute('aria-expanded', String(open));
  });
  for (const key of ['controller', 'hours']) {
    $('lv-' + key).addEventListener('change', event => {
      if (expired) return;
      pause();
      state[key] = event.target.value;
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
    ready = true;
    return tick();
  });
}

if (typeof window !== 'undefined' && window.document?.getElementById('lv-main')) start();
