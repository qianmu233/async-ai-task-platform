import { Bar, BarChart, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import comparison from '../../benchmarks/middleware/results/20261206-round2-summary.csv?raw'
import manifest from '../../benchmarks/middleware/results/20261206-round2-manifest.json'
import faults from '../../docs/round2-faults.md?raw'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'

const [header, ...rows] = comparison.trim().split(/\r?\n/).map(row => row.split(','))
const [baseline, tuned] = ['a-50k', 'c-50k'].map(label =>
  Object.fromEntries(header.map((key, index) => [key, rows.find(row => row[1] === label)[index]])))
const decimal = value => Number(value).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const drainFiles = import.meta.glob('../../target/round2/evidence-*/runs/*-50k-*/drain.csv',
  { eager: true, query: '?raw', import: 'default' })
const faultCases = faults.split('\n').filter(line => line.startsWith('| ') && !line.startsWith('| ---'))
  .slice(1).map(line => line.split('|').slice(1, -1).map(cell => cell.trim().replaceAll('`', '')))

function observedDrain(run) {
  const content = Object.entries(drainFiles).find(([path]) => path.endsWith('/' + run + '/drain.csv'))?.[1]
  const samples = content?.trim().split(/\r?\n/).slice(1).map(row => row.split(',')) || []
  const start = Date.parse(samples[0]?.[0])
  return samples.map(([time, pending]) => ({ elapsed: (Date.parse(time) - start) / 1000, pending: Number(pending) }))
}

function DrainChart({ before, after }) {
  return <ResponsiveContainer width="100%" height={245} minWidth={0}>
    <LineChart margin={{ top: 10, right: 24, bottom: 20, left: 8 }}>
      <XAxis type="number" dataKey="elapsed" domain={[0, 'dataMax']} tickFormatter={value => value.toFixed(0)}
        label={{ value: '距首个采样点（秒）', position: 'insideBottom', offset: -10 }} />
      <YAxis allowDecimals={false} />
      <Tooltip labelFormatter={value => Number(value).toFixed(1) + ' 秒'} />
      <Legend verticalAlign="top" />
      <Line data={before} dataKey="pending" name="A · 待执行" stroke="#315da8" strokeWidth={2} dot={false} isAnimationActive={false} />
      <Line data={after} dataKey="pending" name="C · 待执行" stroke="#147e63" strokeWidth={2} dot={after.length < 4} isAnimationActive={false} />
    </LineChart>
  </ResponsiveContainer>
}

// Adapted from Shadcn Admin's dashboard Overview. Data comes from the archived A/C runs.
function Overview() {
  const data = [{ name: '逐条领取', total: Number(baseline.outboxPendingPeakSample) },
    { name: '窗口批处理', total: Number(tuned.outboxPendingPeakSample) }]
  return <ResponsiveContainer width="100%" height={245} minWidth={0}>
    <BarChart data={data} margin={{ top: 12, right: 16 }}>
      <XAxis dataKey="name" stroke="#64748b" fontSize={13} tickLine={false} axisLine={false} />
      <YAxis stroke="#64748b" fontSize={13} tickLine={false} axisLine={false} />
      <Tooltip formatter={value => [value, '待投递事件']} cursor={{ fill: '#f1f5f9' }} />
      <Bar dataKey="total" fill="currentColor" radius={[4, 4, 0, 0]} className="fill-primary" maxBarSize={100} isAnimationActive={false} />
    </BarChart>
  </ResponsiveContainer>
}

export function Performance() {
  const increase = (tuned.completedRps / baseline.completedRps - 1) * 100
  const before = observedDrain(baseline.run)
  const after = observedDrain(tuned.run)
  const metrics = [
    ['端到端 P95（ms）', decimal(baseline.taskP95Ms), decimal(tuned.taskP95Ms)],
    ['完成吞吐（任务／秒）', decimal(baseline.completedRps), decimal(tuned.completedRps)],
    ['Outbox 待投递采样峰值', baseline.outboxPendingPeakSample, tuned.outboxPendingPeakSample],
    ['HTTP 受理 P95（ms）', decimal(baseline.submitP95Ms), decimal(tuned.submitP95Ms)],
  ]
  return <div className="grid gap-4 xl:grid-cols-[1.35fr_1fr]">
    <Card className="shadow-xs"><CardHeader><CardTitle>50,000 条任务对照压测</CardTitle>
      <CardDescription>两版各 50,000 条 · 双 Worker · 约 65 次／秒提交 · HTTP Mock 模型延迟 20–50 ms</CardDescription>
    </CardHeader><CardContent>
      <Table><TableHeader><TableRow><TableHead>指标</TableHead><TableHead>A · 逐条领取</TableHead><TableHead>C · 窗口批处理</TableHead></TableRow></TableHeader>
        <TableBody>{metrics.map(([name, before, after]) => <TableRow key={name}>
          <TableCell>{name}</TableCell><TableCell className="tabular-nums">{before}</TableCell><TableCell className="tabular-nums">{after}</TableCell>
        </TableRow>)}</TableBody>
      </Table>
      <p className="mt-4 text-sm leading-relaxed">完成吞吐提升 {increase.toFixed(1)}%。端到端 P95 从 {(baseline.taskP95Ms / 1000).toFixed(2)} 秒降至 {decimal(tuned.taskP95Ms)} 毫秒。</p>
      <p className="mt-2 text-sm text-muted-foreground">历史 HTTP Mock 压测。任务尾部延迟包含排队、投递和执行时间。</p>
    </CardContent></Card>
    <Card className="shadow-xs"><CardHeader><CardTitle>Outbox 待投递峰值</CardTitle>
      <CardDescription>批量领取，逐条确认发布结果，批量写回状态</CardDescription></CardHeader>
      <CardContent><Overview /></CardContent>
    </Card>
    {before.length > 0 && after.length > 0 && <Card className="shadow-xs xl:col-span-2">
      <CardHeader><CardTitle>提交结束后待执行任务</CardTitle>
        <CardDescription>实际排空采样，分别从每次运行的首个采样点开始计时。</CardDescription></CardHeader>
      <CardContent><DrainChart before={before} after={after} /></CardContent>
    </Card>}
    <Card className="shadow-xs xl:col-span-2"><CardHeader><CardTitle>复现记录与故障演练</CardTitle></CardHeader>
      <CardContent className="space-y-2 text-sm leading-relaxed">
        <p>运行标识 <code>{baseline.run}</code> 与 <code>{tuned.run}</code>。证据清单包含 {Object.keys(manifest).length} 个顶层条目。</p>
        <Table><TableHeader><TableRow><TableHead>故障场景</TableHead><TableHead>历史实测结果</TableHead></TableRow></TableHeader>
          <TableBody>{faultCases.map(([scenario, outcome]) => <TableRow key={scenario}>
            <TableCell className="whitespace-normal">{scenario}</TableCell><TableCell className="whitespace-normal">{outcome}</TableCell>
          </TableRow>)}</TableBody>
        </Table>
        <p>仓库记录 <code>benchmarks/middleware/results/20261206-round2-summary.csv</code>、<code>20261206-round2-manifest.json</code> 与 <code>docs/project-review.md</code>。</p>
      </CardContent></Card>
  </div>
}
