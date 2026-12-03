"""Profile persistence, send reservations, and node lifecycle for CanService."""

from hashlib import sha256
from pathlib import Path
import time
from uuid import uuid4

from .can_node_config import NodeBundle, encode_frame, frame_key, preview_merge, revision, validate_dbc
from .can_node_runtime import NodeRuntime


class CanNodes:
    def __init__(self, directory):
        self.path = Path(directory) / "settings" / "nodes.json"
        self.active = {}
        self.recent = {}
        self.owners = {}

    def profiles(self):
        if not self.path.exists():
            return NodeBundle(version=1, nodes=[])
        return NodeBundle.model_validate_json(self.path.read_bytes())

    def snapshot(self):
        return [
            {**node.model_dump(include={"id", "name", "platform", "network", "dbc_key", "receive"}),
             "transmit": list(node.transmit), "runtime": (
                self.active[node.id].snapshot() if node.id in self.active
                else self.recent.get(node.id, {"state": "stopped", "events": []})
            )}
            for node in self.profiles().nodes
        ]

    def export(self, ids):
        bundle = self.profiles()
        if ids is None:
            return bundle
        selected = set(ids)
        nodes = [node for node in bundle.nodes if node.id in selected]
        if len(nodes) != len(selected):
            raise ValueError("选中的节点已变更，请刷新后重试")
        return NodeBundle(version=1, nodes=nodes)

    def preview(self, bundle, dbc_key, dbc):
        current = self.profiles()
        if not bundle.nodes:
            raise ValueError("配置没有节点")
        if any(node.dbc_key != dbc_key for node in bundle.nodes):
            raise ValueError("导入配置的 DBC 指纹与当前 DBC 不符")
        for node in bundle.nodes:
            validate_dbc(node, dbc)
        nodes, report = preview_merge(current.nodes, bundle.nodes)
        previous = {node.id: node for node in current.nodes}
        changed = [node for node in nodes if previous.get(node.id) != node]
        for node in changed:
            validate_dbc(node, dbc)
        if not report:
            report.append({"kind": "deduplicated", "node": "", "detail": "配置已存在"})
        token = sha256(f"{revision(current)}:{revision(bundle)}:{dbc_key}".encode()).hexdigest()
        return NodeBundle(version=1, nodes=nodes), {
            "revision": token, "report": report,
            "running": [node.name for node in changed if node.id in self.active],
            "committable": all(item["kind"] != "pending" for item in report),
        }

    def commit(self, bundle, dbc_key, dbc, token):
        merged, preview = self.preview(bundle, dbc_key, dbc)
        if preview["revision"] != token:
            raise ValueError("配置或 DBC 已变更，请重新预览")
        if not preview["committable"]:
            raise ValueError("请先解决导入预览中的待处理项")
        if preview["running"]:
            raise ValueError(f"请先关闭运行中的节点：{', '.join(preview['running'])}")
        self._save(merged)
        return preview

    def _save(self, bundle):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            temp.write_text(bundle.model_dump_json(indent=2), encoding="utf-8")
            temp.replace(self.path)
        finally:
            temp.unlink(missing_ok=True)

    def _initial_node(self, bundle, node_id, dbc_key):
        node = next((item for item in bundle.nodes if item.id == node_id), None)
        if node is None:
            raise ValueError("找不到节点配置")
        if node.dbc_key != dbc_key:
            raise ValueError("节点配置与当前 DBC 不匹配")
        return node

    def initial_values(self, node_id, dbc_key, dbc):
        node = self._initial_node(self.profiles(), node_id, dbc_key)
        messages = []
        for name, tx in node.transmit.items():
            message = dbc.get_message_by_name(name)
            active, _ = encode_frame(message, tx.initial)
            signals = []
            for signal in message.signals:
                default = signal.raw_initial if signal.raw_initial is not None else 0
                current = tx.initial.get(signal.name)
                effective = current if current is not None else default
                signals.append({
                    "name": signal.name, "value": str(current) if current is not None else None,
                    "default": str(default), "active": signal.name in active,
                    "choice": str(signal.choices[effective]) if signal.choices and effective in signal.choices else None,
                })
            messages.append({"name": name, "signals": signals})
        return {"id": node.id, "revision": sha256(node.model_dump_json().encode()).hexdigest(),
                "editable": node.id not in self.active, "messages": messages}

    def update_initial_values(self, node_id, dbc_key, dbc, token, changes):
        bundle = self.profiles()
        node = self._initial_node(bundle, node_id, dbc_key)
        if node_id in self.active:
            raise ValueError("请先关闭节点，再修改初始值")
        if sha256(node.model_dump_json().encode()).hexdigest() != token:
            raise ValueError("节点配置已变更，请重新打开初始值")
        for name, signals in changes.items():
            if name not in node.transmit:
                raise ValueError(f"{name} 不是节点的发送报文")
            message = dbc.get_message_by_name(name)
            initial = node.transmit[name].initial
            for key, value in signals.items():
                signal = message.get_signal_by_name(key)
                if value is None:
                    initial.pop(key, None)
                    continue
                if isinstance(value, str):
                    try:
                        value = float(value) if signal.is_float else int(value, 16 if value.lower().lstrip("+-").startswith("0x") else 10)
                    except ValueError as exc:
                        raise ValueError(f"{name}.{key} 的原始值格式无效") from exc
                initial[key] = value
        validate_dbc(node, dbc)
        self._save(bundle)
        return self.initial_values(node_id, dbc_key, dbc)

    def owner(self, device, channel, name):
        if not self.owners:
            return None
        message = device.db.get_message_by_name(name)
        return self.owners.get((channel, *frame_key(message)))

    def start(self, node_id, channel, device, dbc_key, manual, ui, recent_rx, *, disable_brs=False):
        if node_id in self.active:
            raise ValueError("节点已开启或正在清理，请先关闭")
        node = next((item for item in self.profiles().nodes if item.id == node_id), None)
        if node is None:
            raise ValueError("找不到节点配置")
        if node.dbc_key != dbc_key:
            raise ValueError("节点配置与当前 DBC 不匹配")
        with device._state_lock:
            if channel not in device.channels:
                raise ValueError(f"通道 {channel} 未打开")
            messages = validate_dbc(node, device.db)
            keys = {name: (channel, *frame_key(messages[name])) for name in node.transmit}
            conflicts = []
            for (current_channel, name), task in device.thread_messages.items():
                if current_channel != channel or not task["func"].is_alive():
                    continue
                key = (channel, *frame_key(device.db.get_message_by_name(name)))
                if key in keys.values():
                    source = "唤醒" if task.get("wake") else "UI 用例" if (channel, name) in ui else "手动"
                    conflicts.append(f"{name} 由{source}任务发送")
            for current_channel, name in manual.keys() | ui.keys():
                if current_channel == channel:
                    key = (channel, *frame_key(device.db.get_message_by_name(name)))
                    if key in keys.values() and not any(detail.startswith(f"{name} ") for detail in conflicts):
                        source = "UI 用例" if (channel, name) in ui else "手动"
                        conflicts.append(f"{name} 由{source}任务占用")
            now = time.monotonic()
            for name, key in keys.items():
                if owner := self.owners.get(key):
                    conflicts.append(f"{name} 由节点 {owner.config.name} 占用")
                if key in recent_rx and now - recent_rx[key] <= 1:
                    conflicts.append(f"{name} 最近 1 秒内收到同 ID 的 RX 帧")
            if conflicts:
                raise ValueError(f"通道 {channel}：{'；'.join(conflicts)}。请先停止或修改冲突任务")
            device.validate_node_periods(channel, {name: tx.period_ms for name, tx in node.transmit.items()
                                                    if tx.period_ms is not None})
            runtime = NodeRuntime(node, channel, messages, disable_brs=disable_brs)
            self.active[node_id] = runtime
            self.owners.update({key: runtime for key in keys.values()})
            try:
                runtime.start(device)
            except (RuntimeError, ValueError, OSError, TypeError) as error:
                runtime.error = str(error)
                try:
                    self.stop(node_id, device)
                except RuntimeError as cleanup:
                    raise RuntimeError(f"{error}；清理待重试：{cleanup}") from error
                raise

    def stop(self, node_id, device):
        runtime = self.active.get(node_id)
        if runtime is None:
            return
        try:
            runtime.stop(device)
        except RuntimeError as error:
            runtime.error = str(error)
            raise
        self.release(node_id)

    def release(self, node_id):
        runtime = self.active.pop(node_id)
        for name in runtime.config.transmit:
            self.owners.pop((runtime.channel, *frame_key(runtime.messages[name])), None)
        self.recent[node_id] = runtime.snapshot()

    def dispatch(self, device, frames, now):
        for runtime in list(self.active.values()):
            if runtime.state != "running":
                continue
            try:
                if runtime.channel not in device.channels:
                    raise RuntimeError("节点通道已关闭")
                # Evaluate each request against the latest applied state before
                # processing another request from the same adapter read.
                for frame in frames:
                    if runtime.on_frame(frame, now) and any(item.due <= now for item in runtime.pending):
                        runtime.tick(device, now)
                runtime.tick(device, now)
            except (RuntimeError, OSError, ValueError, TypeError) as error:
                runtime.error = str(error)
                runtime.record("error", detail=runtime.error)
                try:
                    self.stop(runtime.config.id, device)
                except RuntimeError:
                    pass  # Keep ownership until the user retries cleanup.

    def before_close(self):
        for runtime in self.active.values():
            runtime.pending.clear()
            runtime.state = "cleanup"

    def after_close(self):
        for node_id, runtime in list(self.active.items()):
            runtime.state = "stopped"
            self.release(node_id)
