import { useEffect, useState } from "react";
import { CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Button } from "@/components/ui/button";
import { BACKEND_URL } from "@/lib/backend";
import { useWorkspaceProjects } from "@/lib/workspaceProjects";

type Device = { serial: string; state: string; model?: string };
type Point = {
  ts_ms: number;
  sample_kind?: "system" | "gpu";
  cpu_pct: number | null;
  memory: { total_kib: number; used_kib: number; free_kib: number } | null;
  gpu: Record<string, number>;
  gpu_status: string | null;
  error?: string;
};
type Run = {
  id: string;
  serial: string;
  state: "running" | "stopped" | "completed" | "failed" | "interrupted";
  started_at_ms: number;
  interval_seconds: number;
  duration_minutes: number;
};
type RunDetail = Run & { points: Point[] };
type Connection = {
  transport: "adb_ssh" | "ssh" | null;
  active_project_id: string | null;
  gpu_source?: "kgsl_logs" | "sysprofiler";
  config_error?: string;
};

const API = `${BACKEND_URL}/api`;
const field = "h-9 rounded-md border border-input bg-background px-2 text-sm";
const states = { running: "采集中", stopped: "已停止", completed: "已完成", failed: "失败", interrupted: "已中断" };
const timeLabel = (ms: number) => new Date(ms).toLocaleTimeString();
const formatPercent = (value: number | null | undefined) => value == null ? "—" : `${value.toFixed(1)}%`;

async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(API + path, init);
  const result = await response.json();
  if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "请求失败");
  return result as T;
}

