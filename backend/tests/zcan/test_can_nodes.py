import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from can import Message
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.can_node_config import NodeBundle, Rule, encode_frame, validate_dbc
from app.can_node_runtime import NodeRuntime
from app.can_service import CanService, router

ROOT = Path(__file__).resolve().parents[3]
BE14 = ROOT / "docs/can-node-simulation"
SOURCE = [{"document": "test specification", "location": "section 1"}]
DBC = """
VERSION ""
NS_ :
BS_:
BU_: ICC VDC PWC
BO_ 801 ICC_Request: 8 ICC
 SG_ Fold : 0|2@1+ (1,0) [0|3] "" VDC
 SG_ Heat : 2|3@1+ (1,0) [0|7] "" PWC
 SG_ Burst : 5|1@1+ (1,0) [0|1] "" VDC
BO_ 753 VDC_Status: 8 VDC
 SG_ Folded : 0|2@1+ (1,0) [0|3] "" ICC
 SG_ Pause : 2|1@1+ (1,0) [0|1] "" ICC
BO_ 754 VDC_Event: 8 VDC
 SG_ Ack : 0|1@1+ (1,0) [0|1] "" ICC
BO_ 755 PWC_Status: 8 PWC
 SG_ Level : 0|3@1+ (1,0) [0|7] "" ICC
BO_ 756 Misc: 8 ICC
 SG_ Value : 0|1@1+ (1,0) [0|1] "" VDC
"""


def build_rule(id, request, raw, message, signal, value, **action):
    return {"id": id, "message": "ICC_Request", "match": {request: raw},
            "actions": [{"message": message, "values": {signal: value}, **action}], "sources": SOURCE}


def make_node(service, node_id="vdc", name="VDC"):
    if name == "PWC":
        outputs = {"PWC_Status": {"initial": {"Level": 0}, "period_ms": 20}}
        rules = [build_rule("heat", "Heat", 3, "PWC_Status", "Level", 3)]
    else:
        outputs = {"VDC_Status": {"initial": {"Folded": 0}, "period_ms": 20},
                   "VDC_Event": {"initial": {"Ack": 0}, "send_initial": False}}
        rules = [
            build_rule("fold", "Fold", 2, "VDC_Status", "Folded", 1),
            build_rule("burst", "Burst", 1, "VDC_Event", "Ack", 1, count=3, interval_ms=12),
            build_rule("late", "Fold", 1, "VDC_Event", "Ack", 0, delay_ms=300, count=1),
        ]
    return {"id": node_id, "name": name, "platform": "BE14", "network": "IBUS",
            "dbc_key": service.dbc_key, "receive": ["ICC_Request"], "transmit": outputs,
            "rules": rules, "sources": SOURCE, "ecu": name if name in ("VDC", "PWC") else "VDC"}


def bundle(*nodes):
    return NodeBundle.model_validate({"version": 1, "nodes": list(nodes)})


def save(service, *nodes):
    config = bundle(*nodes)
    preview = service.preview_nodes(config)
    service.commit_nodes(config, preview["revision"])
    return preview


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("ZCAN_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ZCAN_BACKEND", "simulation")
    dbc = tmp_path / "test.dbc"
    dbc.write_text(DBC, encoding="utf-8")
    instance = CanService()
    instance.open("simulation", str(dbc), [0, 1])
    yield instance
    instance.close()


def until(condition, duration=2):
    deadline = time.monotonic() + duration
    while time.monotonic() < deadline:
        if result := condition():
            return result
        time.sleep(.01)
    pytest.fail("timed out waiting for CAN state")


def inject(service, values, *, channel=0, received=True, extended=False):
    device = service.device
    definition = device.db.get_message_by_name("ICC_Request")
    payload = definition.encode({"Fold": 0, "Heat": 0, "Burst": 0} | values)
    with device._io_lock:
        device._backend._frames.append(Message(arbitration_id=definition.frame_id, channel=channel,
                                              is_extended_id=extended, is_rx=received, data=payload))


def tx(service, frame_id, raw, *, channel=0):
    with service.lock:
        return [frame for frame in service.frames if frame["arbitration_id"] == frame_id
                and frame["channel"] == channel and not frame["is_rx"] and frame["data"][0] == raw]


def events(service, id, rule):
    runtime = next(item["runtime"] for item in service.node_profiles() if item["id"] == id)
    return [item for item in runtime["events"] if item["kind"] == "match" and item["rule"] == rule]


