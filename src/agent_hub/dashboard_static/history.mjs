import {RequestGate} from './state.mjs';
import {stateLabel, verificationLabel} from './status_labels.mjs';

const $ = id => document.getElementById(id);
const agents = {codex:'Codex', antigravity:'Antigravity', claude:'Claude', muse:'Muse', grok:'Grok'};
const roles = {review:'审核', rework:'返工', development:'开发', continuation:'续接', switch_executor:'切换', switch:'切换', linked:'关联'};
function el(tag, cls, text) {
  const item = document.createElement(tag);
  if (cls) item.className = cls;
  if (text != null) item.textContent = text;
  return item;
}
function button(cls, text, click) {
  const item = el('button', cls, text);
  item.addEventListener('click', click);
  return item;
}
function branch() {
  const svg = name => document.createElementNS('http://www.w3.org/2000/svg', name);
  const icon = svg('svg'), path = svg('path');
  icon.setAttribute('viewBox','0 0 24 24');
  icon.setAttribute('aria-hidden','true');
  path.setAttribute('d','M6 8v8m12-6c0 4-4 4-7 4H6M6 3a2.5 2.5 0 1 0 .01 0M6 16a2.5 2.5 0 1 0 .01 0M18 5a2.5 2.5 0 1 0 .01 0');
  icon.append(path);
  return icon;
}
function stamp(value, timeOnly = false) {
  if (!Number.isFinite(value)) return '—';
  const d = new Date(value * 1000), now = new Date();
  const two = n => String(n).padStart(2, '0');
  const time = two(d.getHours()) + ':' + two(d.getMinutes());
  if (timeOnly) return time;
  if (d.toDateString() === now.toDateString()) return '今天 ' + time;
  now.setDate(now.getDate() - 1);
  if (d.toDateString() === now.toDateString()) return '昨天 ' + time;
  return (d.getFullYear() !== new Date().getFullYear() ? d.getFullYear() + '/' : '') + two(d.getMonth()+1) + '/' + two(d.getDate());
}

export function chainStatus(task) {
  if (task.active_count) return ['进行中', 'blue'];
  if (task.state !== 'succeeded') return [stateLabel(task), 'amber'];
  if (task.verification_state === 'passed') return ['验收通过', 'green'];
  if (['rejected','needs_review','rework_required','pending','awaiting_verification','verifying'].includes(task.verification_state))
    return [verificationLabel(task), 'amber'];
  return ['已完成', 'green'];
}

