from collections import deque
import os
from pathlib import Path
from struct import pack, unpack_from
import tempfile
from threading import Event
import unittest
from unittest.mock import MagicMock, Mock, call, patch

from can import Message
from zlg.backend import LoopbackBackend
from zlg.macos_usb import (
    CHANNEL_CONFIG, CHANNEL_CONFIG_60MHZ, MacUsbCanBackend, _RxDecoder, _periodic_payload, _tx_packet,
)
from zlg.paths import ROOT
from zlg.ucfd_identity import RESPONSE, UCFDCommandRejected, crc16, encode_packet, exchange_command
from zlg.zlgcan import zlgCan


class MacUsbWireTests(unittest.TestCase):
    @staticmethod
    def periodic_backend():
        device = MacUsbCanBackend.__new__(MacUsbCanBackend)
        device._opened = True
        device._channels = set()
        device._periodic_channels = set()
        device._pending = deque()
        device._decoder = _RxDecoder()
        device._claimed = False
        device._handle = None
        device._channel_count = 2
        device._channel_config = CHANNEL_CONFIG
        device._command = Mock()
        device._read_rx = Mock(return_value=b"")
        device._log = Mock()
        device.continuous_rx = False
        device.send = Mock(side_effect=AssertionError("Hardware timing must not send from the host."))
        return device

    def test_usb_open_uses_reported_model_and_hardware_capabilities(self):
        for version, product, model, hardware, firmware, ports, timing in (
            (0x0113, (0x3068, 0x0009), "USBCANFD-200U", 0x0300, 0x0209, 2, CHANNEL_CONFIG),
            (0x0119, (0x3068, 0x0009), "USBCANFD-200U", 0x0300, 0x0235, 2, CHANNEL_CONFIG),
            (0x010f, (0x04cc, 0x1240), "USBCANFD-100U", 0x0200, 0x0210, 1, CHANNEL_CONFIG_60MHZ),
        ):
            with self.subTest(model=model, version=version):
                device = self.periodic_backend()
                device._opened = False
                device._usb = Mock()
                reference = object()
                handle = object()
                device._usb.enumerate_devices.return_value = [reference]
                device._usb.get_device_descriptor.return_value = Mock(idVendor=product[0], idProduct=product[1])
                device._usb.open_device.return_value = handle
                device._usb.get_configuration.return_value = 1
                endpoints = [Mock(bEndpointAddress=address, bmAttributes=2) for address in (1, 2, 129, 130, 131, 132)]
                config = MagicMock(bConfigurationValue=1)
                interface = MagicMock(bInterfaceClass=0xff)
                config.__getitem__.return_value = interface
                interface.__iter__.return_value = iter(endpoints)
                with patch("zlg.macos_usb.query_version", return_value=version), \
                        patch("zlg.macos_usb.query_identity", return_value=(model, hardware, firmware, 0, ports, 0)):
                    device._open(Mock(return_value={0: config}))
                try:
                    self.assertTrue(device.is_online())
                    self.assertEqual(device._channel_count, ports)
                    device._command.assert_called_once_with(0x01)
                    device.open_channel(0)
                    self.assertIn(call(0x11, 0, timing), device._command.call_args_list)
                    with self.assertRaisesRegex(ValueError, "通道必须"):
                        device.open_channel(ports)
                finally:
                    device.close()
                device._usb.release_interface.assert_called_once_with(handle, 0)

    def test_optional_tx_timeout_rejection_does_not_mask_other_usb_failures(self):
        for error in (UCFDCommandRejected(0x44, 1), UCFDCommandRejected(0x44, 2), RuntimeError("CRC")):
            with self.subTest(error=error):
                device = self.periodic_backend()

                def command(opcode, *_args, **_kwargs):
                    if opcode == 0x44:
                        raise error

                device._command.side_effect = command
                if isinstance(error, UCFDCommandRejected) and error.status == 1:
                    device.open_channel(0)
                    self.assertEqual(device.channels, (0,))
                    device._command.assert_called_with(0x12, 0)
                else:
                    with self.assertRaisesRegex(RuntimeError, str(error).rstrip(".")):
                        device.open_channel(0)
                    self.assertEqual(device.channels, ())
                    device._command.assert_called_with(0x13, 0)

    def test_hardware_periodic_classic_and_fd_payloads(self):
        classic = Message(channel=0, arbitration_id=0x230, is_extended_id=False, data=b"\xa5")
        fd = Message(channel=1, arbitration_id=0x12345, is_extended_id=True,
                     is_fd=True, bitrate_switch=True, data=bytes(range(12)), check=True)
        self.assertEqual(
            _periodic_payload(classic, 0, 10, True),
            bytes.fromhex("64 00 00 00 00 00 00 01 00 00 00 00 30 02 00 00 00 40 00 00 00 00 00 01 a5")
            + bytes(63),
        )
        self.assertEqual(
            _periodic_payload(fd, 99, 20, False),
            bytes.fromhex("c8 00 00 00 00 00 63 00 00 00 00 00 45 23 01 00 10 0a 00 00 00 00 01 0c")
            + bytes(range(12)) + bytes(52),
        )



    def test_hardware_slots_update_trigger_and_stop(self):
        backend = self.periodic_backend()
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ZCAN_DATA_DIR": directory}), \
                patch("zlg.zlgcan.open_backend", return_value=backend):
            device = zlgCan(0, str(ROOT / "config" / "Example.dbc"), hardware_periodic=True)
            try:
                device.chn_open(0)
                backend._command.reset_mock()
                device.single_send(0, "TestButtons", {"HeldButton": 1}, cycle_time=50)
                device.single_send(0, "TestButtons", {"PressB": 1}, cycle_time=50)
                with patch("zlg.zlgcan.time") as clock:
                    self.assertTrue(device.send_timed_trigger(0, "TestButtons", {"PressA": 1}, can_fd=True, fd_brs=True, cycle_time=50, stop_after=True))
                self.assertEqual(clock.sleep.call_args_list, [call(.05), call(.05)])
                commands = [entry.args for entry in backend._command.call_args_list]
                slots = [(unpack_from("<IHBB", p), p[24]) for op, _, p in commands if op == 0x16]
                self.assertEqual(slots, [((500,0,0,1),4),((500,0,0,1),6),((500,0,0,1),7),((500,0,0,1),6),((500,0,0,0),6)])
                self.assertIn(call(0x17, 0, b"\x55"), backend._command.call_args_list)
            finally:
                device.close()

    def test_stopping_node_reapplies_live_slots_on_the_same_channel(self):
        backend = self.periodic_backend()
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ZCAN_DATA_DIR": directory}), \
                patch("zlg.zlgcan.open_backend", return_value=backend):
            device = zlgCan(0, str(ROOT / "config" / "Example.dbc"), hardware_periodic=True)
            try:
                device.chn_open(0)
                device.chn_open(1)
                device.single_send(0, "TestClassicA", {"Value": 9}, can_fd=False, cycle_time=50)
                device.single_send(0, "TestButtons", {"PressA": 1}, cycle_time=50)
                device.single_send(0, "TestClassicB", {"Value": 1}, can_fd=False, cycle_time=100)
                device.single_send(1, "TestClassicA", {"Value": 3}, can_fd=False, cycle_time=50)
                backend._command.reset_mock()

                device.stop_node_frames(0, ["TestButtons", "TestClassicB"])
                updates = [(channel, unpack_from("<IHBB", payload)) for opcode, channel, payload
                           in (entry.args for entry in backend._command.call_args_list) if opcode == 0x16]
                self.assertEqual(updates, [(0, (500, 0, 1, 0)), (0, (1000, 0, 2, 0)), (0, (500, 0, 0, 1))])
                self.assertEqual(device.periodic_payload("TestClassicA", 0)[0], 9)
                self.assertEqual(device.periodic_payload("TestClassicA", 1)[0], 3)
                self.assertIsNone(device.periodic_payload("TestButtons", 0))
            finally:
                device.close()

    def test_wake_update_programs_new_slot_without_rewriting_unchanged_or_manual_tasks(self):
        backend = self.periodic_backend()
        backend.periodic_slots = 3
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ZCAN_DATA_DIR": directory}), \
                patch("zlg.zlgcan.open_backend", return_value=backend):
            device = zlgCan(0, str(ROOT / "config" / "Example.dbc"), hardware_periodic=True)
            try:
                device.chn_open(0)
                initial = {"TestButtons": {"PressA": 1}, "TestClassicA": {"Value": 7}}
                device.start_wake(0, initial)
                device.single_send(0, "TestClassicA", {"Value": 9}, can_fd=False, cycle_time=50)
                backend._command.reset_mock()

                draft = {**initial, "TestSpeed": {"DisplaySpeed": 10}}
                device.start_wake(0, draft, update=True)
                commands = [entry.args for entry in backend._command.call_args_list if entry.args[0] == 0x16]
                self.assertEqual(len(commands), 1)
                _, _, packet = commands[0]
                self.assertEqual(unpack_from("<IHBB", packet), (200, 0, 2, 1))
                self.assertEqual(unpack_from("<I", packet, 12)[0], 0x1C5)
                self.assertEqual(packet[24:32], bytes.fromhex("64 00 00 00 00 00 00 00"))

                backend._command.reset_mock()
                draft["TestButtons"] = {"PressA": 0, "PressB": 1}
                with self.assertRaisesRegex(RuntimeError, "定时任务已满"):
                    device.start_wake(0, {**draft, "TestClassicB": {"Value": 1}}, update=True)
                backend._command.assert_not_called()
                self.assertEqual(device.periodic_payload("TestButtons")[0], 1)
                device.start_wake(0, draft, update=True)
                self.assertEqual(device.periodic_payload("TestButtons")[0], 2)
                device.stop_wake()
                self.assertIsNone(device.periodic_payload("TestSpeed"))
                self.assertEqual(device.periodic_payload("TestClassicA")[0], 9)
            finally:
                device.close()

    def test_uncertain_hardware_reply_stops_channel_and_drops_tasks(self):
        backend = self.periodic_backend()
        dbc = ROOT / "config" / "Example.dbc"
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ZCAN_DATA_DIR": directory}), \
                patch("zlg.zlgcan.open_backend", return_value=backend):
            device = zlgCan(0, str(dbc), hardware_periodic=True)
            self.addCleanup(device.close)
            device.chn_open(0)
            device.single_send(0, "TestClassicA", can_fd=False, cycle_time=10)
            def timeout_on_slot(opcode, _channel=0, _payload=b""):
                if opcode == 0x16:
                    raise OSError("lost slot reply")
            backend._command.side_effect = timeout_on_slot
            with self.assertRaisesRegex(RuntimeError, "已停止通道 0"):
                device.single_send(0, "TestClassicB", can_fd=False, cycle_time=50)
            self.assertEqual(backend._command.call_args_list[-2:], [call(0x17, 0, b"\xaa"), call(0x13, 0)])
            self.assertEqual(device.channels, ())
            self.assertFalse(device.thread_messages)
            device.close()


    def test_hardware_channel_requires_reset_if_stopping_cannot_be_confirmed(self):
        backend = self.periodic_backend()
        dbc = ROOT / "config" / "Example.dbc"
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ZCAN_DATA_DIR": directory}), \
                patch("zlg.zlgcan.open_backend", return_value=backend):
            device = zlgCan(0, str(dbc), hardware_periodic=True)
            self.addCleanup(device.close)
            device.chn_open(0)
            device.single_send(0, "TestClassicA", can_fd=False, cycle_time=10)

            def timeout_on_slot_and_stop(opcode, _channel=0, _payload=b""):
                if opcode in (0x16, 0x13):
                    raise OSError("lost reply")
            backend._command.side_effect = timeout_on_slot_and_stop
            with self.assertRaisesRegex(RuntimeError, "无法确认停发"):
                device.single_send(0, "TestClassicA", state=False)
            self.assertIsNone(device.periodic_payload("TestClassicA"))
            self.assertTrue(device.thread_messages)
            backend._command.reset_mock(side_effect=True)
            with self.assertRaisesRegex(RuntimeError, "定时状态未知"):
                device.single_send(0, "TestClassicB", can_fd=False, cycle_time=50)
            backend._command.assert_not_called()
            device.reset(0)
            self.assertFalse(device.thread_messages)
            device.chn_open(0)
            device.single_send(0, "TestClassicB", can_fd=False, cycle_time=50)
            self.assertIsNotNone(device.periodic_payload("TestClassicB"))
            device.close()

    def test_rejected_usb_command_drains_reply_before_next_command(self):
        backend = Mock()
        backend.bulk_write.side_effect = lambda _handle, _ep, _interface, data, _timeout: len(data)
        replies = deque()
        for opcode, status in [(0x12, 1), (0x13, 0)]:
            header = RESPONSE.pack(0x55, opcode, 0, 0, status, 0)
            replies.extend((header, crc16(header)))

        def read(_handle, _ep, _interface, buffer, _timeout):
            payload = replies.popleft()
            for index, byte in enumerate(payload):
                buffer[index] = byte
            return len(payload)

        backend.bulk_read.side_effect = read
        with self.assertRaisesRegex(RuntimeError, "status=1"):
            exchange_command(backend, object(), 0x12)
        self.assertEqual(exchange_command(backend, object(), 0x13), b"")
        self.assertFalse(replies)

    def test_idle_open_channel_drains_rx_without_starting_a_blf_recording(self):
        backend = LoopbackBackend()
        backend.continuous_rx = True
        received = Event()
        frame = Message(channel=0, arbitration_id=0x123, is_extended_id=False, data=b"\x01")
        pending = deque([frame])

        def poll(_limit):
            if backend.channels and pending:
                received.set()
                return [pending.popleft()]
            return []

        backend.poll = poll
        dbc = ROOT / "config" / "Example.dbc"
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"ZCAN_DATA_DIR": directory}), \
                patch("zlg.zlgcan.open_backend", return_value=backend):
            device = zlgCan(0, str(dbc))
            try:
                self.assertIsNone(device._receive_thread)
                device.chn_open(0)
                self.assertTrue(received.wait(1))
                self.assertIsNone(device.custom_log)
                self.assertEqual(device.get_receive_data()[0]["arbitration_id"], 0x123)
                reader = device._receive_thread
                device.blf_start("rx")
                device.blf_stop()
                self.assertTrue(reader.is_alive())
                self.assertTrue((Path(directory) / "can_log" / "rx.blf").is_file())
                device.reset(0)
                self.assertFalse(reader.is_alive())
            finally:
                device.close()

    def test_crc_and_single_shot_fd_packet(self):
        self.assertEqual(crc16(b"123456789"), bytes.fromhex("37 4b"))
        frame = Message(channel=1, arbitration_id=0x12345, is_extended_id=True,
                        is_fd=True, bitrate_switch=True, data=bytes(range(12)), check=True)
        packet = _tx_packet(frame)
        self.assertEqual(packet[:12], bytes.fromhex("55 f2 01 00 54 00 00 00 01 00 00 00"))
        self.assertEqual(packet[12:28], bytes.fromhex("00 00 00 00 45 23 01 80 11 4a 00 00 00 00 01 0c"))
        self.assertEqual(packet[28:40], bytes(range(12)))

    def test_rx_split_and_combined_packets_keep_channel_and_frame_type(self):
        can20 = bytes.fromhex("01 00 00 00 0a 00 00 00 23 01 00 00 00 00 10 00 00 00 00 01")
        can20 += b"\xaa" + bytes(7)
        fd = bytes.fromhex("01 00 00 00 14 00 00 00 45 23 01 00 10 2a 10 00 00 00 01 0c")
        fd += bytes(range(12)) + bytes(52)
        first = encode_packet(0xf1, 0, 0, can20)
        second = encode_packet(0xf2, 0, 0, fd)
        decoder = _RxDecoder()
        self.assertEqual(decoder.feed(first[:9]), [])
        classic, flexible = decoder.feed(first[9:] + second)
        self.assertEqual((classic.channel, classic.arbitration_id, classic.is_fd, classic.data),
                         (0, 0x123, False, b"\xaa"))
        self.assertEqual((flexible.channel, flexible.arbitration_id, flexible.data),
                         (1, 0x12345, bytes(range(12))))
        self.assertTrue(flexible.is_extended_id and flexible.is_fd and flexible.bitrate_switch)
        self.assertTrue(classic.is_rx)
        self.assertFalse(flexible.is_rx)
        damaged = second[:-1] + bytes([second[-1] ^ 1])
        with self.assertRaisesRegex(RuntimeError, "校验"):
            decoder.feed(damaged)

    def test_first_channel_discards_stale_rx_before_calibrating_timestamps(self):
        device = self.periodic_backend()

        def packet(*ticks):
            records = [pack("<IIIHBB", tick, 0x1c5, 1 << 20, 0, 0, 1) + bytes(8) for tick in ticks]
            return encode_packet(0xf1, 0, 0, pack("<HH", len(records), 0) + b"".join(records))

        stale = packet(86_297_000)
        fresh = packet(100_000_000, 100_020_000)
        reads = deque([stale[:10], stale[10:], b""])
        device._read_rx.side_effect = reads.popleft

        def start_channel(opcode, channel=0, payload=b""):
            if opcode == 0x12 and channel == 0:
                self.assertFalse(reads)
                reads.append(fresh)

        device._command.side_effect = start_channel
        device.open_channel(0)
        with patch("zlg.macos_usb.time.time", return_value=1_794_290_000.020):
            first, second = device.poll(1024)
        self.assertAlmostEqual(first.timestamp, 1_794_290_000.000, places=6)
        self.assertAlmostEqual(second.timestamp - first.timestamp, 0.020, places=6)

        # Adding another channel must not drain channel 0's shared USB stream.
        reads.append(packet(100_040_000))
        device.open_channel(1)
        third, = device.poll(1024)
        self.assertAlmostEqual(third.timestamp - second.timestamp, 0.020, places=6)

    def test_open_channel_accepts_periodic_tx_without_a_session_frame_limit(self):
        device = self.periodic_backend()
        del device.send
        device._usb = Mock()
        device._handle = object()
        device._last_tx = float("-inf")
        frame = Message(channel=1, arbitration_id=0x123, is_extended_id=False,
                        data=b"\x01", check=True)
        with self.assertRaisesRegex(RuntimeError, "未打开"):
            device.send(frame)

        device.open_channel(1)
        self.assertEqual(device.channels, (1,))
        for config, expected_clock in ((CHANNEL_CONFIG, 80_000_000), (CHANNEL_CONFIG_60MHZ, 60_000_000)):
            clock, mode = unpack_from("<II", config)
            self.assertEqual((clock, mode), (expected_clock, 0))
            for offset, expected in [(8, 500_000), (14, 2_000_000)]:
                tseg1, tseg2, _, _, prescaler = unpack_from("<BBBBH", config, offset)
                self.assertEqual(clock // ((prescaler + 1) * (tseg1 + tseg2 + 3)), expected)
                self.assertAlmostEqual((tseg1 + 2) / (tseg1 + tseg2 + 3), 0.8)

        def ack(_handle, _ep, _interface, buffer, _timeout):
            header = bytes.fromhex("55 f2 01 00 00 01")
            for index, byte in enumerate(header + crc16(header)):
                buffer[index] = byte
            return len(buffer)

        device._usb.bulk_write.side_effect = lambda _handle, _ep, _interface, data, _timeout: len(data)
        device._usb.bulk_read.side_effect = ack
        with patch("zlg.macos_usb.time.sleep"):
            for _ in range(21):
                device.send(frame)
        self.assertEqual(device._usb.bulk_write.call_count, 21)
