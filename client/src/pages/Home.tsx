import { useWorkspaceProjects } from "@/lib/workspaceProjects";
import { PerformanceReportDialog } from "@/components/PerformanceReportDialog";
import { DeleteRecordButton } from "@/components/DeleteRecordButton";
import { BACKEND_URL } from "@/lib/backend";
/**
 * 设计提示：驾驶舱遥测仪。左侧为会话骨架，右侧为随启用模块数弹性重排的时间轨迹带；不使用虚构性能数据填充空态。
 */
import { Button } from "@/components/ui/button";
import { InteractionDiagnostic } from "@/components/InteractionDiagnostic";
import { Slider } from "@/components/ui/slider";
import { Switch } from "@/components/ui/switch";
import {
  Activity,
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  CircleStop,
  Cpu,
  Download,
  FileText,
  Gauge,
  HardDrive,
  History,
  Layers3,
  Loader2,
  Play,
  RefreshCw,
  SlidersHorizontal,
  TimerReset,
  Usb,
  Wifi,
  X,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { toast } from "sonner";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { ScrollArea } from "@/components/ui/scroll-area";

type MetricKey = "cpu" | "memory" | "fps";
type ProcessMetric = "cpu" | "pss" | "rss" | "rss_growth";
type QnxProcessMetric = "cpu" | "sysram";

type QnxPoint = {
  ts_ms: number;
  sample_kind?: "system" | "gpu";
  cpu_pct: number | null;
  memory: { total_kib: number; used_kib: number; free_kib: number } | null;
  gpu: Record<string, number>;
  gpu_status: string | null;
  error?: string;
};
type QnxData = { points: QnxPoint[]; processes: ProcessRow[] };
type QnxConnection = { transport: "adb_ssh" | "ssh" | null; config_error?: string; gpu_source?: string };

interface Device {
  serial: string;
  state: string;
  model?: string | null;
  product?: string | null;
  device?: string | null;
  android_version?: string | null;
}

interface Health {
  status: "ok" | "degraded";
  adb: string;
  device_count: number;
  active_sessions: number;
  detail?: string;
}

interface SessionPoint {
  ts_ms: number;
  cpu_total_pct: number | null;
  pss_kb: number | null;
  rss_kb: number | null;
  total_ram_kb: number | null;
  mem_total_kb: number | null;
  mem_available_kb: number | null;
  mem_used_kb: number | null;
  memory_used_pct: number | null;
  fps: number | null;
  app_render_fps: number | null;
  app_jank_pct: number | null;
  frame_source: string | null;
  frame_count: number | null;
  jank_count: number | null;
  jank_pct: number | null;
  avg_frame_time_ms: number | null;
  p95_frame_time_ms: number | null;
  p99_frame_time_ms: number | null;
  input_latency_ms: number | null;
}

interface FrameCapabilities {
  sdk_version: number | null;
  android_release: string | null;
  foreground_package: string | null;
  sources: { frametimeline: boolean; framestats: boolean; sf_latency: boolean };
  recommended_source: string;
  notes: string[];
}

const FRAME_SOURCE_LABELS: Record<string, string> = {
  frametimeline: "FrameTimeline",
  framestats: "framestats",
  sf_latency: "SF --latency",
  gfxinfo: "gfxinfo 计数器",
};

// 应用渲染 R 线低于该值时视为“无有效渲染（空闲）”：曲线以虚线呈现并保持
// 最后一次有效值，避免空闲期的低频读数与操作期连线形成剧烈起伏。
const RENDER_IDLE_FPS = 5;
const CHART_WINDOW_POINTS = 180;

function frameSourceLabel(source: string | null | undefined): string {
  return source ? FRAME_SOURCE_LABELS[source] || source : "—";
}

interface SummaryMetric {
  average: number | null;
  peak: number | null;
  valid_count: number;
  unit: string;
}

interface MonitorSession {
  session_id: string;
  project_id?: string;
  project_name?: string;
  state: "running" | "completed" | "stopped" | "interrupted" | "failed";
  serial: string;
  created_at_ms: number;
  started_at_ms: number;
  ended_at_ms?: number | null;
  duration_seconds: number;
  interval_ms: number;
  enabled_metrics: Record<MetricKey, boolean> & { qnx?: boolean };
  surface_layer?: string | null;
  dir_name?: string;
  summary: { sample_count?: number; metrics?: Record<string, SummaryMetric> };
}

interface ProcessRow {
  process_name: string;
  pid: number | null;
  average: number | null;
  peak: number | null;
  samples: number;
}

interface MonitorEvent {
  ts_ms: number;
  severity: string;
  code: string;
  message: string;
}

const API_BASE = (BACKEND_URL).replace(/\/$/, "");

const LOG_PATHS_STORAGE_KEY = "acpm.logPaths.v1";
const COLLAPSED_STORAGE_KEY = "acpm.collapsed.v1";

const DEFAULT_LOG_PATHS = { anr: "", crash: "", tombstone: "", exportRoot: "" };

function loadJsonStorage<T extends Record<string, unknown>>(key: string, fallback: T): T {
  try {
    const raw = localStorage.getItem(key);
    if (raw) {
      const parsed = JSON.parse(raw) as Partial<T>;
      return { ...fallback, ...parsed };
    }
  } catch {
    /* 忽略损坏的本地存储 */
  }
  return fallback;
}

function SectionHeader({
  title,
  icon,
  collapsed,
  onToggle,
  right,
}: {
  title: string;
  icon?: ReactNode;
  collapsed: boolean;
  onToggle: () => void;
  right?: ReactNode;
}) {
  return (
    <button type="button" onClick={onToggle} className="mb-2 flex w-full items-center justify-between text-left">
      <span className="flex items-center gap-1.5">
        {icon}
        <span className="text-xs font-medium text-slate-300">{title}</span>
      </span>
      <span className="flex items-center gap-1.5">
        {right}
        {collapsed ? <ChevronRight size={14} className="text-slate-500" /> : <ChevronDown size={14} className="text-slate-500" />}
      </span>
    </button>
  );
}

function notifyLogExport(events: MonitorEvent[]) {
  const logEvents = events.filter((event) => event.code.startsWith("log_export"));
  if (logEvents.length === 0) return;
  for (const event of logEvents) {
    const kind = event.code.replace("log_export_", "").toUpperCase();
    const title = `设备日志 · ${kind}`;
    if (event.severity === "warning" || event.severity === "error") {
      toast.warning(title, { description: event.message });
    } else {
      toast.success(title, { description: event.message });
    }
  }
}

// 独立倒计时组件：内部每秒 tick，只重渲染自身，
// 避免每秒 setState 触发整个 Home（图表/表格）重渲染。
function Countdown({ startedAtMs, durationSeconds, running }: { startedAtMs: number; durationSeconds: number; running: boolean }) {
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [running]);
  const remaining = running ? Math.max(0, Math.ceil((startedAtMs + durationSeconds * 1000 - nowMs) / 1000)) : null;
  if (remaining === null) return null;
  const text = `${Math.floor(remaining / 60)}:${String(remaining % 60).padStart(2, "0")}`;
  return (
    <div className="rounded-sm border border-cyan-300/25 bg-cyan-300/8 px-3 py-2">
      <p className="font-telemetry text-[9px] uppercase tracking-wider text-cyan-200">Countdown</p>
      <p className="font-telemetry mt-0.5 text-xs text-cyan-100">{text}</p>
    </div>
  );
}
const METRIC_META: Record<MetricKey, { label: string; unit: string; color: string; icon: typeof Cpu; apiKey: string }> = {
  cpu: { label: "CPU 整体占用", unit: "%", color: "var(--chart-cpu)", icon: Cpu, apiKey: "cpu_total_pct" },
  memory: { label: "系统内存占用率", unit: "%", color: "var(--chart-memory)", icon: HardDrive, apiKey: "memory_used_pct" },
  fps: { label: "帧链路：渲染 / 呈现", unit: "fps", color: "var(--chart-fps)", icon: Gauge, apiKey: "fps" },
};

async function requestApi<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    headers: { "Content-Type": "application/json", ...(options?.headers || {}) },
    ...options,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(body.detail || `请求失败：${response.status}`);
  }
  return response.json() as Promise<T>;
}

function formatTime(timestamp: number): string {
  return new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }).format(timestamp);
}

function formatDateTime(timestamp: number): string {
  return new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }).format(timestamp);
}

function stateLabel(state: string): string {
  return state === "completed" ? "完成" : state === "stopped" ? "停止" : state === "interrupted" ? "中断" : state === "failed" ? "失败" : state === "running" ? "运行中" : state;
}

function stateTone(state: string): string {
  if (state === "completed") return "text-emerald-200 border-emerald-300/25 bg-emerald-300/8";
  if (state === "stopped") return "text-sky-200 border-sky-300/25 bg-sky-300/8";
  if (state === "running") return "text-cyan-200 border-cyan-300/25 bg-cyan-300/8";
  return "text-amber-200 border-amber-300/25 bg-amber-300/8";
}

