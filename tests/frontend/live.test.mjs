import test from 'node:test';
import assert from 'node:assert/strict';
import {duration, relationLabel, shortId, stepText, counts, isStalled, STALL_SECONDS} from '../../src/agent_hub/dashboard_static/live.mjs';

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
