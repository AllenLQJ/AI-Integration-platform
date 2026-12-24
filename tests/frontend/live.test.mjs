import test from 'node:test';
import assert from 'node:assert/strict';
import {APIError} from '../../src/agent_hub/dashboard_static/api.mjs';
import {duration, relationLabel, shortId, stepText, counts, isStalled, quotaLabel, resolutionLabel, runningCard, start, STALL_SECONDS} from '../../src/agent_hub/dashboard_static/live.mjs';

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
  assert.equal(resolutionLabel(null), null);
  assert.equal(resolutionLabel({by: 'other'}), null);
});

test('running cards show a branch line only for tasks that have a branch', t => {
  // Like the DOM, append() turns anything that is not a node (null included) into text.
  class Node {
    constructor() { this.children = []; this.style = {}; }
    get firstChild() { return this.children[0]; }
    get textContent() { return this.children.map(c => c instanceof Node ? c.textContent : c).join(''); }
    setAttribute() {}
    append(...items) { this.children.push(...items.map(item => item instanceof Node ? item : String(item))); }
  }
  const saved = {Node: globalThis.Node, document: globalThis.document};
  t.after(() => Object.assign(globalThis, saved));
  Object.assign(globalThis, {Node, document: {createElement: () => new Node()}});
  const card = {agent: 'codex', mode: 'read_only', relation: 'review', title: '审核', elapsed: 5, timeout_seconds: 60, created: 100};
  assert.doesNotMatch(runningCard(card, new Map(), 101).textContent, /null|undefined/);
  assert.match(runningCard({...card, mode: 'edit_worktree', branch: {name: 'hub/x'}}, new Map(), 101).textContent, /⎇ hub\/x/);
});

test('quota label shows usage, reset time, account and reading age by state', () => {
  const now = new Date('2026-12-22T00:10:00').getTime();
  const base = {used_percent: 33.4, resets_at: '2026-12-27T07:53:47', updated_at: '2026-12-22T00:08:00'};
  assert.deepEqual(quotaLabel({...base, state: 'normal', account: '账号 1'}, now),
    {text: '额度已用 33% · 12-27 07:53 恢复 · 账号 1', level: 'normal'});
  assert.deepEqual(quotaLabel({...base, state: 'tight', used_percent: 93, updated_at: '2026-12-22T00:00:00'}, now),
    {text: '紧张 · 额度已用 93% · 12-27 07:53 恢复 · 10 分钟前的读数', level: 'tight'});
  assert.equal(quotaLabel({...base, state: 'exhausted', used_percent: 100}, now).text, '已拦截 · 额度已用 100% · 12-27 07:53 恢复');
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
    get firstChild() { return this.children[0]; }
    setAttribute() {}
    append(...items) { this.children.push(...items); }
    replaceChildren(...items) { this.children = items; }
  }
  const nodes = new Map(), timers = new Map(), calls = [];
  let now = 0;
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, new Element());
    return nodes.get(id);
  };
  const doc = Object.assign(new EventTarget(), {
    visibilityState: 'visible', documentElement: new Element(), getElementById: get, createElement: () => new Element(),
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
