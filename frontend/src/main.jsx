import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { Activity, BarChart3, Boxes, ClipboardList, Gauge, Layers3, Plus, RefreshCw } from 'lucide-react'
import { Header } from '@/components/layout/header'
import { Main } from '@/components/layout/main'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { Sidebar, SidebarContent, SidebarGroup, SidebarGroupLabel, SidebarHeader, SidebarInset,
  SidebarMenu, SidebarMenuButton, SidebarMenuItem, SidebarProvider } from '@/components/ui/sidebar'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { Performance } from './performance'
import './styles/index.css'

const routes = { overview: ['运行概况', Gauge], tasks: ['任务记录', ClipboardList],
  middleware: ['队列与投递', Layers3], performance: ['历史评测', BarChart3] }
const names = { PENDING: '待执行', RUNNING: '运行中', SUCCESS: '成功', FAILED: '失败' }
const clock = value => value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '—'
const count = value => value == null ? '不可用' : Number(value).toLocaleString('zh-CN')
const timeout = task => task.status === 'FAILED' && /TIMEOUT/.test(task.errorCode || '')
const taskPath = id => '/api/tasks/' + encodeURIComponent(id)

async function api(path, options) {
  const response = await fetch(path, { cache: 'no-store', signal: AbortSignal.timeout(8000), ...options })
  const value = await response.json()
  if (!response.ok && !value.taskId) throw new Error(value.message || `请求失败（${response.status}）`)
  return value
}

function useSnapshot(path, refresh, interval) {
  const [state, setState] = useState({ path, value: null, error: '' })
  useEffect(() => {
    if (!path) return
    const controller = new AbortController()
    let timer
    async function load() {
      try {
        const value = await api(path, { signal: AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]) })
        if (!controller.signal.aborted) setState({ path, value, error: '' })
      } catch (failure) {
        if (!controller.signal.aborted) setState({ path, value: null, error: failure.message })
      } finally {
        if (interval && !controller.signal.aborted) timer = setTimeout(load, interval)
      }
    }
    load()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [path, refresh, interval])
  return state.path === path ? state : { value: null, error: '' }
}

function Status({ task }) {
  const label = timeout(task) ? '超时' : names[task.status] || task.status
  const color = { SUCCESS: 'bg-emerald-50 text-emerald-800', RUNNING: 'bg-blue-50 text-blue-800',
    FAILED: 'bg-red-50 text-red-800' }[task.status]
  return <Badge variant="secondary" className={color}>{label}</Badge>
}

function Message({ error, children }) {
  return <p role={error ? 'alert' : 'status'} className={error ? 'text-sm text-red-700' : 'text-sm text-muted-foreground'}>{error || children}</p>
}

function Metric({ title, value, hint, icon: Icon }) {
  return <Card className="gap-3 py-4 shadow-xs">
    <CardHeader className="gap-1"><CardTitle className="flex items-center justify-between text-sm font-medium">
      {title}<Icon className="size-4 text-muted-foreground" /></CardTitle></CardHeader>
    <CardContent><strong className="text-2xl font-semibold tabular-nums">{count(value)}</strong>
      <p className="mt-1 text-sm text-muted-foreground">{hint}</p></CardContent>
  </Card>
}

function Middleware({ state, error }) {
  if (!state) return <Message error={error}>正在读取运行快照…</Message>
  const { rabbit, localPool, outbox } = state
  const rows = [
    ['RabbitMQ', [['Ready', rabbit?.ready], ['Unacked', rabbit?.unacked], ['消费者', rabbit?.consumers], ['停车队列', rabbit?.parked]]],
    ['Outbox', [['待投递', outbox?.pending], ['重试', outbox?.retry], ['投递中', outbox?.dispatching], ['已隔离', outbox?.isolated]]],
    ['本地线程池', [['活跃', localPool?.active], ['等待', localPool?.waiting], ['并发容量', localPool?.workers], ['队列容量', localPool?.queueCapacity]]],
  ]
  return <>
    <div className="grid gap-4 lg:grid-cols-3">{rows.map(([title, values]) => <Card key={title} className="gap-3 shadow-xs">
      <CardHeader><CardTitle>{title}</CardTitle></CardHeader>
      <CardContent><dl className="divide-y">{values.map(([key, value]) => <div className="flex justify-between py-2 text-sm" key={key}>
        <dt>{key}</dt><dd className="font-mono">{count(value)}</dd></div>)}</dl></CardContent>
    </Card>)}</div>
    <Card className="shadow-xs">
      <CardHeader><CardTitle>投递确认与消费确认</CardTitle><CardDescription>当前运行接口未提供逐条发布 Confirm、手动 ACK 和 Worker 心跳。</CardDescription></CardHeader>
      <CardContent className="space-y-2 text-sm leading-relaxed">
        <p>RabbitMQ 模式下，发布端收到对应 Confirm 后更新 Outbox。消费端在任务状态写回后手动确认消息。</p>
        <p>Worker 通过 CAS 领取任务，执行令牌约束结果更新，避免超时后的迟到结果覆盖终态。历史评测页展示已有故障演练证据。</p>
      </CardContent>
    </Card>
  </>
}

