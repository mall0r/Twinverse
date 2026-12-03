"""Remote Play profile and display planning without a running desktop."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from src.core.config import Config
from src.core.tiling import build_session_tiling_plan
from src.models import MonitorLayoutConfig, PlayerInstanceConfig, Profile


def test_remote_play_profile_flags():
    """Persist opt-in flags and resolve the active ones from the selected party."""
    profile = Profile.model_validate(
        {
            "PARTY_PLAYERS": [0, 2, 4],
            "selected_players": [1, 2, 4],
            "PLAYERS": [{"REMOTE_PLAY": True}, {"REMOTE_PLAY": True}, {"REMOTE_PLAY": True}],
        }
    )
    assert not PlayerInstanceConfig().remote_play
    assert profile.remote_play_enabled(0)
    assert not profile.remote_play_enabled(-1)
    assert not profile.remote_play_enabled(4)
    assert profile.remote_play_players() == {2}
    assert profile.model_dump(by_alias=True)["PLAYERS"][2]["REMOTE_PLAY"] is True
    assert Profile.model_validate_json(profile.model_dump_json(by_alias=True)) == profile

    quick_start = profile.model_copy(update={"use_gamescope": False})
    assert quick_start.player_configs[2].remote_play
    assert not quick_start.remote_play_enabled(2)
    assert quick_start.remote_play_players() == set()


def test_virtual_resolution_round_trips_and_preserves_legacy_default():
    """Preserve global dimensions for players without an explicit virtual resolution."""
    profile = Profile.model_validate(
        {
            "INSTANCE_WIDTH": 1600,
            "INSTANCE_HEIGHT": 1000,
            "PLAYERS": [{"REMOTE_PLAY": True}, {"REMOTE_PLAY": True, "VIRTUAL_RESOLUTION": [3440, 1440]}],
        }
    )
    restored = Profile.model_validate_json(profile.model_dump_json(by_alias=True, exclude_none=True))
    assert restored == profile
    assert restored.get_virtual_resolution(0) == (1600, 1000)
    assert restored.get_virtual_resolution(1) == (3440, 1440)
    assert Profile(INSTANCE_WIDTH=None).default_virtual_resolution() == (1920, 1080)
    assert "VIRTUAL_RESOLUTION" not in restored.model_dump(by_alias=True, exclude_none=True)["PLAYERS"][0]


@pytest.mark.parametrize("resolution", [(0, 800), (1280, -800), (True, 800), (1280, 800, 60), (1280, "800")])
def test_invalid_virtual_resolution_is_not_saved(resolution):
    """Feed only well-formed integer pairs to the Preview and Gamescope."""
    with pytest.raises(ValidationError):
        PlayerInstanceConfig.model_validate({"VIRTUAL_RESOLUTION": resolution})


def test_legacy_layout_is_unchanged_without_selected_fullscreen_remote_play():
    """Keep legacy assignment when Remote Play cannot supply virtual overflow."""
    displays = [{"id": 0, "name": "DP-1"}]
    assert build_session_tiling_plan([0, 2], displays, {}, remote_players={2}) is None
    assert build_session_tiling_plan([0, 2], displays, {}, remote_players={1}, fullscreen=True) is None
    assert build_session_tiling_plan([0, 2], displays, {}, fullscreen=True) is None


def test_fullscreen_does_not_reorder_when_every_player_fits():
    """Keep normal slot order when both local and remote players fit physically."""
    displays = [{"id": 0, "name": "DP-1"}, {"id": 1, "name": "DP-2"}]
    plan = build_session_tiling_plan([2, 0], displays, {}, remote_players={2}, fullscreen=True)
    assert plan is not None
    assert [monitor.players for monitor in plan.monitors] == [[2], [0]]
    assert not plan.virtual_players and not plan.unassigned


def test_mixed_layout_reserves_physical_players_before_prioritizing_locals():
    """Keep reserved remotes physical and preserve order within each overflow group."""
    instances = [6, 3, 1, 4, 5, 0, 2, 7]
    displays = [{"id": 1, "name": "DP-2"}, {"id": 0, "name": "DP-1"}]
    layouts = {
        "DP-1": {"template": "columns"},
        "DP-2": MonitorLayoutConfig(players=[4]),
        "offline": {"template": "fullscreen", "players": [6]},
    }
    before = deepcopy((instances, displays, layouts))
    plan = build_session_tiling_plan(instances, displays, layouts, remote_players=(6, 4, 2, 99))
    assert plan is not None
    assert [(monitor.key, monitor.players) for monitor in plan.monitors] == [("DP-1", [3, 1]), ("DP-2", [4])]
    assert plan.virtual_players == [6, 2]
    assert plan.unassigned == [5, 0, 7]
    assert (instances, displays, layouts) == before


def test_connected_split_templates_override_fullscreen_mode_and_offline_templates():
    """Require an actual fullscreen tile policy when physical monitors are connected."""
    displays = [{"id": 0, "name": "DP-1"}]
    layouts = {"DP-1": {"template": "columns"}, "offline": {"template": "fullscreen"}}
    plan = build_session_tiling_plan([2, 1, 0], displays, layouts, remote_players={0, 2}, fullscreen=True)
    assert plan is not None
    assert plan.monitors[0].players == [2, 1]
    assert plan.unassigned == [0]
    assert not plan.virtual_players


def test_headless_plan_uses_fullscreen_mode_or_saved_fullscreen_template():
    """Never advertise virtual placements as connected host monitors."""
    for layouts, fullscreen, allowed in (
        ({}, True, True),
        ({}, False, False),
        ({"offline": {"template": "columns"}}, True, True),
        ({"offline": MonitorLayoutConfig()}, False, True),
        ({"offline": {"template": "columns"}}, False, False),
    ):
        plan = build_session_tiling_plan([2, 0, 1], [], layouts, remote_players={1, 2}, fullscreen=fullscreen)
        assert plan is not None
        assert plan.monitors == []
        assert plan.virtual_players == ([2, 1] if allowed else [])
        assert plan.unassigned == ([0] if allowed else [2, 0, 1])


def test_device_and_kwin_consume_only_physical_placements(monkeypatch, tmp_path):
    """Use one fullscreen connector for the local player without assigning it twice."""
    from src.services.device_manager import DeviceManager
    from src.services.kde_manager import KdeManager

    display = {"id": 0, "name": "DP-1", "x": 0, "y": 0, "width": 2560, "height": 1440, "refresh_rate_mhz": 143980}
    monkeypatch.setattr(DeviceManager, "get_screen_info", lambda self: [display])
    profile = Profile(
        mode="fullscreen",
        num_players=3,
        layout_order=[1, 0, 2],
        player_configs=[PlayerInstanceConfig(), PlayerInstanceConfig(remote_play=True)],
    )
    manager = DeviceManager()
    plan = manager.get_session_tiling_plan(profile)
    assert plan is not None
    assert plan.virtual_players == [1]
    assert plan.unassigned == [2]
    assert manager.get_instance_placement(profile, 0) == plan.get_placement(0)
    assert manager.get_instance_dimensions(profile, 0) == (2560, 1440)
    assert manager.get_instance_refresh_rate(profile, 0) == 144
    for player in (1, 2):
        assert manager.get_instance_placement(profile, player) is None
        assert manager.get_instance_dimensions(profile, player) == (None, None)
        assert manager.get_instance_refresh_rate(profile, player) is None

    bus = Mock()
    bus.con.get_unique_name.return_value = ":1.42"
    bus.con.call_sync.return_value = SimpleNamespace(unpack=lambda: (0,))
    bus.get.return_value.isScriptLoaded.return_value = False
    monkeypatch.setattr("src.services.kde_manager.pydbus.SessionBus", lambda: bus)
    monkeypatch.setattr(Config, "cache_dir", lambda: tmp_path)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    kde = KdeManager()
    kde.start_kwin_script(profile)
    settings_line = kde._kwin_script_temp_path.read_text().splitlines()[0]
    settings = json.loads(settings_line.removeprefix("var twinverseLayout = ").removesuffix(";"))
    assert settings["instances"] == [0]
    assert settings["monitors"] == ["DP-1"]
    assert settings["placements"] == {"0": {"monitor": "DP-1", "template": "fullscreen", "rectangle": [0, 0, 1, 1]}}


def test_screeninfo_no_enumerators_allows_a_headless_session(monkeypatch):
    """Treat screeninfo's no-monitor error as an empty physical monitor list."""
    from screeninfo.common import ScreenInfoError

    from src.services.device_manager import DeviceManager

    monkeypatch.setattr(
        "src.services.device_manager.get_monitors", Mock(side_effect=ScreenInfoError("No enumerators available"))
    )
    monkeypatch.setattr("src.services.device_manager.Gdk.Display.get_default", lambda: None)
    profile = Profile(mode="fullscreen", num_players=1, player_configs=[PlayerInstanceConfig(remote_play=True)])
    manager = DeviceManager()
    assert manager.get_screen_info() == []
    plan = manager.get_session_tiling_plan(profile)
    assert plan is not None
    assert plan.monitors == []
    assert plan.virtual_players == [0]
    assert not plan.unassigned
