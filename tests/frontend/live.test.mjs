import test from 'node:test';
import assert from 'node:assert/strict';
import {APIError} from '../../src/agent_hub/dashboard_static/api.mjs';
import {remainingWindow, duration, relationLabel, shortId, stepText, counts, isStalled, resetLabel, quotaLabel, resolutionLabel, runningCard, start, STALL_SECONDS} from '../../src/agent_hub/dashboard_static/live.mjs';

test('duration formats elapsed time compactly', () => {
  assert.equal(duration(0), '0:00');
  assert.equal(duration(65), '1:05');
  assert.equal(duration(3725), '1:02:05');
  assert.equal(duration(-1), '–');
  assert.equal(duration(undefined), '–');
});

test('labels and ids', () => {
  assert.equal(relationLabel('review'), '审核');
  assert.equal(relationLabel('unknown'), 'unknown');
  assert.equal(relationLabel(null), '');
  assert.equal(shortId('85a979f547c04f24'), '85a979f5');
  assert.equal(shortId(null), '');
});

test('step text shows tool, target and non-zero exit codes only', () => {
  assert.equal(stepText({tool: 'run_command', target: 'pytest -q', exit_code: 0}), 'run_command pytest -q');
  assert.equal(stepText({tool: 'run_command', target: 'pytest -q', exit_code: 1}), 'run_command pytest -q → exit 1');
  assert.equal(stepText({tool: 'web_search', target: 'web_search'}), 'web_search');
  assert.equal(stepText({kind: 'file_read', target: 'a.txt'}), 'file_read a.txt');
  assert.equal(stepText(null), '');
});

test('counts and stall detection', () => {
  assert.deepEqual(counts({running: [1, 2], queued: [], attention: [1]}), {running: 2, queued: 0, attention: 1});
  assert.deepEqual(counts({}), {running: 0, queued: 0, attention: 0});
  const now = 10_000;
  assert.equal(isStalled({last_event_at: now - STALL_SECONDS - 1}, now), true);
  assert.equal(isStalled({last_event_at: now - 10}, now), false);
  assert.equal(isStalled({created: now - STALL_SECONDS - 5}, now), true);
});

test('resolution labels distinguish controller notes from follow-up tasks', () => {
  assert.deepEqual(resolutionLabel({by: 'controller', note: '已裁决：合入'}), {text: '已处理', hint: '已裁决：合入'});
  assert.deepEqual(resolutionLabel({by: 'controller'}), {text: '已处理', hint: '总控已登记处理结论'});
  assert.deepEqual(resolutionLabel({by: 'followup', task_id: '3ba76d718e674dae'}), {text: '已跟进', hint: '后续任务 3ba76d71'});
  assert.equal(resolutionLabel({by: 'rereview', task_id: 'abc'}).text, '复审通过');
  assert.match(resolutionLabel({by: 'rereview', task_id: 'abc', inferred: true}).hint, /历史自动补判.*abc/);
  assert.equal(resolutionLabel(null), null);
  assert.equal(resolutionLabel({by: 'other'}), null);
});

test('running cards show a branch line only for tasks that have a branch', t => {
  livePage(t);
  const card = {agent: 'codex', mode: 'read_only', relation: 'review', title: '审核', elapsed: 5, timeout_seconds: 60, created: 100};
  assert.doesNotMatch(runningCard(card, new Map(), 101).textContent, /null|undefined|代码改动/);
  const edit = {...card, mode: 'edit_worktree', branch: {name: 'hub/x'}};
  assert.match(runningCard(edit, new Map(), 101).textContent, /代码改动hub\/x/);
  assert.doesNotMatch(runningCard(edit, new Map(), 101).textContent, /null|undefined|个文件/);
  const stats = {name: 'hub/' + 'a'.repeat(32), files: 3, insertions: 42, deletions: 0};
  assert.match(runningCard({...edit, branch: stats}, new Map(), 101).textContent, /hub\/a{8}3 个文件\+42−0/);
});

