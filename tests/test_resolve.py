# -*- coding: utf-8 -*-
"""Строгое определение базы: правила resolve_base и коды выхода CLI."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import onec_debug.detector as detector
from onec_debug.detector import BaseInfo, BaseResolveError, resolve_base

REPO_ROOT = Path(__file__).resolve().parents[1]

PROD_BASES = [
    BaseInfo("prod-main", "x", False, "prod-main", r'/S"srv:1541\prod-main"'),
    BaseInfo("prod-test", "x", False, "prod-test", r'/S"srv:1541\prod-test"'),
]


def set_bases(monkeypatch, bases):
    monkeypatch.setattr(detector, "list_known_bases", lambda: list(bases))


@pytest.mark.parametrize("identifier", ["", "   "])
def test_empty_identifier_rejected(identifier, monkeypatch):
    set_bases(monkeypatch, PROD_BASES)

    with pytest.raises(BaseResolveError):
        resolve_base(identifier)


def test_control_chars_rejected(monkeypatch):
    set_bases(monkeypatch, PROD_BASES)

    with pytest.raises(BaseResolveError):
        resolve_base("prod\nmain")


def test_ambiguous_partial_name_lists_candidates(monkeypatch):
    set_bases(monkeypatch, PROD_BASES)

    with pytest.raises(BaseResolveError) as exc:
        resolve_base("prod")

    assert "prod-main" in str(exc.value)
    assert "prod-test" in str(exc.value)


@pytest.mark.parametrize(
    "identifier",
    [r"C:\no\such\base", r"\\server\share\missing", "/no/such/dir", os.path.join(".", "missing")],
)
def test_missing_path_rejected(identifier, monkeypatch):
    set_bases(monkeypatch, [])

    with pytest.raises(BaseResolveError):
        resolve_base(identifier)


def test_unknown_name_rejected(monkeypatch):
    set_bases(monkeypatch, [])

    with pytest.raises(BaseResolveError):
        resolve_base("typo-name")


@pytest.mark.parametrize("identifier", [r'File="C:\a"b";', r'srv\ba"se'])
def test_quote_in_value_rejected(identifier, monkeypatch):
    set_bases(monkeypatch, [])

    with pytest.raises(BaseResolveError):
        resolve_base(identifier)


def test_empty_value_rejected(monkeypatch):
    set_bases(monkeypatch, [])

    with pytest.raises(BaseResolveError):
        resolve_base(r'Srvr="";Ref="x";')


def test_exact_name_ignores_case(monkeypatch):
    set_bases(monkeypatch, PROD_BASES)

    assert resolve_base("PROD-MAIN").name == "prod-main"


def test_unique_partial_name_found(monkeypatch):
    set_bases(monkeypatch, PROD_BASES)

    assert resolve_base("main").name == "prod-main"


def test_exact_match_wins_over_partial(monkeypatch):
    bases = [
        BaseInfo("test", r'File="C:\b\test";', True, "DefAlias", r'/F"C:\b\test"'),
        BaseInfo("test-file", r'File="C:\b\test-file";', True, "DefAlias", r'/F"C:\b\test-file"'),
    ]
    set_bases(monkeypatch, bases)

    assert resolve_base("test").name == "test"


def test_existing_directory_is_file_base(monkeypatch, tmp_path):
    set_bases(monkeypatch, [])
    base_dir = tmp_path / "demo"
    base_dir.mkdir()

    info = resolve_base(str(base_dir))

    absolute = os.path.abspath(str(base_dir))
    assert info.is_file is True
    assert info.alias == "DefAlias"
    assert info.file_path == absolute
    assert info.launch_arg == f'/F"{absolute}"'


def test_file_connect_string(monkeypatch):
    set_bases(monkeypatch, [])

    info = resolve_base(r'File="C:\Bases\demo";')

    assert info.is_file is True
    assert info.file_path == r"C:\Bases\demo"
    assert info.launch_arg == r'/F"C:\Bases\demo"'


def test_server_connect_string_default_port(monkeypatch):
    set_bases(monkeypatch, [])

    info = resolve_base(r'Srvr="srv";Ref="acc";')

    assert info.is_file is False
    assert info.alias == "acc"
    assert info.launch_arg == r'/S"srv:1541\acc"'


def test_server_connect_string_explicit_port(monkeypatch):
    set_bases(monkeypatch, [])

    info = resolve_base(r'Srvr="srv:2541";Ref="acc";')

    assert info.server_host == "srv:2541"
    assert info.launch_arg == r'/S"srv:2541\acc"'


def test_host_ref_form(monkeypatch):
    set_bases(monkeypatch, [])

    info = resolve_base(r"srv\acc")

    assert info.server_host == "srv:1541"
    assert info.alias == "acc"


def test_host_port_ref_form(monkeypatch):
    set_bases(monkeypatch, [])

    info = resolve_base(r"srv:2541\acc")

    assert info.server_host == "srv:2541"
    assert info.launch_arg == r'/S"srv:2541\acc"'


def test_cyrillic_base_name_preserved(monkeypatch):
    set_bases(monkeypatch, [])

    info = resolve_base(r"localhost\Бухгалтерия")

    assert info.alias == "Бухгалтерия"
    assert info.launch_arg == r'/S"localhost:1541\Бухгалтерия"'


def test_cli_run_unknown_base_exits_with_code_2():
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["APPDATA"] = str(REPO_ROOT / "tests" / "_no_appdata")
    env["LOCALAPPDATA"] = str(REPO_ROOT / "tests" / "_no_localappdata")
    env["USERPROFILE"] = str(REPO_ROOT / "tests" / "_no_home")
    env["HOME"] = str(REPO_ROOT / "tests" / "_no_home")

    result = subprocess.run(
        [sys.executable, "-m", "onec_debug", "run", "typo-name"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
    )

    assert result.returncode == 2, result.stdout + result.stderr
    assert "База не найдена" in result.stderr
    assert "Traceback" not in result.stderr