function TaskList({ open, refresh }) {
  const [status, setStatus] = useState('')
  const [cursor, setCursor] = useState('')
  const query = new URLSearchParams({ limit: '12' })
  if (status) query.set('status', status)
  if (cursor) query.set('cursor', cursor)
  const { value, error } = useSnapshot('/api/tasks?' + query, refresh, cursor ? 0 : 4000)
  return <Card className="gap-2 shadow-xs">
    <CardHeader className="flex flex-wrap items-center justify-between gap-3">
      <div><CardTitle>任务列表</CardTitle><CardDescription className="mt-1">按提交时间排序，选择任务查看结果和时间线。</CardDescription></div>
      <label className="flex items-center gap-2 text-sm">状态
        <select className="rounded-md border bg-background px-3 py-2" value={status}
          onChange={event => { setStatus(event.target.value); setCursor('') }}>
          <option value="">全部</option>{Object.entries(names).map(([key, label]) => <option value={key} key={key}>{label}</option>)}
        </select>
      </label>
    </CardHeader>
    <CardContent>{!value ? <Message error={error}>加载任务…</Message> : <>
      <Table><TableHeader><TableRow>{['任务 ID', '状态', '提交时间', '执行耗时', '错误码'].map(column => <TableHead key={column}>{column}</TableHead>)}</TableRow></TableHeader>
        <TableBody>{value.items.map(row => <TableRow key={row.taskId}>
          <TableCell><button className="font-mono text-sm text-blue-800 hover:underline" onClick={() => open(row.taskId)}>{row.taskId}</button></TableCell>
          <TableCell><Status task={row} /></TableCell><TableCell>{clock(row.createdAt)}</TableCell>
          <TableCell>{row.startedAt && row.completedAt ? `${Date.parse(row.completedAt) - Date.parse(row.startedAt)} ms` : '—'}</TableCell>
          <TableCell>{row.errorCode || '—'}</TableCell>
        </TableRow>)}</TableBody>
      </Table>
      {!value.items.length && <p className="py-8 text-center text-sm text-muted-foreground">此筛选条件下暂无任务</p>}
      {(cursor || value.nextCursor) && <div className="mt-3 flex justify-end gap-2">
        {cursor && <Button variant="outline" onClick={() => setCursor('')}>回到最新</Button>}
        {value.nextCursor && <Button variant="outline" onClick={() => setCursor(value.nextCursor)}>下一页</Button>}
      </div>}
    </>}</CardContent>
  </Card>
}

function TaskDetail({ id, submitted, refresh }) {
  const { value: task, error } = useSnapshot(id && taskPath(id), refresh, 1300)
  const finished = task?.status === 'SUCCESS' || task?.status === 'FAILED'
  const { value: result, error: resultError } = useSnapshot(finished && taskPath(id) + '/result', refresh, 0)
  if (!task) return <Message error={error}>正在读取任务…</Message>
  const events = [['受理任务', task.createdAt], ['Worker 开始执行', task.startedAt], [task.status === 'SUCCESS' ? '成功写回' : '任务结束', task.completedAt]]
  return <div className="space-y-5">
    {submitted != null && <Message>{submitted ? '已受理新任务' : '已命中幂等提交，复用已有任务 ID'}</Message>}
    <Status task={task} />
    <section><h3 className="mb-3 font-semibold">执行时间线</h3>
      <ol className="space-y-4 border-l pl-4">{events.filter(([, time]) => time).map(([label, time]) =>
        <li key={label}><p className="text-sm font-medium">{label}</p><time dateTime={time} className="text-sm text-muted-foreground">{clock(time)}</time></li>)}</ol>
      <p className="mt-3 text-xs text-muted-foreground">根据已持久化的任务时间戳显示，当前接口未记录逐任务 Confirm、ACK 或执行令牌。</p>
    </section>
    <section><h3 className="mb-3 font-semibold">任务结果</h3>
      {result ? <pre className="rounded-md border bg-muted p-3 text-sm whitespace-pre-wrap break-words">{result.output || result.errorCode || '无输出'}</pre>
        : <Message error={resultError}>{finished ? '正在读取结果…' : '等待任务进入终态'}</Message>}
    </section>
  </div>
}

