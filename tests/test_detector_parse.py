# -*- coding: utf-8 -*-
"""Разбор строки соединения и чтение списка баз из ibases.v8i."""

import pytest

from onec_debug.detector import _parse_connect_string, list_known_bases


def test_parse_file_base():
    info = _parse_connect_string("demo", r'File="C:\Bases\demo";')

    assert info is not None
    assert info.is_file is True
    assert info.alias == "DefAlias"
    assert info.launch_arg == r'/F"C:\Bases\demo"'
    assert info.file_path == r"C:\Bases\demo"


def test_parse_server_base_default_port():
    info = _parse_connect_string("acc", r'Srvr="srv";Ref="acc";')

    assert info is not None
    assert info.is_file is False
    assert info.alias == "acc"
    assert info.server_host == "srv:1541"
    assert info.launch_arg == r'/S"srv:1541\acc"'


def test_parse_server_base_explicit_port():
    info = _parse_connect_string("acc", r'Srvr="srv:2541";Ref="acc";')

    assert info is not None
    assert info.server_host == "srv:2541"
    assert info.launch_arg == r'/S"srv:2541\acc"'


@pytest.mark.parametrize("connect", [r'ws="http://host/base";', "", "garbage"])
def test_parse_unsupported_connect_string(connect):
    assert _parse_connect_string("base", connect) is None


def test_list_known_bases_reads_sections(tmp_path):
    start_dir = tmp_path / "appdata" / "1C" / "1CEStart"
    start_dir.mkdir(parents=True)
    (start_dir / "ibases.v8i").write_text(
        '[Демо]\r\nConnect=File="C:\\Bases\\demo";\r\n\r\n'
        '[Серверная]\r\nConnect=Srvr="srv";Ref="acc";\r\n\r\n'
        "[Папка]\r\n",
        encoding="utf-8-sig",
    )

    bases = list_known_bases()

    assert [b.name for b in bases] == ["Демо", "Серверная"]
    assert bases[0].is_file is True
    assert bases[1].alias == "acc"


def test_list_known_bases_without_file():
    assert list_known_bases() == []