// Use the stored final answer only. An execution status cannot attest to a review verdict.
export function milestones(data) {
  const incoming = new Map(data.edges.map(edge => [edge.target, edge.kind]));
  const results = new Map();
  for (const m of data.messages) {
    if (m.source === 'task.result' || (m.source === 'task.result.error' && !results.has(m.task_id)))
      results.set(m.task_id, m);
  }
  let reviewed = false;
  return data.nodes.map(task => {
    const kind = task.relation || incoming.get(task.id);
    const message = results.get(task.id);
    const result = (message?.text || '').trim();
    const lines = result.split('\n',8).map(line => line.replace(/[*#\x60]/g,'').trim()).filter(Boolean);
    // A null verdict from the daemon is authoritative. Older snapshots may have
    // no verdict field; only accept their unambiguous standalone legacy labels.
    const verdict = kind === 'review' && task.state === 'succeeded' && message?.source === 'task.result' &&
      (Object.hasOwn(message, 'review_verdict') ? message.review_verdict
        : message.completeness !== 'truncated' && !/VERDICT\s*[:：]/i.test(result) &&
          result.match(/\b(?:PASS|FAIL(?:ED)?|REJECT(?:ED)?|REVISION_REQUIRED)\b/gi)?.length === 1 &&
          lines[0]?.match(/^(?:结论[：:]\s*)?(PASS|FAIL(?:ED)?|REJECT(?:ED)?|REVISION_REQUIRED)$/i)?.[1]);
    const name = kind === 'review' && reviewed ? '复核' : roles[kind] || (task.mode === 'edit_worktree' ? '开发' : '执行');
    if (kind === 'review') reviewed = true;
    const status = verdict ? (verdict.toUpperCase() === 'PASS' ? '审核通过' : '审核未通过') : stateLabel(task);
    const line = lines.find(value => !/^(?:改动摘要|结论|总结|摘要|结果|PASS|FAIL|REJECT|REVISION_REQUIRED)[：:]?$/i.test(value));
    const summary = line || (verdict ? '' : task.title);
    const tone = task.state !== 'succeeded' || status === '审核未通过' ? 'amber' : verdict ? 'green' : 'blue';
    return {task, name, tone, status, verdict, result:line,
      text: [verdict || !line || task.state !== 'succeeded' ? status : '', summary].filter(Boolean).join(' · ')};
  });
}

export function reviewOfLatest(data, steps) {
  const last = steps.at(-1);
  if (!last?.verdict || data.chain.active_count || data.warnings.includes('nodes_truncated')) return null;
  return data.edges.some(e => e.kind === 'review' && e.source === data.chain.latest_task_id && e.target === last.task.id)
    ? last : null;
}

export function keySteps(steps) {
  if (steps.length <= 4) return steps;
  const keep = new Set([steps[0], steps.at(-1)]);
  for (const item of [...steps].reverse()) {
    if (keep.size >= 4) break;
    if (item.tone === 'amber' || item.name === '返工') keep.add(item);
  }
  for (let i = steps.length - 2; keep.size < 4; i--) keep.add(steps[i]);
  return steps.filter(step => keep.has(step));
}

// Chain snapshots expose submission and last update, not worker CPU time.
export function timeRange(tasks) {
  const valid = tasks.filter(t => Number.isFinite(t.created) && Number.isFinite(t.updated) && t.updated >= t.created);
  if (!valid.length) return null;
  const start = Math.min(...valid.map(t => t.created));
  const end = Math.max(...valid.map(t => t.updated));
  return {start, end, span: Math.max(1, end - start)};
}

function traceRow(row, task, range, label, tone) {
  const lane = el('span', 'hs-lane');
  const valid = timeRange([task]);
  if (valid) {
    const bar = el('span', tone);
    bar.style.left = 'min(calc(100% - 2px), ' + 100 * (task.created - range.start) / range.span + '%)';
    bar.style.width = 100 * (task.updated - task.created) / range.span + '%';
    lane.append(bar);
  }
  const seconds = valid && Math.round(task.updated - task.created);
  const duration = valid ? Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2,'0') : '—';
  const agent = Object.hasOwn(agents, task.agent) ? agents[task.agent] : task.agent || '—';
  row.append(el('span',tone,label), el('span','hs-worker',agent),lane,el('time','',duration));
  row.setAttribute('aria-label', [label, agent, duration, row.title].join(' · '));
}

function renderPanel(host, data, inspect, all = false) {
  const steps = milestones(data), visible = all ? steps : keySteps(steps);
  const latest = steps.find(s => s.task.id === data.chain.latest_task_id);
  const review = reviewOfLatest(data,steps);
  const badge = host.parentElement?.querySelector('.hs-badge');
  if (review && badge && chainStatus(data.chain)[0] === '已完成') {
    badge.className = 'hs-badge ' + review.tone;
    badge.textContent = review.status;
  }
  const summary = el('div', 'hs-conclusion');
  const conclusion = el('strong','',review?.text || (latest?.result ? latest.text : chainStatus(data.chain)[0]));
  conclusion.title = conclusion.textContent;
  summary.append(el('span','',data.chain.active_count ? '当前进展' : review ? '审核结论' : '主执行结果'), conclusion);
  const timeline = el('div', 'hs-timeline');
  const range = !all && timeRange(data.nodes);
  if (range) {
    timeline.classList.add('hs-trace');
    const axis = el('div','hs-scale');
    const ticks = el('span','hs-ticks');
    const sameDay = new Date(range.start*1000).toDateString() === new Date(range.end*1000).toDateString();
    ticks.append(el('span','',stamp(range.start,sameDay)), el('span','',stamp(range.end,sameDay)));
    axis.append(el('span','','提交至更新'),ticks,el('span','','时长'));
    timeline.append(axis);
  }
  for (const step of visible) {
    const row = button('hs-step', '', () => inspect(data.chain.id, 'messages', step.task.id));
    const time = el('time','',stamp(step.task.created, true));
    time.title = new Date(step.task.created * 1000).toLocaleString('zh-CN');
    const text = el('span','hs-description',step.text);
    text.title = step.text;
    if (all) text.append(el('small','', [time.title,step.task.agent,step.status].filter(Boolean).join(' · ')));
    const label = step.verdict ? step.status.replace('审核', step.name) : step.name;
    row.title = step.text;
    row.setAttribute('aria-label', [step.name, time.textContent, step.text].join(' · '));
    if (range) traceRow(row, step.task, range, label, step.tone);
    else row.append(el('i',step.tone), time, el('span','',all ? step.name : label), text);
    timeline.append(row);
  }
  if (all) timeline.classList.add('hs-full');
  const actions = el('div','hs-actions');
  const count = steps.length, partial = count < data.chain.task_count;
  const expand = button('hs-link', all ? '收起执行记录 ↑' : `${partial ? '已载入' : '全部'} ${count} 次执行 ›`,
    () => renderPanel(host, data, inspect, !all));
  expand.setAttribute('aria-expanded', String(all));
  actions.append(expand, button('hs-link','关系图 ›', () => inspect(data.chain.id,'graph')),
    button('hs-link','协作对话 ›', () => inspect(data.chain.id,'messages')));
  if (all) host.replaceChildren(summary, el('h3','','执行记录'), timeline);
  else host.replaceChildren(summary, timeline);
  if (data.truncated) host.append(el('p','hs-info','部分记录已截断，仅展示已载入内容。'));
  host.append(actions);
}

function makeRow(task, open, toggle) {
  const article = el('article',open ? 'hs-card expanded' : 'hs-card');
  const row = button('hs-row','',toggle);
  row.setAttribute('aria-expanded',String(open));
  const title = el('strong','',task.title || task.id);
  title.title = task.title || task.id;
  const main = el('span','hs-main');
  const team = task.agents?.map(name => agents[name] || name).join(' / ');
  main.append(title, el('span','hs-meta',[team, open && task.controller, open && `${task.task_count} 次执行`,
    open && task.rework_count && `返工 ${task.rework_count} 次`].filter(Boolean).join('  ·  ')));
  if (!open) main.append(el('span','hs-count', task.task_count+' 次'));
  const [label, tone] = chainStatus(task);
  const time = el('time','',stamp(task.updated));
  time.title = new Date(task.updated * 1000).toLocaleString('zh-CN');
  row.append(branch(), main, el('span','hs-badge '+tone,label), time, el('i','hs-arrow'));
  article.append(row);
  return article;
}

function dailyChart(stats, daily, rate) {
  const dial = el('div','hs-rate');

  dial.append(el('b','',rate), el('small','','执行成功率'));
  const graph = el('div','hs-days-graph');
  const caption = el('div','hs-caption');
  caption.append(el('b','', Number($('hs-days').value) ? '每日执行' : '近 14 天执行'),
    ...['succeeded','other'].map(k => el('span',k === 'other' ? 'amber' : 'green',
      (k === 'other' ? '其他终态 ' : '成功 ') + daily.reduce((sum,day) => sum + day[k],0))));
  const bars = el('div','hs-bars');
  const max = Math.max(1, ...daily.map(d => d.succeeded + d.other));
  const unit = Math.ceil(max / 21);
  for (const day of daily) {
    const bar = el('div');
    bar.title = day.date + ' · 成功 ' + day.succeeded + ' · 其他终态 ' + day.other;
    // Scale high-volume days into 21 cells, keeping rare outcomes visible.
    const total = day.succeeded + day.other;
    const filled = Math.max(Math.ceil(total / unit), day.succeeded && day.other ? 2 : 0);
    const other = total ? Math.min(filled - Number(day.succeeded > 0), Math.ceil(filled * day.other / total)) : 0;
    for (let i = 0; i < 21; i++) {
      bar.append(el('i', i >= filled ? '' : i < filled - other ? 'succeeded' : 'other'));
    }
    bars.append(bar);
  }
  const dates = el('div','hs-axis');
  const last = daily.length - 1;
  const ticks = Math.min(5, daily.length);
  for (let i = 0; i < ticks; i++) {
    const index = Math.round(i * last / Math.max(1, ticks - 1));
    const label = el('span','',daily[index].date.slice(5).replace('-', '/'));
    label.style.gridColumn = String(index + 1);
    dates.append(label);
  }
  graph.style.setProperty('--days', String(daily.length || 1));
  graph.append(caption,bars,dates);
  $('hs-chart').replaceChildren(dial,graph);
}

export function createHistory({api, inspect, change, page, fail, overview, refresh}) {
  const home = $('history-home'), gate = new RequestGate();
  let selected, order = 'desc', response, panel, key, signature;
  const active = () => !home.hidden;
  function params() {
    if (!active()) return {};
    const days = Number($('hs-days').value || 14);
    const date = new Date();
    date.setHours(0,0,0,0);
    date.setDate(date.getDate() - days + 1);
    return {since:days ? Math.floor(date.getTime()/1000) : 0, order};
  }
  function reset() {
    key = signature = selected = panel = response = null;
    gate.invalidate();
    $('hs-list').replaceChildren();
    $('hs-chart').replaceChildren();
    $('hs-total').textContent = '';
    $('hs-stats').textContent = '正在读取…';
    $('hs-prev').disabled = $('hs-next').disabled = true;
    home.scrollTop = 0;
  }
  function drawRows() {
    const items = response.items;
    if (selected !== null && !items.some(t => t.id === selected)) selected = items[0]?.id;
    const current = items.find(t => t.id === selected);
    const next = current && JSON.stringify(current);
    const rows = items.map((task,index) => {
      if (task === current && signature === next && panel?.parentElement) return panel.parentElement;
      const article = makeRow(task, task === current, () => {
        selected = selected === task.id ? null : task.id;
        drawRows();
        const target = $('hs-list').children[index]?.firstElementChild;
        target?.focus({preventScroll:true});
        target?.scrollIntoView({block:'nearest'});
      });
      if (task === current) {
        if (signature !== next) {
          panel = el('div','hs-panel','正在读取执行记录…');
          readPanel(task, panel);
        }
        article.append(panel);
      }
      return article;
    });
    if (!current) gate.invalidate();
    signature = next;
    if (!rows.length) rows.push(el('p','hs-info','没有匹配的任务链。试试调整时间范围或筛选条件。'));
    $('hs-list').replaceChildren(...rows);
  }
  async function readPanel(task, host) {
    const token = gate.next();
    try {
      const data = await api.chain(task.id, token.signal);
      if (gate.current(token)) renderPanel(host, data, inspect);
    } catch (error) {
      if (!gate.current(token)) return;
      if (error.status === 401 || error.status === 403) fail(error);
      host.replaceChildren(button('hs-link','读取失败，点击重试', () => readPanel(task, host)));
    }
  }
  function render(data, offset) {
    if (!active()) return;
    response = data;
    const stats = data.summary;
    if (stats) {
      const rate = stats.finished ? Math.round(1000 * stats.succeeded / stats.finished) / 10 + '%' : '—';
      const metric = (label,value,cls='') => {
        const item = el('span','',label+' ');
        item.append(el('b',cls,value));
        return item;
      };
      dailyChart(stats, data.daily || [], rate);
      $('hs-total').textContent = stats.chains;
      $('hs-stats').replaceChildren(metric('任务链',stats.chains),metric('执行次数',stats.executions),
        metric('待处理',stats.attention,stats.attention ? 'amber' : ''));
      $('hs-stats').title = '按更新时间筛选任务链，按提交时间统计链内执行。成功率仅计已结束的执行。';
      $('hs-page').textContent = `${Math.floor(offset/30)+1} / ${Math.max(1,Math.ceil(stats.chains/30))}`;
    }
    $('hs-prev').disabled = !offset;
    $('hs-next').disabled = data.next_offset == null;
    const next = JSON.stringify(data.items);
    if (key !== next) { drawRows(); key = next; }
  }
  function leave() {
    home.hidden = true;
    gate.invalidate();
    if (!panel?.children.length) signature = key = null;
  }
  function back() {
    home.hidden = false;
    if (response && !key) drawRows();
  }
  function filters() {
    reset();
    change($('hs-search').value, $('hs-state').value, $('hs-agent').value);
  }
  $('hs-search').addEventListener('input',filters);
  for (const id of ['hs-state','hs-agent','hs-days']) $(id).addEventListener('change',filters);
  $('hs-order').addEventListener('click', () => {
    order = order === 'desc' ? 'asc' : 'desc';
    $('hs-order').textContent = '按时间排序 ' + (order === 'desc' ? '↓' : '↑');
    $('hs-heading').textContent = order === 'desc' ? '最近更新' : '最早更新';
    filters();
  });
  $('hs-overview').addEventListener('click',overview);
  $('hs-refresh').addEventListener('click', () => { signature = key = null; refresh(); });
  $('hs-prev').addEventListener('click',()=>{ home.scrollTop = 0; page(-1); });
  $('hs-next').addEventListener('click',()=>{ home.scrollTop = 0; page(1); });
  return {active, params, render, leave, back};
}
