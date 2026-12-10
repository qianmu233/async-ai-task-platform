import http from 'k6/http';
import exec from 'k6/execution';
import { check } from 'k6';
import { Counter } from 'k6/metrics';

const accepted = new Counter('tasks_accepted');
const category = ['Summarize', 'Describe the product', 'Extract business fields', 'Classify the ticket'];
const fixture = 'The distribution team scheduled six insulated shipments after the supplier confirmed dispatch. ';
const source = __ENV.RUN_PREFIX;
if (!/^[a-z0-9-]{1,80}$/.test(source)) throw new Error('Set a literal RUN_PREFIX for this run');

export const options = {
  scenarios: {
    rising: {
      executor: 'ramping-arrival-rate', startRate: 10, timeUnit: '1s', preAllocatedVUs: 40, maxVUs: 150,
      stages: [{duration: '15s', target: 25}, {duration: '15s', target: 60}, {duration: '15s', target: 110},
        {duration: '15s', target: 150}, {duration: '10s', target: 20}],
      gracefulStop: '20s'
    }
  },
  thresholds: {checks: ['rate==1'], dropped_iterations: ['count==0']},
  summaryTrendStats: ['count', 'avg', 'med', 'p(95)', 'p(99)', 'max']
};

export default function () {
  const seq = exec.scenario.iterationInTest;
  const key = `${source}:${String(seq).padStart(8, '0')}`;
  const input = `${category[seq % category.length]}\nFixture ${key}\n${fixture.repeat(2 + seq % 22)}`;
  const response = http.post(`${__ENV.API_BASE}/api/tasks`, JSON.stringify({idempotencyKey: key, input}),
    {headers: {'Content-Type': 'application/json'}, tags: {name: 'POST /api/tasks'}, timeout: '20s'});
  const valid = check(response, {'accepted with task ID': res => res.status === 202 && Boolean(res.json('taskId'))});
  if (valid) accepted.add(1);
}

export function handleSummary(data) {
  return {'/out/k6-summary.json': JSON.stringify(data, null, 2), stdout: `${JSON.stringify(data.metrics)}\n`};
}
