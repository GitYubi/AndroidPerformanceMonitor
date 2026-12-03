import struct
from unittest.mock import Mock

import pytest

from zlg import native


def write_pe(path, machine, *, dll=True):
    dos = bytearray(64)
    dos[:2] = b"MZ"
    struct.pack_into("<I", dos, 60, len(dos))
    pe = struct.pack("<4sHHIIIHH", b"PE\0\0", machine, 1, 0, 0, 0, 0, 0x2000 if dll else 0)
    path.write_bytes(dos + pe)


@pytest.mark.parametrize(("machine", "expected"), [(0x014C, "x86"), (0xAA64, "ARM64"), (0x8664, None)])
def test_sdk_loader_checks_main_dll_before_windows_load(tmp_path, monkeypatch, machine, expected):
    library = tmp_path / "zlgcan.dll"
    write_pe(library, machine)
    loader = Mock()
    monkeypatch.setattr(native, "_dll_directories", {})
    monkeypatch.setattr(native, "vendor_sdk_path", lambda *_: library)
    monkeypatch.setattr(native.platform, "system", lambda: "Windows")
    monkeypatch.setattr(native.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(native.os, "add_dll_directory", Mock(), raising=False)
    monkeypatch.setattr(native.ct, "WinDLL", loader, raising=False)

    if expected:
        with pytest.raises(OSError, match=expected):
            native.load_vendor_library("zlgcan_x64", "zlgcan.dll")
        loader.assert_not_called()
    else:
        assert native.load_vendor_library("zlgcan_x64", "zlgcan.dll") is loader.return_value
        loader.assert_called_once_with(str(library))


def test_bad_image_diagnostic_lists_local_non_x64_candidates(tmp_path, monkeypatch):
    library = tmp_path / "zlgcan.dll"
    write_pe(library, 0x8664)
    folder = tmp_path / "kerneldlls"
    folder.mkdir()
    write_pe(folder / "driver.dll", 0x014C)
    error = OSError("bad image")
    error.winerror = 193
    monkeypatch.setattr(native, "_dll_directories", {})
    monkeypatch.setattr(native, "vendor_sdk_path", lambda *_: library)
    monkeypatch.setattr(native.platform, "system", lambda: "Windows")
    monkeypatch.setattr(native.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(native.os, "add_dll_directory", Mock(), raising=False)
    monkeypatch.setattr(native.ct, "WinDLL", Mock(side_effect=error), raising=False)

    with pytest.raises(OSError) as result:
        native.load_vendor_library("zlgcan_x64", "zlgcan.dll")
    assert "文件头为 x64" in str(result.value)
    assert "WinError 193" in str(result.value)
    assert "driver.dll" in str(result.value)


def test_invalid_or_non_dll_pe_file_is_rejected(tmp_path):
    library = tmp_path / "zlgcan.dll"
    for payload in (b"MZ", b"download error page"):
        library.write_bytes(payload)
        with pytest.raises(OSError, match="文件头无效"):
            native.validate_x64_dll(library)
    write_pe(library, 0x8664, dll=False)
    with pytest.raises(OSError, match="文件头无效"):
        native.validate_x64_dll(library)