test('quota label shows usage, reset time, account and reading age by state', () => {
  const now = new Date('2026-12-22T00:10:00').getTime();
  const base = {used_percent: 33.4, resets_at: '2026-12-27T07:53:47', updated_at: '2026-12-22T00:08:00'};
  assert.deepEqual(quotaLabel({...base, state: 'normal', account: '账号 1'}, now),
    {text: '额度已用 33% · 12-27 07:53 重置 · 账号 1', level: 'normal'});
  assert.deepEqual(quotaLabel({...base, state: 'tight', used_percent: 93, updated_at: '2026-12-22T00:00:00'}, now),
    {text: '紧张 · 额度已用 93% · 12-27 07:53 重置 · 10 分钟前的读数', level: 'tight'});
  assert.equal(quotaLabel({...base, state: 'exhausted', used_percent: 100}, now).text, '已拦截 · 额度已用 100% · 12-27 07:53 重置');
  assert.deepEqual(quotaLabel({state: 'unknown', reason: 'timeout', used_percent: null}, now), {text: '额度未知', level: 'unknown'});
  assert.deepEqual(quotaLabel({state: 'unknown', reason: 'stale', used_percent: null}, now), {text: '额度更新中', level: 'unknown'});
  assert.equal(quotaLabel({state: 'normal'}, now).text, '额度未知');
  assert.equal(quotaLabel({state: 'normal', used_percent: 5}, now).text, '额度已用 5%');
  assert.equal(quotaLabel(undefined, now), null);
});

// Exercise the real live view with a controllable clock, using no network or Hub data.
function livePage(t) {
  class Element extends EventTarget {
    children = [];
    dataset = {};
    style = {};
    attrs = {};
    parentElement = {};
    get firstChild() { return this.children[0]; }
    get textContent() { return this.children.map(c => c instanceof Element ? c.textContent : c).join(''); }
    set textContent(text) { this.replaceChildren(text); }
    setAttribute(key, value) { this.attrs[key] = value; if (key === 'id') this.id = value; }
    append(...items) { this.children.push(...items.map(item => item instanceof Element ? item : String(item))); }
    replaceChildren(...items) { this.children = []; this.append(...items); }
    find(id) {
      if (this.id === id) return this;
      for (const item of this.children) {
        if (item instanceof Element) {
          const found = item.find(id);
          if (found) return found;
        }
      }
    }
    focus() { doc.activeElement = this; }
    click() { this.focus(); this.dispatchEvent(new Event('click')); }
    showModal() { this.open = true; get('lv-close').focus(); }
    close() { this.open = false; this.dispatchEvent(new Event('close')); }
  }
  const nodes = new Map(), timers = new Map(), calls = [];
  let now = 0;
  const get = id => {
    const row = nodes.get('lv-main')?.find(id);
    if (row) return row;
    if (!nodes.has(id)) nodes.set(id, Object.assign(new Element(), {id}));
    return nodes.get(id);
  };
  const doc = Object.assign(new EventTarget(), {
    visibilityState: 'visible', documentElement: new Element(), getElementById: get, createElement: () => new Element(),
    createElementNS: () => new Element(),
  });
  const win = Object.assign(new EventTarget(), {
    document: doc, location: {pathname: '/dashboard/live.html', search: '?controller=dev', hash: ''},
    history: {replaceState() {}}, performance: {now: () => now},
    setTimeout(fn, delay) { const id = {fn}; timers.set(id, delay); return id; },
    clearTimeout(id) { timers.delete(id); },
  });
  const saved = {Node: globalThis.Node, document: globalThis.document};
  t.after(() => Object.assign(globalThis, saved));
  Object.assign(globalThis, {Node: Element, document: doc});
  const api = {live: (filters, signal) => new Promise((resolve, reject) => {
    calls.push({filters, signal, resolve, reject});
  })};
  return {
    api, win, calls, get, begin: () => start({win, api}),
    delays: () => [...timers.values()],
    visibility(value) { doc.visibilityState = value; doc.dispatchEvent(new Event('visibilitychange')); },
    advance(ms) { now += ms; },
    tick() {
      assert.equal(timers.size, 1);
      const [[id, delay]] = timers;
      timers.delete(id);
      now += delay;
      id.fn();
    },
    async reply(extra = {}, call = calls.at(-1)) {
      call.resolve({running: [], queued: [], attention: [], recent: [], controllers: ['dev'],
        capacity: {agents: [], global: {used: 0, limit: 10, queued: 0}}, ...extra});
      await flush();
    },
  };
}
const flush = () => new Promise(resolve => setImmediate(resolve));

