"""Windows SDK loading and pointer-safe ZCAN signatures from zlgcan.h."""
import ctypes as ct
import os
import platform
from pathlib import Path
from struct import unpack_from
import sys
from zlg.paths import resource_path

# Keep directory cookies alive: vendor DLLs also load dependencies after startup.
_dll_directories = {}
_AMD64 = 0x8664
_PE_ARCHITECTURE = {0x014C: "x86（32 位）", _AMD64: "x64", 0xAA64: "ARM64", 0xA641: "ARM64EC", 0xA64E: "ARM64X"}


def vendor_sdk_path(folder: str, filename: str) -> Path:
    directory = (Path(sys.executable).parent / folder if getattr(sys, "frozen", False)
                 else resource_path(folder))
    return directory / filename


def validate_x64_dll(path: Path) -> None:
    """Check the DLL header without executing vendor code."""
    with path.open("rb") as dll:
        header = dll.read(64)
        offset = unpack_from("<I", header, 60)[0] if len(header) == 64 and header[:2] == b"MZ" else 0
        if offset >= 64:
            dll.seek(offset)
            pe = dll.read(24)
            if len(pe) == 24 and pe[:4] == b"PE\0\0":
                machine = unpack_from("<H", pe, 4)[0]
                characteristics = unpack_from("<H", pe, 22)[0]
                if characteristics & 0x2000:
                    if machine == _AMD64:
                        return
                    architecture = _PE_ARCHITECTURE.get(machine, f"架构 {machine:#06x}")
                    raise OSError(f"{path} 是 {architecture} DLL，请改用周立功完整的 Windows x64 SDK。")
    raise OSError(f"{path} 的 Windows DLL 文件头无效，请重新解压完整的 Windows x64 SDK。")


def load_vendor_library(folder: str, filename: str):
    if platform.system() != "Windows":
        raise RuntimeError(
            "周立功 SDK 加载器需要 Windows x64。macOS 可使用「Mac USB」连接兼容设备。"
        )
    if ct.sizeof(ct.c_void_p) != 8 or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise RuntimeError("周立功 DLL 需要 Windows x64 和 64 位 x86 Python 3.12。")
    library = vendor_sdk_path(folder, filename)
    if not library.is_file():
        raise FileNotFoundError(f"找不到周立功 SDK：{library}。请将厂商提供的完整 SDK 放到 {library.parent}。")
    validate_x64_dll(library)
    search_paths = (library.parent, library.parent / "kerneldlls")
    for path in search_paths:
        if path.is_dir() and path not in _dll_directories:
            _dll_directories[path] = os.add_dll_directory(str(path))
    try:
        return ct.WinDLL(str(library))
    except OSError as exc:
        if getattr(exc, "winerror", None) == 193:
            candidates = []
            for directory in search_paths:
                for path in sorted(directory.glob("*.dll")):
                    if path == library or not path.is_file():
                        continue
                    try:
                        validate_x64_dll(path)
                    except OSError:
                        candidates.append(str(path.relative_to(library.parent)))
            detail = f"。SDK 目录中另有无法通过 x64 DLL 检查的文件：{'、'.join(candidates[:5])}" if candidates else ""
            raise OSError(f"{library} 的文件头为 x64，Windows 仍返回 WinError 193。"
                          f"请用同一份完整 x64 SDK 替换 SDK 目录（包括 kerneldlls）{detail}。原始错误：{exc}") from exc
        raise OSError(f"无法加载 {library}。请检查 x64 驱动、SDK 依赖和 VC++ 运行库：{exc}") from exc


def configure_zcan(dll):
    """Use void* for both device and channel handles to avoid x64 truncation."""
    p, u = ct.c_void_p, ct.c_uint
    signatures = {
        "ZCAN_OpenDevice": (p, [u, u, u]),
        "ZCAN_InitCAN": (p, [p, u, p]),
        "GetIProperty": (p, [p]),
        "ReleaseIProperty": (u, [p]),
        "ZCAN_GetReceiveNum": (u, [p, ct.c_ubyte]),
    }
    for name in ("CloseDevice", "IsDeviceOnLine", "StartCAN", "ResetCAN", "ClearBuffer"):
        signatures[f"ZCAN_{name}"] = (u, [p])
    for name in ("GetDeviceInf", "ReadChannelErrInfo", "ReadChannelStatus"):
        signatures[f"ZCAN_{name}"] = (u, [p, p])
    for name in ("Transmit", "TransmitFD", "TransmitData"):
        signatures[f"ZCAN_{name}"] = (u, [p, p, u])
    for name in ("Receive", "ReceiveFD", "ReceiveData"):
        signatures[f"ZCAN_{name}"] = (u, [p, p, u, ct.c_int])
    for name, (result, arguments) in signatures.items():
        function = getattr(dll, name)
        function.restype = result
        function.argtypes = arguments
