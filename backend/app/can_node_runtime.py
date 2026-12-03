"""Node rule execution, serialized by the CAN service lock."""

from collections import defaultdict, deque
from dataclasses import dataclass
import time

from cantools.database.errors import Error as DbcError

from .can_node_config import Action, encode_frame, endpoints, frame_key


@dataclass
class PendingAction:
    due: float
    rule_id: str
    sequence: int
    action: Action
    values: dict


class NodeRuntime:
    def __init__(self, config, channel, messages, *, disable_brs=False):
        self.config = config
        self.channel = channel
        self.messages = messages
        self.disable_brs = disable_brs
        self.receive = {frame_key(messages[name]): name for name in config.receive}
        self.values = {name: encode_frame(messages[name], tx.initial)[0]
                       for name, tx in config.transmit.items()}
        self.rules = defaultdict(list)
        for rule in config.rules:
            self.rules[rule.message].append(rule)
        self.latest = {}
        self.latched = {}
        self.pending = []
        self.sending = {}
        self.events = deque(maxlen=40)
        self.state = "starting"
        self.error = None

    def record(self, kind, **detail):
        self.events.append({"at": time.time(), "kind": kind, **detail})

    def snapshot(self):
        return {"state": self.state, "channel": self.channel, "error": self.error,
                "disable_brs": self.disable_brs,
                "events": list(self.events)}

    def start(self, device):
        for name, config in self.config.transmit.items():
            if config.period_ms is not None or config.send_initial:
                self.submit(device, name, {}, config.period_ms or 100,
                            -1 if config.period_ms is not None else 1)
                self.record("initial", message=name, values=config.initial)
        self.state = "running"

    def submit(self, device, name, raw, interval, count):
        message = self.messages[name]
        config = self.config.transmit[name]
        active, payload = encode_frame(message, raw, self.values[name])
        device.schedule_node_frame(self.channel, message, active, payload,
                                   config.brs and not self.disable_brs, interval, count)
        self.values[name] = active
        self.sending[name] = (count, {})

    def on_frame(self, frame, now):
        if (frame["channel"] != self.channel or not frame["is_rx"]
                or frame["is_error_frame"] or frame["is_remote_frame"]):
            return
        name = self.receive.get((frame["arbitration_id"], frame["is_extended_id"]))
        if name is None:
            return
        message = self.messages[name]
        if frame["is_fd"] != message.is_fd or len(frame["data"]) != message.length:
            return
        try:
            current = message.decode(bytes(frame["data"]), decode_choices=False, scaling=False)
        except DbcError:
            return
        self.latest[name] = current
        for rule in self.rules[name]:
            if not matches(current, rule.match):
                self.latched.pop(rule.id, None)
                continue
            inputs = {signal: current[signal] for signal in rule.match}
            if rule.trigger == "edge" and self.latched.get(rule.id) == inputs:
                continue
            if any(not matches(self.values.get(msg, self.latest.get(msg, {})), values)
                   for msg, values in rule.when.items()):
                continue
            self.latched[rule.id] = inputs
            self.record("match", rule=rule.id, sequence=frame["sequence"], message=name,
                        values=inputs)
            self.pending = [
                item for item in self.pending
                if item.rule_id not in rule.cancel_rules
                and not any(action.cancel_pending and action.message == item.action.message
                           and touched(action) & touched(item.action) for action in rule.actions)
            ]
            if len(self.pending) + len(rule.actions) > 1024:
                raise RuntimeError("待发送动作过多")
            for action in rule.actions:
                values = action.values | {target: inputs[source] for target, source in action.copy_from.items()}
                self.pending.append(PendingAction(now + action.delay_ms / 1000,
                                                  rule.id, frame["sequence"], action, values))
        return True

    def tick(self, device, now):
        for name, (count, restore) in list(self.sending.items()):
            error, active = device.node_task_status(self.channel, name)
            if error or (count == -1 and not active):
                raise RuntimeError(f"{name} 发送任务异常：{error or '任务已停止'}")
            if not active:
                del self.sending[name]
                config = self.config.transmit[name]
                if config.period_ms is not None:
                    self.submit(device, name, restore, config.period_ms, -1)
                elif restore:
                    self.values[name] = encode_frame(self.messages[name], restore, self.values[name])[0]
        ready = sorted((item for item in self.pending if item.due <= now), key=lambda item: item.due)
        self.pending = [item for item in self.pending if item.due > now]
        for item in ready:
            action = item.action
            name = action.message
            if name in self.sending and self.sending[name][0] != -1:
                self.pending.append(item)
                continue
            config = self.config.transmit[name]
            interval = config.period_ms if action.count is None else action.interval_ms
            values = dict(item.values)
            for signal, step in action.adjust.items():
                current = self.values[name].get(signal, step.minimum)
                values[signal] = max(step.minimum, min(step.maximum, current + step.delta))
            self.submit(device, name, values, interval, action.count or -1)
            if action.count is not None:
                self.sending[name] = (action.count, action.restore)
            self.record("sent", rule=item.rule_id, sequence=item.sequence, message=name,
                        values=values, count=action.count)

    def stop(self, device):
        self.pending.clear()
        self.state = "cleanup"
        try:
            device.stop_node_frames(self.channel, self.config.transmit)
        except (RuntimeError, OSError, ValueError) as exc:
            raise RuntimeError(str(exc)) from exc
        self.state = "stopped"


def touched(action):
    return action.values.keys() | action.restore.keys() | action.copy_from.keys() | action.adjust.keys()


def matches(values, expected):
    return all(name in values and endpoints(raw)[0] <= values[name] <= endpoints(raw)[-1]
               for name, raw in expected.items())
