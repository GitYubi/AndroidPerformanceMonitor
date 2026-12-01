"""Versioned node profiles and deterministic, reviewable import merging."""

from __future__ import annotations

from hashlib import sha256
from math import isfinite
from typing import Annotated, Literal

from cantools.database.errors import Error as DbcError
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Milliseconds = Annotated[int, Field(ge=1, le=3_600_000)]
Raw = int | float
Signals = dict[Name, Raw]
SignalReferences = dict[Name, Signals]


class ProfileModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Source(ProfileModel):
    document: Name
    location: Name


class Transmission(ProfileModel):
    initial: Signals
    period_ms: Milliseconds | None = None
    brs: bool = False
    send_initial: bool = True


class RawRange(ProfileModel):
    minimum: Raw
    maximum: Raw

    @model_validator(mode="after")
    def ordered(self):
        if self.minimum > self.maximum:
            raise ValueError("原始值区间的最小值不能大于最大值")
        return self


class Step(ProfileModel):
    delta: int
    minimum: int
    maximum: int

    @model_validator(mode="after")
    def ordered(self):
        if not self.delta or self.minimum > self.maximum:
            raise ValueError("步进动作需要非零步长和有序边界")
        return self


class Action(ProfileModel):
    message: Name
    values: Signals = Field(default_factory=dict)
    copy_from: dict[Name, Name] = Field(default_factory=dict)
    adjust: dict[Name, Step] = Field(default_factory=dict)
    delay_ms: Annotated[int, Field(ge=0, le=3_600_000)] = 0
    count: Annotated[int, Field(ge=1, le=1000)] | None = None
    interval_ms: Milliseconds = 100
    restore: Signals = Field(default_factory=dict)
    cancel_pending: bool = True


class Rule(ProfileModel):
    id: Name
    message: Name
    match: Annotated[dict[Name, Raw | RawRange], Field(min_length=1)]
    when: SignalReferences = Field(default_factory=dict)
    trigger: Literal["edge", "every"] = "edge"
    actions: list[Action]
    cancel_rules: list[Name] = Field(default_factory=list)
    sources: Annotated[list[Source], Field(min_length=1)]


class Node(ProfileModel):
    id: Name
    name: Name
    platform: Name
    network: Name
    ecu: Name | None = None
    dbc_key: Digest
    receive: list[Name]
    transmit: Annotated[dict[Name, Transmission], Field(min_length=1)]
    rules: list[Rule]
    sources: Annotated[list[Source], Field(min_length=1)]

    @property
    def identity(self):
        return self.platform, self.network, self.name

    @model_validator(mode="after")
    def check_references(self):
        if len(set(self.receive)) != len(self.receive):
            raise ValueError(f"{self.name} 有重复监听报文")
        if self.transmit.keys() & set(self.receive):
            raise ValueError(f"{self.name} 的发送和监听报文重叠")
        if len({rule.id for rule in self.rules}) != len(self.rules):
            raise ValueError(f"{self.name} 有重复规则 ID")
        rule_ids = {rule.id for rule in self.rules}
        for rule in self.rules:
            if not rule.actions and not rule.cancel_rules:
                raise ValueError(f"{rule.id} 缺少动作")
            if invalid_rules := set(rule.cancel_rules) - rule_ids:
                raise ValueError(f"{rule.id} 引用未声明的取消规则 {', '.join(sorted(invalid_rules))}")
            if rule.message not in self.receive:
                raise ValueError(f"{rule.id} 引用未声明的监听报文 {rule.message}")
            if not compatible_predicates(rule.match, rule.when.get(rule.message, {})):
                raise ValueError(f"{rule.id} 的触发值与条件相矛盾")
            if invalid := rule.when.keys() - (self.transmit.keys() | set(self.receive)):
                raise ValueError(f"{rule.id} 引用未声明的条件报文 {', '.join(sorted(invalid))}")
            for action in rule.actions:
                targets = action.values.keys() | action.copy_from.keys() | action.adjust.keys()
                if not targets or len(targets) != len(action.values) + len(action.copy_from) + len(action.adjust):
                    raise ValueError(f"{rule.id} 的动作应提供唯一的写入信号")
                if set(action.copy_from.values()) - rule.match.keys():
                    raise ValueError(f"{rule.id} 的复制来源须列在触发条件")
                if action.message not in self.transmit:
                    raise ValueError(f"{rule.id} 引用未声明的发送报文 {action.message}")
                if action.count is None and self.transmit[action.message].period_ms is None:
                    raise ValueError(f"{rule.id} 的事件报文 {action.message} 缺少发送次数")
                if action.restore and action.count is None:
                    raise ValueError(f"{rule.id} 的恢复值需要有限帧发送")
        return self


