"""Verify Remote Play selects a private media graph and the right Gamescope backend."""

from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from src.core.config import Config
from src.core.exceptions import DependencyError
from src.models import PlayerInstanceConfig, Profile
from src.services import cmd_builder, remote_play
from src.services.device_manager import DeviceManager
from src.services.instance import InstanceService
from src.services.virtual_uinput import ENV_SHARE_REMOTE_PLAY_PORT, VirtualUinputConfig


@pytest.fixture
def build_player(monkeypatch, tmp_path):
    """Build a real Bwrap command without accessing installed games or host tools."""
    home = tmp_path / "player"
    tools = Mock()
    monkeypatch.setattr(cmd_builder, "check_remote_play_host", tools)
    monkeypatch.setattr(cmd_builder, "build_host_opener_mounts", lambda: [])
    monkeypatch.setattr(cmd_builder, "find_hidraw_devices_to_mask", lambda _: [])
    monkeypatch.setattr(
        cmd_builder, "stage_virtual_uinput", lambda *_: VirtualUinputConfig(home / ".tw-in/sock", (Path("/lib.so"),))
    )

    def build(profile, displays, local_sink=None, application=None):
        devices = DeviceManager()
        devices.get_screen_info = lambda: displays
        builder = cmd_builder.CommandBuilder(
            profile, {"audio_device_id_for_instance": local_sink, "should_add_grab_flags": True}, devices, 1, home, None
        )
        return builder.build_command(application), tools

    return build


@pytest.fixture
def two_players():
    """Configure one local player and a fullscreen Remote Play player."""
    return Profile(
        mode="fullscreen",
        instance_width=1600,
        instance_height=900,
        player_configs=[PlayerInstanceConfig(), PlayerInstanceConfig(remote_play=True)],
    )


PRIMARY = {"id": 0, "name": "DP-1", "width": 1920, "height": 1080, "refresh_rate_mhz": 60000}
SECONDARY = {"id": 1, "name": "DP-2", "width": 2560, "height": 1440, "refresh_rate_mhz": 120000}


def test_remote_overflow_gets_virtual_gamescope_without_host_window(build_player, two_players):
    """Put the media supervisor before headless Gamescope, keeping Steam and its input hook inside."""
    command, tools = build_player(two_players, [PRIMARY])
    tools.assert_called_once_with(virtual_display=True, local_audio=False)
    outer, sandbox = command[: command.index("--")], command[command.index("--") + 1 :]
    assert outer[0] == "bwrap"
    assert outer[outer.index("--hostname") + 1].endswith("twinverse-p2")
    assert "--unshare-uts" in outer
    assert outer[outer.index(ENV_SHARE_REMOTE_PLAY_PORT) + 1] == "1"
    assert sandbox[:5] == remote_play.remote_play_command("")
    assert sandbox[5 : sandbox.index("--")] == [
        "gamescope",
        "-e",
        "-W",
        "1600",
        "-H",
        "900",
        "-w",
        "1600",
        "-h",
        "900",
        "--backend",
        "headless",
        "-r",
        "60",
    ]
    assert sandbox[sandbox.index("--") + 1 : sandbox.index("sh")] == ["dbus-run-session", "--"]
    assert sandbox[-2:] == ["-private_ip_override", "192.0.2.2"]


@pytest.mark.parametrize("mode", [(1280, 800), (1024, 768), (3440, 1440)])
def test_remote_virtual_resolution_sets_both_gamescope_sizes(build_player, two_players, mode):
    """Use the selected pixel dimensions for both rendering and the headless output."""
    two_players.player_configs[1] = PlayerInstanceConfig(REMOTE_PLAY=True, VIRTUAL_RESOLUTION=mode)
    command, tools = build_player(two_players, [PRIMARY])
    tools.assert_called_once_with(virtual_display=True, local_audio=False)
    for flag, size in zip(("-W", "-H", "-w", "-h"), mode * 2):
        assert command[command.index(flag) + 1] == str(size)