function formatValue(value: number | null | undefined, unit = "", fractionDigits = 1): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return `${value.toFixed(fractionDigits)}${unit}`;
}

function displayMetricValue(metric: MetricKey, value: number | null | undefined): string {
  return formatValue(value, METRIC_META[metric].unit);
}

function formatProcessValue(value: number | null | undefined, metric: ProcessMetric): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  if (metric === "cpu") return `${value.toFixed(1)}%`;
  return `${(value / 1024).toFixed(1)} MiB`;
}

function formatMemorySummary(item: SummaryMetric): string {
  return `${formatValue(item.average == null ? null : item.average / 1024, " MiB")} / ${formatValue(item.peak == null ? null : item.peak / 1024, " MiB")}`;
}

function metricSummary(session: MonitorSession | null, key: string): SummaryMetric | undefined {
  return session?.summary?.metrics?.[key];
}

function StatusPill({ health }: { health: Health | null }) {
  const connected = health?.status === "ok";
  return (
    <div className={`flex items-center gap-2 rounded-sm border px-2.5 py-1 text-[11px] font-medium ${connected ? "border-cyan-300/25 bg-cyan-300/8 text-cyan-200" : "border-amber-300/25 bg-amber-300/8 text-amber-200"}`}>
      <span className={`h-1.5 w-1.5 rounded-full ${connected ? "bg-cyan-300 telemetry-live" : "bg-amber-300"}`} />
      {connected ? "LOCAL ADB READY" : "LOCAL ADB CHECK"}
    </div>
  );
}

function MetricToggle({ metric, checked, onCheckedChange }: { metric: MetricKey; checked: boolean; onCheckedChange: (checked: boolean) => void }) {
  const meta = METRIC_META[metric];
  const Icon = meta.icon;
  return (
    <label className={`group flex cursor-pointer items-center justify-between rounded-md border px-3 py-2.5 transition-all duration-200 ${checked ? "border-cyan-300/30 bg-cyan-300/7" : "border-slate-600/60 bg-slate-950/15 hover:border-slate-500"}`}>
      <span className="flex items-center gap-2.5">
        <span className={`grid h-7 w-7 place-items-center rounded-sm ${checked ? "bg-cyan-300/14 text-cyan-200" : "bg-slate-800 text-slate-500"}`}><Icon size={15} /></span>
        <span>
          <span className="block text-xs font-medium text-slate-200">{meta.label}</span>
          <span className="font-telemetry text-[10px] text-slate-500">{metric === "memory" ? "MemAvailable · 同时保留 PSS" : meta.unit}</span>
        </span>
      </span>
      <Switch checked={checked} onCheckedChange={onCheckedChange} aria-label={`启用${meta.label}`} />
    </label>
  );
}

function MetricChart({ metric, points, qnx, height }: {
  metric: MetricKey; points: SessionPoint[]; qnx?: QnxPoint[]; height: number;
}) {
  const meta = METRIC_META[metric];
  const dataKey = meta.apiKey as keyof SessionPoint;
  const isFramePipeline = metric === "fps";
  const androidHasData = isFramePipeline
    ? points.some((point) => point.fps !== null || point.app_render_fps !== null || point.jank_pct !== null)
    : points.some((point) => point[dataKey] != null);
  const qnxSeries = qnx?.map(point => ({ ts_ms: point.ts_ms,
    qnxValue: metric === "cpu" ? point.cpu_pct : point.memory && point.memory.used_kib / point.memory.total_kib * 100,
  }));
  const qnxHasData = qnxSeries?.some(point => point.qnxValue != null);
  const hasData = androidHasData || qnxHasData;
  const firstTs = Math.min(points[0]?.ts_ms ?? Infinity, qnxSeries?.[0]?.ts_ms ?? Infinity);
  const lastTs = Math.max(points.at(-1)?.ts_ms ?? -Infinity, qnxSeries?.at(-1)?.ts_ms ?? -Infinity);
  // 应用渲染 R 线拆分为两条：活跃期实线（真实值）与空闲期虚线（保持最后一次活跃值）。
  let lastRenderFps: number | null = null;
  const renderFpsActive: (number | null)[] = [];
  const renderFpsHeld: (number | null)[] = [];
  for (const point of points) {
    const value = point.app_render_fps;
    if (value !== null && value >= RENDER_IDLE_FPS) {
      lastRenderFps = value;
      renderFpsActive.push(value);
      renderFpsHeld.push(null);
    } else {
      renderFpsActive.push(null);
      renderFpsHeld.push(lastRenderFps);
    }
  }
  const chartData = points.map((point, index) => ({
    ...point,
    viewValue: point[dataKey],
    renderFpsActive: isFramePipeline ? renderFpsActive[index] : undefined,
    renderFpsHeld: isFramePipeline ? renderFpsHeld[index] : undefined,
  }));
  const latest = points.at(-1);
  // System totals and availability always come from the same /proc snapshot.
  let latestText: string;
  if (isFramePipeline) {
    latestText = `R ${formatValue(latest?.app_render_fps, " fps")} · P ${formatValue(latest?.fps, " fps")} · J ${formatValue(latest?.jank_pct, "%")}`;
  } else if (metric === "memory") {
    if (latest?.memory_used_pct != null && latest.mem_used_kb != null && latest.mem_total_kb && latest.mem_available_kb != null) {
      latestText = `${latest.memory_used_pct.toFixed(1)}% · 已用 ${(latest.mem_used_kb / 1024).toFixed(0)} / 总计 ${(latest.mem_total_kb / 1024).toFixed(0)} MiB · 可用 ${(latest.mem_available_kb / 1024).toFixed(0)} MiB`;
    } else {
      latestText = "未记录有效的 MemAvailable";
    }
  } else {
    latestText = displayMetricValue(metric, latest?.[dataKey] as number | null);
  }
  return (
    <section className="telemetry-panel relative min-h-0 overflow-hidden rounded-md border border-slate-700/70 bg-slate-900/80" style={{ height }}>
      <div className="pointer-events-none absolute inset-x-0 top-0 h-px bg-gradient-to-r from-transparent via-cyan-200/50 to-transparent" />
      <div className="flex items-start justify-between px-4 pb-1 pt-3">
        <div className="flex items-center gap-2.5">
          <span className="h-2 w-2 rounded-full" style={{ backgroundColor: meta.color, boxShadow: `0 0 12px ${meta.color}` }} />
          <div>
            <h2 className="text-xs font-semibold tracking-[0.08em] text-slate-100">{meta.label}</h2>
            <p className="font-telemetry text-[10px] uppercase tracking-wider text-slate-500">{isFramePipeline ? `LIVE TRACE · SOURCE ${frameSourceLabel(latest?.frame_source)} · RENDER / PRESENT / JANK` : metric === "memory" ? (qnx ? "Android MemAvailable · QNX sysram 已用 / 总量" : "(MemTotal − MemAvailable) / MemTotal · %") : `LIVE TRACE · ${meta.unit}`}</p>
          </div>
        </div>
        <span className="font-telemetry text-right text-[11px] text-slate-300">
          {androidHasData ? (qnx ? `Android ${latestText}` : latestText) : !qnx && (metric === "memory" && points.length ? "未记录系统内存率" : "等待首个采样点")}
          {qnx && <span className="block text-violet-300">QNX {formatValue(qnxSeries?.at(-1)?.qnxValue, "%")}</span>}
        </span>
      </div>
      <div className="h-[calc(100%-58px)] px-1 pb-2">
        {hasData ? (
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={chartData} margin={{ top: 4, right: 20, left: -15, bottom: 0 }}>
              <CartesianGrid stroke="var(--chart-grid)" strokeDasharray="2 5" vertical={false} />
              <XAxis dataKey="ts_ms" type={qnx ? "number" : "category"} allowDuplicatedCategory={!qnx} domain={qnx ? [firstTs, Math.max(firstTs + 1, lastTs)] : undefined} tickFormatter={formatTime} minTickGap={46} tick={{ fill: "var(--chart-tick)", fontSize: 10, fontFamily: "IBM Plex Mono" }} axisLine={false} tickLine={false} />
              <YAxis yAxisId="fps" width={44} domain={metric === "memory" ? [0, 100] : undefined} tick={{ fill: "var(--chart-tick)", fontSize: 10, fontFamily: "IBM Plex Mono" }} axisLine={false} tickLine={false} />
              {isFramePipeline && <YAxis yAxisId="jank" orientation="right" width={36} domain={[0, 100]} tick={{ fill: "var(--chart-jank)", fontSize: 9, fontFamily: "IBM Plex Mono" }} axisLine={false} tickLine={false} tickFormatter={(value: number) => `${value}%`} />}
              <Tooltip cursor={{ stroke: "#64748b", strokeDasharray: "3 3" }} contentStyle={{ background: "var(--popover)", color: "var(--popover-foreground)", border: "1px solid var(--border)", borderRadius: 4, fontFamily: "IBM Plex Mono", fontSize: 11 }} labelFormatter={(label) => formatTime(Number(label))} formatter={(value: number, name: string) => {
                const unit = name === "逐帧 Jank" ? "%" : isFramePipeline ? " fps" : "%";
                return [formatValue(value, unit), name];
              }} />
              {isFramePipeline && <Line yAxisId="fps" type="monotone" dataKey="renderFpsActive" name="应用渲染" stroke="var(--chart-render)" strokeWidth={2} dot={false} activeDot={{ r: 3, fill: "var(--chart-render)", stroke: "var(--console-background)", strokeWidth: 2 }} isAnimationActive={false} connectNulls={false} />}
              {isFramePipeline && <Line yAxisId="fps" type="monotone" dataKey="renderFpsHeld" name="渲染（空闲保持）" stroke="var(--chart-render)" strokeWidth={1.5} strokeDasharray="5 4" dot={false} activeDot={false} isAnimationActive={false} connectNulls={false} opacity={0.65} />}
              {androidHasData && <Line yAxisId="fps" type="monotone" data={qnx ? chartData : undefined} dataKey={isFramePipeline ? "fps" : "viewValue"} name={isFramePipeline ? "内容呈现" : qnx ? "Android" : meta.label} stroke={isFramePipeline ? "var(--chart-fps)" : meta.color} strokeWidth={2} dot={false} activeDot={{ r: 3, fill: isFramePipeline ? "var(--chart-fps)" : meta.color, stroke: "var(--console-background)", strokeWidth: 2 }} isAnimationActive={false} connectNulls={metric !== "memory"} />}
              {qnxHasData && <Line yAxisId="fps" type="linear" data={qnxSeries} dataKey="qnxValue" name="QNX" stroke="#a78bfa" strokeWidth={2} strokeDasharray="5 3" dot={qnxSeries?.length === 1} connectNulls={false} isAnimationActive={false} />}
              {isFramePipeline && <Line yAxisId="jank" type="monotone" dataKey="jank_pct" name="逐帧 Jank" stroke="var(--chart-jank)" strokeWidth={1.5} strokeDasharray="4 3" dot={false} connectNulls isAnimationActive={false} />}
            </LineChart>
          </ResponsiveContainer>
        ) : <div className="scanline-accent grid h-full place-items-center border-t border-dashed border-slate-700/60"><div className="text-center"><Activity className="mx-auto mb-2 text-slate-600" size={18} /><p className="font-telemetry text-[11px] tracking-wider text-slate-500">{metric === "memory" && points.length ? "未采集有效 MemAvailable；PSS 可在汇总和进程排行查看" : "NO TELEMETRY YET"}</p></div></div>}
      </div>
    </section>
  );
}

