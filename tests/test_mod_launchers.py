"""Check mod executable registration and attachment to the running player."""

import os
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from src.core import Config, Utils
from src.core.exceptions import TwinverseError
from src.models import GameModConfig, ModLauncherConfig, PlayerInstanceConfig
from src.services.game_mods import register_mod_launcher
from src.services.instance import (
    _NSENTER_ATTACH_SCRIPT,
    _RUN_MOD_LAUNCHER_SCRIPT,
    InstanceService,
)
from src.services.steam_compat import ProtonLaunch


def test_registration_stages_outside_files_in_the_selected_player(tmp_path):
    """Make the private copy executable without changing the original or another player's home."""
    game = GameModConfig(install_dir="A Game")
    executable = tmp_path / "Extra Script.sh"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o600)
    launcher = register_mod_launcher(1, game, executable)

    assert launcher.location == "home"
    assert not launcher.windows
    assert Path(launcher.path).name == executable.name
    assert not (Config.get_steam_home_path(0) / launcher.path).exists()
    managed = Config.get_steam_home_path(1) / launcher.path
    assert managed.read_bytes() == executable.read_bytes()
    assert os.access(managed, os.X_OK)
    assert not os.access(executable, os.X_OK)


def test_registration_reuses_executables_in_game_or_player_home(monkeypatch, tmp_path):
    """Save relative paths in place and recognize Windows executables even without an extension."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(Utils, "is_flatpak", lambda: False)
    game = GameModConfig(install_dir="A Game")
    installed = tmp_path / ".local/share/Steam/steamapps/common/A Game/Sibling Files/Launcher.EXE"
    installed.parent.mkdir(parents=True)
    installed.write_bytes(b"MZ")
    home = Config.get_steam_home_path(1)
    helper = home / "Mods/helpers/utility"
    helper.parent.mkdir(parents=True)
    helper.write_bytes(b"MZ")

    game_launcher = register_mod_launcher(1, game, installed)
    helper_launcher = register_mod_launcher(1, game, helper)
    assert game_launcher == ModLauncherConfig(path="Sibling Files/Launcher.EXE", location="game", windows=True)
    assert helper_launcher == ModLauncherConfig(path="Mods/helpers/utility", windows=True)
    assert not (home / ".tw-mod-launchers").exists()

    config = PlayerInstanceConfig(GAME_MODS=[game.model_copy(update={"launchers": [game_launcher, helper_launcher]})])
    assert PlayerInstanceConfig.model_validate(config.model_dump(by_alias=True)) == config
    with pytest.raises(ValidationError):
        ModLauncherConfig(path="../../outside/launch.exe")


def test_stopped_player_rejected_before_resolving_launch(monkeypatch):
    """Reject the launch without checking host dependencies or preparing a sandbox."""
    service = InstanceService.__new__(InstanceService)
    service._running_instance_pgid = Mock(return_value=None)
    service._ensure_host_nsenter = Mock()
    service._prepare_instance_launch = Mock()
    spawn = Mock()
    monkeypatch.setattr(Utils, "flatpak_spawn_host", spawn)

    with pytest.raises(TwinverseError, match="instance is running"):
        service.run_mod_launcher(2, GameModConfig(install_dir="Game"), ModLauncherConfig(path="Tool.exe"))
    service._ensure_host_nsenter.assert_not_called()
    service._prepare_instance_launch.assert_not_called()
    spawn.assert_not_called()


def test_windows_launcher_uses_the_resolved_player_command_on_host(monkeypatch, tmp_path):
    """Pass Proton arguments verbatim through the host attachment without leaking the GUI preload."""
    home = tmp_path / "sandbox home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("LD_PRELOAD", "host-shim")
    service = InstanceService.__new__(InstanceService)
    service._running_instance_pgid = Mock(return_value=123)
    service._find_running_sandbox_pid = Mock(return_value=456)
    service._ensure_host_nsenter = Mock()
    service._prepare_instance_launch = Mock()
    game = GameModConfig(install_dir="Game", enabled=False)
    launcher = ModLauncherConfig(path="mods/start tool.exe")
    compatdata = home / ".local/share/Steam/steamapps/compatdata/10"
    launch = ProtonLaunch(
        ["/Steam Runtime/_v2-entry-point", "--verb=run", "--", "/Proton Build/proton", "run"],
        {"SteamAppId": "10", "STEAM_COMPAT_DATA_PATH": str(compatdata), "WINEDLLOVERRIDES": "x=n,b;y=d"},
        compatdata,
    )
    resolve = Mock(return_value=launch)
    monkeypatch.setattr("src.services.instance.resolve_proton_launch", resolve)
    process = Mock(wait=Mock(return_value=0))
    spawn = Mock(return_value=process)
    monkeypatch.setattr(Utils, "flatpak_spawn_host", spawn)

    service.run_mod_launcher(2, game, launcher)

    resolve.assert_called_once_with(Config.get_steam_home_path(2), home, game)
    service._find_running_sandbox_pid.assert_called_once_with(2, 123)
    service._prepare_instance_launch.assert_not_called()
    command = spawn.call_args.args[0]
    assert command[:6] == ["/bin/bash", "-c", _NSENTER_ATTACH_SCRIPT, "twinverse-mod-launcher", "456", str(home)]
    assert command[command.index(_RUN_MOD_LAUNCHER_SCRIPT) + 2 :] == [
        str(home / launcher.path),
        str(compatdata),
        "",
        "/usr/bin/env",
        "-u",
        "WINEPREFIX",
        "--",
        "SteamAppId=10",
        f"STEAM_COMPAT_DATA_PATH={compatdata}",
        "WINEDLLOVERRIDES=x=n,b;y=d",
        *launch.argv,
    ]
    assert spawn.call_args.kwargs["async_"] is True
    assert "LD_PRELOAD" not in spawn.call_args.kwargs["env"]
    process.wait.assert_called_once()


def test_player_stopping_during_resolution_is_not_attached(monkeypatch):
    """Recheck liveness after resolving the target PID so a concurrent stop wins."""
    service = InstanceService.__new__(InstanceService)
    service._running_instance_pgid = Mock(side_effect=[123, None])
    service._find_running_sandbox_pid = Mock(return_value=456)
    service._ensure_host_nsenter = Mock()
    spawn = Mock()
    monkeypatch.setattr(Utils, "flatpak_spawn_host", spawn)

    with pytest.raises(TwinverseError, match="instance is running"):
        service.run_mod_launcher(0, GameModConfig(install_dir="Game"), ModLauncherConfig(path="tool.sh"))
    spawn.assert_not_called()


def test_launcher_uses_the_merged_game_view_only_for_the_same_file_contents(tmp_path):
    """Prefer the mounted mod but never substitute an original file with the same name."""
    source = tmp_path / "player mods" / "start.sh"
    source.parent.mkdir()
    source.write_text('#!/bin/sh\nprintf "%s\\n" "$PWD"\n')
    source.chmod(0o700)
    game_file = tmp_path / "game install" / source.name
    game_file.parent.mkdir()
    game_file.write_text("#!/bin/sh\nexit 99\n")
    game_file.chmod(0o700)
    command = ["sh", "-c", _RUN_MOD_LAUNCHER_SCRIPT, "test-run", str(source), "", str(game_file)]

    def workdir():
        return subprocess.check_output(command, text=True, timeout=5).strip()

    assert workdir() == str(source.parent)
    game_file.write_bytes(source.read_bytes())
    assert workdir() == str(game_file.parent)


def test_launcher_does_not_execute_when_target_is_not_a_sandbox(tmp_path):
    """Reject attachment to the test process, which shares the launcher's host namespaces."""
    marker = tmp_path / "should not start"
    result = subprocess.run(
        ["bash", "-c", _NSENTER_ATTACH_SCRIPT, "test-attach", str(os.getpid()), str(tmp_path), "touch", str(marker)],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode != 0
    assert "namespaces are unavailable" in result.stderr
    assert not marker.exists()


def test_attach_uses_gamescope_child_display_without_steam_library_paths(monkeypatch, tmp_path):
    """Keep the outer sandbox's libraries and take only display settings from its child."""
    proc = tmp_path / "proc"
    base = proc / "1000"
    child = proc / "1001"
    for root in (proc / "self", base):
        (root / "ns").mkdir(parents=True)
    for ns in ("mnt", "pid", "ipc", "net", "user"):
        (proc / "self/ns" / ns).symlink_to(f"{ns}:[1]")
        (base / "ns" / ns).symlink_to(f"{ns}:[2]")
    (base / "comm").write_text("gamescope\n")
    (base / "environ").write_bytes(
        b"DISPLAY=:0\0WAYLAND_DISPLAY=desktop\0TEST_PLAYER=two\0PULSE_SINK=player-2\0LD_LIBRARY_PATH=/player/lib\0"
    )
    children = base / "task/1000/children"
    children.parent.mkdir(parents=True)
    children.write_text(child.name + " ")
    child.mkdir()
    (child / "environ").write_bytes(
        b"DISPLAY=:24\0GAMESCOPE_WAYLAND_DISPLAY=gamescope-1\0GAMESCOPE_LIMITER_FILE=/private/limiter\0"
        b"LD_LIBRARY_PATH=/steam/private-lib\0"
    )
    nsenter = tmp_path / "nsenter"
    nsenter.write_text(
        '#!/bin/sh\ncase " $* " in *" --mount "*" --pid "*) ;; *) exit 3 ;; esac\n'
        'while [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n'
    )
    nsenter.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("TWINVERSE_TEST_HOST_ONLY", "must not leak")
    script = _NSENTER_ATTACH_SCRIPT.replace("/proc/", f"{proc}/")

    result = subprocess.run(
        ["bash", "-c", script, "test-attach", base.name, str(tmp_path), "/usr/bin/env"],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    env = dict(line.split("=", 1) for line in result.stdout.splitlines())
    assert env == {
        "HOME": str(tmp_path),
        "TEST_PLAYER": "two",
        "PULSE_SINK": "player-2",
        "LD_LIBRARY_PATH": "/player/lib",
        "DISPLAY": ":24",
        "GAMESCOPE_WAYLAND_DISPLAY": "gamescope-1",
        "GAMESCOPE_LIMITER_FILE": "/private/limiter",
    }