def test_merge_conflicts_dependencies_idempotency_and_atomic_commit(service):
    save(service, make_node(service))
    incoming = make_node(service, "alternate")
    incoming["name"] = " VDC "
    incoming["rules"] = [
        build_rule("alias", "Fold", 2, "VDC_Status", "Folded", 1),
        build_rule("unfold", "Fold", 1, "VDC_Status", "Folded", 2),
        build_rule("wrong", "Fold", 2, "VDC_Status", "Folded", 3),
        {**build_rule("depends", "Fold", 0, "VDC_Status", "Folded", 0), "cancel_rules": ["wrong"]},
    ]
    incoming["transmit"]["VDC_Event"]["period_ms"] = 60
    original = service.export_nodes(None)
    preview = service.preview_nodes(bundle(incoming))
    assert {item["kind"] for item in preview["report"]} == {"added", "deduplicated", "excluded"}
    assert any("depends" in item["detail"] for item in preview["report"] if item["kind"] == "excluded")
    assert service.export_nodes(None) == original
    service.start_node("vdc", 0)
    with pytest.raises(ValueError, match="关闭运行"):
        service.commit_nodes(bundle(incoming), preview["revision"])
    service.stop_node("vdc")
    with patch("app.can_nodes.Path.replace", side_effect=OSError("storage failed")):
        with pytest.raises(OSError, match="storage failed"):
            service.commit_nodes(bundle(incoming), preview["revision"])
    assert service.export_nodes(None) == original
    service.commit_nodes(bundle(incoming), preview["revision"])
    merged = service.export_nodes(["vdc"])
    assert len(merged.nodes) == 1
    assert {rule.id for rule in merged.nodes[0].rules} == {"fold", "burst", "late", "unfold"}
    assert merged.nodes[0].transmit["VDC_Event"].period_ms is None
    with pytest.raises(ValueError, match="重新预览"):
        service.commit_nodes(bundle(incoming), preview["revision"])
    save(service, incoming)
    save(service, *[node.model_dump() for node in merged.nodes])
    assert service.export_nodes(None) == merged
    incompatible = {**incoming, "dbc_key": "f" * 64}
    with pytest.raises(ValueError, match="指纹"):
        service.preview_nodes(bundle(incompatible))


def test_two_nodes_rx_repeat_burst_and_cleanup(service):
    save(service, make_node(service), make_node(service, "pwc", "PWC"))
    service.start_node("vdc", 0)
    inject(service, {"Fold": 2, "Heat": 3}, received=False)
    inject(service, {"Fold": 2}, channel=1)
    inject(service, {"Fold": 2}, extended=True)
    until(lambda: len(service.frames) >= 4)
    assert not events(service, "vdc", "fold")
    inject(service, {"Fold": 2, "Heat": 3})
    inject(service, {"Fold": 2, "Heat": 3})
    until(lambda: tx(service, 753, 1))
    assert len(events(service, "vdc", "fold")) == 1
    assert not events(service, "pwc", "heat")
    service.start_node("pwc", 0)
    inject(service, {"Fold": 0, "Heat": 3, "Burst": 1})
    until(lambda: tx(service, 755, 3) and len(tx(service, 754, 1)) == 3)
    inject(service, {"Fold": 2})
    until(lambda: len(events(service, "vdc", "fold")) == 2)
    inject(service, {"Fold": 1})
    until(lambda: events(service, "vdc", "late"))
    service.stop_node("vdc")
    before = len(tx(service, 755, 3))
    time.sleep(.35)
    assert len(tx(service, 754, 1)) == 3
    assert not tx(service, 754, 0)
    assert len(tx(service, 755, 3)) > before
    assert service.device.periodic_payload("VDC_Status", 0) is None
    dbc = service.dbc_path
    service.close()
    service.open("simulation", str(dbc), [0])
    assert all(node["runtime"]["state"] == "stopped" for node in service.node_profiles())
    service.start_node("vdc", 0)
    until(lambda: tx(service, 753, 0))


