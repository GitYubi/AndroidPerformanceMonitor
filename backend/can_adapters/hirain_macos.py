"""Native USB transport for the TestBase VCI V0420."""
from array import array
from collections import Counter, deque
from dataclasses import dataclass
from struct import Struct, pack, unpack_from
import time

from can import Message

from can_adapters.hirain import CAN_FD_TIMING, FD_LENGTHS, _Timestamp
from zlg.backend import attempt_cleanup, validate_channel
from zlg.paths import resource_path


USB_ID = (0x0003, 0x0005)
CONFIGURATION = 1
INTERFACE = 0
ENDPOINT_OUT = 0x01
ENDPOINT_IN = 0x81
USB_BUFFER_SIZE = 0xFFF6
MAX_SERVICE_SIZE = USB_BUFFER_SIZE - 8
COMMAND_TIMEOUT = 1.0
_LENGTH = Struct("<H")
_TRAILER = Struct("<IH")
CHANNEL_COUNT = 4
_VERSION = b"\x01\x06"
_DEVICE_CLOSE = b"\x01\x08"
_PORT = b"\x01\x0d"
_CONFIGURE = b"\x01\x16"
_TRACE_ENABLE = b"\x09\x0a"
_CAN_TRACE = b"\x09\x0b"
_BUS_ERROR = b"\x68\x01"
_SEND = b"\x05\x02"
_PERIODIC = b"\x05\x01"
_CLEAR_TX = b"\x05\x08"


def _libusb_backend():
    try:
        from usb.backend import libusb1
    except ImportError as exc:
        raise RuntimeError("恒润 V0420 需要 PyUSB。") from exc

    bundled = resource_path("libusb-1.0.0.dylib")
    backend = libusb1.get_backend(find_library=lambda _: str(bundled)) if bundled.is_file() else libusb1.get_backend()
    if backend is None:
        raise RuntimeError("macOS 找不到 libusb。请安装与当前架构匹配的 libusb。")
    return backend


def _candidate_devices():
    backend = _libusb_backend()
    from usb import core
    from usb.util import dispose_resources

    for device in core.find(find_all=True, backend=backend, idVendor=USB_ID[0], idProduct=USB_ID[1]):
        try:
            configuration = device[0]
            interface = configuration[(INTERFACE, 0)]
            endpoints = {ep.bEndpointAddress: ep.bmAttributes & 3 for ep in interface}
            if (configuration.bConfigurationValue != CONFIGURATION
                    or interface.bInterfaceClass != 0xFF
                    or endpoints != {ENDPOINT_OUT: 2, ENDPOINT_IN: 2}):
                continue
            manufacturer = (device.manufacturer or "").strip().casefold()
            serial = (device.serial_number or "").strip()
            if manufacturer == "hirain" and serial.startswith("HRG") and serial[7:8] == "1":
                yield serial, device
        except (IndexError, KeyError):
            continue
        finally:
            dispose_resources(device)


def discover():
    devices = []
    seen = set()
    for serial, _ in _candidate_devices():
        if serial in seen:
            raise RuntimeError(f"恒润设备标识 {serial!r} 重复，无法安全选择。")
        seen.add(serial)
        devices.append({
            "vendor": "hirain",
            "model": "TestBase VCI V0420",
            "device_id": serial,
            "connected": True,
            "channels": [{"number": channel, "sdk_channel_index": None, "hardware_channel": channel + 1}
                         for channel in range(CHANNEL_COUNT)],
            "capabilities": {"can": True, "can_fd": True, "periodic": "HARDWARE",
                             "active_scheduler": "HARDWARE_SCHEDULED"},
            "sdk_version": None,
        })
    return devices


@dataclass(frozen=True)
class _Service:
    body: bytes
    token: int
    checksum: int


def _pack_service(body, token):
    if not 2 <= len(body) <= MAX_SERVICE_SIZE:
        raise ValueError("恒润 USB 服务长度无效。")
    padding = bytes((-len(body)) % 4)
    return _LENGTH.pack(len(body)) + body + _TRAILER.pack(token, 0) + padding