def test_remote_with_spare_output_keeps_fullscreen_and_mirrors_only_the_selected_sink(build_player, two_players):
    """Use the physical display and pass the audio device only as the local mirror destination."""
    two_players.player_configs[1] = PlayerInstanceConfig(REMOTE_PLAY=True, VIRTUAL_RESOLUTION=(3440, 1440))
    command, tools = build_player(two_players, [PRIMARY, SECONDARY], local_sink="headset-output")
    tools.assert_called_once_with(virtual_display=False, local_audio=True)
    sandbox = command[command.index("--") + 1 :]
    gamescope = sandbox[5 : sandbox.index("--")]
    assert sandbox[:5] == remote_play.remote_play_command("headset-output")
    assert "--backend" not in gamescope and "-f" in gamescope
    assert gamescope[gamescope.index("-W") + 1] == "2560"
    assert gamescope[gamescope.index("-r") + 1] == "120"
    assert "PULSE_SINK" not in InstanceService._prepare_environment(
        None, two_players, {"audio_device_id_for_instance": "headset-output"}, 1
    )


def test_direct_mode_and_quick_start_do_not_start_private_audio(build_player, two_players):
    """Keep the desktop setup launch on the host audio server."""
    two_players.use_gamescope = False
    command, tools = build_player(two_players, [])
    tools.assert_not_called()
    assert remote_play.REMOTE_PLAY_ENV not in command
    assert "gamescope" not in command
    assert command[command.index("--") + 1 :] == [
        "dbus-run-session",
        "--",
        "steam",
        "-private_ip_override",
        "192.0.2.2",
    ]
    env = InstanceService._prepare_environment(None, two_players, {"audio_device_id_for_instance": "headset"}, 1)
    assert env["PULSE_SINK"] == "headset"


def test_missing_native_input_libraries_is_actionable(build_player, two_players, monkeypatch):
    """Do not silently launch a remote session without its native input stack."""
    monkeypatch.setattr(cmd_builder, "stage_virtual_uinput", lambda *_: None)
    with pytest.raises(DependencyError, match="native input libraries"):
        build_player(two_players, [PRIMARY])


def test_resource_stage_has_a_distinct_and_bounded_hostname_per_player(monkeypatch):
    """Stage host-visible resources and a Steam Link label for each player."""
    monkeypatch.setattr(remote_play.socket, "gethostname", lambda: "-workstation_" + "x" * 80 + ".local")
    first = remote_play.stage_remote_play(0)
    second = remote_play.stage_remote_play(1)
    assert first[2].endswith("twinverse-p1") and second[2].endswith("twinverse-p2")
    assert len(first[2]) <= 64 and not first[2].startswith("-") and "_" not in first[2]
    staged = Path(first[4])
    assert staged.is_relative_to(Config.cache_dir())
    assert (staged / "session.py").is_file()
    assert (staged / "pipewire.conf").is_file()
    assert (staged / "wireplumber/wireplumber.conf.d/90-twinverse-remote-play.conf").is_file()


@pytest.mark.parametrize(
    "replies, virtual, local_audio, message",
    [
        (["pipewire\n"], False, False, "Install these tools.*pipewire"),
        (["", "Linked with libwireplumber 0.4.17"], False, False, "WirePlumber 0.5"),
        (["", "Linked with libwireplumber 0.5.19", "--backend auto, wayland"], True, False, "--backend headless"),
        (["pw-cat\npacat\n"], False, True, "pw-cat, pacat"),
        (["", "Linked with libwireplumber 0.5.19"], False, True, None),
        (["", "Linked with libwireplumber 0.5.19", "--backend\nheadless => no window"], True, False, None),
    ],
)
def test_dependencies_are_reported_before_starting_steam(monkeypatch, replies, virtual, local_audio, message):
    """Verify host tool, policy and headless backend requirements independently."""
    spawn = Mock(side_effect=[CompletedProcess([], 0, reply) for reply in replies])
    monkeypatch.setattr(remote_play.Utils, "flatpak_spawn_host", spawn)
    if message:
        with pytest.raises(DependencyError, match=message):
            remote_play.check_remote_play_host(virtual_display=virtual, local_audio=local_audio)
    else:
        remote_play.check_remote_play_host(virtual_display=virtual, local_audio=local_audio)
    probed_tools = spawn.call_args_list[0].args[0]
    assert ("pw-cat" in probed_tools) == local_audio
    assert all(call.kwargs["timeout"] for call in spawn.call_args_list)
