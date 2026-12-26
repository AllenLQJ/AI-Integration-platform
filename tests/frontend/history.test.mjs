import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {timeRange, chainStatus, keySteps, milestones, reviewOfLatest} from '../../src/agent_hub/dashboard_static/history.mjs';

const edit = {id:'dev', state:'succeeded', mode:'edit_worktree', title:'目标'};
test('history preserves the workspace and gives live the overview button style without the seal', () => {
  const html = readFileSync(new URL('../../src/agent_hub/dashboard_static/index.html',import.meta.url),'utf8');
  assert.match(html,/id="hs-overview"/);
  assert.match(html,/id="hs-back"/);
  assert.match(html,/class="plain-btn overview-btn" href="\/dashboard\/live.html">实时/);
  assert.doesNotMatch(html,/logo-mark|seal-stroke/);
});
const review = {id:'review', relation:'review', state:'succeeded'};
const data = {
  chain:{latest_task_id:'dev'}, nodes:[edit, review], warnings:[],
  edges:[{kind:'review',source:'dev',target:'review'}],
  messages:[{task_id:'review', source:'task.prompt', text:'PASS'},
    {task_id:'review',source:'task.result',text:'**FAIL**\n测试遗漏'}],
};

test('history keeps review, execution and verification separate', () => {
  assert.equal(chainStatus(edit)[0], '已完成');
  assert.equal(chainStatus({...edit,verification_state:'passed'})[0], '验收通过');
  assert.equal(chainStatus({...edit,verification_state:'rejected'})[0], '验收未通过');
  assert.equal(chainStatus({...edit,active_count:1})[0], '进行中');
  const steps = milestones(data);
  assert.equal(steps[1].text, '审核未通过 · 测试遗漏');
  assert.equal(reviewOfLatest(data,steps).tone,'amber');
  for (const fields of [{edges:[]},{warnings:['nodes_truncated']},{chain:{latest_task_id:'newer'}}])
    assert.equal(reviewOfLatest({...data,...fields},steps),null);
  assert.equal(reviewOfLatest(data,milestones({...data,messages:data.messages.slice(0,1)})),null);
  assert.equal(reviewOfLatest(data,milestones({...data,nodes:[edit,{...review,state:'failed'}]})),null);
});

test('history respects the full-answer verdict including an inconclusive result', () => {
  for (const [text, verdict, status] of [
    ['PASS\nVERDICT: FAIL', 'FAIL', '审核未通过'],
    ['单测 FAIL\nVERDICT: PASS', 'PASS', '审核通过'],
    ['PASS\nVERDICT: PASS wrong-sha', null, '执行成功'],
  ]) {
    const step = milestones({...data, messages: [
      {task_id:'review', source:'task.result', text, review_verdict: verdict}
    ]})[1];
    assert.equal(step.status, status);
  }
  const oldMessages = text => [{task_id:'review', source:'task.result', text}];
  assert.equal(milestones({...data, messages:oldMessages('PASS\nFAIL')})[1].status, '执行成功');
  assert.equal(milestones({...data, messages:[...data.messages,
    {task_id:'review',source:'task.result.error',text:'PASS'}]})[1].status, '审核未通过');
});

test('history selects four real milestones in chronological order, keeping first and last', () => {
  const steps = milestones({...data,nodes:[edit,{...edit,id:'x'},review,
    {...edit,id:'y'},{...edit,id:'fix',relation:'rework'},{...review,id:'pass'}],
    messages:[...data.messages,{task_id:'pass',source:'task.result',text:'PASS'}]});
  assert.deepEqual(keySteps(steps).map(item=>item.task.id),['dev','review','fix','pass']);
  assert.equal(steps.at(-1).status,'审核通过');
  assert.equal(steps.at(-1).name,'复核');
  assert.equal(steps.length,6);
  assert.deepEqual(keySteps([]),[]);
});

test('timeline spans submission to last update and ignores invalid intervals', () => {
  assert.deepEqual(timeRange([{created:5,updated:10},{created:1,updated:4},{created:15,updated:0}]),
    {start:1,end:10,span:9});
  assert.equal(timeRange([{created:1,updated:1}]).span, 1);
  assert.equal(timeRange([{created:1}]), null);
});
