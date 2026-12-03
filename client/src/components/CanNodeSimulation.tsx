import { useCallback, useEffect, useRef, useState } from "react";

type NodeEvent = {
  at: number;
  kind: string;
  message?: string;
  rule?: string;
  sequence?: number;
  values?: Record<string, number>;
  count?: number | null;
  detail?: string;
};

type Node = {
  id: string;
  name: string;
  platform: string;
  network: string;
  dbc_key: string;
  receive: string[];
  transmit: string[];
  runtime: {
    state: "stopped" | "starting" | "running" | "cleanup";
    channel?: number;
    error?: string;
    disable_brs?: boolean;
    events: NodeEvent[];
  };
};

type Preview = {
  revision: string;
  running: string[];
  committable: boolean;
  report: { kind: string; node: string; detail: string }[];
};

type InitialValues = {
  id: string;
  revision: string;
  editable: boolean;
  messages: {
    name: string;
    signals: { name: string; value: string | null; default: string; active: boolean; choice: string | null }[];
  }[];
};

type Request = (path: string, body?: unknown) => Promise<any>;

const control = "rounded-md border border-border bg-background px-2.5 py-1.5 disabled:opacity-50";
const stateLabels = { stopped: "已关闭", starting: "开启中", running: "运行中", cleanup: "待清理" };
const reportLabels: Record<string, string> = {
  added: "新增",
  deduplicated: "去重",
  excluded: "剔除",
  pending: "待处理",
};
const eventLabels: Record<string, string> = {
  initial: "初始发送",
  match: "规则命中",
  sent: "已提交发送",
  error: "运行错误",
};

