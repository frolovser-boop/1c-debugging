# -*- coding: utf-8 -*-
"""Общие фикстуры: тесты не читают файлы пользователя и не запускают 1С."""

import pytest


@pytest.fixture(autouse=True)
def isolated_user_dirs(tmp_path, monkeypatch):
    """Подменяет каталоги пользователя, чтобы ibases.v8i не читался с машины."""
    appdata = tmp_path / "appdata"
    local_appdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    for directory in (appdata, local_appdata, home):
        directory.mkdir()
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    yield tmp_path
