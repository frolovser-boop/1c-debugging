# -*- coding: utf-8 -*-
"""Выбор платформы 1С и поиск списка баз: тесты на временных каталогах."""

import builtins
import os
import sys
from pathlib import Path

import onec_debug.detector as detector
from onec_debug.detector import detect_platform, list_known_bases

EXE_EXT = ".exe" if sys.platform.startswith("win") else ""


def make_install(root: Path, version: str, *, x86: bool = False, files_in_bin: bool = True):
    """Создаёт каталог установки платформы и пустые исполняемые файлы."""
    if x86:
        base = root / "Program Files (x86)" / "1cv8" / version
    else:
        base = root / "Program Files" / "1cv8" / version
    bin_dir = base / "bin" if files_in_bin else base
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in ("1cv8c", "1cv8", "dbgs"):
        (bin_dir / f"{name}{EXE_EXT}").write_bytes(b"")
    return bin_dir


def dirs_for(root: Path):
    return [
        str(root / "Program Files" / "1cv8"),
        str(root / "Program Files (x86)" / "1cv8"),
    ]


def test_64_bit_wins_on_equal_versions(tmp_path):
    bin_64 = make_install(tmp_path, "8.3.27.2342")
    make_install(tmp_path, "8.3.27.2342", x86=True)

    info = detect_platform(search_dirs=dirs_for(tmp_path))

    assert info is not None
    assert info.bin_dir == str(bin_64)
    assert info.is_64bit is True


def test_newest_version_chosen(tmp_path):
    make_install(tmp_path, "8.3.27.1859")
    newest = make_install(tmp_path, "8.3.27.2342")

    info = detect_platform(search_dirs=dirs_for(tmp_path))

    assert info is not None
    assert info.bin_dir == str(newest)
    assert info.version == "8.3.27.2342"


def test_versions_compared_numerically(tmp_path):
    make_install(tmp_path, "8.3.9.100")
    newest = make_install(tmp_path, "8.3.27.1")

    info = detect_platform(search_dirs=dirs_for(tmp_path))

    assert info is not None
    assert info.bin_dir == str(newest)


def test_preferred_version_by_components(tmp_path):
    make_install(tmp_path, "8.3.27.1859")
    expected = make_install(tmp_path, "8.3.27.2342")
    make_install(tmp_path, "8.3.270.1")

    info = detect_platform(preferred_version="8.3.27", search_dirs=dirs_for(tmp_path))

    assert info is not None
    assert info.bin_dir == str(expected)


def test_preferred_version_is_not_prefix_string(tmp_path):
    make_install(tmp_path, "8.3.27.1")

    assert detect_platform(preferred_version="8.3.2", search_dirs=dirs_for(tmp_path)) is None


def test_preferred_version_exact(tmp_path):
    make_install(tmp_path, "8.3.27.1859")
    expected = make_install(tmp_path, "8.3.27.2342")

    info = detect_platform(preferred_version="8.3.27.2342", search_dirs=dirs_for(tmp_path))

    assert info is not None
    assert info.bin_dir == str(expected)


def test_other_minor_version_recognized(tmp_path):
    expected = make_install(tmp_path, "8.5.1.100")

    info = detect_platform(search_dirs=dirs_for(tmp_path))

    assert info is not None
    assert info.bin_dir == str(expected)


def test_non_version_directories_ignored(tmp_path):
    for name in ("common", "conf", "8.3.27"):
        (tmp_path / "Program Files" / "1cv8" / name).mkdir(parents=True)

    assert detect_platform(search_dirs=dirs_for(tmp_path)) is None


def test_missing_search_dirs(tmp_path):
    assert detect_platform(search_dirs=[str(tmp_path / "missing")]) is None
    assert detect_platform(search_dirs=[]) is None


def test_missing_debugger_server_reported_as_none(tmp_path):
    base = tmp_path / "Program Files" / "1cv8" / "8.3.27.1" / "bin"
    base.mkdir(parents=True)
    (base / f"1cv8c{EXE_EXT}").write_bytes(b"")
    (base / f"1cv8{EXE_EXT}").write_bytes(b"")

    info = detect_platform(search_dirs=dirs_for(tmp_path))

    assert info is not None
    assert info.debugger_server is None
    assert info.enterprise is not None
    assert info.thick_client is not None


def test_linux_layout_without_bin_directory(tmp_path):
    expected = make_install(tmp_path, "8.3.27.1", files_in_bin=False)

    info = detect_platform(search_dirs=[str(tmp_path / "Program Files" / "1cv8")])

    assert info is not None
    assert info.bin_dir == str(expected)


def test_relative_path_is_not_used_when_env_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", "")
    monkeypatch.setenv("LOCALAPPDATA", "")
    (tmp_path / "1C" / "1CEStart").mkdir(parents=True)
    (tmp_path / "1C" / "1CEStart" / "ibases.v8i").write_text(
        '[Демо]\r\nConnect=File="C:\\Bases\\demo";\r\n', encoding="utf-8-sig"
    )
    monkeypatch.chdir(tmp_path)

    assert list_known_bases() == []


def test_explicit_paths_are_read(tmp_path):
    path = tmp_path / "ibases.v8i"
    path.write_text('[Демо]\r\nConnect=File="C:\\Bases\\demo";\r\n', encoding="utf-8-sig")

    bases = list_known_bases(paths=[str(path)])

    assert [b.name for b in bases] == ["Демо"]


def test_unreadable_file_returns_empty_list(tmp_path, monkeypatch):
    path = tmp_path / "ibases.v8i"
    path.write_text("[Демо]\r\n", encoding="utf-8-sig")
    real_open = builtins.open

    def fake_open(file, *args, **kwargs):
        if os.path.abspath(str(file)) == os.path.abspath(str(path)):
            raise OSError("нет доступа")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)

    assert list_known_bases(paths=[str(path)]) == []


def test_default_paths_are_absolute():
    for path in detector._default_v8i_paths():
        assert os.path.isabs(path)
