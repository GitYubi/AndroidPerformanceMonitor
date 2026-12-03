from collections import deque
from pathlib import Path
from struct import pack
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from can import Message
from fastapi import FastAPI
from fastapi.testclient import TestClient
from usb.core import USBError

from app.can_node_config import NodeBundle
from app.can_service import CanService, router
from can_adapters import hirain, hirain_macos as mac
from can_adapters.hirain_macos import _UsbTransport


class FakeTransport:
    def __init__(self):
        self.requests = []
        self.replies = deque()
        self.drop = set()
        self.online = True
        self.closed = False

    def write(self, body, token):
        if not self.online:
            raise USBError("device disconnected", error_code=-4)
        self.requests.append((body, token))
        tag = body[:2]
        if body in self.drop or tag == b"\x01\x08":
            return
        payload = {b"\x01\x06": bytes.fromhex("01 00 01 01 01 03 01 04"), b"\x01\x16": b""}
        self.replies.append(mac._Service(tag + payload.get(tag, b"\x00\x01\x00\x00"), token, 0))

    def read(self, _timeout_ms):
        replies = list(self.replies)
        self.replies.clear()
        return replies

    def is_online(self):
        return self.online

    def close(self):
        self.closed = True


class HirainMacTest(unittest.TestCase):
    def setUp(self):
        self.usb = FakeTransport()
        self.enterContext(patch.object(hirain.platform, "system", return_value="Darwin"))
        self.enterContext(patch.object(mac, "_candidate_devices", return_value=[("VCI", object())]))
        self.enterContext(patch.object(mac, "_UsbTransport", return_value=self.usb))
        self.enterContext(patch.object(mac, "COMMAND_TIMEOUT", .01))

    @staticmethod
    def frame(channel=2, data=bytes(range(64)), frame_id=0x271):
        return Message(channel=channel, arbitration_id=frame_id, is_extended_id=False, data=data,
                       is_fd=True, bitrate_switch=True, is_rx=False, check=True)

    def open_node_service(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", {"ZCAN_DATA_DIR": directory, "HIRAIN_BRIDGE_COMMAND": ""}))
        service = CanService()
        dbc = Path(__file__).resolve().parents[2] / "config" / "Example.dbc"
        service.open("hirain", dbc, [0, 2], device_id="VCI")
        self.addCleanup(service.close)
        return service

    def install_node(self, service):
        source = {"document": "DBC fixture", "location": "Example.dbc"}
        config = NodeBundle.model_validate({"version": 1, "nodes": [{
            "id": "demo", "name": "Demo", "platform": "Test", "network": "CAN",
            "dbc_key": service.dbc_key, "receive": ["TestClassicA"], "sources": [source],
            "transmit": {
                "TestButtons": {"initial": {"HeldButton": 0}, "period_ms": 50, "brs": True},
                "TestNetwork": {"initial": {"Value": 3}, "period_ms": 100, "brs": True},
            },
            "rules": [
                {"id": "hold", "message": "TestClassicA", "match": {"Value": 1}, "trigger": "every",
                 "sources": [source], "actions": [{"message": "TestButtons", "values": {"HeldButton": 1}}]},
                {"id": "burst", "message": "TestClassicA", "match": {"Value": 2}, "sources": [source],
                 "actions": [{"message": "TestButtons", "values": {"PressA": 1}, "count": 2,
                              "interval_ms": 10, "restore": {"PressA": 0}}]},
            ],
        }, {
            "id": "second", "name": "Second", "platform": "Test", "network": "CAN",
            "dbc_key": service.dbc_key, "receive": [], "sources": [source], "rules": [],
            "transmit": {"TestSpeed": {"initial": {}, "period_ms": 100}},
        }]})
        preview = service.preview_nodes(config)
        service.commit_nodes(config, preview["revision"])

    def test_node_rx_updates_hardware_periods_and_stops_only_its_own_frames(self):
        service = self.open_node_service()
        self.install_node(service)
        service.send_msg_by_name(2, "TestFast", {"Value": 1}, fd_brs=True, cycle_time=200)
        service.start_node("demo", 2)
        service.start_node("second", 2)
        self.assertEqual({row["runtime"]["state"] for row in service.node_profiles()}, {"running"})

        def receive(value, *, channel=2, rx=True):
            body = b"\x09\x0b" + pack("<BIIB", channel, 6, 512, 0x88 if rx else 8)
            with service.device._io_lock:
                self.usb.replies.append(mac._Service(body + bytes([value]) + bytes(7), 0, 0))

        def wait_for(condition):
            for _ in range(200):
                if condition():
                    return
                time.sleep(.01)
            self.fail("node did not reach the expected state")

        def node_commands():
            return [body for body, _ in self.usb.requests
                    if body[:2] in (mac._SEND, mac._PERIODIC) and body[4:8] == pack("<I", 647)]

        self.assertEqual([(cmd[8:10], cmd[11]) for cmd in node_commands()], [(b"\x32\x00", 0)])
        receive(1, channel=0)
        receive(1, rx=False)
        wait_for(lambda: service.seq >= 2)
        self.assertEqual(len(node_commands()), 1)
        receive(1)
        wait_for(lambda: len(node_commands()) == 2)
        self.assertEqual(node_commands()[-1][10:12], b"\x68\x04")
        receive(1)
        wait_for(lambda: service.seq >= 4)
        self.assertEqual(len(node_commands()), 2)
        receive(2)
        wait_for(lambda: len(node_commands()) == 6)
        update, disable, first, second, restore = node_commands()[1:]
        self.assertEqual([body[:2] for body in (update, disable, first, second, restore)],
                         [mac._PERIODIC, mac._PERIODIC, mac._SEND, mac._SEND, mac._PERIODIC])
        self.assertEqual((disable[8:10], first[9], second[9], restore[11]), (bytes(2), 5, 5, 4))
        service.stop_node("demo")
        slots = service.device._backend._periodic.values()
        self.assertEqual({(frame.channel, frame.arbitration_id) for frame in slots}, {(2, 560), (2, 453)})
        self.assertEqual(service.node_profiles()[0]["runtime"]["state"], "stopped")
        self.assertEqual(service.node_profiles()[1]["runtime"]["state"], "running")

    def test_node_checks_hardware_limits_before_any_frame(self):
        service = self.open_node_service()
        self.install_node(service)
        service.send_msg_by_name(2, "TestFast", {"Value": 1}, fd_brs=True, cycle_time=200)
        before = list(self.usb.requests)
        with patch.object(service.device._backend, "max_period_ms", 75):
            with self.assertRaisesRegex(ValueError, "TestNetwork.*周期超出"):
                service.start_node("demo", 2)
        self.assertEqual(self.usb.requests, before)
        with patch.object(mac.MacHirainCanBackend, "periodic_slots", 2):
            with self.assertRaisesRegex(ValueError, "硬件定时槽不足"):
                service.start_node("demo", 2)
            self.assertEqual(self.usb.requests, before)
            self.assertEqual(service.nodes.owners, {})

    def test_node_can_disable_brs_for_one_run_without_changing_config(self):
        service = self.open_node_service()
        self.install_node(service)
        app = FastAPI()
        app.state.can = service
        app.include_router(router)
        with TestClient(app) as client:
            response = client.post("/api/can/nodes/start", json={"id": "demo", "channel": 2, "disable_brs": True})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()[0]["runtime"]["disable_brs"])
            requests = [body for body, _ in self.usb.requests if body.startswith(mac._PERIODIC)]
            self.assertEqual([body[10] for body in requests], [0x48, 0x49])
            self.assertTrue(all(tx.brs for tx in service.export_nodes(["demo"]).nodes[0].transmit.values()))
            self.assertEqual(client.post("/api/can/nodes/stop", json={"id": "demo"}).status_code, 200)
            self.assertEqual(client.post("/api/can/nodes/start", json={"id": "demo", "channel": 2}).status_code, 200)
            requests = [body for body, _ in self.usb.requests if body.startswith(mac._PERIODIC)]
            self.assertEqual([body[10] for body in requests[-2:]], [0x68, 0x69])

    def test_platform_entry_uses_usb_and_maps_physical_channels(self):
        with patch.object(hirain, "_sdk", side_effect=AssertionError("macOS must use USB")):
            device, = hirain.discover()
            self.assertEqual(device["model"], "TestBase VCI V0420")
            self.assertEqual([(ch["number"], ch["hardware_channel"]) for ch in device["channels"]],
                             [(0, 1), (1, 2), (2, 3), (3, 4)])
            backend = hirain.open_backend(device["device_id"])
        self.addCleanup(backend.close)
        self.assertEqual(backend.firmware, (3, 1, 4))
        backend.open_channel(2)
        self.assertEqual(backend.channels, (2,))
        self.assertEqual([body.hex() for body, _ in self.usb.requests],
                         ["0106", "010d0201", "011602010001043f1001040f04", "090a010201"])
        backend.close()
        self.assertEqual([body.hex() for body, _ in self.usb.requests[-3:]],
                         ["090a010200", "010d0200", "0108"])
        self.assertFalse(backend.is_online())
        self.assertTrue(self.usb.closed)

    def test_service_stream_uses_captured_framing(self):
        first = bytes.fromhex("0a 00 01 06 01 00 01 01 01 03 01 04 00 00 00 00 00 00 00 00")
        second = bytes.fromhex("06 00 05 02 ad 05 b2 19 10 d5 14 00 00 00 00 00")
        stream = mac._ServiceStream()
        raw = first + second
        records = []
        for offset in range(0, len(raw), 3):
            records.extend(stream.feed(raw[offset:offset + 3]))
        self.assertEqual(records, [mac._Service(first[2:12], 0, 0), mac._Service(second[2:8], 0x14D510, 0)])
        self.assertEqual(mac._pack_service(records[1].body, records[1].token), second)
        with self.assertRaisesRegex(RuntimeError, "长度无效"):
            stream.feed(b"\x00\x00")

    def test_trace_flags_and_timestamps(self):
        backend = hirain.open_backend("VCI")
        self.addCleanup(backend.close)
        backend.open_channel(0)
        trace = bytes.fromhex("09 0b 00 c5 01 00 00 34 c6 b1 19 e8 29 09 ff ff 26 01 00 00")
        echo = trace[:11] + bytes([trace[11] & 0x7F]) + trace[12:]
        error = bytes.fromhex("68 01 5b 81 46 1f 01 00 00 05")
        classic = bytes.fromhex("09 0b 00 23 01 00 80 35 c6 b1 19 82 03 04")
        self.usb.replies.extend(mac._Service(body, 0, 0) for body in (trace, error, classic, echo, trace[:-1]))
        received, reported_error, received_classic, transmitted = backend.poll(5)
        self.assertEqual(received.arbitration_id, 0x1C5)
        self.assertTrue(received.is_rx and received.is_fd and received.bitrate_switch)
        self.assertEqual(bytes(received.data), trace[12:])
        self.assertTrue(reported_error.is_error_frame)
        self.assertEqual(reported_error.channel, 0)
        self.assertEqual(reported_error.data, b"\x05")
        self.assertTrue(received_classic.is_rx and received_classic.is_extended_id)
        self.assertFalse(received_classic.is_fd)
        self.assertEqual(received_classic.arbitration_id, 0x123)
        self.assertFalse(transmitted.is_rx or transmitted.is_error_frame)
        self.assertEqual(transmitted.data, received.data)
        self.assertAlmostEqual(received_classic.timestamp - received.timestamp, 1e-6, places=6)
        clock = mac._Timestamp()
        start = clock.convert(0xFFFFFFF0)
        self.assertAlmostEqual(clock.convert(0x10) - start, 0.000032, places=6)
        self.assertAlmostEqual(clock.convert(0xFFFFFFF8) - start, 0.000008, places=6)

    def test_send_and_periodic_update_stop_use_the_same_can_id(self):
        backend = hirain.open_backend("VCI")
        self.addCleanup(backend.close)
        backend.open_channel(2)
        message = self.frame()
        backend.send(message)
        self.assertEqual(self.usb.requests[-1], (bytes.fromhex("05 02 02 01 71 02 00 00 6f") + message.data, 1))
        backend.set_periodic(message, 0, 100, enabled=True)
        updated = self.frame(data=bytes(reversed(message.data)))
        backend.set_periodic(updated, 0, 150, enabled=True)
        with self.assertRaisesRegex(ValueError, "同一 CAN ID"):
            backend.set_periodic(updated, 1, 150, enabled=True)
        with self.assertRaisesRegex(ValueError, "更换 CAN ID"):
            backend.set_periodic(self.frame(frame_id=0x123), 0, 100, enabled=True)
        backend.set_periodic(message, 0, 150, enabled=False)
        prefix = bytes.fromhex("05 01 02 01 71 02 00 00")
        self.assertEqual([body for body, _ in self.usb.requests[-3:]],
                         [prefix + b"\x64\x00\x6f" + message.data,
                          prefix + b"\x96\x00\x6f" + updated.data,
                          prefix + b"\x00\x00\x6f" + updated.data])
        backend.close()
        self.assertEqual(self.usb.requests[-4][0], bytes.fromhex("05 08 02 00"))

    def test_failed_usb_ack_still_attempts_to_disable_the_port(self):
        backend = hirain.open_backend("VCI")
        self.addCleanup(backend.close)
        backend.open_channel(2)
        message = self.frame()
        self.usb.drop.add(mac._encode_can(message, 100))
        self.usb.replies.extend([
            mac._Service(bytes.fromhex("68 01 5b 81 46 1f 03 00 00 05"), 0, 0),
            mac._Service(bytes.fromhex("68 01 5c 81 46 1f 01 00 00 03"), 0, 0),
        ])
        with self.assertRaisesRegex(RuntimeError, "回包超时.*1 条总线错误.*0x05"):
            backend.set_periodic(message, 0, 100, enabled=True)
        self.assertEqual([frame.data for frame in backend.poll(2)], [b"\x05"])
        self.usb.drop.update((bytes.fromhex("05 08 02 00"), bytes.fromhex("09 0a 01 02 00")))
        with self.assertRaisesRegex(RuntimeError, "清除发送设置.*停止跟踪"):
            backend.close()
        self.assertEqual([body.hex() for body, _ in self.usb.requests[-4:]],
                         ["05080200", "090a010200", "010d0200", "0108"])
        self.assertEqual(backend.channels, ())
        self.assertTrue(self.usb.closed)

    def test_failed_port_close_can_be_retried_and_unplug_releases_resources(self):
        backend = hirain.open_backend("VCI")
        self.addCleanup(backend.close)
        backend.open_channel(2)
        self.usb.drop.add(bytes.fromhex("01 0d 02 00"))
        with self.assertRaisesRegex(RuntimeError, "关闭待确认"):
            backend.close()
        self.assertEqual(backend.channels, (2,))
        self.assertTrue(backend.is_online())
        self.usb.online = False
        self.assertFalse(backend.is_online())
        self.usb.requests.clear()
        backend.close()
        self.assertEqual(self.usb.requests, [])
        self.assertTrue(self.usb.closed)
        self.assertEqual(backend.channels, ())

    def test_removal_between_port_and_device_close_releases_without_retry(self):
        backend = hirain.open_backend("VCI")
        self.addCleanup(backend.close)
        backend.open_channel(2)
        write = self.usb.write

        def unplug_after_port_close(body, token):
            if body == b"\x01\x08":
                self.usb.online = False
            write(body, token)

        with patch.object(self.usb, "write", side_effect=unplug_after_port_close):
            backend.close()
        self.assertTrue(self.usb.closed)
        self.assertEqual(backend.channels, ())

    def test_darwin_usb_errors_distinguish_removed_device_from_live_device(self):
        device = Mock(bus=1, address=6)
        device.get_active_configuration.return_value.bConfigurationValue = 1
        with patch("usb.util.claim_interface"), patch.object(mac, "_libusb_backend", return_value=object()), \
                patch("usb.core.find") as find:
            transport = _UsbTransport(device)
            device.ctrl_transfer.return_value = [1]
            self.assertTrue(transport.is_online())
            for code in (-1, -9):
                with self.subTest(code=code):
                    device.ctrl_transfer.side_effect = USBError("Darwin USB failure", error_code=code)
                    find.return_value = object()
                    with self.assertRaises(USBError):
                        transport.is_online()
                    find.return_value = None
                    self.assertFalse(transport.is_online())
                    self.assertEqual(find.call_args.kwargs["address"], 6)
            device.ctrl_transfer.side_effect = USBError("device disconnected", error_code=-4)
            find.reset_mock()
            self.assertFalse(transport.is_online())
            find.assert_not_called()
