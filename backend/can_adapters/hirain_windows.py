"""Windows V0420 transport backed by the installed TestBaseVCI x64 SDK."""

import ctypes
from dataclasses import dataclass, field
import logging

from can import Message

from can_adapters.hirain import CAN_FD_TIMING, FD_LENGTHS, _Timestamp, _discover_sdk
from zlg.backend import attempt_cleanup, validate_channel


_RX_QUEUE_EMPTY = 0x1003
_BUS_ERROR = 0
_CAN_TRACE = 8
_RX_BATCH_SIZE = 128


@dataclass
class _Port:
    handle: ctypes.c_size_t
    index: ctypes.c_uint8
    clock: _Timestamp = field(default_factory=_Timestamp)
    periodic: dict[int, Message] = field(default_factory=dict)
    tracing: bool = False


def _check_status(status, operation):
    if status != 0:
        raise RuntimeError(f"恒润 {operation}失败（SDK 0x{status & 0xFFFFFFFF:04X}）。")


class WindowsV0420CanBackend:
    supports_diagnostics = False
    continuous_rx = True
    receive_interval = .005
    periodic_slots = 150
    max_period_ms = 0xFFFF

    def __init__(self, sdk, device):
        self._sdk = sdk
        self._dll = sdk.dll
        self._structs = sdk.BasicStructure
        self._channel_config = device["channels"]
        self.device_id = device["device_id"]
        self.supports_hardware_periodic = device["capabilities"]["periodic"] == "HARDWARE"
        self._ports = {}
        self._closed = False

    @property
    def channels(self):
        return tuple(sorted(self._ports))

    def _can_fd_params(self):
        params = self._structs.CHANNEL_BUS_PARAMS()
        params.ucBusType = 8  # CAN FD explicit timing
        timing = params.busParam.canCanfdEx
        timing.ucCanMode = 1
        timing.ucListenFlag = 0
        (timing.ucCanBrtBrp, timing.ucCanBrtSjw, timing.ucCanBrtTseg1, timing.ucCanBrtTseg2,
         timing.ucCanfdBrtBrp, timing.ucCanfdBrtSjw, timing.ucCanfdBrtTseg1,
         timing.ucCanfdBrtTseg2) = CAN_FD_TIMING
        sample_point = self._structs.TestBaseVCI_SAMPLEPOINT.SAMPLE_80
        timing.unAbrBaudrate, timing.ucAbrSamplePoint = 500_000, sample_point
        timing.unDbrBaudrate, timing.ucDbrSamplePoint = 2_000_000, sample_point
        return params

    def open_channel(self, channel):
        validate_channel(channel, len(self._channel_config))
        if self._closed:
            raise RuntimeError("恒润 V0420 已关闭。")
        if channel in self._ports:
            return
        config = self._channel_config[channel]
        mask = config["sdk_channel_mask"]
        if not mask:
            raise RuntimeError(f"恒润通道 {channel} 缺少有效的 SDK 端口掩码。")
        port = _Port(ctypes.c_size_t(), ctypes.c_uint8(config["sdk_channel_index"]))
        status = self._dll.H3OpenPort(ctypes.byref(port.handle), ctypes.c_uint64(mask))
        if port.handle.value:
            self._ports[channel] = port
        try:
            _check_status(status, "打开端口")
            if not port.handle.value:
                raise RuntimeError(f"恒润通道 {channel} 未返回端口句柄。")
            timestamp = ctypes.c_uint32()
            _check_status(self._dll.H3ActiveChannel(
                port.handle, port.index, self._can_fd_params(), ctypes.byref(timestamp)), "激活 CAN FD 通道")
            port.clock.convert(timestamp.value)
            # Both platforms use the bench's external termination.
            _check_status(self._dll.H3CANSetResistor(port.handle, port.index, ctypes.c_bool(False)),
                          "关闭内置终端电阻")
            port.tracing = True
            self._trace(port, True)
        except (OSError, RuntimeError, ValueError) as exc:
            try:
                self.close_channel(channel)
            except (OSError, RuntimeError) as cleanup:
                raise RuntimeError(f"{exc} 通道 {channel} 关闭未确认。{cleanup}") from exc
            raise

    def _trace(self, port, enabled):
        timestamp = ctypes.c_uint32()
        _check_status(self._dll.H3StartStopBusTrace(
            port.handle, port.index, ctypes.c_bool(enabled), ctypes.byref(timestamp)),
            "开启报文跟踪" if enabled else "停止报文跟踪")

    def close_channel(self, channel):
        port = self._ports.get(channel)
        if port is None:
            return
        errors = []
        for slot, message in tuple(port.periodic.items()):
            if attempt_cleanup(errors, f"停止报文 0x{message.arbitration_id:X}",
                               lambda: self._write_periodic(port, message, 0)):
                del port.periodic[slot]
        if port.tracing and attempt_cleanup(errors, "停止报文跟踪", lambda: self._trace(port, False)):
            port.tracing = False
        closed = attempt_cleanup(errors, "关闭端口",
                                 lambda: _check_status(self._dll.H3ClosePort(port.handle), "关闭端口"))
        if not closed and self.is_online():
            raise RuntimeError("。".join(errors))
        del self._ports[channel]
        if errors:
            logging.warning("恒润通道 %d 已释放。%s", channel, "。".join(errors))

    def _port(self, message):
        port = self._ports.get(message.channel)
        if port is None or self._closed:
            raise RuntimeError("恒润通道未打开。")
        if message.is_remote_frame or message.is_error_frame:
            raise ValueError("恒润 V0420 暂不支持发送远程帧或错误帧。")
        return port

    def _trace_message(self, message):
        max_id = 0x1FFFFFFF if message.is_extended_id else 0x7FF
        if not 0 <= message.arbitration_id <= max_id:
            raise ValueError("恒润 V0420 的 CAN 标识符超出范围。")
        lengths = FD_LENGTHS if message.is_fd else tuple(range(9))
        if message.dlc != len(message.data) or len(message.data) not in lengths:
            raise ValueError("CAN 报文长度与 DLC 不匹配。")
        trace = self._structs.GET_CAN_TRACE()
        trace.unCanId = message.arbitration_id | (0x80000000 if message.is_extended_id else 0)
        trace.ucDLC = lengths.index(len(message.data))
        trace.ucEDL = int(message.is_fd)
        trace.ucBRS = int(message.is_fd and message.bitrate_switch)
        trace.ucData[:len(message.data)] = message.data
        return trace

    def send(self, message):
        port = self._port(message)
        trace = self._trace_message(message)
        timestamp = ctypes.c_uint32()
        _check_status(self._dll.H3CANSetOneTimeTxMsgs(
            port.handle, port.index, ctypes.c_uint8(1), ctypes.byref(trace), ctypes.byref(timestamp)),
            f"单次发送 0x{message.arbitration_id:X}")

    def _write_periodic(self, port, message, period_ms):
        entry = self._structs.CanPeriodTxInfo()
        entry.canMsg = self._trace_message(message)
        entry.usPeriod = period_ms
        timestamp = ctypes.c_uint32()
        _check_status(self._dll.H3CANSetPeriodicTxMsgs(
            port.handle, port.index, ctypes.c_uint8(1), ctypes.byref(entry), ctypes.byref(timestamp)),
            f"设置报文 0x{message.arbitration_id:X} 的周期 {period_ms} ms")

    def set_periodic(self, message, slot, period_ms, *, enabled):
        port = self._port(message)
        if not self.supports_hardware_periodic:
            raise RuntimeError("恒润 SDK 未提供硬件周期发送接口。")
        if not 0 <= slot < self.periodic_slots or not 1 <= period_ms <= self.max_period_ms:
            raise ValueError("恒润硬件定时槽位或周期无效。")
        current = port.periodic.get(slot)
        if not enabled:
            if current is not None:
                self._write_periodic(port, current, 0)
                del port.periodic[slot]
            return
        wire_id = (message.arbitration_id, message.is_extended_id)
        if current is not None and (current.arbitration_id, current.is_extended_id) != wire_id:
            raise ValueError("请先停止该恒润周期任务再更换 CAN ID。")
        if any(key != slot and (frame.arbitration_id, frame.is_extended_id) == wire_id
               for key, frame in port.periodic.items()):
            raise ValueError("恒润同一通道的同一 CAN ID 只能有一个周期任务。")
        # Keep the command target for cleanup even if the SDK reports a failure.
        port.periodic[slot] = message
        self._write_periodic(port, message, period_ms)

    def _read(self, port, limit):
        records = (self._structs.RX_SERVICE * limit)()
        count = ctypes.c_uint32(limit)
        result = self._dll.H3GetRxService(port.handle, records, ctypes.byref(count))
        if result == _RX_QUEUE_EMPTY:
            return records, 0
        _check_status(result, "读取报文跟踪")
        if count.value > limit:
            raise RuntimeError("恒润 SDK 返回的报文数超出缓冲区。")
        return records, count.value

    def poll_raw(self, limit):
        batches = []
        for channel, port in self._ports.items():
            if limit <= 0:
                break
            records, count = self._read(port, min(limit, _RX_BATCH_SIZE))
            batches.append((channel, port, records, count))
            limit -= count
        return batches

    @staticmethod
    def decode_poll(batches):
        frames = []
        for channel, port, records, count in batches:
            for record in records[:count]:
                if record.ucChannelIndex != port.index.value:
                    continue
                if record.nServiceType == _BUS_ERROR:
                    error = record.service.getBusError
                    frames.append(Message(channel=channel, timestamp=port.clock.convert(error.unTimestamp),
                                          is_extended_id=False, is_error_frame=True,
                                          data=bytes((error.ucErrorCode,))))
                elif record.nServiceType == _CAN_TRACE:
                    trace = record.service.getCanTrace
                    fd = bool(trace.ucEDL)
                    if trace.ucTag not in (0, 1) or trace.ucDLC > 15:
                        continue
                    length = FD_LENGTHS[trace.ucDLC] if fd else min(trace.ucDLC, 8)
                    frames.append(Message(channel=channel, timestamp=port.clock.convert(trace.unTimestamp),
                                          arbitration_id=trace.unCanId & 0x1FFFFFFF,
                                          is_extended_id=bool(trace.unCanId & 0x80000000),
                                          is_rx=trace.ucTag == 1, is_fd=fd,
                                          bitrate_switch=fd and bool(trace.ucBRS),
                                          data=bytes(trace.ucData[:length])))
        return frames

    def poll(self, limit):
        return self.decode_poll(self.poll_raw(limit))

    def clear(self, channel):
        port = self._ports.get(channel)
        if port is None:
            return
        for _ in range(4096 // _RX_BATCH_SIZE):
            _, count = self._read(port, _RX_BATCH_SIZE)
            if count < _RX_BATCH_SIZE:
                break

    def is_online(self):
        return not self._closed and any(device["device_id"] == self.device_id
                                        for device in _discover_sdk(self._sdk))

    def close(self):
        errors = []
        for channel in self.channels:
            attempt_cleanup(errors, f"关闭恒润通道 {channel}", lambda: self.close_channel(channel))
        if errors:
            raise RuntimeError("。".join(errors))
        self._closed = True