class NodeBundle(ProfileModel):
    version: Literal[1]
    nodes: list[Node]


def encode_frame(message, raw_values, previous=None):
    if message.is_container:
        raise ValueError(f"{message.name} 是容器报文")
    raw = {signal.name: signal.raw_initial if signal.raw_initial is not None else 0
           for signal in message.signals}
    raw.update(previous or {})
    raw.update(raw_values)
    try:
        for name, value in raw.items():
            validate_value(message, name, value)
        active = message.gather_signals(raw)
        if inactive := raw_values.keys() - active.keys():
            raise ValueError(f"未启用的复用信号 {', '.join(sorted(inactive))}")
        return active, message.encode(active, scaling=False, strict=False)
    except (DbcError, ValueError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError(f"{message.name} 无法编码：{exc}") from exc


def validate_value(message, name, value):
    signal = message.get_signal_by_name(name)
    if signal.is_float:
        if not isfinite(value):
            raise ValueError(f"{message.name}.{name} 原始值须为有限数值")
        return
    signed = int(signal.is_signed)
    limit = 1 << (signal.length - signed)
    if type(value) is not int or not (-(limit * signed) <= value < limit):
        raise ValueError(f"{message.name}.{name} 的原始值 {value} 超出 {signal.length} 位定义")


def frame_key(message):
    return message.frame_id, message.is_extended_frame


def validate_dbc(node, dbc):
    entries = {name: dbc.get_message_by_name(name) for name in [*node.receive, *node.transmit]}
    if node.ecu:
        for name in node.transmit:
            if node.ecu not in entries[name].senders:
                raise ValueError(f"{name} 的 DBC 发送节点不包含 {node.ecu}")
        for name in node.receive:
            if node.ecu not in entries[name].receivers:
                raise ValueError(f"{name} 的 DBC 接收节点不包含 {node.ecu}")
    if len({frame_key(message) for message in entries.values()}) != len(entries):
        raise ValueError(f"{node.name} 的报文存在相同的总线标识符")
    for name, tx in node.transmit.items():
        message = entries[name]
        if tx.brs and not message.is_fd:
            raise ValueError(f"{name} 的经典 CAN 帧不能使用 BRS")
        if message.length not in ((*range(9), 12, 16, 20, 24, 32, 48, 64) if message.is_fd else range(9)):
            raise ValueError(f"{name} 的报文长度无有效 DLC")
        encode_frame(message, tx.initial)
    for rule in node.rules:
        for name, values in ((rule.message, rule.match), *rule.when.items()):
            for signal, raw in values.items():
                for endpoint in endpoints(raw):
                    validate_value(entries[name], signal, endpoint)
    for rule in node.rules:
        for action in rule.actions:
            message = entries[action.message]
            initial = node.transmit[action.message].initial
            for at in (0, -1):
                values = action.values | {target: endpoints(rule.match[source])[at]
                                          for target, source in action.copy_from.items()}
                for name, step in action.adjust.items():
                    if message.get_signal_by_name(name).is_float:
                        raise ValueError(f"{message.name}.{name} 步进需要整数原始值")
                    values[name] = step.minimum if at == 0 else step.maximum
                active, _ = encode_frame(message, values, initial)
                encode_frame(message, action.restore, active)
    return entries


def with_sources(existing, incoming):
    result = list(existing)
    for source in incoming:
        if source not in result:
            result.append(source)
    return result


def endpoints(value):
    return (value.minimum, value.maximum) if isinstance(value, RawRange) else (value,)


def compatible_predicates(left, right):
    """Two predicates can overlap unless a common signal has disjoint values."""
    for name in left.keys() & right.keys():
        a, b = endpoints(left[name]), endpoints(right[name])
        if a[-1] < b[0] or b[-1] < a[0]:
            return False
    return True


def predicates(rule):
    result = {(name, signal): raw for name, values in rule.when.items() for signal, raw in values.items()}
    result.update({(rule.message, signal): raw for signal, raw in rule.match.items()})
    return result


def conflicting_actions(left, right):
    for first in left.actions:
        for second in right.actions:
            if first.message != second.message:
                continue
            first_fields = first.values.keys() | first.restore.keys() | first.copy_from.keys() | first.adjust.keys()
            second_fields = second.values.keys() | second.restore.keys() | second.copy_from.keys() | second.adjust.keys()
            if first_fields & second_fields and first != second:
                return True
    return False


def rule_behavior(rule):
    return rule.model_dump(exclude={"id", "sources"})


def rule_messages(rule):
    return {rule.message, *rule.when, *(action.message for action in rule.actions)}


def merge_node(existing, incoming, note):
    current = existing.model_copy(deep=True)
    current.sources = with_sources(current.sources, incoming.sources)
    blocked = set()
    for name in incoming.receive:
        if name in current.transmit:
            blocked.add(name)
            note("excluded", f"{name} 监听与已有发送方向冲突")
        elif name not in current.receive:
            current.receive.append(name)
            note("added", f"监听 {name}")
    for name, tx in incoming.transmit.items():
        previous = current.transmit.get(name)
        if (name in current.receive or
                (previous is not None and (previous.period_ms != tx.period_ms or
                 previous.brs != tx.brs or previous.send_initial != tx.send_initial
                 or not compatible_predicates(previous.initial, tx.initial)))):
            blocked.add(name)
            note("excluded", f"{name} 的方向、初始值或发送参数冲突")
        elif previous is None:
            current.transmit[name] = tx
            note("added", f"发送 {name}")
        else:
            current.transmit[name] = previous.model_copy(update={"initial": previous.initial | tx.initial})
            note("deduplicated" if previous == tx else "added", f"{name} 初始值")
    existing_rules = list(current.rules)
    aliases = {}
    removed = set()
    for rule in incoming.rules:
        if blocked & rule_messages(rule):
            removed.add(rule.id)
            note("excluded", f"规则 {rule.id} 依赖已剔除的报文定义")
            continue
        candidate = rule.model_copy(update={"cancel_rules": [aliases.get(key, key) for key in rule.cancel_rules]})
        identical = next((old for old in current.rules if rule_behavior(old) == rule_behavior(candidate)), None)
        if identical is not None:
            aliases[rule.id] = identical.id
            identical.sources = with_sources(identical.sources, rule.sources)
            note("deduplicated", f"规则 {rule.id}")
        elif any(old.id == rule.id or (old.message == rule.message
                 and compatible_predicates(predicates(old), predicates(rule))
                 and conflicting_actions(old, rule)) for old in existing_rules):
            removed.add(rule.id)
            note("excluded", f"规则 {rule.id} 与已有规则冲突")
        else:
            current.rules.append(rule)
    # Remove dependent imported rules transitively, even if they appeared first.
    new_rules = current.rules[len(existing.rules):]
    while invalid := {rule.id for rule in new_rules
                      if rule.id not in removed and removed.intersection(rule.cancel_rules)}:
        removed.update(invalid)
        for rule_id in sorted(invalid):
            note("excluded", f"规则 {rule_id} 依赖已剔除的取消规则")
    for rule in new_rules:
        if rule.id not in removed:
            note("added", f"规则 {rule.id}")
    current.rules = [
        *current.rules[:len(existing.rules)],
        *(rule.model_copy(update={"cancel_rules": [aliases.get(key, key) for key in rule.cancel_rules]})
          for rule in new_rules if rule.id not in removed),
    ]
    return Node.model_validate(current.model_dump())


def preview_merge(stored, incoming):
    merged = {node.identity: node for node in stored}
    ids = {node.id: node.identity for node in stored}
    report = []
    for node in incoming:
        current = merged.get(node.identity)

        def note(kind, detail):
            report.append({"kind": kind, "node": node.name, "detail": detail})

        if current and (current.dbc_key != node.dbc_key or current.ecu != node.ecu):
            note("pending", "同名节点的 DBC 指纹或 ECU 不同")
        elif current:
            merged[node.identity] = merge_node(current, node, note)
        elif node.id in ids:
            note("pending", f"节点 ID {node.id} 已被其他节点使用")
        else:
            merged[node.identity] = node
            ids[node.id] = node.identity
            note("added", "新节点")
    return list(merged.values()), report


def revision(bundle):
    return sha256(bundle.model_dump_json().encode()).hexdigest()