def test_send_wake_ui_and_competing_nodes(service):
    save(service, make_node(service), make_node(service, "another", "Alternate"))
    kwargs = {"can_fd": False, "cycle_time": 20}
    service.send_msg_by_name(0, "VDC_Status", {"Folded": 0}, **kwargs)
    with pytest.raises(ValueError, match="手动"):
        service.start_node("vdc", 0)
    service.break_msg_by_name(0, "VDC_Status")
    service.start_wake(0, {"VDC_Status": {"Folded": 0}})
    with pytest.raises(ValueError, match="唤醒"):
        service.start_node("vdc", 0)
    service.stop_wake()
    service.start_wake(0, {"Misc": {"Value": 0}})
    service.start_node("vdc", 0)
    for action in (
        lambda: service.send_msg_by_name(0, "VDC_Status", {"Folded": 0}, **kwargs),
        lambda: service.break_msg_by_name(0, "VDC_Status"),
        lambda: service.pulse_message(0, "VDC_Status", {"Folded": 0}, 1, can_fd=False),
        lambda: service.trigger_message(0, "VDC_Status", {"Folded": 0}, fd_brs=False, stop_after=True, **kwargs),
        lambda: service.prepare_ui_run([("can_send_once", {"dbcKey": service.dbc_key, "channel": 0,
                                                         "message": "VDC_Status", "signals": {"Folded": 0}})]),
        lambda: service.start_wake(0, {"VDC_Status": {"Folded": 0}}),
        lambda: service.start_node("another", 0),
    ):
        with pytest.raises(ValueError, match="节点.*VDC"):
            action()
    with pytest.raises(ValueError, match="唤醒冲突"):
        service.start_wake(0, {"Misc": {"Value": 1}, "VDC_Status": {"Folded": 0}}, update=True)
    until(lambda: service.device.periodic_payload("Misc", 0) == bytes(8))
    service.send_msg_by_name(0, "ICC_Request", {"Fold": 0}, **kwargs)
    service.send_msg_by_name(1, "VDC_Status", {"Folded": 2}, **kwargs)
    service.stop_node("vdc")
    service.send_msg_by_name(0, "VDC_Status", {"Folded": 2}, **kwargs)
    service.break_msg_by_name(0, "VDC_Status")

    def start(id):
        try:
            service.start_node(id, 0)
        except ValueError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(start, ["vdc", "another"])) == 1


def test_http_contract(service):
    app = FastAPI()
    app.state.can = service
    app.include_router(router)
    client = TestClient(app)
    data = bundle(make_node(service)).model_dump()
    pending = client.post("/api/can/nodes/import/preview", json=data)
    assert pending.status_code == 200, pending.text
    assert client.get("/api/can/nodes").json() == []
    commit = client.post("/api/can/nodes/import/commit",
                         json={"bundle": data, "revision": pending.json()["revision"]})
    assert commit.status_code == 200, commit.text
    assert client.post("/api/can/nodes/export", json={"ids": ["vdc"]}).json() == data
    assert client.post("/api/can/nodes/start", json={"id": "vdc", "channel": 0}).json()[0]["runtime"]["state"] == "running"
    assert client.post("/api/can/nodes/stop", json={"id": "vdc"}).json()[0]["runtime"]["state"] == "stopped"


def test_node_initial_values_round_trip(service):
    save(service, make_node(service))
    app = FastAPI()
    app.state.can = service
    app.include_router(router)
    client = TestClient(app)
    url = "/api/can/nodes/initial"

    def read():
        result = client.get(url, params={"id": "vdc"})
        assert result.status_code == 200, result.text
        return result.json()

    def update(revision, changes):
        return client.post(url, json={"id": "vdc", "revision": revision, "changes": changes})

    initial = read()
    signal = initial["messages"][0]["signals"][0]
    assert signal == {"name": "Folded", "value": "0", "default": "0", "active": True, "choice": None}

    invalid = update(initial["revision"], {"VDC_Status": {"Folded": "0x2", "Pause": "0x4"}})
    assert invalid.status_code == 400
    assert read() == initial
    assert update(initial["revision"], {"ICC_Request": {"Fold": "2"}}).status_code == 400

    changed = update(initial["revision"], {"VDC_Status": {"Folded": "0x2"}})
    assert changed.status_code == 200, changed.text
    current = changed.json()
    assert current["messages"][0]["signals"][0]["value"] == "2"
    assert update(initial["revision"], {"VDC_Status": {"Folded": "3"}}).status_code == 400
    assert service.export_nodes(["vdc"]).nodes[0].transmit["VDC_Status"].initial["Folded"] == 2

    service.start_node("vdc", 0)
    until(lambda: tx(service, 753, 2))
    assert not read()["editable"]
    assert update(current["revision"], {"VDC_Status": {"Folded": "3"}}).status_code == 400
    service.stop_node("vdc")

    dbc = service.dbc_path
    service.close()
    reset = update(current["revision"], {"VDC_Status": {"Folded": None}})
    assert reset.status_code == 200, reset.text
    assert reset.json()["messages"][0]["signals"][0]["value"] is None
    service.open("simulation", str(dbc), [0])
    service.start_node("vdc", 0)
    until(lambda: tx(service, 753, 0))


