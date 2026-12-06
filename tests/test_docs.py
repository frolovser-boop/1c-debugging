# -*- coding: utf-8 -*-
"""Документация и упаковка соответствуют коду."""

import importlib.util
import re
import shlex
import zipfile
from pathlib import Path

import pytest

import onec_debug
from onec_debug.cli import build_parser
from onec_debug.mcp_server import get_tool_definitions

REPO = Path(__file__).resolve().parent.parent
README = REPO / "README.md"
SKILL = REPO / "skill" / "1c-debugging" / "SKILL.md"
COMMAND_PREFIXES = ("onec-debug ", "python -m onec_debug ")


def documented_commands(path):
    """Команды onec-debug из блоков кода документа."""
    commands = []
    in_block = False
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_block = not in_block
            continue
        if not in_block:
            continue
        for prefix in COMMAND_PREFIXES:
            if stripped.startswith(prefix):
                commands.append(stripped[len(prefix):])
    return commands


ALL_COMMANDS = [(doc.name, command) for doc in (README, SKILL) for command in documented_commands(doc)]


def test_documents_contain_commands():
    assert len(documented_commands(README)) >= 8
    assert len(documented_commands(SKILL)) >= 4


@pytest.mark.parametrize("doc, command", ALL_COMMANDS)
def test_documented_command_is_accepted_by_cli(doc, command):
    args = shlex.split(command, posix=True)

    parsed = build_parser().parse_args(args)

    assert parsed.subcommand in ("list", "run", "test", "mcp")


def test_readme_mentions_every_tool():
    text = README.read_text(encoding="utf-8")

    for tool in get_tool_definitions():
        assert f"`{tool['name']}`" in text, tool["name"]


def test_skill_tool_count_matches_code():
    numbers = re.findall(r"(\d+)\s+инструмент", SKILL.read_text(encoding="utf-8"))

    assert numbers, "в SKILL.md не названо число инструментов"
    assert {int(number) for number in numbers} == {len(get_tool_definitions())}


def test_documents_have_no_personal_paths():
    for doc in (README, SKILL):
        assert "C:/Hermes/profiles" not in doc.read_text(encoding="utf-8"), doc.name


def test_installed_version_matches_package():
    metadata = pytest.importorskip("importlib.metadata")
    try:
        installed = metadata.version("onec-debug")
    except metadata.PackageNotFoundError:
        pytest.skip("пакет onec-debug не установлен в окружение")

    assert installed == onec_debug.__version__


def test_version_is_declared_once():
    pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    setup_py = (REPO / "setup.py").read_text(encoding="utf-8")

    assert 'dynamic = ["version"]' in pyproject
    assert not re.search(r'^version\s*=\s*"', pyproject, re.MULTILINE)
    assert "version=" not in setup_py


def test_linux_archive_has_no_bytecode(tmp_path):
    spec = importlib.util.spec_from_file_location("build_linux_app", REPO / "build_linux_app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    archive = module.build(str(tmp_path))

    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
    assert "__main__.py" in names
    assert "onec_debug/cli.py" in names
    assert not [name for name in names if "__pycache__" in name or name.endswith(".pyc")]
