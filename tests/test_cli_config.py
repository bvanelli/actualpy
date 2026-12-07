from pathlib import Path

import pytest
import yaml

from actual import Actual
from actual.cli.config import Config, default_cache_path, default_config_path


def test_default_config_path_uses_xdg_config_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    assert default_config_path() == tmp_path / "xdg-config" / "actualpy" / "config.yaml"


def test_default_config_path_defaults_to_config_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_config_path() == tmp_path / ".config" / "actualpy" / "config.yaml"


def test_default_config_path_empty_xdg_falls_back(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_config_path() == tmp_path / ".config" / "actualpy" / "config.yaml"


def test_default_cache_path_uses_xdg_cache_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    assert default_cache_path() == tmp_path / "xdg-cache" / "actualpy"


def test_load_config_falls_back_to_legacy_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    legacy_file = home / ".actualpy" / "config.yaml"
    legacy_file.parent.mkdir(parents=True)
    legacy_config = {
        "defaultContext": "legacy",
        "budgets": {"legacy": {"url": "http://localhost", "password": "pw", "fileId": "abc"}},
    }
    with open(legacy_file, "w") as file:
        yaml.dump(legacy_config, file)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    config = Config.load()
    assert config.default_context == "legacy"
    assert config.budgets["legacy"].file_id == "abc"
    # fallback must not shadow the legacy file with an empty fresh config
    assert not (tmp_path / "xdg-config" / "actualpy" / "config.yaml").exists()


def test_actual_uses_xdg_cache_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache_home = tmp_path / "xdg-cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    config = Config(budgets={"ctx": {"url": "http://localhost", "password": "pw", "fileId": "abc"}})
    config.default_context = "ctx"
    monkeypatch.setattr(Actual, "login", lambda self, password, **kwargs: setattr(self, "_token", "fake-token"))
    monkeypatch.setattr(Actual, "validate", lambda self: None)
    monkeypatch.setattr(Actual, "set_file", lambda self, file: None)
    actual = config.actual()
    assert actual.data_dir == cache_home / "actualpy" / "ctx"