test('a wake during the initial session exchange waits for the ticket', async t => {
  const p = livePage(t);
  let finish;
  p.win.location.hash = '#ticket=fixture';
  p.api.session = () => new Promise(resolve => { finish = resolve; });
  const opened = p.begin();
  p.win.dispatchEvent(new Event('focus'));
  p.visibility('visible');
  assert.equal(p.calls.length, 0);
  finish();
  await flush();
  assert.equal(p.calls.length, 1);
  await p.reply();
  await opened;
  assert.deepEqual(p.delays(), [15000]);
});

test('live uses 3s for running or queued work, 15s for idle, and displays the actual interval', async t => {
  const p = livePage(t);
  const opened = p.begin();
  await flush();
  await p.reply();
  await opened;
  assert.deepEqual(p.delays(), [15000]);
  assert.match(p.get('lv-updated').textContent, /每 15 秒刷新/);
  for (const key of ['queued', 'running']) {
    p.tick();
    await p.reply({[key]: [{agent: 'test', title: 'work', state: key}]});
    assert.deepEqual(p.delays(), [3000]);
    assert.match(p.get('lv-updated').textContent, /每 3 秒刷新/);
  }
  p.tick();
  await p.reply({attention: [{agent: 'test', attention: 'review'}]});
  assert.deepEqual(p.delays(), [15000]);
});

test('hidden live page pauses, aborts an in-flight read and coalesces wake events', async t => {
  const p = livePage(t), doc = p.win.document;
  p.visibility('hidden');
  await p.begin();
  assert.equal(p.calls.length, 0);
  p.visibility('visible');
  const stale = p.calls[0];
  p.visibility('hidden');
  assert.ok(stale.signal.aborted);
  p.win.dispatchEvent(new Event('focus'));
  doc.dispatchEvent(new Event('pointerenter'));
  assert.equal(p.calls.length, 1);
  p.visibility('visible');
  p.win.dispatchEvent(new Event('focus'));
  doc.dispatchEvent(new Event('pointerenter'));
  assert.equal(p.calls.length, 2);
  await p.reply();
  await p.reply({running: [{}]}, stale);
  assert.deepEqual(p.delays(), [15000]);
  assert.match(p.get('lv-updated').textContent, /每 15 秒刷新/);
  doc.dispatchEvent(new Event('pointerenter'));
  assert.equal(p.calls.length, 2);
  p.advance(2000);
  doc.dispatchEvent(new Event('pointerenter'));
  assert.equal(p.calls.length, 3);
  await p.reply();
  p.advance(2000);
  p.win.dispatchEvent(new Event('focus'));
  assert.equal(p.calls.length, 4);
  await p.reply();
  p.visibility('hidden');
  assert.deepEqual(p.delays(), []);
});

test('live filters ignore stale responses and errors keep the retry and expiry rules', async t => {
  const p = livePage(t);
  const opened = p.begin();
  await flush();
  const previous = p.calls[0];
  for (const [key, value] of [['controller', 'other'], ['hours', '24']]) {
    const select = p.get('lv-' + key);
    select.value = value;
    select.dispatchEvent(new Event('change'));
  }
  assert.ok(previous.signal.aborted && p.calls[1].signal.aborted);
  assert.deepEqual(p.calls[2].filters, {controller: 'other', hours: '24'});
  previous.reject(new APIError('stale', 401));
  await opened;
  await p.reply({}, p.calls[1]);
  assert.deepEqual(p.delays(), []);
  p.calls[2].reject(new APIError('try later', 503));
  await flush();
  assert.deepEqual(p.delays(), [5000]);
  p.tick();
  p.calls.at(-1).reject(new APIError('expired', 403));
  await flush();
  assert.equal(p.win.document.documentElement.dataset.hubState, 'expired');
  p.visibility('hidden');
  p.visibility('visible');
  p.advance(3000);
  p.win.dispatchEvent(new Event('focus'));
  assert.equal(p.calls.length, 4);
  assert.deepEqual(p.delays(), []);
});