export default function CanNodeSimulation({
  request,
  channels,
  dbcKey,
  canDisableBrs,
}: {
  request: Request;
  channels: number[];
  dbcKey?: string | null;
  canDisableBrs: boolean;
}) {
  const importFile = useRef<HTMLInputElement>(null);
  const [nodes, setNodes] = useState<Node[]>([]);
  const [selection, setSelection] = useState<string[]>([]);
  const [channelByNode, setChannelByNode] = useState<Record<string, number>>({});
  const [disableBrsByNode, setDisableBrsByNode] = useState<Record<string, boolean>>({});
  const [draft, setDraft] = useState<{ bundle: unknown; preview: Preview }>();
  const [initial, setInitial] = useState<InitialValues>();
  const [initialMessage, setInitialMessage] = useState("");
  const [initialChanges, setInitialChanges] = useState<Record<string, Record<string, string>>>({});
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);

  const refresh = useCallback(async () => {
    setNodes(await request("/nodes"));
  }, [request]);

  useEffect(() => {
    let active = true;
    const update = async () => {
      try {
        const result: Node[] = await request("/nodes");
        if (active) setNodes(result);
      } catch (failure) {
        if (active) setError(String(failure));
      }
    };
    void update();
    const timer = window.setInterval(() => void update(), 1500);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [request]);

  async function operate(operation: () => Promise<void>) {
    setError("");
    setMessage("");
    setBusy(true);
    try {
      await operation();
    } catch (failure) {
      setError(String(failure));
    } finally {
      setBusy(false);
    }
  }

  async function load(file: File) {
    setDraft(undefined);
    const bundle: unknown = JSON.parse(await file.text());
    const preview: Preview = await request("/nodes/import/preview", bundle);
    setDraft({ bundle, preview });
  }

  async function commit() {
    if (!draft) return;
    await request("/nodes/import/commit", {
      bundle: draft.bundle,
      revision: draft.preview.revision,
    });
    setDraft(undefined);
    await refresh();
    setMessage("节点配置已保存");
  }

  async function openInitial(id: string) {
    const config: InitialValues = await request(`/nodes/initial?${new URLSearchParams({ id })}`);
    setInitial(config);
    setInitialMessage(config.messages[0]?.name ?? "");
    setInitialChanges({});
  }

  async function saveInitial(config: InitialValues) {
    const changes = Object.fromEntries(Object.entries(initialChanges).map(([name, values]) => [
      name, Object.fromEntries(Object.entries(values).map(([key, raw]) => [key, raw.trim() || null])),
    ]));
    const saved: InitialValues = await request("/nodes/initial", {
      id: config.id, revision: config.revision, changes,
    });
    setInitial(saved);
    setInitialChanges({});
    setMessage("节点初始值已保存，下次开启时生效");
  }

  async function exportNodes(ids?: string[]) {
    const bundle = await request("/nodes/export", { ids });
    const url = URL.createObjectURL(new Blob([JSON.stringify(bundle, null, 2)], {
      type: "application/json",
    }));
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "can-nodes.json";
    anchor.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 0);
  }

  return (
    <section aria-label="节点仿真" className="space-y-3 rounded-lg border border-border bg-card p-3 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <button className={control} disabled={busy || !dbcKey}
          onClick={() => importFile.current?.click()}>导入节点配置</button>
        <input
          ref={importFile}
          type="file"
          accept=".json,application/json"
          hidden
          aria-label="选择节点配置文件"
          onChange={event => {
            const file = event.currentTarget.files?.[0];
            event.currentTarget.value = "";
            if (file) void operate(() => load(file));
          }}
        />
        <button className={control} disabled={busy || !selection.length} onClick={() => void operate(() => exportNodes(selection))}>
          导出选中
        </button>
        <button className={control} disabled={busy || !nodes.length} onClick={() => void operate(() => exportNodes())}>
          导出全部
        </button>
      </div>
      {!dbcKey && <p className="text-muted-foreground">加载对应 DBC 后可导入节点配置。</p>}
      {error && <p role="alert" className="text-destructive">{error}</p>}
      {message && <p role="status">{message}</p>}
      {draft && (
        <section aria-label="导入预览" className="space-y-2 rounded-md border border-border p-3">
          <h2 className="font-semibold">导入预览</h2>
          <ul className="max-h-56 space-y-1 overflow-auto">
            {draft.preview.report.map(({ kind, node, detail }, index) => (
              <li key={index}>{[reportLabels[kind], node, detail].filter(Boolean).join(" · ")}</li>
            ))}
          </ul>
          {!!draft.preview.running.length && (
            <p>保存前请关闭节点 {draft.preview.running.join("、")}。</p>
          )}
          <div className="flex gap-2">
            <button className={control} disabled={busy || !draft.preview.committable}
              onClick={() => void operate(commit)}>保存合并结果</button>
            <button className={control} disabled={busy} onClick={() => setDraft(undefined)}>取消</button>
          </div>
        </section>
      )}
      {!nodes.length && <p className="text-muted-foreground">暂无节点。</p>}
      {nodes.map(node => {
        const runtime = node.runtime;
        const running = runtime.state !== "stopped";
        const requestedChannel = channelByNode[node.id];
        const channel = channels.includes(requestedChannel) ? requestedChannel : channels[0];
        const displayedChannel = running ? runtime.channel : channel;
        const compatible = node.dbc_key === dbcKey;
        const disableBrs = canDisableBrs && (running ? Boolean(runtime.disable_brs) :
          (disableBrsByNode[node.id] ?? Boolean(runtime.disable_brs)));
        return (
          <article key={node.id} className="space-y-2 rounded-md border border-border p-3">
            <div className="flex flex-wrap items-center gap-2">
              <input type="checkbox" aria-label={`选中 ${node.name}`}
                checked={selection.includes(node.id)}
                onChange={event => {
                  const checked = event.currentTarget.checked;
                  setSelection(current => checked ? [...current, node.id] : current.filter(id => id !== node.id));
                }} />
              <strong>{node.name}</strong>
              <span className="text-muted-foreground">{node.platform} · {node.network} · {stateLabels[runtime.state]}</span>
              <select className={control} aria-label={`${node.name} 通道`} disabled={busy || running || !channels.length}
                value={displayedChannel ?? ""}
                onChange={event => {
                  const value = Number(event.currentTarget.value);
                  setChannelByNode(current => ({ ...current, [node.id]: value }));
                }}>
                {displayedChannel === undefined && <option value="">无连接通道</option>}
                {running && runtime.channel !== undefined && !channels.includes(runtime.channel) && (
                  <option value={runtime.channel}>通道 {runtime.channel}</option>
                )}
                {channels.map(value => <option key={value} value={value}>通道 {value}</option>)}
              </select>
              {canDisableBrs && (
                <select className={control} aria-label={`${node.name} BRS`}
                  disabled={busy || running} value={disableBrs ? "disabled" : "configured"}
                  onChange={event => {
                    const disabled = event.currentTarget.value === "disabled";
                    setDisableBrsByNode(current => ({ ...current, [node.id]: disabled }));
                  }}>
                  <option value="configured">按配置使用 BRS</option>
                  <option value="disabled">关闭 BRS</option>
                </select>
              )}
              <button className={control} role="switch" aria-label={`${node.name} 仿真`}
                aria-checked={running} disabled={busy || (running ? !channels.length : channel === undefined || !compatible)}
                onClick={() => void operate(async () => {
                  setNodes(await request(running ? "/nodes/stop" : "/nodes/start",
                    running ? { id: node.id } : { id: node.id, channel, disable_brs: disableBrs }));
                })}>
                {runtime.state === "cleanup" ? "重试关闭" : running ? "关闭" : "开启"}
              </button>
              <button className={control} disabled={busy || !compatible}
                onClick={() => {
                  if (initial?.id === node.id) setInitial(undefined);
                  else void operate(() => openInitial(node.id));
                }}>初始值</button>
              <button className={control} disabled={busy} onClick={() => void operate(() => exportNodes([node.id]))}>导出</button>
            </div>
            {!compatible && <p className="text-muted-foreground">请加载该节点对应的 DBC。</p>}
            {runtime.state === "cleanup" && !channels.length && <p>请在设备控制区重试断开。</p>}
            {runtime.error && <p role="alert" className="text-destructive">{runtime.error}</p>}
            {initial?.id === node.id && (
              <section aria-label={`${node.name} 初始值`} className="space-y-2 rounded-md border border-border p-3">
                <div className="flex flex-wrap items-center gap-2">
                  <label className="flex items-center gap-2">
                    发送报文
                    <select className={control} value={initialMessage}
                      onChange={event => setInitialMessage(event.target.value)}>
                      {initial.messages.map(item => <option key={item.name}>{item.name}</option>)}
                    </select>
                  </label>
                  <button className={control} disabled={busy || running || !compatible || !Object.keys(initialChanges).length}
                    onClick={() => void operate(() => saveInitial(initial))}>保存初始值</button>
                  <button className={control} disabled={busy} onClick={() => void operate(() => openInitial(node.id))}>重新读取</button>
                </div>
                <p className="text-xs text-muted-foreground">
                  {running ? "关闭节点后可编辑。"
                    : "填写原始值，整数支持十进制或 0x 十六进制。清空输入会恢复 DBC 默认。"}
                </p>
                <div className="max-h-72 space-y-1 overflow-auto">
                  {initial.messages.find(item => item.name === initialMessage)?.signals.map(signal => (
                    <label key={signal.name} className="flex flex-wrap items-center gap-2 border-b border-border/60 py-1 text-xs">
                      <span className="min-w-56 break-all">{signal.name}</span>
                      <input className={control} spellCheck={false}
                        value={initialChanges[initialMessage]?.[signal.name] ?? signal.value ?? ""}
                        placeholder={signal.default}
                        disabled={busy || running || !compatible}
                        onChange={event => {
                          const value = event.target.value;
                          setInitialChanges(current => ({
                            ...current, [initialMessage]: { ...current[initialMessage], [signal.name]: value },
                          }));
                        }} />
                      {signal.choice && initialChanges[initialMessage]?.[signal.name] === undefined && (
                        <span className="text-muted-foreground">{signal.choice}</span>
                      )}
                      {!signal.active && <span className="text-muted-foreground">当前复用分支未启用</span>}
                    </label>
                  ))}
                </div>
              </section>
            )}
            <details>
              <summary className="cursor-pointer">监听、发送及运行记录</summary>
              <div className="mt-2 space-y-1 text-xs">
                <p>监听 {node.receive.join("、") || "无"}</p>
                <p>发送 {node.transmit.join("、")}</p>
                {runtime.events.length > 0 && (
                  <ul className="max-h-52 space-y-1 overflow-auto">
                    {[...runtime.events].reverse().map((item, index) => (
                      <li key={index} className="break-all">{[
                        new Date(item.at * 1000).toLocaleTimeString(),
                        eventLabels[item.kind],
                        item.message,
                        item.rule,
                        item.sequence === undefined ? undefined : `帧 #${item.sequence}`,
                        item.values && JSON.stringify(item.values),
                        item.count && `${item.count} 帧`,
                        item.detail,
                      ].filter(Boolean).join(" · ")}</li>
                    ))}
                  </ul>
                )}
              </div>
            </details>
          </article>
        );
      })}
    </section>
  );
}