class _ServiceStream:
    def __init__(self):
        self._buffer = bytearray()

    def feed(self, data):
        self._buffer.extend(data)
        services = []
        offset = 0
        while len(self._buffer) - offset >= _LENGTH.size:
            length, = _LENGTH.unpack_from(self._buffer, offset)
            if not 2 <= length <= MAX_SERVICE_SIZE:
                self._buffer.clear()
                raise RuntimeError(f"恒润 USB 服务长度无效（{length}）。")
            end = offset + _LENGTH.size + length
            next_offset = end + _TRAILER.size + (-length) % 4
            if next_offset > len(self._buffer):
                break
            body = bytes(self._buffer[offset + _LENGTH.size:end])
            token, checksum = _TRAILER.unpack_from(self._buffer, end)
            services.append(_Service(body, token, checksum))
            offset = next_offset
        del self._buffer[:offset]
        return services


class _UsbTransport:
    def __init__(self, device):
        from usb.core import USBTimeoutError
        from usb.util import claim_interface, dispose_resources

        self._usb_timeout = USBTimeoutError
        self._dispose = dispose_resources
        self._device = device
        self._stream = _ServiceStream()
        try:
            if device.get_active_configuration().bConfigurationValue != CONFIGURATION:
                raise RuntimeError("恒润设备没有启用 USB 配置 1。")
            claim_interface(device, INTERFACE)
        except BaseException:
            self.close()
            raise

    def write(self, body, token):
        packet = array("B", _pack_service(body, token))
        if self._device.write(ENDPOINT_OUT, packet, timeout=400) != len(packet):
            raise RuntimeError("恒润 USB 请求未完整发送。")

    def read(self, timeout_ms):
        try:
            data = self._device.read(ENDPOINT_IN, USB_BUFFER_SIZE, timeout=timeout_ms)
        except self._usb_timeout:
            return []
        return self._stream.feed(data)

    def close(self):
        self._dispose(self._device)

    def is_online(self):
        from usb import core

        # GET_CONFIGURATION reads the current device, unlike the cached PyUSB configuration.
        try:
            return list(self._device.ctrl_transfer(0x80, 8, 0, 0, 1, timeout=150)) == [CONFIGURATION]
        except core.USBError as exc:
            if exc.backend_error_code == -4:  # LIBUSB_ERROR_NO_DEVICE
                return False
            # Darwin can report generic I/O or a stalled pipe during removal.
            # Keep failing live devices distinct from a vanished USB address.
            if (exc.backend_error_code not in (-1, -9)
                    or self._device.bus is None or self._device.address is None):
                raise
            if core.find(backend=_libusb_backend(), idVendor=USB_ID[0], idProduct=USB_ID[1],
                         bus=self._device.bus, address=self._device.address) is None:
                return False
            raise


def _decode_can(body, clock):
    if body.startswith(_CAN_TRACE) and len(body) >= 12:
        channel, can_id, raw_time, flags = unpack_from("<BIIB", body, 2)
        fd = bool(flags & 0x40)
        dlc = flags & 0xF
        length = FD_LENGTHS[dlc] if fd else min(dlc, 8)
        extended = bool(can_id & 0x80000000)
        frame_id = can_id & 0x1FFFFFFF
        data = body[12:]
        if (channel >= CHANNEL_COUNT or len(data) != length
                or (not extended and frame_id > 0x7FF)):
            return None
        return Message(timestamp=clock.convert(raw_time), channel=channel, arbitration_id=frame_id,
                       is_extended_id=extended, is_fd=fd, bitrate_switch=fd and bool(flags & 0x20),
                       is_rx=bool(flags & 0x80), data=data)
    if len(body) == 10 and body.startswith(_BUS_ERROR) and 1 <= body[6] <= CHANNEL_COUNT:
        raw_time, = unpack_from("<I", body, 2)
        return Message(timestamp=clock.convert(raw_time), channel=body[6] - 1,
                       is_error_frame=True, is_extended_id=False, data=body[9:10])
    return None


