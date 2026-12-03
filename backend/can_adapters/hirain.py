"""Select the platform's TestBase VCI backend."""
from copy import copy
import ctypes
from importlib.metadata import PackageNotFoundError, version
import platform
import time

from zlg.backend import validate_channel

V0420_DEVICE_TYPE = 0x1B
FD_LENGTHS = (*range(9), 12, 16, 20, 24, 32, 48, 64)
# V0420 SDK timing at 80 MHz for 500 kbit/s / 2 Mbit/s and 80% sample points.
CAN_FD_TIMING = (1, 4, 63, 16, 1, 4, 15, 4)
V0420_WINDOWS_EXPORTS = (
    'H3OpenPort', 'H3ClosePort', 'H3ActiveChannel', 'H3CANSetResistor',
    'H3StartStopBusTrace', 'H3GetRxService', 'H3CANSetOneTimeTxMsgs',
)


class _Timestamp:
    def __init__(self):
        self._raw = None
        self._absolute = 0.0

    def convert(self, raw):
        if self._raw is None:
            self._raw = raw
            self._absolute = time.time()
            return self._absolute
        delta = ((raw - self._raw + 0x80000000) & 0xFFFFFFFF) - 0x80000000
        stamp = self._absolute + delta / 1_000_000
        if delta >= 0:
            self._raw = raw
            self._absolute = stamp
        return stamp


def _sdk():
    if platform.system() not in ('Windows', 'Linux'):
        raise RuntimeError('恒润厂商 SDK 仅支持 Windows 和 Linux。')
    try:
        from can_hirain import hrcan
        return hrcan
    except (ImportError, OSError) as exc:
        raise RuntimeError(f'无法加载恒润 SDK：请安装 python-can-hirain==0.3.0 和 TestBaseVCI 驱动。{exc}') from exc


def _driver_channels(sdk):
    """Unlike the vendor convenience wrapper, preserve enumeration failures."""
    config = sdk.BasicStructure.H3DriverConfig()
    result = sdk.dll.H3GetDriverConfig(ctypes.byref(config), ctypes.c_char_p())
    if result != 0:
        raise RuntimeError(f'恒润驱动枚举失败，错误码：{result}。')
    if not 0 <= config.nChannelCount <= len(config.h3Channels):
        raise RuntimeError('恒润驱动返回的通道数量超出结构容量。')
    result = []
    for channel in config.h3Channels[:config.nChannelCount]:
        result.append({'bus_capabilities': channel.ucBusCapabilities,
                       'hw_name': channel.szHwName.decode('utf-8', errors='replace').rstrip('\0'),
                       'hw_type': channel.szHwType, 'channel_mask': channel.unChannelMask,
                       'channel_index': channel.ucChannelIndex,
                       'hw_channel_no': channel.ucHwChannelNo})
    return result


def _discover_sdk(sdk):
    groups = {}
    for entry in _driver_channels(sdk):
        if entry['bus_capabilities'] != 3:
            continue
        name = entry['hw_name']
        if not name:
            continue  # selecting a device without a stable SDK identifier is unsafe
        group = groups.setdefault(name, [])
        if any(ch['hw_channel_no'] == entry['hw_channel_no'] for ch in group):
            raise RuntimeError(f'恒润设备标识 {name!r} 重复，无法安全区分设备。')
        group.append(entry)
    try:
        sdk_version = version('python-can-hirain')
    except PackageNotFoundError:
        sdk_version = None
    devices = []
    for name, channels in groups.items():
        v0420 = all(ch.get('hw_type') == V0420_DEVICE_TYPE for ch in channels)
        windows_v0420 = v0420 and platform.system() == 'Windows'
        hardware = False
        if windows_v0420:
            missing = [symbol for symbol in V0420_WINDOWS_EXPORTS if not hasattr(sdk.dll, symbol)]
            if missing:
                raise RuntimeError(f"恒润 Windows SDK 缺少接口：{'、'.join(missing)}。")
            hardware = hasattr(sdk.dll, 'H3CANSetPeriodicTxMsgs')
            channels = sorted(channels, key=lambda ch: ch['hw_channel_no'])
        devices.append(dict(vendor='hirain', model='TestBase VCI V0420' if v0420 else None,
                            device_id=name, connected=True, sdk_version=sdk_version,
                            channels=[{'number': i, 'sdk_channel_index': ch['channel_index'],
                                       'hardware_channel': ch['hw_channel_no'],
                                       'sdk_channel_mask': ch.get('channel_mask')}
                                      for i, ch in enumerate(channels)],
                            capabilities={'can': True, 'can_fd': True,
                                          'periodic': 'HARDWARE' if hardware else 'UNVERIFIED',
                                          'active_scheduler': 'HARDWARE_SCHEDULED' if hardware else 'SOFTWARE_SCHEDULED'}))
    return devices