def test_be14_pending_rule_preserves_unrepresentable_spec_value(service):
    path = BE14 / "BE14-pending-rules.json"
    pending = Rule.model_validate(json.loads(path.read_text())["rules"][0])
    assert pending.match == {"DrvrSeatBedModSwt": 5}
    assert pending.actions[0].values == {"DrvrSeatBedPauseSts": 4}
    frame = service.device.db.get_message_by_name("VDC_Status")
    with pytest.raises(ValueError, match="超出 1 位"):
        encode_frame(frame, {"Pause": 4})
    included = NodeBundle.model_validate_json((BE14 / "BE14-VDC.nodes.json").read_bytes())
    assert pending.id not in {rule.id for node in included.nodes for rule in node.rules}


def test_recent_hardware_rx_blocks_reservation(service):
    save(service, make_node(service))
    with service.lock:
        service.backend = "hardware"
    with service.device._io_lock:
        service.device._backend._frames.append(Message(arbitration_id=753, channel=0,
                                                        is_extended_id=False, is_rx=True, data=bytes(8)))
    until(lambda: (0, 753, False) in service._recent_rx)
    with pytest.raises(ValueError, match="同 ID 的 RX 帧"):
        service.start_node("vdc", 0)
    assert service.device.periodic_payload("VDC_Status") is None
    service.start_node("vdc", 1)