const work = (id, fields = {}) => ({
  id, agent: 'codex', state: 'running', title: '任务 ' + id, elapsed: 73, timeout_seconds: 900,
  created: Date.now() / 1000 - 73, ...fields,
});

async function openView(t, data) {
  const p = livePage(t);
  const opened = p.begin();
  await flush();
  await p.reply(data);
  await opened;
  return p;
}

test('running cards keep the chosen task, steps and explicit collapse across polls', async t => {
  const steps = Array.from({length: 6}, (_, i) => ({
    tool: '步骤' + (i + 1), status: i === 5 ? 'started' : 'completed', at: 1_700_000_000 + i,
  }));
  const a = work('a', {title: '## **窄栏**列表', steps, current: steps.at(-1)});
  const b = work('b', {steps, message: {text: '第二个任务的进展'}});
  const p = await openView(t, {running: [a, b]});
  const main = p.get('lv-main');
  assert.equal(p.get('run-a').attrs['aria-expanded'], 'false');
  p.get('run-a').click();
  assert.match(main.textContent, /窄栏列表Codex01:13 \/ 15:00当前步骤步骤6/);
  assert.doesNotMatch(main.textContent, /步骤4|第二个任务的进展/);
  assert.match(main.textContent, /步骤5.*最近 6 步/);
  p.get('run-b').click();
  p.get('steps-b').click();
  p.tick();
  await p.reply({running: [{...b, elapsed: 76}, a]});
  assert.equal(p.get('run-a').attrs['aria-expanded'], 'false');
  assert.equal(p.get('run-b').attrs['aria-expanded'], 'true');
  assert.match(main.textContent, /第二个任务的进展.*步骤1.*收起步骤/);
  p.get('steps-b').click();
  assert.doesNotMatch(main.textContent, /步骤1/);
  p.get('run-b').click();
  p.tick();
  await p.reply({running: [b, a]});
  assert.doesNotMatch(main.textContent, /步骤5|第二个任务的进展/);
  p.get('run-b').click();
  p.tick();
  await p.reply({running: [a]});
  assert.equal(p.get('run-a').attrs['aria-expanded'], 'false');
  p.tick();
  await p.reply({running: [work('c', {created: Date.now() / 1000 - 360})]});
  p.get('run-c').click();
  assert.match(main.textContent, /尚未上报过程事件.*无新事件/);
  assert.doesNotMatch(main.textContent, /null|undefined|最近步骤/);
});

test('idle totals use the full interval and update even with an unchanged recent page', async t => {
  const recent = Array.from({length: 20}, (_, i) => work(String(i), {state: 'succeeded'}));
  const p = await openView(t, {recent, finished_total: 21});
  assert.match(p.get('lv-main').textContent, /近 2 小时已结束 21 项/);
  assert.match(p.get('lv-counts').textContent, /已结束21/);
  p.tick();
  await p.reply({recent, finished_total: 22});
  assert.match(p.get('lv-main').textContent, /近 2 小时已结束 22 项/);
  p.tick();
  await p.reply({recent});
  assert.match(p.get('lv-main').textContent, /最近展示 20 项/);
});