function App() {
  const initial = location.hash.slice(1)
  const [route, setRoute] = useState(Object.hasOwn(routes, initial) ? initial : 'overview')
  const [refresh, setRefresh] = useState(0)
  const [panel, setPanel] = useState(null)
  const [prompt, setPrompt] = useState('')
  const [key, setKey] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [submitError, setSubmitError] = useState('')
  const { value: operations, error } = useSnapshot('/api/operations', refresh, 5000)
  function open(taskId) { setPanel({ type: 'detail', taskId }) }
  function newTask() {
    setSubmitError('')
    if (!key) setKey('demo-' + crypto.randomUUID())
    setPanel({ type: 'new' })
  }
  useEffect(() => {
    function sync() {
      const next = location.hash.slice(1)
      setRoute(Object.hasOwn(routes, next) ? next : 'overview')
    }
    window.addEventListener('hashchange', sync)
    return () => window.removeEventListener('hashchange', sync)
  }, [])
  async function submit(event) {
    event.preventDefault()
    setSubmitting(true)
    setSubmitError('')
    try {
      const result = await api('/api/tasks', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ idempotencyKey: key.trim(), input: prompt.trim() }) })
      setRefresh(value => value + 1)
      setPanel({ type: 'detail', taskId: result.taskId, submitted: result.created })
    } catch (failure) { setSubmitError(failure.message) }
    finally { setSubmitting(false) }
  }
  return <SidebarProvider>
    <Sidebar variant="inset" collapsible="icon">
      <SidebarHeader className="py-4"><div className="flex items-center gap-3 px-2">
        <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-primary text-primary-foreground"><Boxes size={17} /></span>
        <div className="min-w-0 group-data-[collapsible=icon]:hidden"><p className="font-semibold">异步任务平台</p><p className="text-xs text-muted-foreground">执行与监控</p></div>
      </div></SidebarHeader>
      <SidebarContent><SidebarGroup><SidebarGroupLabel>控制台</SidebarGroupLabel>
        <SidebarMenu>{Object.entries(routes).map(([id, [name, Icon]]) => <SidebarMenuItem key={id}>
          <SidebarMenuButton asChild isActive={route === id} tooltip={name}><a href={'#' + id}><Icon /><span>{name}</span></a></SidebarMenuButton>
        </SidebarMenuItem>)}</SidebarMenu>
      </SidebarGroup></SidebarContent>
    </Sidebar>
    <SidebarInset className="min-w-0">
      <Header fixed className="border-b bg-background"><span className="text-sm text-muted-foreground">控制台</span>
        <span aria-hidden>/</span><strong className="text-sm">{routes[route][0]}</strong>
        <Badge variant="outline" className="ml-auto">{operations?.mode === 'rabbit' ? 'RabbitMQ' : operations?.mode === 'local' ? '本地执行' : '服务待连接'}</Badge>
      </Header>
      <Main className="min-w-0 space-y-5 px-5 lg:px-8">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div><h1 className="text-3xl font-semibold tracking-tight">{routes[route][0]}</h1>
            <p className="mt-2 text-sm text-muted-foreground">{route === 'performance' ? '独立于当前运行的历史负载与故障记录' :
              operations?.observedAt ? '服务快照 · ' + clock(operations.observedAt) : '正在连接任务服务'}</p></div>
          <div className="flex gap-2">
            <Button variant="outline" onClick={() => setRefresh(value => value + 1)}><RefreshCw />刷新</Button>
            <Button onClick={newTask}><Plus />提交任务</Button>
          </div>
        </div>
        {route === 'overview' && <>
          {error && <Message error={error} />}
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
            <Metric title="运行中" value={operations?.tasks.running} hint="任务存储即时计数" icon={Activity} />
            <Metric title="成功" value={operations?.tasks.succeededLastMinute} hint="最近一分钟" icon={Gauge} />
            <Metric title="失败或超时" value={operations?.tasks.failedLastMinute} hint="最近一分钟" icon={ClipboardList} />
            <Metric title="Outbox 待投递" value={operations?.outbox?.pending} hint="MySQL Outbox" icon={Layers3} />
          </div>
          <TaskList open={open} refresh={refresh} />
        </>}
        {route === 'tasks' && <TaskList open={open} refresh={refresh} />}
        {route === 'middleware' && <Middleware state={operations} error={error} />}
        {route === 'performance' && <Performance />}
      </Main>
    </SidebarInset>
    <Sheet open={!!panel} onOpenChange={visible => { if (!visible && !submitting) setPanel(null) }}>
      <SheetContent className="w-full overflow-y-auto sm:max-w-lg">
        <SheetHeader><SheetTitle>{panel?.type === 'new' ? '提交异步任务' : '任务详情'}</SheetTitle>
          <SheetDescription>{panel?.type === 'new' ? '使用同一幂等键重新提交可核对去重结果。' : panel?.taskId}</SheetDescription>
        </SheetHeader>
        <div className="px-4 pb-6">
          {panel?.type === 'new' && <form className="space-y-4" onSubmit={submit}>
            <label className="block space-y-2 text-sm">任务输入<Textarea value={prompt} required rows={5} onChange={event => setPrompt(event.target.value)} /></label>
            <label className="block space-y-2 text-sm">幂等键<Input value={key} required maxLength={128} onChange={event => setKey(event.target.value)} /></label>
            <div className="flex gap-3"><Button disabled={submitting}>{submitting ? '提交中…' : '提交'}</Button>
              <Button type="button" variant="outline" onClick={() => setKey('demo-' + crypto.randomUUID())}>生成新键</Button></div>
            {submitError && <Message error={submitError} />}
          </form>}
          {panel?.type === 'detail' && <TaskDetail id={panel.taskId} submitted={panel.submitted} refresh={refresh} />}
        </div>
      </SheetContent>
    </Sheet>
  </SidebarProvider>
}

createRoot(document.getElementById('root')).render(<App />)
