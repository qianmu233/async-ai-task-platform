'use strict';

const byId = id => document.getElementById(id);
const states = {PENDING: '待运行', RUNNING: '运行中', SUCCESS: '成功', FAILED: '失败'};
const examples = {
  summary: '请概括这张工单的故障现象、已尝试操作和后续处理。\n客户已重置设备三次，切换到电池供电时仍会重启。',
  product: '根据要点编写一段简洁的商品描述。\n保温瓶：650 毫升，不锈钢材质，翻盖和可更换密封圈，重 290 克。',
  extract: '提取订单数量、交付地址、日期和预算上限。\n海岸供应商要求 10 月 19 日前将 400 箱货物送到 12 号门店。财务批准最高 4800 元。'
};
let mode;
let activeId;
let poll;
let nextCursor;
let historyVersion = 0;

async function request(path, payload) {
  const options = payload ? {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)} : {};
  const response = await fetch(path, {...options, signal: AbortSignal.timeout(8000)});
  const data = await response.json();
  return {response, data};
}

function newKey() {
  byId('idempotency-key').value = `demo-${crypto.randomUUID()}`;
}

function setPill(element, status) {
  element.dataset.state = status || '';
  element.textContent = states[status] || '—';
}

function formattedTime(timestamp) {
  return timestamp ? new Date(timestamp).toLocaleString('zh-CN', {hour12: false}) : '—';
}

function duration(start, end) {
  return start && end ? `${Math.max(0, Date.parse(end) - Date.parse(start))} ms` : '—';
}

async function operations() {
  const connection = byId('connection');
  try {
    const {response, data} = await request('/api/operations');
    if (!response.ok) throw new Error();
    mode = data.mode;
    connection.classList.remove('offline');
    connection.textContent = mode === 'rabbit' ? '中间件模式' : '本地线程池';
    byId('observed-time').textContent = `采样于 ${formattedTime(data.observedAt)}`;
    byId('running').textContent = data.tasks.running;
    byId('execution-capacity').textContent = data.rabbit ? `RabbitMQ 消费者 ${data.rabbit.consumers}`
      : data.localPool ? `活跃线程 ${data.localPool.active} / ${data.localPool.workers}` : 'RabbitMQ 暂不可查询';
    byId('waiting').textContent = data.rabbit?.ready ?? data.localPool?.waiting ?? '—';
    byId('waiting-detail').textContent = data.outbox
      ? `Outbox 待发 ${data.outbox.pending} · 重试 ${data.outbox.retry} · 隔离 ${data.outbox.isolated} · 停放 ${data.rabbit?.parked ?? '—'}`
      : `本地队列容量 ${data.localPool?.queueCapacity ?? '—'}`;
    const {succeededLastMinute, failedLastMinute} = data.tasks;
    const completed = succeededLastMinute + failedLastMinute;
    byId('completed').textContent = completed;
    byId('rate').textContent = `${(completed / 60).toFixed(2)} 任务/秒`;
    byId('success-rate').textContent = completed ? `${(succeededLastMinute * 100 / completed).toFixed(1)}%` : '—';
    byId('failure').textContent = `失败 ${failedLastMinute} · 成功 ${succeededLastMinute}`;
  } catch {
    connection.classList.add('offline');
    connection.textContent = '监控暂不可用';
  } finally {
    window.setTimeout(operations, 5000);
  }
}

async function showTask(id) {
  window.clearTimeout(poll);
  activeId = id;
  byId('lookup').value = id;
  try {
    const {response, data} = await request(`/api/tasks/${encodeURIComponent(id)}`);
    if (id !== activeId) return;
    if (!response.ok) {
      setPill(byId('task-state'));
      for (const field of ['task-created', 'task-queue', 'task-runtime']) byId(field).textContent = '—';
      byId('task-output').textContent = `${data.code || ''} ${data.message || '查询失败'}`;
      if (response.status === 503) poll = window.setTimeout(() => showTask(id), 2000);
      return;
    }
    setPill(byId('task-state'), data.status);
    byId('task-created').textContent = formattedTime(data.createdAt);
    byId('task-queue').textContent = duration(data.createdAt, data.startedAt);
    byId('task-runtime').textContent = duration(data.startedAt, data.completedAt);
    if (data.status === 'SUCCESS') {
      const result = await request(`/api/tasks/${id}/result`);
      if (id === activeId) byId('task-output').textContent = result.data.output ?? result.data.message ?? '结果暂不可用';
    } else if (data.status === 'FAILED') {
      byId('task-output').textContent = data.errorCode;
    } else {
      byId('task-output').textContent = '等待任务完成…';
      poll = window.setTimeout(() => showTask(id), 800);
    }
  } catch {
    if (id !== activeId) return;
    byId('task-output').textContent = '查询暂不可用，正在重试。';
    poll = window.setTimeout(() => showTask(id), 2000);
  }
}

async function history(cursor) {
  const version = ++historyVersion;
  const filters = new URLSearchParams({limit: '10'});
  if (byId('history-status').value) filters.set('status', byId('history-status').value);
  if (cursor) filters.set('cursor', cursor);
  byId('more-history').disabled = true;
  try {
    const {response, data} = await request(`/api/tasks?${filters}`);
    if (version !== historyVersion) return;
    if (!response.ok) throw new Error();
    const table = byId('task-history');
    table.replaceChildren();
    for (const task of data.items) {
      const row = table.insertRow();
      const id = document.createElement('button');
      id.textContent = task.taskId;
      id.addEventListener('click', () => showTask(task.taskId));
      row.insertCell().appendChild(id);
      const pill = document.createElement('span');
      pill.className = 'pill';
      setPill(pill, task.status);
      row.insertCell().appendChild(pill);
      row.insertCell().textContent = formattedTime(task.createdAt);
      row.insertCell().textContent = task.errorCode || '—';
    }
    nextCursor = data.nextCursor;
    byId('more-history').disabled = !nextCursor;
    byId('history-feedback').textContent = data.items.length ? '' : '暂无匹配任务';
  } catch {
    if (version === historyVersion) byId('history-feedback').textContent = '任务历史暂不可用';
  }
}

byId('new-key').addEventListener('click', newKey);
byId('example').addEventListener('change', event => {
  const value = event.target.value;
  if (value === 'failure') byId('prompt').value = mode === 'rabbit' ? '[lab-invalid]\n检查上游响应校验' : '[MOCK_FAIL]';
  else if (examples[value]) byId('prompt').value = examples[value];
});
byId('submit-form').addEventListener('submit', async event => {
  event.preventDefault();
  byId('submit-button').disabled = true;
  const feedback = byId('submit-feedback');
  try {
    const {response, data} = await request('/api/tasks', {idempotencyKey: byId('idempotency-key').value, input: byId('prompt').value});
    const descriptions = {202: '已受理', 200: '幂等复用原任务', 409: '幂等键已用于其他输入', 429: '触发入口限流'};
    feedback.textContent = descriptions[response.status] || data.code || `HTTP ${response.status}`;
    if (data.taskId) showTask(data.taskId);
    history();
  } catch {
    feedback.textContent = '提交结果未知，可用原幂等键重试。';
  } finally {
    byId('submit-button').disabled = false;
  }
});
byId('lookup-form').addEventListener('submit', event => { event.preventDefault(); showTask(byId('lookup').value.trim()); });
byId('refresh-history').addEventListener('click', () => history());
byId('history-status').addEventListener('change', () => history());
byId('more-history').addEventListener('click', () => history(nextCursor));
newKey();
operations();
history();