test('recent rows show three initially, preserve show-all, and distinguish followups, failures and passes', async t => {
  const recent = ['a', 'b', 'c', 'd', 'e'].map(id => work(id, {state: 'succeeded'}));
  recent[0].verdict = 'PASS';
  recent[1].verdict = 'FAIL';
  recent[1].resolution = {by: 'followup', task_id: 'rework'};
  recent[3].state = 'failed';
  recent[4].merge_blocked = true;
  const attention = [{...recent[2], id: 'f', attention: '审核未通过', verdict: 'FAIL', answer_head: '用例未覆盖'}];
  const p = await openView(t, {recent, attention});
  const main = p.get('lv-main');
  p.win.innerHeight = 560;
  p.win.dispatchEvent(new Event('resize'));
  assert.match(main.textContent, /需处理1.*用例未覆盖未通过.*最近完成5另有 2 项/);
  assert.match(main.textContent, /任务 aCodex通过.*任务 bCodex已跟进.*任务 cCodex完成/);
  assert.doesNotMatch(main.textContent, /任务 d/);
  p.get('lv-all').click();
  p.tick();
  await p.reply({recent, attention, queued: [work('g', {state: 'queued', queue_reason: '等待同目录的任务释放', waiting: 18})]});
  assert.match(main.textContent, /等待工作区00:18.*收起.*任务 dCodex执行失败.*任务 eCodex合并受阻/);
  p.get('lv-all').click();
  assert.doesNotMatch(main.textContent, /任务 e/);
  const select = p.get('lv-controller');
  select.value = '';
  select.dispatchEvent(new Event('change'));
  assert.equal(main.textContent, '');
  await p.reply();
  assert.match(main.textContent, /近 2 小时内没有任务/);
});

test('task details are on demand, track completion, and ignore a late reply from another task', async t => {
  const run = work('a'), queue = work('b', {state: 'queued', queue_reason: '等待调度', waiting: 36});
  const p = await openView(t, {running: [run], queued: [queue]});
  const requests = [];
  p.api.detail = (id, signal) => new Promise((resolve, reject) => requests.push({id, signal, resolve, reject}));
  const extra = p.get('lv-detail-extra'), dialog = p.get('lv-detail');
  assert.equal(requests.length, 0);
  p.get('queued-b').click();
  assert.ok(dialog.open);
  assert.match(p.get('lv-detail-card').textContent, /排队原因等待调度/);
  p.get('lv-close').click();
  assert.ok(requests[0].signal.aborted);
  p.get('run-a').click();
  p.get('detail-a').click();
  assert.equal(p.get('lv-task-id').textContent, 'a');
  requests[1].resolve({task: {id: 'a', workspace_label: 'dev'}, messages: [{source: 'task.prompt', text: '原始指令'}]});
  await flush();
  requests[0].resolve({task: {id: 'b'}, messages: [{source: 'task.prompt', text: '过期指令'}]});
  await flush();
  assert.match(extra.textContent, /任务指令原始指令/);
  assert.doesNotMatch(extra.textContent, /过期/);
  p.tick();
  await p.reply({running: [{...run, elapsed: 76, message: {text: '测试进行中'}}]});
  assert.match(p.get('lv-detail-card').textContent, /测试进行中/);
  assert.equal(requests.length, 2);
  p.tick();
  await p.reply({recent: [{...run, state: 'succeeded', duration: 77, verdict: 'PASS'}]});
  assert.match(p.get('lv-detail-card').textContent, /执行成功.*审核结果PASS/);
  assert.equal(requests.length, 3);
  requests[2].resolve({task: {id: 'a'}, messages: [{source: 'task.result', text: '最终结果'}]});
  await flush();
  assert.match(extra.textContent, /执行结果最终结果/);
  dialog.close();
  assert.equal(extra.textContent, '');
  p.get('done-a').click();
  requests[3].reject(new APIError('任务记录不可用', 404));
  await flush();
  assert.match(extra.textContent, /任务记录不可用/);
  assert.deepEqual(p.delays(), [15000]);
});