function Trend({ data, series, label }: {
  data: Record<string, number | null>[];
  series: { key: string; name: string; color: string }[];
  label: string;
}) {
  return (
    <div className="h-64 min-w-0" aria-label={label}>
      <ResponsiveContainer width="100%" height="100%">
        <LineChart data={data} margin={{ top: 10, right: 16, left: 0, bottom: 0 }}>
          <CartesianGrid stroke="var(--border)" strokeDasharray="3 3" />
          <XAxis dataKey="ts_ms" type="number" domain={["dataMin", "dataMax"]} tickFormatter={timeLabel} tick={{ fontSize: 11 }} />
          <YAxis domain={[0, 100]} tickFormatter={value => `${value}%`} tick={{ fontSize: 11 }} width={48} />
          <Tooltip labelFormatter={value => timeLabel(Number(value))} formatter={value => `${Number(value).toFixed(1)}%`}
            contentStyle={{ background: "var(--popover)", borderColor: "var(--border)", color: "var(--popover-foreground)" }} />
          <Legend />
          {series.map(item => (
            <Line key={item.key} dataKey={item.key} name={item.name} stroke={item.color} dot={{ r: 2 }}
              type="linear" connectNulls={false} isAnimationActive={false} />
          ))}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

export default function QnxPerformance() {
  const { projects, projectId, selectProject, projectError } = useWorkspaceProjects();
  const [connection, setConnection] = useState<(Connection & { projectId: string })>();
  const [devices, setDevices] = useState<Device[]>([]);
  const [serial, setSerial] = useState("");
  const [duration, setDuration] = useState("15");
  const [interval, setInterval] = useState("5");
  const [runs, setRuns] = useState<Run[]>([]);
  const [selected, setSelected] = useState("");
  const [detail, setDetail] = useState<RunDetail>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const active = runs.find(run => run.state === "running");
  const profile = connection?.projectId === projectId ? connection : undefined;
  const usesAdb = profile?.transport === "adb_ssh";
  const anotherActive = !!profile?.active_project_id && profile.active_project_id !== projectId;

  async function refreshDevices() {
    try {
      const found = (await api<Device[]>("/devices")).filter(device => device.state === "device");
      setDevices(found);
      setSerial(current => found.some(device => device.serial === current) ? current : found[0]?.serial ?? "");
    } catch (exc) {
      setError((exc as Error).message);
    }
  }

  useEffect(() => {
    setRuns([]);
    setSelected("");
    setDetail(undefined);
    setError("");
    let closed = false;
    const refresh = async () => {
      try {
        const [next, configured] = await Promise.all([
          api<Run[]>(`/qnx/runs?project_id=${encodeURIComponent(projectId)}`),
          api<Connection>(`/qnx/projects/${encodeURIComponent(projectId)}`),
        ]);
        if (!closed) {
          setConnection({ ...configured, projectId });
          setRuns(next);
          setSelected(current => current || next[0]?.id || "");
        }
      } catch (exc) {
        if (!closed) setError((exc as Error).message);
      }
    };
    void refresh();
    const timer = window.setInterval(refresh, 2500);
    return () => { closed = true; clearInterval(timer); };
  }, [projectId]);

  useEffect(() => {
    if (usesAdb) void refreshDevices();
  }, [usesAdb]);

  useEffect(() => {
    if (!selected) return;
    let closed = false;
    const refresh = async () => {
      try {
        const next = await api<RunDetail>(`/qnx/runs/${selected}`);
        if (!closed) setDetail(next);
      } catch (exc) {
        if (!closed) setError((exc as Error).message);
      }
    };
    void refresh();
    const timer = window.setInterval(refresh, 2500);
    return () => { closed = true; clearInterval(timer); };
  }, [selected]);

  async function start() {
    setBusy(true);
    setError("");
    try {
      const next = await api<RunDetail>("/qnx/runs", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project_id: projectId, serial: usesAdb ? serial : null,
          duration_minutes: Number(duration), interval_seconds: Number(interval) }),
      });
      setRuns(current => [next, ...current.filter(run => run.id !== next.id)]);
      setSelected(next.id);
      setDetail(next);
    } catch (exc) {
      setError((exc as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function stop() {
    if (!active) return;
    setBusy(true);
    setError("");
    try {
      const next = await api<RunDetail>(`/qnx/runs/${active.id}/stop`, { method: "POST" });
      setRuns(current => current.map(run => run.id === next.id ? next : run));
      if (selected === next.id) setDetail(next);
    } catch (exc) {
      setError((exc as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const current = detail?.id === selected ? detail : undefined;
  const points = current?.points ?? [];
  const systemPoints = points.filter(point => point.sample_kind !== "gpu");
  const latest = systemPoints.at(-1);
  const gpuPoints = points.filter(point => point.gpu_status);
  const gpuKeys = Array.from(new Set(gpuPoints.flatMap(point => Object.keys(point.gpu)))).sort();
  const lastGpu = gpuPoints.at(-1);
  const memory = latest?.memory;

  return (
    <main className="space-y-5 p-4 md:p-7">
      <h1 className="text-2xl font-semibold">QNX 性能监控</h1>
      <section className="space-y-3 rounded-lg border border-border bg-card p-4">
        <form className="flex flex-wrap items-end gap-3" onSubmit={event => { event.preventDefault(); void start(); }}>
          <label className="grid gap-1 text-sm">项目
            <select className={field} value={projectId} onChange={event => selectProject(event.target.value)} disabled={busy}>
              {projects.map(project => <option key={project.id} value={project.id}>{project.name}</option>)}
            </select>
          </label>
          {usesAdb && <>
            <label className="grid gap-1 text-sm">Android ADB 设备
              <select className={field} value={serial} onChange={event => setSerial(event.target.value)} disabled={busy || !!active}>
                <option value="">选择已授权设备</option>
                {devices.map(device => <option key={device.serial} value={device.serial}>{device.model ? `${device.model} · ` : ""}{device.serial}</option>)}
              </select>
            </label>
            <Button type="button" variant="outline" onClick={() => void refreshDevices()}>刷新设备</Button>
          </>}
          <label className="grid gap-1 text-sm">采样间隔（秒）
            <input className={`${field} w-28`} type="number" min={3} max={30} required value={interval}
              onChange={event => setInterval(event.target.value)} disabled={busy || !!active} />
          </label>
          <label className="grid gap-1 text-sm">时长（分钟）
            <input className={`${field} w-28`} type="number" min={1} max={60} required value={duration}
              onChange={event => setDuration(event.target.value)} disabled={busy || !!active} />
          </label>
          {active
            ? <Button type="button" variant="outline" disabled={busy} onClick={() => void stop()}>{busy ? "正在停止…" : "停止采集"}</Button>
            : <Button type="submit" disabled={busy || !profile?.transport || anotherActive || (usesAdb && !serial)}>开始采集</Button>}
        </form>
        {profile?.transport
          ? <p className="text-sm text-muted-foreground">{usesAdb ? "通过 Android 转 SSH" : "通过电脑直接 SSH"}。
            GPU 来源：{profile.gpu_source === "sysprofiler" ? "Sysprofiler，约 30 秒一轮" : "KGSL 日志，检查间隔至少 15 秒"}。</p>
          : profile && <p role="status" className="text-sm text-muted-foreground">{profile.config_error || "此项目尚未配置 QNX 登录方式。"}</p>}
        {anotherActive && <p role="status" className="text-sm text-muted-foreground">另一个项目正在采集 QNX 指标。</p>}
        {(error || projectError) && <p role="alert" className="text-sm text-destructive">{error || projectError}</p>}
      </section>
      <section className="space-y-4 rounded-lg border border-border bg-card p-4">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <label className="grid gap-1 text-sm">采集记录
            <select className={field} value={selected} onChange={event => setSelected(event.target.value)}>
              <option value="" disabled>暂无记录</option>
              {runs.map(run => <option key={run.id} value={run.id}>{new Date(run.started_at_ms).toLocaleString()} · {run.serial} · {states[run.state]}</option>)}
            </select>
          </label>
          {current && <Button asChild variant="outline"><a href={`${API}/qnx/runs/${current.id}/csv`}>导出 CSV</a></Button>}
        </div>
        {latest?.error && <p role="status" className="text-sm text-destructive">{latest.error}</p>}
        <div className="grid gap-3 sm:grid-cols-3">
          <div className="rounded-md border border-border p-3"><p className="text-sm text-muted-foreground">CPU</p><p className="mt-1 font-mono text-xl">{formatPercent(latest?.cpu_pct)}</p></div>
          <div className="rounded-md border border-border p-3">
            <p className="text-sm text-muted-foreground">QNX sysram</p>
            <p className="mt-1 font-mono text-xl">{formatPercent(memory ? memory.used_kib / memory.total_kib * 100 : null)}</p>
            {memory && <p className="text-xs text-muted-foreground">{(memory.used_kib / 1048576).toFixed(2)} / {(memory.total_kib / 1048576).toFixed(2)} GiB</p>}
          </div>
          <div className="rounded-md border border-border p-3">
            <p className="text-sm text-muted-foreground">GPU</p>
            {lastGpu && Object.keys(lastGpu.gpu).length > 0 && <p className="mt-1 font-mono text-xl">
              {Object.entries(lastGpu.gpu).map(([name, value]) => `${name} ${formatPercent(value)}`).join(" · ")}
            </p>}
            {lastGpu?.gpu_status !== "已采集" && <p className="mt-1 text-sm">{lastGpu?.gpu_status || "暂无 GPU 数据"}</p>}
          </div>
        </div>
        {systemPoints.length > 0 && <Trend label="CPU 与内存趋势"
          data={systemPoints.map(point => ({ ts_ms: point.ts_ms, cpu: point.cpu_pct, mem: point.memory ? point.memory.used_kib / point.memory.total_kib * 100 : null }))}
          series={[{ key: "cpu", name: "CPU", color: "#0891b2" }, { key: "mem", name: "sysram", color: "#7c3aed" }]} />}
        {gpuKeys.length > 0 && <Trend label="GPU 趋势"
          data={gpuPoints.map(point => ({ ts_ms: point.ts_ms, ...point.gpu }))}
          series={gpuKeys.map((key, i) => ({ key, name: key, color: ["#16a34a", "#ea580c", "#2563eb"][i % 3] }))} />}
      </section>
    </main>
  );
}
