"""Separate the Steam Runtime D-Bus name from other player instances."""

from unittest.mock import Mock

import pytest

from src.models import Profile
from src.services.cmd_builder import CommandBuilder


@pytest.mark.parametrize("gamescope", [False, True])
def test_steam_uses_private_session_bus_inside_display_wrapper(tmp_path, monkeypatch, gamescope):
    """Keep Steam on a private bus without changing standalone application launches."""
    builder = CommandBuilder(Profile(use_gamescope=gamescope), {}, Mock(), 0, tmp_path, None)
    monkeypatch.setattr(builder, "_build_base_steam_command", lambda: ["steam", "-silent"])
    monkeypatch.setattr(builder, "_build_bwrap_command", lambda _: ["bwrap"])
    monkeypatch.setattr(builder, "_build_gamescope_command", lambda _: ["gamescope"])
    monkeypatch.setattr(builder, "_prepare_pipewire_config", lambda: None)

    prefix = ["bwrap", "--"] + (["gamescope", "--"] if gamescope else [])
    setup = ["sh", "-c", builder.GAMESCOPE_RUNTIME_SETUP, "twinverse-gamescope"] if gamescope else []
    assert builder.build_command() == prefix + ["dbus-run-session", "--"] + setup + ["steam", "-silent"]
    assert builder.build_command(["/other-app"]) == prefix + setup + ["/other-app"]