test('capacity groups models by provider and renders shared windows only once', async t => {
  const quota = {pool: 'antigravity_gemini', state: 'tight', used_percent: 93, windows: [
    {window_minutes: 300, used_percent: 2, state: 'normal'},
    {window_minutes: 10080, used_percent: 93, state: 'tight'},
  ]};
  const base = {provider: 'antigravity', modes: [], used: 1, limit: 5, quota};
  const p = await openView(t, {capacity: {global: {used: 3, limit: 10, queued: 0}, agents: [
    {...base, name: 'antigravity', model: 'neon'},
    {...base, name: 'antigravity_hydrogen', model: 'hydrogen'},
    {...base, name: 'antigravity_claude', quota: {pool: 'antigravity_claude_gpt', state: 'unknown'}},
  ]}});
  const summary = p.get('lv-providers').textContent;
  assert.equal(summary.split('98%').length, 2);
  assert.equal(summary.split('7%').length, 2);
  const panel = p.get('lv-capacity');
  assert.equal(panel.children.length, 2);
  const [heading, group] = panel.children;
  assert.equal(heading.textContent, '执行器模型调用名并发槽位额度已用距重置');
  assert.match(group.textContent, /neonantigravity1\/5hydrogenantigravity_hydrogen1\/5/);
  assert.match(group.textContent, /Claude\/GPT · 额度未知/);
  const meters = group.children.find(row => row.className === 'lv-pools').children.slice(0, 2);
  assert.deepEqual(meters.map(row => row.children[1].firstChild.style.width), ['2%', '93%']);
  assert.match(meters[1].textContent, /Gemini 周紧张93%/);
});

test('zero usage with no reset stays distinct from an unavailable reading', async t => {
  const quota = {pool: 'antigravity_claude_gpt', state: 'unknown',
    windows: [{state: 'normal', window_minutes: 300, used_percent: 0, resets_at: null}]};
  const p = await openView(t, {capacity: {global: {used: 0, limit: 10, queued: 0}, agents: [
    {name: 'antigravity_claude', provider: 'antigravity', modes: [], used: 0, limit: 2, quota},
  ]}});
  const row = p.get('lv-capacity').children[1].children[2].firstChild;
  assert.equal(row.textContent, 'Claude/GPT 5h0%—');
  assert.equal(row.children.at(-1).attrs.title, '暂无重置时间');
});

test('quota countdown handles minutes, days, missing and expired resets', () => {
  const now = Date.UTC(2026, 11, 24);
  assert.equal(resetLabel(now + 273 * 60000, now), '4 小时 33 分钟后重置');
  assert.equal(resetLabel(now + 136 * 3600000, now), '5 天 16 小时后重置');
  assert.equal(resetLabel(now, now), '等待更新');
  assert.equal(resetLabel(null, now), '—');
});

test('refresh coalesces pending reads, and capacity uses the global pool, not filtered counts', async t => {
  const pool = {global: {used: 2, limit: 10, queued: 3}, agents: [
    {name: 'codex', used: 1, limit: 4, queued: 2, modes: ['read_only'], os_sandbox: true},
  ]};
  const p = await openView(t, {capacity: pool});
  assert.equal(p.get('lv-counts').textContent, '运行中0排队0最近完成0需处理0');
  const capacity = p.get('lv-dial'), slots = capacity.firstChild;
  assert.equal(capacity.title, '全局槽位 2/10 · 排队 3');
  assert.equal(slots.children.length, 10);
  assert.equal(slots.children.filter(s => s.className === 'used').length, 2);
  assert.doesNotMatch(p.get('lv-capacity').textContent, /全局并行/);
  assert.match(p.get('lv-capacity').textContent, /只读 · 沙箱开/);
  const refresh = p.get('lv-refresh');
  refresh.click();
  refresh.click();
  assert.equal(p.calls.length, 2);
  assert.equal(refresh.attrs['aria-busy'], 'true');
  await p.reply({capacity: pool});
  assert.equal(refresh.attrs['aria-busy'], 'false');
  assert.deepEqual(p.delays(), [15000]);
  assert.equal(p.win.document.documentElement.dataset.hubAgents, '1');
  assert.equal(p.win.document.documentElement.dataset.hubController, 'dev');
});