function QnxGpuChart({ points, height }: { points: QnxPoint[]; height: number }) {
  const samples = points.filter(point => point.sample_kind === "gpu" || point.gpu_status);
  const keys = Array.from(new Set(samples.flatMap(point => Object.keys(point.gpu)))).sort();
  const latest = samples.at(-1);
  const status = latest?.gpu_status;
  return <section className="telemetry-panel overflow-hidden rounded-md border border-slate-700/70 bg-slate-900/80" style={{ height }}>
    <div className="flex items-center justify-between gap-2 px-4 py-3">
      <h2 className="text-xs font-semibold text-slate-100">QNX GPU 利用率</h2>
      <span className="text-[11px] text-slate-400">采样窗口均值 · 缺测断线</span>
    </div>
    {status && status !== "已采集" && <p className="px-4 text-xs text-slate-400">{status}</p>}
    {keys.length > 0 ? <div className="h-[calc(100%-59px)]">
      <ResponsiveContainer width="100%" height="100%">
        <LineChart data={samples.map(point => ({ ts_ms: point.ts_ms, ...point.gpu }))} margin={{ right: 20, left: -12 }}>
          <CartesianGrid stroke="var(--chart-grid)" strokeDasharray="2 5" vertical={false} />
          <XAxis dataKey="ts_ms" type="number" domain={["dataMin", "dataMax"]} tickFormatter={formatTime} minTickGap={46} tick={{ fontSize: 10 }} />
          <YAxis width={49} domain={[0, 100]} tickFormatter={(value: number) => `${value}%`} tick={{ fontSize: 10 }} />
          <Tooltip contentStyle={{ background: "var(--popover)", color: "var(--popover-foreground)", border: "1px solid var(--border)" }}
            labelFormatter={value => formatTime(Number(value))} formatter={(value: number, key: string) => [formatValue(value, "%"), key]} />
          <Legend />
          {keys.map((key, index) => <Line key={key} dataKey={key} stroke={["#22c55e", "#fbbf24", "#38bdf8"][index % 3]}
            dot={{ r: 3 }} connectNulls={false} isAnimationActive={false} />)}
        </LineChart>
      </ResponsiveContainer>
    </div> : <p className="px-4 py-6 text-xs text-slate-500">{!status && "等待首轮 GPU 采样"}</p>}
  </section>;
}
export default function Home() {
  const [health, setHealth] = useState<Health | null>(null);
  const [devices, setDevices] = useState<Device[]>([]);
  const [selectedSerial, setSelectedSerial] = useState("");
  const [durationMinutes, setDurationMinutes] = useState(60);
  const [intervalMs, setIntervalMs] = useState(2000);
  const [metrics, setMetrics] = useState<Record<MetricKey | "qnx", boolean>>({ cpu: true, memory: true, fps: true, qnx: false });
  const [surfaceLayer, setSurfaceLayer] = useState("");
  const [layers, setLayers] = useState<string[]>([]);
  const [frameCapability, setFrameCapability] = useState<FrameCapabilities | null>(null);
  const [logPaths, setLogPaths] = useState(() => loadJsonStorage(LOG_PATHS_STORAGE_KEY, DEFAULT_LOG_PATHS));
  const [deleteDeviceLogs, setDeleteDeviceLogs] = useState(false);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>(() => loadJsonStorage(COLLAPSED_STORAGE_KEY, {}));
  const prevSessionState = useRef<string | null>(null);
  const activeSessionIdRef = useRef<string | null>(null);
  const coreRequest = useRef(0);
  const committedCoreRequest = useRef(0);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const { projects, projectId, selectProject, projectError } = useWorkspaceProjects();
  const [qnxConnection, setQnxConnection] = useState<QnxConnection>();
  const [qnxData, setQnxData] = useState<QnxData>({ points: [], processes: [] });
  const [session, setSession] = useState<MonitorSession | null>(null);
  const [points, setPoints] = useState<SessionPoint[]>([]);
  const [timelineStart, setTimelineStart] = useState(0);
  const [processMetric, setProcessMetric] = useState<ProcessMetric>("cpu");
  const [processPlatform, setProcessPlatform] = useState<"android" | "qnx">("android");
  const [qnxProcessMetric, setQnxProcessMetric] = useState<QnxProcessMetric>("cpu");
  const [processes, setProcesses] = useState<ProcessRow[]>([]);
  const [events, setEvents] = useState<MonitorEvent[]>([]);
  const [loading, setLoading] = useState(false);
  const [apiError, setApiError] = useState("");
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historySessions, setHistorySessions] = useState<MonitorSession[]>([]);
  const [historyLoading, setHistoryLoading] = useState(false);

  const enabledMetrics = useMemo(() => (Object.keys(METRIC_META) as MetricKey[]).filter((metric) => metrics[metric]), [metrics]);
  const showQnx = session ? Boolean(session.enabled_metrics.qnx) : metrics.qnx;
  const chartMetrics = (Object.keys(METRIC_META) as MetricKey[]).filter(
    metric => (session?.enabled_metrics ?? metrics)[metric] || (showQnx && metric !== "fps"),
  );
  const chartCount = chartMetrics.length + Number(showQnx);
  const chartHeight = chartCount === 1 ? 400 : chartCount === 2 ? 278 : 210;
  const needsAdb = enabledMetrics.length > 0 || (metrics.qnx && qnxConnection?.transport === "adb_ssh");
  const selectedDevice = devices.find((device) => device.serial === selectedSerial);
  const running = session?.state === "running";
  useEffect(() => {
    if (session && session.state !== "running" && (session.project_id || "default") !== projectId) {
      activeSessionIdRef.current = null;
      setActiveSessionId(null);
      setSession(null);
      setPoints([]);
      setProcesses([]);
      setQnxData({ points: [], processes: [] });
      setEvents([]);
    }
  }, [projectId, session?.project_id, session?.state]);
  const qnxSystemPoints = qnxData.points.filter(point => point.sample_kind !== "gpu");
  const timelinePoints = points.length ? points : qnxSystemPoints;
  const maxTimelineStart = Math.max(0, timelinePoints.length - CHART_WINDOW_POINTS);
  const visiblePoints = useMemo(
    () => running ? points : points.slice(timelineStart, timelineStart + CHART_WINDOW_POINTS),
    [points, running, timelineStart],
  );
  const visibleTimeline = points.length ? visiblePoints
    : running ? qnxSystemPoints : qnxSystemPoints.slice(timelineStart, timelineStart + CHART_WINDOW_POINTS);
  const visibleQnx = qnxData.points.filter(point => {
    if (running) return !points.length || point.ts_ms >= points[0].ts_ms;
    if (!maxTimelineStart) return true;
    const start = timelineStart > 0 ? visibleTimeline[0]?.ts_ms ?? -Infinity : -Infinity;
    const end = timelineStart < maxTimelineStart ? visibleTimeline.at(-1)?.ts_ms ?? Infinity : Infinity;
    return point.ts_ms >= start && point.ts_ms <= end;
  });
  const visibleQnxSystem = visibleQnx.filter(point => point.sample_kind !== "gpu");
  const rankRows = processPlatform === "android" ? processes : qnxData.processes;
  const isGrowth = processPlatform === "android" && processMetric === "rss_growth";
  const rankFormat: ProcessMetric = processPlatform === "android" ? processMetric : qnxProcessMetric === "cpu" ? "cpu" : "rss";
  const activateSession = useCallback((nextSession: MonitorSession) => {
    committedCoreRequest.current = ++coreRequest.current;
    prevSessionState.current = nextSession.state;
    activeSessionIdRef.current = nextSession.session_id;
    setActiveSessionId(nextSession.session_id);
    setQnxData({ points: [], processes: [] });
    setSession(nextSession);
  }, []);

  useEffect(() => {
    let disposed = false;
    setQnxConnection(undefined);
    requestApi<QnxConnection>(`/api/qnx/projects/${encodeURIComponent(projectId)}`)
      .then(value => { if (!disposed) setQnxConnection(value); })
      .catch(() => { if (!disposed) setQnxConnection({ transport: null, config_error: "QNX 配置读取失败" }); });
    return () => { disposed = true; };
  }, [projectId]);

  useEffect(() => {
    if (!activeSessionId || !session?.enabled_metrics.qnx) return;
    let disposed = false;
    const refresh = async () => {
      try {
        const data = await requestApi<QnxData>(`/api/sessions/${activeSessionId}/qnx?metric=${qnxProcessMetric}&full=${!running}`);
        if (!disposed && activeSessionIdRef.current === activeSessionId) setQnxData(data);
      } catch {
        // Keep the current graph while retrying and let Android refresh independently.
      }
    };
    void refresh();
    const timer = running ? window.setInterval(refresh, 3000) : undefined;
    return () => { disposed = true; clearInterval(timer); };
  }, [activeSessionId, qnxProcessMetric, running, session?.enabled_metrics.qnx]);
  const refreshDevices = useCallback(async () => {
    try {
      const [healthPayload, devicePayload, activePayload] = await Promise.all([
        requestApi<Health>("/api/health"),
        requestApi<Device[]>("/api/devices"),
        requestApi<MonitorSession | null>("/api/sessions/active").catch(() => null),
      ]);
      setHealth(healthPayload);
      setDevices(devicePayload);
      setSelectedSerial((current) => current || devicePayload.find((device) => device.state === "device")?.serial || "");
      // 后端可能仍有正在运行的采样会话（例如前端刷新）：恢复接管，而不是显示“未开始”状态。
      if (activePayload) {
        activateSession(activePayload);
      }
      setApiError("");
    } catch (error) {
      const message = error instanceof Error ? error.message : "无法连接本地后端";
      setHealth({ status: "degraded", adb: "unavailable", device_count: 0, active_sessions: 0, detail: message });
      setApiError(message);
    }
  }, [activateSession]);

  // 快速轮询（1s）：会话状态 + 曲线核心；检测运行结束并弹日志导出 toast
  const refreshCore = useCallback(async (sessionId: string) => {
    const request = ++coreRequest.current;
    const isStale = () => activeSessionIdRef.current !== sessionId || request < committedCoreRequest.current;
    try {
      const sessionPayload = await requestApi<MonitorSession>(`/api/sessions/${sessionId}`);
      if (isStale()) return;
      const seriesQuery = sessionPayload.state === "running" ? `limit=${CHART_WINDOW_POINTS}` : "full=true";
      const seriesPayload = await requestApi<{ points: SessionPoint[] }>(`/api/sessions/${sessionId}/series?${seriesQuery}`);
      if (isStale()) return;
      const previousState = prevSessionState.current;
      if (previousState && previousState !== "running" && sessionPayload.state === "running") return;
      committedCoreRequest.current = request;
      setSession(sessionPayload);
      setPoints(seriesPayload.points);
      prevSessionState.current = sessionPayload.state;
      if (previousState === "running" && sessionPayload.state !== "running") {
        try {
          const eventPayload = await requestApi<{ events: MonitorEvent[] }>(`/api/sessions/${sessionId}/events`);
          if (activeSessionIdRef.current !== sessionId) return;
          notifyLogExport(eventPayload.events);
        } catch { /* toast 失败不影响状态 */ }
      }
    } catch (error) {
      if (isStale()) return;
      setApiError(error instanceof Error ? error.message : "刷新会话失败");
    }
  }, []);

  // 慢速轮询（3s）：进程排行 + 事件（非核心曲线，降低轮询开销）
  const refreshSlow = useCallback(async (sessionId: string) => {
    try {
      const [processPayload, eventPayload] = await Promise.all([
        requestApi<{ processes: ProcessRow[] }>(`/api/sessions/${sessionId}/processes?metric=${processMetric}&limit=10`),
        requestApi<{ events: MonitorEvent[] }>(`/api/sessions/${sessionId}/events`),
      ]);
      if (activeSessionIdRef.current !== sessionId) return;
      setProcesses(processPayload.processes);
      setEvents(eventPayload.events);
    } catch { /* 慢速轮询失败静默，下轮重试 */ }
  }, [processMetric]);

  useEffect(() => { void refreshDevices(); }, [refreshDevices]);

  useEffect(() => {
    try { localStorage.setItem(LOG_PATHS_STORAGE_KEY, JSON.stringify(logPaths)); } catch { /* ignore */ }
  }, [logPaths]);

  useEffect(() => {
    try { localStorage.setItem(COLLAPSED_STORAGE_KEY, JSON.stringify(collapsed)); } catch { /* ignore */ }
  }, [collapsed]);

  const toggleSection = useCallback((key: string) => {
    setCollapsed((current) => ({ ...current, [key]: !current[key] }));
  }, []);

  const loadHistory = useCallback(async () => {
    setHistoryLoading(true);
    try {
      const payload = await requestApi<{ sessions: MonitorSession[] }>(`/api/sessions?project_id=${encodeURIComponent(projectId)}`);
      setHistorySessions(payload.sessions);
    } catch (error) {
      toast.error("加载历史会话失败", { description: error instanceof Error ? error.message : "未知错误" });
    } finally {
      setHistoryLoading(false);
    }
  }, [projectId]);

  const viewHistorySession = (historySession: MonitorSession) => {
    setHistoryOpen(false);
    activateSession(historySession);
    setPoints([]);
    setProcesses([]);
    setEvents([]);
    toast.info("正在查看历史会话", { description: "历史数据仅保存在本机 data/ 目录；开始新采样会切换到新会话。" });
  };

  const importSessionFile = async (file: File) => {
    const form = new FormData();
    form.append("file", file);
    form.append("project_id", projectId);
    try {
      const response = await fetch(`${API_BASE}/api/sessions/import`, { method: "POST", body: form });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(body.detail || `导入失败：${response.status}`);
      toast.success("会话已导入", { description: `session ${String(body.session_id || "").slice(0, 8)} 已加入历史列表` });
      await loadHistory();
    } catch (error) {
      toast.error("导入失败", { description: error instanceof Error ? error.message : "未知错误" });
    }
  };

  useEffect(() => {
    if (!selectedSerial || !metrics.fps) {
      setLayers([]);
      return;
    }
    void requestApi<{ layers: string[] }>(`/api/surface-layers?serial=${encodeURIComponent(selectedSerial)}`)
      .then((payload) => setLayers(payload.layers.slice(0, 80)))
      .catch(() => setLayers([]));
  }, [selectedSerial, metrics.fps]);

  useEffect(() => {
    if (!selectedSerial || !metrics.fps) {
      setFrameCapability(null);
      return;
    }
    void requestApi<FrameCapabilities>(`/api/frame-capabilities?serial=${encodeURIComponent(selectedSerial)}`)
      .then(setFrameCapability)
      .catch(() => setFrameCapability(null));
  }, [selectedSerial, metrics.fps]);

  useEffect(() => {
    if (!activeSessionId) return;
    void refreshCore(activeSessionId);
    if (session && session.state !== "running") return;
    const timer = window.setInterval(() => { void refreshCore(activeSessionId); }, 1000);
    return () => window.clearInterval(timer);
  }, [activeSessionId, refreshCore, session?.state]);

  useEffect(() => {
    setTimelineStart(running ? 0 : maxTimelineStart);
  }, [activeSessionId, maxTimelineStart, running]);

  useEffect(() => {
    if (!activeSessionId) return;
    void refreshSlow(activeSessionId);
    if (session && session.state !== "running") return;
    const timer = window.setInterval(() => { void refreshSlow(activeSessionId); }, 3000);
    return () => window.clearInterval(timer);
  }, [activeSessionId, refreshSlow, session?.state]);

  const startSession = async () => {
    if (needsAdb && !selectedSerial) {
      toast.error("请先连接并授权一台 ADB 设备");
      return;
    }
    if (!enabledMetrics.length && !metrics.qnx) {
      toast.error("请至少启用一项测试");
      return;
    }
    setLoading(true);
    try {
      const started = await requestApi<MonitorSession>("/api/sessions", {
        method: "POST",
        body: JSON.stringify({
          serial: needsAdb ? selectedSerial : null,
          project_id: projectId,
          duration_seconds: durationMinutes * 60,
          interval_ms: intervalMs,
          metrics,
          surface_layer: metrics.fps && surfaceLayer ? surfaceLayer : null,
          anr_path: logPaths.anr.trim() || null,
          crash_path: logPaths.crash.trim() || null,
          tombstone_path: logPaths.tombstone.trim() || null,
          log_export_root: logPaths.exportRoot.trim() || null,
          delete_device_logs: deleteDeviceLogs,
        }),
      });
      activateSession(started);
      setPoints([]);
      setProcesses([]);
      setEvents([]);
      toast.success("采样会话已启动", { description: "数据将按设定节拍落盘，并最多运行 60 分钟。" });
    } catch (error) {
      toast.error("无法启动采样", { description: error instanceof Error ? error.message : "未知错误" });
    } finally {
      setLoading(false);
    }
  };

  const stopSession = async () => {
    if (!activeSessionId) return;
    setLoading(true);
    try {
      await requestApi(`/api/sessions/${activeSessionId}/stop`, { method: "POST" });
      await Promise.all([refreshCore(activeSessionId), refreshSlow(activeSessionId)]);
      toast.success("采样已停止", { description: "会话汇总已写入本地 SQLite；设备日志导出结果见会话事件区。" });
    } catch (error) {
      toast.error("停止采样失败", { description: error instanceof Error ? error.message : "未知错误" });
    } finally {
      setLoading(false);
    }
  };

  const downloadCsv = () => {
    if (!activeSessionId) return;
    window.open(`${API_BASE}/api/sessions/${activeSessionId}/export`, "_blank", "noopener,noreferrer");
  };

  return (
    <div className="min-h-screen bg-[var(--console-background)] text-slate-100">
      <header className="relative h-24 overflow-hidden border-b border-slate-700/70 bg-[var(--console-background)]">
        <img src="/manus-storage/telemetry-hero_91d70b81.jpg" alt="" className="absolute inset-0 h-full w-full object-cover object-center opacity-20 dark:opacity-45" />
        <div className="absolute inset-0 bg-gradient-to-r from-[var(--console-background)] via-[var(--console-background)]/92 to-[var(--console-background)]/45" />
        <div className="relative mx-auto flex h-full max-w-[1600px] items-center justify-between px-5 lg:px-8">
          <div className="flex items-center gap-3.5">
            <div className="grid h-11 w-11 place-items-center rounded-md border border-cyan-200/25 bg-cyan-200/8 p-2 shadow-[0_0_30px_rgba(57,214,211,0.14)]">
              <img src="/manus-storage/telemetry-logo_5446425a.png" alt="Telemetry Console" className="h-full w-full object-contain" />
            </div>
            <div>
              <p className="font-telemetry text-[10px] uppercase tracking-[0.22em] text-cyan-200/80">Android Vehicle Lab</p>
              <h1 className="text-lg font-semibold tracking-[0.08em] text-foreground sm:text-xl">车机性能遥测控制台</h1>
            </div>
          </div>
          <div className="flex items-center gap-3">
            <StatusPill health={health} />
            <span className="hidden font-telemetry text-[10px] uppercase tracking-wider text-slate-400 md:block">v0.1 · local only</span>
          </div>
        </div>
      </header>

      <main className="mx-auto grid max-w-[1600px] gap-5 p-4 lg:grid-cols-[314px_minmax(0,1fr)] lg:p-6">
        <aside className="telemetry-panel h-fit overflow-hidden rounded-md border border-slate-700/70 bg-slate-900/80 lg:sticky lg:top-5">
          <div className="border-b border-slate-700/70 px-4 py-3.5">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2"><SlidersHorizontal size={15} className="text-cyan-200" /><h2 className="text-sm font-semibold">配置信息</h2></div>
              <span className="font-telemetry text-[10px] text-slate-500">01 / CONFIG</span>
            </div>
          </div>
          <div className="space-y-5 p-4">
            <section>
              <label className="mb-2 block text-xs text-slate-400" htmlFor="performance-project">所属项目</label>
              <select id="performance-project" value={running ? (session?.project_id || "default") : projectId} onChange={event => selectProject(event.target.value)} disabled={running} className="h-10 w-full rounded-sm border border-slate-600/80 bg-slate-950/55 px-3 text-xs text-slate-200 disabled:opacity-60">
                {running && session?.project_id && !projects.some(project => project.id === session.project_id) && <option value={session.project_id}>{session.project_name || session.project_id}</option>}
                {projects.map(project => <option key={project.id} value={project.id}>{project.name}</option>)}
              </select>
              {projectError && <p className="mt-1 text-xs text-red-300">{projectError}</p>}
            </section>
            <section>
              <SectionHeader
                title="目标车机"
                collapsed={!!collapsed.device}
                onToggle={() => toggleSection("device")}
                right={<button type="button" onClick={(event) => { event.stopPropagation(); void refreshDevices(); }} className="text-slate-500 transition hover:text-cyan-200" aria-label="刷新 ADB 设备"><RefreshCw size={14} /></button>}
              />
              {!collapsed.device && <><div className="relative">
                <Usb size={14} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-slate-500" />
                <select value={selectedSerial} onChange={(event) => setSelectedSerial(event.target.value)} disabled={running} className="h-10 w-full appearance-none rounded-sm border border-slate-600/80 bg-slate-950/55 pl-9 pr-7 text-xs text-slate-200 outline-none transition focus:border-cyan-300/70 disabled:cursor-not-allowed disabled:opacity-60">
                  <option value="">选择已连接设备</option>
                  {devices.map((device) => <option key={device.serial} value={device.serial} disabled={device.state !== "device"}>{device.model || device.serial} · {device.state}</option>)}
                </select>
              </div>
              <p className="mt-2 font-telemetry text-[10px] text-slate-500">{selectedDevice ? `${selectedDevice.serial} · Android ${selectedDevice.android_version || "—"}` : "USB / TCP ADB · 需完成设备授权"}</p></>}
            </section>

            <section>
              <SectionHeader title="采样窗口" collapsed={!!collapsed.window} onToggle={() => toggleSection("window")} />
              {!collapsed.window && <><div className="grid grid-cols-4 gap-1.5">
                {[5, 15, 30, 60].map((minutes) => <button key={minutes} disabled={running} onClick={() => setDurationMinutes(minutes)} className={`rounded-sm border py-2 font-telemetry text-[11px] transition ${durationMinutes === minutes ? "border-cyan-300/45 bg-cyan-300/12 text-cyan-100" : "border-slate-700 bg-slate-950/30 text-slate-500 hover:border-slate-500"}`}>{minutes}m</button>)}
              </div>
              <div className="mt-2 flex items-center justify-between rounded-sm border border-slate-700/60 bg-slate-950/30 px-2.5 py-2"><span className="text-[11px] text-slate-400">采样间隔</span><select value={intervalMs} onChange={(event) => setIntervalMs(Number(event.target.value))} disabled={running} className="bg-transparent font-telemetry text-[11px] text-cyan-100 outline-none"><option value={500}>0.5s</option><option value={1000}>1.0s</option><option value={2000}>2.0s</option><option value={5000}>5.0s</option></select></div>
              {intervalMs < 2000 && <p className="mt-1 text-[10px] text-amber-300">高频采样会增加设备负载；长时测试建议使用 2 秒或更长间隔。</p>}</>}
            </section>

            <section>
              <SectionHeader
                title="采样模块"
                collapsed={!!collapsed.metrics}
                onToggle={() => toggleSection("metrics")}
                right={<span className="font-telemetry text-[10px] text-cyan-200">{enabledMetrics.length + Number(metrics.qnx)}/4 ON</span>}
              />
              {!collapsed.metrics && <div className="space-y-2">
                {(Object.keys(METRIC_META) as MetricKey[]).map((metric) => <MetricToggle key={metric} metric={metric} checked={metrics[metric]} onCheckedChange={(checked) => !running && setMetrics((current) => ({ ...current, [metric]: checked }))} />)}
                <label className="flex items-center justify-between gap-2 rounded-md border border-slate-600/60 px-3 py-2.5">
                  <span><span className="block text-xs font-medium text-slate-200">QNX 性能</span>
                    <span className="text-[10px] text-slate-500">{qnxConnection?.transport ? "CPU · sysram · GPU" : qnxConnection?.config_error || "当前项目未配置 QNX"}</span></span>
                  <Switch aria-label="启用 QNX 性能" checked={running ? Boolean(session?.enabled_metrics.qnx) : metrics.qnx}
                    disabled={running || (!qnxConnection?.transport && !metrics.qnx)} onCheckedChange={qnx => setMetrics(current => ({ ...current, qnx }))} />
                </label>
              </div>}
            </section>

            {metrics.fps && <section>
              <SectionHeader title="帧率数据源 · SurfaceFlinger layer" icon={<Layers3 size={14} className="text-amber-200" />} collapsed={!!collapsed.fps} onToggle={() => toggleSection("fps")} />
              {!collapsed.fps && <><select value={surfaceLayer} disabled={running || !selectedSerial} onChange={(event) => setSurfaceLayer(event.target.value)} className="h-9 w-full rounded-sm border border-slate-700 bg-slate-950/35 px-2 text-[11px] text-slate-300 outline-none focus:border-amber-300/60">
                <option value="">自动选择活跃 layer</option>
                {layers.map((layer) => <option key={layer} value={layer}>{layer}</option>)}
              </select>
              {frameCapability ? (
                <div className="mt-2 rounded-sm border border-slate-700 bg-slate-950/35 px-2.5 py-2">
                  <div className="flex items-center justify-between">
                    <p className="font-telemetry text-[10px] uppercase tracking-wider text-slate-500">Android {frameCapability.android_release || (frameCapability.sdk_version ?? "—")} · FRAME SOURCE</p>
                    <span className="font-telemetry text-[10px] text-cyan-200">→ {frameSourceLabel(frameCapability.recommended_source)}</span>
                  </div>
                  <p className="mt-1.5 text-[10px] leading-4 text-slate-400">
                    FrameTimeline {frameCapability.sources.frametimeline ? "✓" : "✗"} · framestats {frameCapability.sources.framestats ? "✓" : "✗"} · SF latency ✓
                  </p>
                  {frameCapability.notes.length > 0 && <p className="mt-1 text-[10px] leading-4 text-amber-100/70">{frameCapability.notes[0]}</p>}
                </div>
              ) : <p className="mt-1.5 text-[10px] leading-4 text-slate-500">选择设备后自动探测可用的逐帧数据源；采集时按版本自动降级。</p>}</>}
            </section>}

            <section>
              <SectionHeader title="设备日志导出" icon={<Download size={14} className="text-emerald-200" />} collapsed={!!collapsed.logs} onToggle={() => toggleSection("logs")} />
              {!collapsed.logs && <><div className="space-y-1.5">
                <button type="button" disabled={running} onClick={() => setLogPaths((current) => ({ ...current, anr: "/data/anr", crash: "/data/system/dropbox", tombstone: "/data/tombstones" }))} className="text-[11px] text-emerald-300 disabled:opacity-60">
                  填入常用车机路径
                </button>
                <input value={logPaths.anr} disabled={running} onChange={(event) => setLogPaths((current) => ({ ...current, anr: event.target.value }))} placeholder="ANR 路径，如 /data/anr" className="h-8 w-full rounded-sm border border-slate-700 bg-slate-950/35 px-2 text-[11px] text-slate-300 outline-none focus:border-emerald-300/60 disabled:cursor-not-allowed disabled:opacity-60" />
                <input aria-label="Crash 日志路径" value={logPaths.crash} disabled={running} onChange={(event) => setLogPaths((current) => ({ ...current, crash: event.target.value }))} placeholder="Crash 留空默认 /data/system/dropbox" className="h-8 w-full rounded-sm border border-slate-700 bg-slate-950/35 px-2 text-[11px] text-slate-300 outline-none focus:border-emerald-300/60 disabled:cursor-not-allowed disabled:opacity-60" />
                <input value={logPaths.tombstone} disabled={running} onChange={(event) => setLogPaths((current) => ({ ...current, tombstone: event.target.value }))} placeholder="Tombstone 路径，如 /data/tombstones" className="h-8 w-full rounded-sm border border-slate-700 bg-slate-950/35 px-2 text-[11px] text-slate-300 outline-none focus:border-emerald-300/60 disabled:cursor-not-allowed disabled:opacity-60" />
                <input value={logPaths.exportRoot} disabled={running} onChange={(event) => setLogPaths((current) => ({ ...current, exportRoot: event.target.value }))} placeholder="导出根目录（留空 = 项目根/DevicesLogs）" className="h-8 w-full rounded-sm border border-slate-700 bg-slate-950/35 px-2 text-[11px] text-slate-300 outline-none focus:border-emerald-300/60 disabled:cursor-not-allowed disabled:opacity-60" />
                <label className="flex items-center gap-2 text-xs text-slate-300">
                  <input type="checkbox" checked={deleteDeviceLogs} disabled={running || loading} onChange={(event) => setDeleteDeviceLogs(event.target.checked)} />
                  导出后删除车机源日志
                </label>
                <p className="text-[11px] text-slate-400">只删除已成功导出且核验通过的文件。</p>
              </div>
              </>}
            </section>

            <section>
              <SectionHeader title="交互诊断（Perfetto）" icon={<Activity size={14} className="text-violet-200" />} collapsed={!!collapsed.interaction} onToggle={() => toggleSection("interaction")} />
              {!collapsed.interaction && <InteractionDiagnostic serial={selectedSerial} />}
            </section>
            <div className="border-t border-slate-700/70 pt-4">
              {running ? (
                <Button onClick={() => void stopSession()} disabled={loading} className="h-10 w-full bg-red-400 text-red-950 hover:bg-red-300"><CircleStop size={15} /> {loading ? "正在停止…" : "停止并汇总"}</Button>
              ) : (
                <Button onClick={() => void startSession()} disabled={loading || !!projectError || (needsAdb && !selectedSerial) || (metrics.qnx && !qnxConnection?.transport) || (!enabledMetrics.length && !metrics.qnx)} className="h-10 w-full bg-cyan-300 text-slate-950 hover:bg-cyan-200"><Play size={15} fill="currentColor" /> {loading ? "正在建立会话…" : "开始连续采样"}</Button>
              )}
              <p className="mt-2 text-center font-telemetry text-[10px] text-slate-500">HARD LIMIT · 60 MINUTES</p>
            </div>
          </div>
        </aside>

        <div className="min-w-0 space-y-5">
          <section className="telemetry-panel relative overflow-hidden rounded-md border border-slate-700/70 bg-slate-900/80">
            <img src="/manus-storage/telemetry-texture_c54753f2.jpg" alt="" className="pointer-events-none absolute inset-0 h-full w-full object-cover opacity-[0.08]" />
            <div className="relative flex flex-col gap-4 p-4 xl:flex-row xl:items-center xl:justify-between">
              <div className="flex items-center gap-4">
                <div className={`grid h-12 w-12 place-items-center rounded-md border ${running ? "border-cyan-200/30 bg-cyan-200/10 text-cyan-200" : "border-slate-700 bg-slate-950/35 text-slate-500"}`}>
                  {running ? <Activity className="telemetry-live" size={22} /> : <TimerReset size={20} />}
                </div>
                <div>
                  <p className="font-telemetry text-[10px] uppercase tracking-[0.18em] text-slate-500">Session status</p>
                  <h2 className="mt-0.5 text-lg font-semibold text-slate-100">{running ? "正在连续采样" : session ? `会话已${session.state === "completed" ? "完成" : session.state === "stopped" ? "停止" : session.state}` : "等待建立会话"}</h2>
                  <p className="mt-1 text-xs text-slate-500">{running ? `${session?.project_name || "默认项目"} · 目标 ${session?.serial} · ${session?.summary?.sample_count || 0} 个有效采样周期` : "数据仅保存于本机 data/ 会话目录；运行中显示最近 180 点，结束后可浏览全周期。"}</p>
                </div>
              </div>
              <div className="flex flex-wrap gap-2 xl:justify-end">
                {session?.started_at_ms && <Countdown startedAtMs={session.started_at_ms} durationSeconds={session.duration_seconds} running={running} />}
                <div className="rounded-sm border border-slate-700 bg-slate-950/35 px-3 py-2"><p className="font-telemetry text-[9px] uppercase tracking-wider text-slate-500">Window</p><p className="font-telemetry mt-0.5 text-xs text-slate-200">{session ? `${Math.ceil(session.duration_seconds / 60)}m @ ${session.interval_ms / 1000}s` : `${durationMinutes}m @ ${intervalMs / 1000}s`}</p></div>
                <div className="rounded-sm border border-slate-700 bg-slate-950/35 px-3 py-2"><p className="font-telemetry text-[9px] uppercase tracking-wider text-slate-500">Storage</p><p className="font-telemetry mt-0.5 text-xs text-slate-200">SQLite · WAL</p></div>
                {activeSessionId && <Button variant="outline" onClick={downloadCsv} className="h-auto border-slate-600 bg-slate-950/20 text-slate-300 hover:bg-slate-800 hover:text-cyan-100"><Download size={14} /> 导出 CSV</Button>}
                {activeSessionId && (
                  <PerformanceReportDialog url={`${API_BASE}/api/sessions/${activeSessionId}/report`} enabledMetrics={session?.enabled_metrics}>
                    <Button variant="outline" className="h-auto border-slate-600 bg-slate-950/20 text-slate-300 hover:bg-slate-800 hover:text-cyan-100"><FileText size={14} /> 生成报告</Button>
                  </PerformanceReportDialog>
                )}
                <Button variant="outline" disabled={running || loading} onClick={() => { void loadHistory(); setHistoryOpen(true); }} className="h-auto border-slate-600 bg-slate-950/20 text-slate-300 hover:bg-slate-800 hover:text-cyan-100"><History size={14} /> 历史会话</Button>
              </div>
            </div>
          </section>

          {apiError && <div className="flex items-start gap-2 rounded-sm border border-amber-300/25 bg-amber-300/8 px-3 py-2.5 text-xs text-amber-100"><AlertTriangle size={15} className="mt-0.5 shrink-0" /><div><strong>本地服务提示：</strong>{apiError}<p className="mt-1 text-amber-100/65">运行 <code className="font-telemetry">./run-local.sh</code> 后，刷新设备列表以重新连接。</p></div><button onClick={() => setApiError("")} className="ml-auto text-amber-100/60 hover:text-amber-100" aria-label="关闭提示"><X size={14} /></button></div>}

          <section className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
            {[
              { label: "CPU 平均 / 峰值", metric: metricSummary(session, "cpu"), icon: Cpu, tone: "text-cyan-200", output: (item: SummaryMetric) => `${formatValue(item.average, "%")} / ${formatValue(item.peak, "%")}` },
              { label: "系统内存占用率 平均 / 峰值", metric: metricSummary(session, "memory_used_pct"), icon: HardDrive, tone: "text-lime-200", output: (item: SummaryMetric) => `${formatValue(item.average, "%")} / ${formatValue(item.peak, "%")}` },
              { label: "PSS 平均 / 峰值", metric: metricSummary(session, "memory_pss"), icon: HardDrive, tone: "text-lime-200", output: (item: SummaryMetric) => formatMemorySummary(item) },
              { label: "应用渲染 FPS 平均 / 最低", metric: metricSummary(session, "app_render_fps"), icon: Activity, tone: "text-sky-200", output: (item: SummaryMetric) => formatValue(item.average, " fps") + " / " + formatValue(item.peak, " fps") },
              { label: "内容呈现 FPS 平均 / 最低", metric: metricSummary(session, "fps"), icon: Gauge, tone: "text-amber-200", output: (item: SummaryMetric) => formatValue(item.average, " fps") + " / " + formatValue(item.peak, " fps") },
              { label: "渲染 Jank 平均 / 峰值", metric: metricSummary(session, "app_jank_pct"), icon: AlertTriangle, tone: "text-rose-200", output: (item: SummaryMetric) => formatValue(item.average, "%") + " / " + formatValue(item.peak, "%") },
              { label: "逐帧 Jank 平均 / 峰值", metric: metricSummary(session, "frame_jank_pct"), icon: AlertTriangle, tone: "text-rose-200", output: (item: SummaryMetric) => formatValue(item.average, "%") + " / " + formatValue(item.peak, "%") },
              { label: "逐帧 P95 帧耗时 平均 / 峰值", metric: metricSummary(session, "frame_p95"), icon: Activity, tone: "text-violet-200", output: (item: SummaryMetric) => formatValue(item.average, " ms") + " / " + formatValue(item.peak, " ms") },
            ].map(({ label, metric, icon: Icon, tone, output }) => <article key={label} className="telemetry-panel rounded-md border border-slate-700/70 bg-slate-900/80 p-3.5"><div className="flex items-center justify-between"><p className="text-[11px] text-slate-400">{label}</p><Icon size={14} className={tone} /></div><p className="font-telemetry mt-2.5 text-sm font-medium text-slate-100">{metric ? output(metric) : "— / —"}</p><p className="mt-1 font-telemetry text-[10px] text-slate-500">{metric?.valid_count ? `${metric.valid_count} VALID SAMPLES` : "NOT RECORDED"}</p></article>)}
          </section>

          <section className="space-y-3">
            <div className="flex items-center justify-between px-1"><div><p className="font-telemetry text-[10px] uppercase tracking-[0.18em] text-cyan-200">Telemetry bands</p><h2 className="mt-1 text-sm font-semibold">{running ? "实时性能轨迹" : "会话性能轨迹"}</h2></div><p className="font-telemetry text-[10px] text-slate-500">WINDOW · {visibleTimeline.length}/{timelinePoints.length || CHART_WINDOW_POINTS}</p></div>
            {!running && maxTimelineStart > 0 && visibleTimeline.length > 0 && (
              <div className="rounded-sm border border-slate-700/70 bg-slate-900/65 px-4 py-3">
                <div className="mb-2 grid grid-cols-[auto_minmax(0,1fr)_auto] items-center gap-2 font-telemetry text-[10px] text-slate-500 sm:gap-4">
                  <span className="whitespace-nowrap"><span className="hidden sm:inline">全周期 · </span>{formatTime(timelinePoints[0].ts_ms)}</span>
                  <span className="truncate text-center text-cyan-100">当前窗口 {formatTime(visibleTimeline[0].ts_ms)} - {formatTime(visibleTimeline.at(-1)!.ts_ms)}</span>
                  <span className="whitespace-nowrap">{formatTime(timelinePoints.at(-1)!.ts_ms)}</span>
                </div>
                <Slider
                  aria-label="浏览完整采样周期"
                  min={0}
                  max={maxTimelineStart}
                  step={1}
                  value={[timelineStart]}
                  onValueChange={([value]) => setTimelineStart(value)}
                  className="[&_[data-slot=slider-track]]:bg-slate-700 [&_[data-slot=slider-range]]:bg-cyan-300 [&_[data-slot=slider-thumb]]:border-cyan-200 [&_[data-slot=slider-thumb]]:bg-slate-950"
                />
              </div>
            )}
            {chartMetrics.length > 0 ? chartMetrics.map((metric) => <MetricChart key={metric} metric={metric} points={(session?.enabled_metrics ?? metrics)[metric] ? visiblePoints : []} qnx={showQnx && metric !== "fps" ? visibleQnxSystem : undefined} height={chartHeight} />) : <div className="grid h-48 place-items-center rounded-md border border-dashed border-slate-700 bg-slate-900/45 text-center"><div><SlidersHorizontal className="mx-auto mb-2 text-slate-600" size={20} /><p className="text-sm text-slate-400">请启用至少一个采样模块</p></div></div>}
            {showQnx && <QnxGpuChart points={visibleQnx} height={chartHeight} />}
          </section>

          <section className="grid gap-5 2xl:grid-cols-[minmax(0,1fr)_330px]">
            <article className="telemetry-panel overflow-hidden rounded-md border border-slate-700/70 bg-slate-900/80">
              <div className="flex items-center justify-between border-b border-slate-800/70 px-4 py-3">
                <div>
                  <p className="font-telemetry text-[10px] uppercase tracking-wider text-slate-500">Process pressure</p>
                  <h2 className="mt-0.5 text-sm font-semibold">应用 / 进程聚合排行</h2>
                </div>
                {processPlatform === "android" ? <select
                  aria-label="进程排行指标"
                  value={processMetric}
                  onChange={(event) => setProcessMetric(event.target.value as ProcessMetric)}
                  className="rounded-sm border border-slate-700 bg-slate-950/30 px-2 py-1 text-[11px] text-slate-300 outline-none"
                >
                  <option value="cpu">CPU</option>
                  <option value="pss">PSS</option>
                  <option value="rss">RSS</option>
                  <option value="rss_growth">RSS 新增 / 增长</option>
                </select> : <select aria-label="QNX 进程排行指标" value={qnxProcessMetric}
                  onChange={event => { setQnxProcessMetric(event.target.value as QnxProcessMetric); setQnxData(current => ({ ...current, processes: [] })); }}
                  className="rounded-sm border border-slate-700 bg-slate-950/30 px-2 py-1 text-[11px] text-slate-300">
                  <option value="cpu">CPU</option><option value="sysram">sysram</option>
                </select>}
              </div>
              <div role="tablist" aria-label="进程排行系统" className="flex gap-1 border-b border-slate-800/70 px-3 py-2">
                {(["android", "qnx"] as const).map(platform => <button key={platform} type="button" role="tab"
                  aria-selected={processPlatform === platform}
                  className={`rounded px-3 py-1.5 text-xs ${processPlatform === platform ? "bg-cyan-300/15 text-cyan-200" : "text-slate-400 hover:bg-slate-800"}`}
                  onClick={() => setProcessPlatform(platform)}>{platform === "android" ? "Android" : "QNX"}</button>)}
              </div>
              {processPlatform === "qnx" && <p className="border-b border-slate-800/70 px-4 py-2 text-xs text-slate-500">
                {qnxProcessMetric === "cpu" ? "进程 CPU 以单核为 100%，多线程进程可超过 100%。" : "每进程 sysram 用量，来源为 showmem 的 Total mem。"}
              </p>}
              {isGrowth && (
                <p className="border-b border-slate-800/70 px-4 py-2 text-xs text-slate-500">
                  比较相邻有效 RSS 快照，新出现的进程按当次 RSS 计入。
                </p>
              )}
              <div className="overflow-x-auto">
                <table className="w-full min-w-[560px] text-left">
                  <thead className="bg-slate-950/35 font-telemetry text-[10px] uppercase tracking-wider text-slate-500">
                    <tr>
                      <th className="px-4 py-2.5 font-medium">Process</th>
                      <th className="px-3 py-2.5 font-medium">PID</th>
                      <th className="px-3 py-2.5 font-medium">{isGrowth ? "平均增量" : "Average"}</th>
                      <th className="px-3 py-2.5 font-medium">{isGrowth ? "最大增量" : "Peak"}</th>
                      <th className="px-4 py-2.5 text-right font-medium">{isGrowth ? "增长次数" : "Samples"}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {rankRows.length ? rankRows.map((row, index) => (
                      <tr key={`${row.process_name}-${row.pid ?? index}`} className="border-t border-slate-800/85 text-xs text-slate-300">
                        <td className="max-w-[260px] truncate px-4 py-3 font-medium text-slate-200">{row.process_name}</td>
                        <td className="font-telemetry px-3 py-3 text-slate-500">{row.pid ?? "—"}</td>
                        <td className="font-telemetry px-3 py-3 text-cyan-100">{formatProcessValue(row.average, rankFormat)}</td>
                        <td className="font-telemetry px-3 py-3 text-amber-100">{formatProcessValue(row.peak, rankFormat)}</td>
                        <td className="font-telemetry px-4 py-3 text-right text-slate-500">{row.samples}</td>
                      </tr>
                    )) : (
                      <tr>
                        <td colSpan={5} className="px-4 py-9 text-center text-xs text-slate-500">
                          {isGrowth ? "至少需要两次 RSS 快照，当前暂无可显示的新增或增长。" : processPlatform === "qnx" && !showQnx ? "启用 QNX 性能后采集进程数据。" : "开始采样后，按所选指标显示进程的平均值与峰值。"}
                        </td>
                      </tr>
                    )}
                  </tbody>
                </table>
              </div>
            </article>
            <article className="telemetry-panel overflow-hidden rounded-md border border-slate-700/70 bg-slate-900/80">
              <div className="border-b border-slate-700/70 px-4 py-3"><p className="font-telemetry text-[10px] uppercase tracking-[0.16em] text-amber-200">Session events</p><h2 className="mt-0.5 text-sm font-semibold">会话事件</h2></div>
              <div className="max-h-[310px] divide-y divide-slate-800/85 overflow-y-auto">{events.length ? events.map((event, index) => <div key={`${event.ts_ms}-${index}`} className="flex gap-2.5 px-4 py-3"><span className={`mt-1 h-1.5 w-1.5 shrink-0 rounded-full ${event.severity === "error" ? "bg-red-300" : "bg-amber-300"}`} /><div className="min-w-0"><p className="font-telemetry text-[10px] text-slate-500">{formatTime(event.ts_ms)} · {event.code}</p><p className="mt-1 break-words text-[11px] leading-4 text-slate-300">{event.message}</p></div></div>) : <div className="px-4 py-9 text-center"><Check className="mx-auto mb-2 text-slate-600" size={18} /><p className="text-xs text-slate-500">暂无事件记录</p></div>}</div>
            </article>
          </section>
          <footer className="flex flex-col justify-between gap-2 border-t border-slate-700/55 px-1 pt-4 pb-2 text-[10px] text-slate-500 sm:flex-row"><p>ADB 指令在本地后端执行；任一模块失败仅降级该模块并写入会话事件。</p><p className="font-telemetry">LOCALHOST · SQLITE WAL · NO CLOUD UPLOAD</p></footer>
        </div>
      </main>

      <Dialog open={historyOpen} onOpenChange={setHistoryOpen}>
        <DialogContent className="max-h-[85vh] max-w-3xl overflow-y-auto border-slate-700 bg-slate-900 text-slate-100 sm:max-w-3xl">
          <DialogHeader>
            <DialogTitle className="text-sm font-semibold">历史会话 · {projects.find(project => project.id === projectId)?.name}</DialogTitle>
            <DialogDescription className="text-xs text-slate-500">本地 data/ 目录中的会话记录；可导入外部 monitor.db 文件后查看。</DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-2 rounded-sm border border-slate-700 bg-slate-950/35 px-2.5 py-2">
              <input
                type="file"
                accept=".db"
                onChange={(event) => {
                  const file = event.target.files?.[0];
                  if (file) void importSessionFile(file);
                  event.target.value = "";
                }}
                className="text-[11px] text-slate-400 file:mr-2 file:rounded-sm file:border-0 file:bg-slate-700 file:px-2 file:py-1 file:text-[11px] file:text-slate-200"
              />
              <span className="text-[10px] text-slate-500">导入 monitor.db（支持跨机器拷贝的会话文件）</span>
            </div>
            <ScrollArea className="h-[50vh] rounded-sm border border-slate-700/70">
              {historyLoading ? (
                <div className="grid h-full place-items-center"><Loader2 className="animate-spin text-cyan-200" size={18} /></div>
              ) : historySessions.length === 0 ? (
                <div className="grid h-full place-items-center text-xs text-slate-500">暂无历史会话</div>
              ) : (
                <div className="divide-y divide-slate-800/85">
                  {historySessions.map((item) => (
                    <div key={item.session_id} className="flex items-center justify-between gap-3 px-4 py-3">
                      <div className="min-w-0">
                        <p className="font-telemetry text-[11px] text-slate-200">{item.dir_name || item.session_id.slice(0, 8)}</p>
                        <p className="mt-0.5 truncate text-[11px] text-slate-500">{formatDateTime(item.created_at_ms)} · {item.serial} · {item.duration_seconds / 60}m @ {item.interval_ms / 1000}s · {item.summary?.sample_count ?? 0} 样本</p>
                      </div>
                      <div className="flex shrink-0 items-center gap-2">
                        <span className={`rounded-sm border px-1.5 py-0.5 font-telemetry text-[10px] ${stateTone(item.state)}`}>{stateLabel(item.state)}</span>
                        <PerformanceReportDialog url={`${API_BASE}/api/sessions/${item.session_id}/report`} enabledMetrics={item.enabled_metrics}>
                          <Button variant="outline" className="h-7 border-slate-600 bg-slate-950/20 px-2.5 text-[11px] text-slate-300 hover:bg-slate-800 hover:text-cyan-100"><FileText size={12} /> 报告</Button>
                        </PerformanceReportDialog>
                        <Button variant="outline" onClick={() => viewHistorySession(item)} className="h-7 border-slate-600 bg-slate-950/20 px-2.5 text-[11px] text-slate-300 hover:bg-slate-800 hover:text-cyan-100">查看</Button>
                        <DeleteRecordButton
                          path={`/sessions/${encodeURIComponent(item.session_id)}/delete`}
                          title={`删除 ${item.dir_name || item.serial} 的性能记录`}
                          description="将删除该性能会话及其数据文件，关联的其他测试记录将无法显示此会话的性能数据。删除后无法恢复。"
                          disabled={item.state === "running"}
                          className="h-7 border-slate-600 bg-slate-950/20 px-2.5 text-[11px] text-slate-300 hover:bg-slate-800 hover:text-cyan-100"
                          onDeleted={() => {
                            setHistorySessions(current => current.filter(value => value.session_id !== item.session_id));
                            if (activeSessionIdRef.current === item.session_id) {
                              activeSessionIdRef.current = null;
                              setActiveSessionId(null);
                              setSession(null);
                              setPoints([]);
                              setProcesses([]);
                              setEvents([]);
                            }
                          }}
                        />
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </ScrollArea>
          </div>
        </DialogContent>
      </Dialog>
    </div>
  );
}