def _select_device(devices, device_id):
    if device_id is None and len(devices) == 1:
        return devices[0]
    if device_id is None:
        raise RuntimeError(f'请选择恒润设备：当前发现 {len(devices)} 台。')
    matches = [device for device in devices if device['device_id'] == device_id]
    if len(matches) != 1:
        raise RuntimeError('所选恒润设备不存在或标识不唯一，请刷新。')
    return matches[0]


def discover():
    if platform.system() == 'Darwin':
        from can_adapters.hirain_macos import discover as discover_macos

        return discover_macos()
    return _discover_sdk(_sdk())


def open_backend(device_id=None):
    if platform.system() == 'Darwin':
        from can_adapters.hirain_macos import MacHirainCanBackend

        return MacHirainCanBackend(device_id)
    if platform.system() == 'Windows':
        sdk = _sdk()
        selected = _select_device(_discover_sdk(sdk), device_id)
        if selected['model'] == 'TestBase VCI V0420':
            from can_adapters.hirain_windows import WindowsV0420CanBackend

            return WindowsV0420CanBackend(sdk, selected)
    return HirainCanBackend(device_id)


class HirainCanBackend:
    supports_diagnostics = False
    supports_hardware_periodic = False
    continuous_rx = True
    receive_interval = .01

    def __init__(self, device_id=None, *, bitrate=500000, data_bitrate=2000000, fd=True, resistance=True):
        self._sdk = _sdk()
        selected = _select_device(_discover_sdk(self._sdk), device_id)
        self.device_id = selected['device_id']
        self._available = len(selected['channels'])
        self._buses = {}
        self._closed = False
        self._config = {'resistance': int(resistance), 'listenFlag': 0}
        bs = self._sdk.BasicStructure
        if fd:
            self._config.update(mode=bs.TestBaseVCI_ChlMode.CANFD, abrBaudrate=bitrate,
                                dbrBaudrate=data_bitrate, abrSamplePoint=bs.TestBaseVCI_SAMPLEPOINT.SAMPLE_80,
                                dbrSamplePoint=bs.TestBaseVCI_SAMPLEPOINT.SAMPLE_80)
        else:
            self._config.update(mode=bs.TestBaseVCI_ChlMode.CAN, baudrate=bitrate,
                                samplePoint=bs.TestBaseVCI_SAMPLEPOINT.SAMPLE_75)

    @property
    def channels(self):
        return tuple(sorted(self._buses))

    def open_channel(self, channel):
        validate_channel(channel)
        if self._closed or channel >= self._available:
            raise RuntimeError('设备已关闭或通道不可用。')
        if channel in self._buses:
            return
        try:
            bus = self._sdk.HRCANBus(channel=channel, hwserial=self.device_id, configs=[self._config.copy()])
            if not hasattr(bus, 'port_handle') or not bus.port_handle:
                raise RuntimeError('恒润通道未能初始化。')
            self._buses[channel] = bus
        except Exception as exc:
            raise RuntimeError(f'恒润通道 {channel} 初始化失败：{exc}') from exc

    def close_channel(self, channel):
        bus = self._buses.pop(channel, None)
        if bus:
            try:
                bus.shutdown()
            except Exception as exc:
                raise RuntimeError(f'恒润通道关闭失败：{exc}') from exc

    def send(self, message):
        if message.channel not in self._buses:
            raise RuntimeError('恒润通道未打开。')
        if message.is_remote_frame or message.is_error_frame:
            raise RuntimeError('恒润适配器暂不支持发送远程帧或错误帧。')
        try:
            self._buses[message.channel].send(message)
        except Exception as exc:
            raise RuntimeError(f'恒润发送失败：{exc}') from exc

    def poll(self, limit):
        frames = []
        for channel, bus in self._buses.items():
            while len(frames) < limit:
                try:
                    frame = bus.recv(timeout=0)
                except Exception as exc:
                    raise RuntimeError(f'恒润接收失败：{exc}') from exc
                if frame is None:
                    break
                frame = copy(frame)
                frame.channel = channel
                frames.append(frame)
        return frames

    def clear(self, channel):
        if channel not in self._buses:
            raise RuntimeError('恒润通道未打开。')
        # Drain a bounded number; do not loop forever on a busy bus.
        for _ in range(4096):
            if self._buses[channel].recv(timeout=0) is None:
                break

    def is_online(self):
        if self._closed:
            return False
        return any(d['device_id'] == self.device_id for d in _discover_sdk(self._sdk))

    def close(self):
        errors = []
        for channel in list(self._buses):
            try:
                self.close_channel(channel)
            except RuntimeError as exc:
                errors.append(str(exc))
        self._closed = True
        if errors:
            raise RuntimeError('; '.join(errors))