test('live polling preserves untouched groups and clears the previous filter immediately', async t => {
  const running = [work('a')], recent = [work('b', {state: 'succeeded'})];
  const p = await openView(t, {running, recent});
  const main = p.get('lv-main'), previous = main.children[1];
  p.tick();
  await p.reply({running: [{...running[0], elapsed: 76}], recent});
  assert.equal(main.children[1], previous);
  assert.match(main.textContent, /01:16/);
  const select = p.get('lv-hours');
  select.value = '6';
  select.dispatchEvent(new Event('change'));
  assert.equal(main.textContent, '');
  assert.equal(main.inert, true);
  await p.reply({recent});
  assert.equal(main.inert, false);
  assert.notEqual(main.firstChild, previous);
  assert.match(main.textContent, /任务 b/);
});

test('reduced motion closes immediately and keeps capacity controls usable', async t => {
  const p = await openView(t, {recent: [work('x', {state: 'succeeded'})]});
  p.win.matchMedia = () => ({matches: true});
  const panel = p.get('lv-capacity'), dialog = p.get('lv-detail');
  panel.hidden = true;
  dialog.animate = panel.animate = () => assert.fail('unexpected animation');
  p.get('lv-capacity-btn').click();
  assert.equal(panel.hidden, false);
  p.get('lv-capacity-btn').click();
  assert.equal(panel.hidden, true);
  p.api.detail = async () => ({});
  p.get('done-x').click();
  assert.equal(dialog.open, true);
  dialog.dispatchEvent(new Event('cancel'));
  assert.equal(dialog.open, false);
});

test('history return restores this tab’s controller while new launches override it', async t => {
  const store = new Map();
  const sessionStorage = {getItem: k => store.get(k), setItem: (k, v) => store.set(k, v)};
  for (const [search, hash, expected] of [
    ['?controller=mbp-03', '', 'mbp-03'], ['', '', 'mbp-03'],
    ['?controller=mbp-05', '', 'mbp-05'], ['', '#ticket=fixture', ''], ['', '', ''],
  ]) {
    const p = livePage(t);
    Object.assign(p.win.location, {search, hash});
    p.win.sessionStorage = sessionStorage;
    p.api.session = async () => {};
    const opened = p.begin();
    await flush();
    assert.equal(p.calls[0].filters.controller, expected);
    await p.reply();
    await opened;
  }
});

test('capacity keeps a manual collapse across refresh and colors slots by provider', async t => {
  const agents = ['antigravity', 'codex', 'muse'].map(name => ({name, used: 1, limit: 2, modes: []}));
  const capacity = {global: {used: 3, limit: 10}, agents};
  const p = await openView(t, {capacity});
  const btn = p.get('lv-capacity-btn'), panel = p.get('lv-capacity');
  assert.deepEqual(p.get('lv-dial').firstChild.children.slice(0, 3).map(el => el.attrs['data-provider']),
    ['antigravity', 'codex', 'muse']);
  assert.equal(panel.children.length, 4);
  btn.click();
  assert.equal(panel.hidden, true);
  assert.equal(btn.attrs['aria-expanded'], 'false');
  p.tick();
  await p.reply({capacity: {...capacity, global: {used: 4, limit: 10}}});
  assert.equal(panel.hidden, true);
  assert.equal(p.get('lv-dial').title, '全局槽位 4/10 · 排队 0');
  btn.click();
  assert.equal(panel.hidden, false);
  assert.equal(btn.attrs['aria-expanded'], 'true');
});

test('remaining quota separates weekly and five-hour windows from missing or stale readings', () => {
  const quota = {windows:[{window_minutes:300,used_percent:0},{window_minutes:10080,used_percent:72}]};
  assert.equal(remainingWindow(quota, 300).left, 100);
  assert.equal(remainingWindow(quota, 10080).left, 28);
  assert.equal(remainingWindow({...quota,reason:'stale'}, 300), null);
  assert.equal(remainingWindow(null, 300), null);
});