def _encode_can(message, period_ms=None):
    validate_channel(message.channel, CHANNEL_COUNT)
    if message.is_remote_frame or message.is_error_frame:
        raise ValueError("恒润 V0420 暂不支持发送远程帧或错误帧。")
    if not 0 <= message.arbitration_id <= (0x1FFFFFFF if message.is_extended_id else 0x7FF):
        raise ValueError("恒润 V0420 的 CAN 标识符超出范围。")
    data = bytes(message.data)
    lengths = FD_LENGTHS if message.is_fd else tuple(range(9))
    if message.dlc != len(data) or len(data) not in lengths:
        raise ValueError("CAN 报文长度与 DLC 不匹配。")
    can_id = message.arbitration_id | (0x80000000 if message.is_extended_id else 0)
    flags = lengths.index(len(data))
    if message.is_fd:
        flags |= 0x40 | (0x20 if message.bitrate_switch else 0)
    record = pack("<BBI", message.channel, 1, can_id)
    if period_ms is None:
        return _SEND + record + bytes((flags,)) + data
    return _PERIODIC + record + pack("<HB", period_ms, flags) + data


class MacHirainCanBackend:
    supports_diagnostics = False
    supports_hardware_periodic = True
    periodic_slots = 150
    max_period_ms = 0xFFFF
    continuous_rx = True
    receive_interval = .005

    def __init__(self, device_id=None, *, listen_only=False):
        matches = [(serial, device) for serial, device in _candidate_devices()
                   if device_id is None or serial == device_id]
        if len(matches) != 1:
            raise RuntimeError(f"请选择唯一的恒润 V0420 设备，当前匹配 {len(matches)} 台。")
        self.device_id, device = matches[0]
        self._listen_only = listen_only
        self._channels = set()
        self._periodic = {}
        self._tx_channels = set()
        self._pending = deque(maxlen=4096)
        self._clock = _Timestamp()
        self._token = 0
        self._closed = False
        self._usb = _UsbTransport(device)
        try:
            version = self._command(_VERSION, response_size=10)
            self.firmware = tuple(version[5:8])
            if self.firmware < (3, 1, 3):
                raise RuntimeError(f"恒润 V0420 固件 {self.firmware} 不支持此 CAN FD 适配。")
        except BaseException:
            self._usb.close()
            raise

    def _observe(self, service):
        body = service.body
        if len(body) < 7 or not body.startswith((_CAN_TRACE, _BUS_ERROR)):
            return
        frame = _decode_can(body, self._clock)
        if frame is not None and frame.channel in self._channels:
            self._pending.append(frame)

    def _command(self, operation, body=b"", *, response_size=6, token=0):
        self._usb.write(operation + body, token)
        deadline = time.monotonic() + COMMAND_TIMEOUT
        bus_errors = Counter()
        while time.monotonic() < deadline:
            reply = None
            for service in self._usb.read(25):
                if (service.body.startswith(operation) and len(service.body) == response_size
                        and service.token == token):
                    reply = service.body[2:]
                else:
                    self._observe(service)
                    trace = service.body
                    if (operation == _PERIODIC and len(trace) == 10
                            and trace.startswith(_BUS_ERROR) and trace[6] == body[0] + 1):
                        bus_errors[trace[9]] += 1
            if reply is not None:
                if response_size == 6:
                    self._clock.convert(unpack_from("<I", reply)[0])
                return reply
        detail = ""
        if bus_errors:
            codes = "，".join(f"0x{code:02X} × {count}" for code, count in sorted(bus_errors.items()))
            detail = f"等待期间同通道收到 {sum(bus_errors.values())} 条总线错误（{codes}）。"
        raise RuntimeError(f"恒润 USB 命令 {operation.hex(' ')} 回包超时。{detail}")

    @property
    def channels(self):
        return tuple(sorted(self._channels))

    def open_channel(self, channel):
        validate_channel(channel, CHANNEL_COUNT)
        if self._closed:
            raise RuntimeError("恒润 V0420 已关闭。")
        if channel in self._channels:
            return
        self._channels.add(channel)
        try:
            self._command(_PORT, bytes((channel, 1)))
            params = bytes((channel, 1, self._listen_only, *CAN_FD_TIMING))
            self._command(_CONFIGURE, params, response_size=2)
            self._command(_TRACE_ENABLE, bytes((1, channel, 1)))
        except (RuntimeError, OSError) as exc:
            try:
                self.close_channel(channel)
            except (RuntimeError, OSError) as cleanup:
                raise RuntimeError(f"{exc}；通道 {channel} 关闭未确认：{cleanup}") from exc
            raise

    def close_channel(self, channel):
        validate_channel(channel, CHANNEL_COUNT)
        if channel not in self._channels:
            return
        failures = []
        if channel in self._tx_channels:
            # Clear queued single frames and periodic entries even after an uncertain ACK.
            attempt_cleanup(failures, "清除发送设置", lambda: self._command(_CLEAR_TX, bytes((channel, 0))))
        attempt_cleanup(failures, "停止跟踪", lambda: self._command(_TRACE_ENABLE, bytes((1, channel, 0))))
        if not attempt_cleanup(failures, "关闭通道", lambda: self._command(_PORT, bytes((channel, 0)))):
            raise RuntimeError("；".join(failures))
        self._channels.discard(channel)
        self._tx_channels.discard(channel)
        self._periodic = {key: frame for key, frame in self._periodic.items() if key[0] != channel}
        self.clear(channel)
        if failures:
            raise RuntimeError(f"恒润通道 {channel} 已关闭，" + "；".join(failures))

    def _check_send(self, message):
        if self._closed or message.channel not in self._channels:
            raise RuntimeError("恒润通道未打开。")
        if self._listen_only:
            raise RuntimeError("恒润通道处于静默监听模式。")

    def send(self, message):
        self._check_send(message)
        request = _encode_can(message)
        self._tx_channels.add(message.channel)
        self._token = self._token % 0xFFFFFFFF + 1
        self._command(_SEND, request[2:], token=self._token)

    def set_periodic(self, message, slot, period_ms, *, enabled):
        self._check_send(message)
        if not 0 <= slot < self.periodic_slots or not 1 <= period_ms <= self.max_period_ms:
            raise ValueError("恒润硬件周期任务编号或周期无效。")
        key = (message.channel, slot)
        current = self._periodic.get(key)
        if enabled:
            wire_id = (message.arbitration_id, message.is_extended_id)
            if current is not None and (current.arbitration_id, current.is_extended_id) != wire_id:
                raise ValueError("请先停止该恒润周期任务再更换 CAN ID。")
            if any(other != key and old.channel == message.channel
                   and (old.arbitration_id, old.is_extended_id) == wire_id
                   for other, old in self._periodic.items()):
                raise ValueError("恒润同一通道的同一 CAN ID 只能有一个周期任务。")
        elif current is not None:
            message = current
        request = _encode_can(message, period_ms if enabled else 0)
        self._tx_channels.add(message.channel)
        self._command(_PERIODIC, request[2:])
        if enabled:
            self._periodic[key] = message
        else:
            self._periodic.pop(key, None)

    def poll(self, limit):
        if self._closed:
            raise RuntimeError("恒润 V0420 已关闭。")
        if len(self._pending) < limit:
            for service in self._usb.read(5):
                self._observe(service)
        return [self._pending.popleft() for _ in range(min(limit, len(self._pending)))]

    def clear(self, channel):
        self._pending = deque((frame for frame in self._pending if frame.channel != channel), maxlen=4096)

    def is_online(self):
        return not self._closed and self._usb.is_online()

    def close(self):
        if self._closed:
            return
        failures = []
        connected = self.is_online()
        if connected:
            for channel in self.channels:
                try:
                    self.close_channel(channel)
                except (OSError, RuntimeError) as exc:
                    failures.append(str(exc))
            if failures:
                connected = self.is_online()
                if connected and self._channels:
                    raise RuntimeError("恒润通道关闭待确认：" + "；".join(failures))
        try:
            if connected:
                self._usb.write(_DEVICE_CLOSE, 0)
        except OSError:
            if self.is_online():
                raise
            connected = False
        finally:
            self._usb.close()
            self._closed = True
            self._channels.clear()
            self._periodic.clear()
            self._tx_channels.clear()
            self._pending.clear()
        if connected and failures:
            raise RuntimeError("恒润设备已释放，通道清理有异常：" + "；".join(failures))