def test_be14_profiles_against_supplied_dbc(tmp_path, monkeypatch):
    import os

    if not (path := os.environ.get("BE14_NODE_TEST_DBC")):
        pytest.skip("set BE14_NODE_TEST_DBC to validate the supplied BE14 DBC")
    monkeypatch.setenv("ZCAN_DATA_DIR", str(tmp_path))
    instance = CanService()
    instance.open("simulation", path, [0])
    try:
        device = instance.device
        request = device.db.get_message_by_name("ICC_0x321")
        node_id = "be14-ibus-vdc"

        def request_frame(**signals):
            values = {signal.name: 0 for signal in request.signals}
            window_idle = {key: 0xFE for key in values if key.endswith("WinPosnSet")}
            payload = request.encode(values | window_idle | signals, scaling=False, strict=False)
            return Message(arbitration_id=0x321, channel=0, is_fd=True,
                           is_extended_id=False, bitrate_switch=True, is_rx=True, data=payload)

        def request_value(**signals):
            with device._io_lock:
                device._backend._frames.append(request_frame(**signals))

        def saw_feedback(message, signal, raw, after=0):
            definition = device.db.get_message_by_name(message)
            with instance.lock:
                frames = [f for f in instance.frames if f["arbitration_id"] == definition.frame_id and f["sequence"] > after
                          and not f["is_rx"] and f["is_fd"] and f["bitrate_switch"]]
            return any(definition.decode(bytes(f["data"]), scaling=False,
                                         decode_choices=False)[signal] == raw for f in frames)

        def import_file(filename):
            data = NodeBundle.model_validate_json((BE14 / filename).read_bytes())
            preview = instance.preview_nodes(data)
            instance.commit_nodes(data, preview["revision"])
            assert instance.export_nodes(None).nodes[0].id == node_id
            return preview

        import_file("BE14-VDC-headlamp.nodes.json")
        instance.start_node(node_id, 0)
        until(lambda: saw_feedback("VDC_0x2D2", "BDCExtrLampSts", 1))
        for value in (2, 3, 4, 1):
            with instance.lock:
                cursor = instance.seq
            for _ in range(3):
                request_value(ICCExtrLampSwt=value)
            request_value(ICCExtrLampSwt=0)
            until(lambda: saw_feedback("VDC_0x2D2", "BDCExtrLampSts", value, cursor))
            assert len(events(instance, node_id, f"headlamp-{value}")) == 1
        instance.stop_node(node_id)
        assert device.periodic_payload("VDC_0x2D2") is None

        preview = import_file("BE14-VDC.nodes.json")
        assert len([item for item in preview["report"]
                    if item["kind"] == "deduplicated" and "headlamp-" in item["detail"]]) == 4
        config = instance.export_nodes(None).nodes[0]
        supplied = NodeBundle.model_validate_json((BE14 / "BE14-VDC.nodes.json").read_bytes()).nodes[0]
        assert {rule.id for rule in config.rules} == {rule.id for rule in supplied.rules}
        assert not any(item["kind"] == "excluded" for item in preview["report"])
        instance.start_node(node_id, 0)
        request_value(MirrFadeReq=2, SteWhlheatCmd=3)
        until(lambda: saw_feedback("VDC_0x2F1", "ElecReviewMirrFoldSts", 1)
              and saw_feedback("VDC_0x2D2", "SteerWhlHeatSts", 3))
        request_value(SteWhlheatCmd=4)
        request_value(SteWhlheatCmd=0)
        until(lambda: saw_feedback("VDC_0x2D2", "SteerWhlHeatSts", 4))
        response = device.db.get_message_by_name("VDC_0x2D2")
        payload = device.periodic_payload("VDC_0x2D2")
        assert response.decode(payload, scaling=False, decode_choices=False)["SteerWhlHeatSts"] == 4
        request_value(FrntLeWinPosnSet=120)
        until(lambda: saw_feedback("VDC_0x2D0", "BDCFrntLeWinPosn", 120))
        request_value(FrntLeWinPosnSet=200)
        until(lambda: saw_feedback("VDC_0x2D0", "BDCFrntLeWinPosn", 200))
        request_value(FrntLeWinPosnSet=0xFE)
        request_value(FrntLeWinPosnSet=0xFF)
        request_value(ICC_DrvrSeatHeiAdjReq=1)
        request_value(ICC_DrvrSeatHeiAdjReq=1)
        until(lambda: saw_feedback("VDC_DSMC_0x3EA", "DrvrSeatHeiAdjPosn", 20))
        until(lambda: saw_feedback("VDC_DSMC_0x325", "DrvrSeatHeiAdjSwtSts", 1))
        with instance.lock:
            released_after = instance.seq
        request_value(ICC_DrvrSeatHeiAdjReq=0)
        until(lambda: saw_feedback("VDC_DSMC_0x325", "DrvrSeatHeiAdjSwtSts", 0, released_after))
        assert len(events(instance, node_id, "window-FrntLe")) == 2

        ambient_cmd = device.db.get_message_by_name("ICC_0x3FE")
        colors = {signal.name: 0 for signal in ambient_cmd.signals}
        color = ambient_cmd.encode(colors | {"ICC_ALClrCstmSet": 256}, scaling=False, strict=False)
        with device._io_lock:
            device._backend._frames.append(Message(arbitration_id=ambient_cmd.frame_id, channel=0,
                                                    is_extended_id=ambient_cmd.is_extended_frame,
                                                    is_fd=ambient_cmd.is_fd, is_rx=True, data=color))
        until(lambda: saw_feedback("VDC_AL_0x3E8", "ALClrCstmSts", 256))

        def seat_statuses(after, front_value, front_seat_value):
            with instance.lock:
                frames = [f for f in instance.frames if f["sequence"] > after and not f["is_rx"]]
            driver = device.db.get_message_by_name("VDC_DSMC_0x325")
            passenger = device.db.get_message_by_name("VDC_DSMC_0x51C")
            driver_frames = [driver.decode(bytes(f["data"]), scaling=False, decode_choices=False)
                             for f in frames if f["arbitration_id"] == driver.frame_id]
            passenger_frames = [passenger.decode(bytes(f["data"]), scaling=False, decode_choices=False)
                                for f in frames if f["arbitration_id"] == passenger.frame_id]
            common = [f for f in driver_frames if f["FronSeatBedModSts"] == front_value
                      and f["DrvrSeatBedModSts"] == front_value]
            passenger_matching = [f for f in passenger_frames if f["PassSeatBedModSts"] == front_value]
            return (sum(f["FronSeatBedStsFb"] == front_seat_value for f in common),
                    any(f["FronSeatBedStsFb"] == 0 for f in common),
                    bool(passenger_matching),
                    all(f["DrvrSeatBedStsFb"] == 0 for f in driver_frames),
                    all(f["PassSeatBedStsFb"] == 0 for f in passenger_frames))

        for command, mode, success, timeout in ((1, 2, 1, 7), (2, 0, 3, 2)):
            with instance.lock:
                after = instance.seq
            for _ in range(3):
                request_value(FronSeatBedModSwt=command)
            request_value(FronSeatBedModSwt=0)
            expected = (3, True, True, True, True)
            until(lambda: seat_statuses(after, mode, success) == expected, duration=timeout)

        instance.stop_node(node_id)

        pending = Rule.model_validate(json.loads((BE14 / "BE14-pending-rules.json").read_text())["rules"][0])
        runtime = NodeRuntime(config.model_copy(update={"rules": [pending]}), 0, validate_dbc(config, device.db))
        runtime.values["VDC_DSMC_0x325"]["DrvrSeatBedPauseSts"] = 1
        frame = {"sequence": 1, **device._frame_info(request_frame(DrvrSeatBedModSwt=5))}
        runtime.on_frame(frame, time.monotonic())
        assert runtime.pending[0].action.values == {"DrvrSeatBedPauseSts": 4}
        with pytest.raises(ValueError, match="超出 1 位"):
            encode_frame(device.db.get_message_by_name("VDC_DSMC_0x325"), runtime.pending[0].action.values)
    finally:
        instance.close()
