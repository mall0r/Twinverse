"""Check mod executable registration and attachment to the running player."""

import os
import signal
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from src.core import Config, Utils
from src.core.exceptions import TwinverseError
from src.core.i18n import t
from src.gui.notifications import ERROR
from src.gui.presenters.main_presenter import MainPresenter
from src.gui.widgets.player_row import INSTANCE_RUNNING
from src.models import GameModConfig, ModLauncherConfig, PlayerInstanceConfig
from src.services.game_mods import (
    ensure_game_mod_dir,
    mod_launcher_exists,
    register_mod_launcher,
)
from src.services.instance import (
    _NSENTER_ATTACH_SCRIPT,
    _RUN_MOD_LAUNCHER_SCRIPT,
    InstanceService,
)
from src.services.steam_compat import ProtonLaunch
from src.services.steam_library import OVERLAY_DIR_NAME, _safe_folder_key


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


@pytest.fixture
def running_player(monkeypatch):
    """Track a player whose host wrapper stays alive until shutdown finishes."""
    service = InstanceService.__new__(InstanceService)
    sandbox = Mock(pid=123, poll=Mock(return_value=None))
    service.processes = {0: sandbox}
    service.pids = {0: 123}
    service.pgids = {0: 123}
    service.termination_in_progress = False
    service.finish_instance_log = Mock()
    service._forget_instance = Mock()
    service._cleanup_shared_resources = Mock()
    service._ensure_host_nsenter = Mock()
    service._find_running_sandbox_pid = Mock(return_value=456)
    monkeypatch.setattr(Utils, "is_flatpak", lambda: True)
    return service, sandbox


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("status", [-signal.SIGTERM, -signal.SIGKILL, 143, 137, 1])
def test_launcher_exit_during_planned_stop_only_ignores_shutdown_signals(monkeypatch, running_player, bulk, status):
    """Reap the launcher while the tracked instance wrapper is still alive."""
    service, sandbox = running_player
    waiting = threading.Event()
    stopping = threading.Event()
    finished = threading.Event()

    def wait_for_launcher():
        waiting.set()
        assert stopping.wait(timeout=5)
        return status

    def stop_sandbox(*_args):
        stopping.set()
        assert finished.wait(timeout=5)
        sandbox.poll.return_value = 143

    service._terminate_flatpak_instance = Mock(side_effect=stop_sandbox)
    monkeypatch.setattr(Utils, "flatpak_spawn_host", Mock(return_value=Mock(wait=wait_for_launcher)))

    def run_mod():
        try:
            service.run_mod_launcher(0, GameModConfig(install_dir="Game"), ModLauncherConfig(path="tool.sh"))
        finally:
            finished.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        launcher = executor.submit(run_mod)
        assert waiting.wait(timeout=5)
        if bulk:
            service.terminate_all()
        else:
            service.terminate_instance(0)
        if status == 1:
            with pytest.raises(TwinverseError, match="status 1"):
                launcher.result(timeout=5)
        else:
            launcher.result(timeout=5)

    assert not service.processes
    service._terminate_flatpak_instance.assert_called_once()


@pytest.mark.parametrize("status", [1, 137, 143])
@pytest.mark.parametrize("failed_stop", [False, True])
def test_launcher_errors_are_still_reported_while_player_is_running(monkeypatch, running_player, status, failed_stop):
    """Ignore only a current, intentional stop of the launcher's own instance."""
    service, _sandbox = running_player
    service._stopping_instances = {1}
    if failed_stop:
        service._terminate_flatpak_instance = Mock(side_effect=OSError("Failed to stop player"))
        with pytest.raises(OSError, match="Failed to stop player"):
            service.terminate_instance(0)

    def spawn(_command, **kwargs):
        kwargs["stderr"].write(b"detail from the launcher\n")
        return Mock(wait=Mock(return_value=status))

    monkeypatch.setattr(Utils, "flatpak_spawn_host", spawn)
    with pytest.raises(TwinverseError, match=f"status {status}: detail from the launcher"):
        service.run_mod_launcher(0, GameModConfig(install_dir="Game"), ModLauncherConfig(path="tool.sh"))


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


@pytest.mark.parametrize("remote_play", [False, True])
@pytest.mark.parametrize("wayland", [False, True])
def test_mod_launcher_uses_local_desktop_and_outer_sandbox(monkeypatch, tmp_path, remote_play, wayland):
    """Run on the local desktop without opting into the player's streaming environment."""
    proc = tmp_path / "proc"
    base = proc / "1000"
    child = proc / "1001"
    for root in (proc / "self", base):
        (root / "ns").mkdir(parents=True)
    for ns in ("mnt", "pid", "ipc", "net", "user"):
        (proc / "self/ns" / ns).symlink_to(f"{ns}:[1]")
        (base / "ns" / ns).symlink_to(f"{ns}:[2]")
    (base / "comm").write_text("python3\n" if remote_play else "gamescope-wl\n")
    player_env = (
        b"DISPLAY=:24\0WAYLAND_DISPLAY=player-wayland\0WAYLAND_SOCKET=12\0"
        b"XAUTHORITY=/player/Xauthority\0XDG_RUNTIME_DIR=/player/run\0"
        b"GAMESCOPE_WAYLAND_DISPLAY=gamescope-1\0GAMESCOPE_LIMITER_FILE=/private/limiter\0"
        b"TEST_PLAYER=two\0LD_LIBRARY_PATH=/player/lib\0PULSE_SERVER=unix:/desktop/pulse/native\0"
    )
    (base / "environ").write_bytes(player_env + (b"TWINVERSE_REMOTE_PLAY=1\0" if remote_play else b""))
    children = base / "task/1000/children"
    children.parent.mkdir(parents=True)
    children.write_text(child.name + " ")
    (child / "ns").mkdir(parents=True)
    (child / "comm").write_text("gamescope-wl\n" if remote_play else "steam\n")
    (child / "environ").write_bytes(
        b"DISPLAY=:25\0GAMESCOPE_WAYLAND_DISPLAY=gamescope-2\0LD_LIBRARY_PATH=/steam/private-lib\0"
        b"PULSE_SERVER=unix:/tmp/twinverse-remote-play/run/pulse/native\0"
    )
    nsenter = tmp_path / "nsenter"
    nsenter.write_text(
        '#!/bin/sh\ncase " $* " in *" --target 1000 "*" --mount "*" --pid "*) ;; *) exit 3 ;; esac\n'
        'while [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n'
    )
    nsenter.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("TWINVERSE_TEST_HOST_ONLY", "must not leak")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    desktop = {
        "DISPLAY": ":0",
        "XAUTHORITY": "/desktop/Xauthority",
        "XDG_RUNTIME_DIR": "/desktop/run",
        "XDG_SESSION_TYPE": "wayland" if wayland else "x11",
    }
    if wayland:
        desktop["WAYLAND_DISPLAY"] = "desktop-wayland"
    for key, value in desktop.items():
        monkeypatch.setenv(key, value)
    script = _NSENTER_ATTACH_SCRIPT.replace("/proc/", f"{proc}/")

    result = subprocess.run(
        ["bash", "-c", script, "test-attach", base.name, str(tmp_path), "/usr/bin/env"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    env = dict(line.split("=", 1) for line in result.stdout.splitlines())
    assert env == {
        "HOME": str(tmp_path),
        "TEST_PLAYER": "two",
        "LD_LIBRARY_PATH": "/player/lib",
        "PULSE_SERVER": "unix:/desktop/pulse/native",
        **desktop,
    }


def test_mod_launcher_exists_checks_home_game_mod_layer_and_overlay(monkeypatch, tmp_path):
    """Detect extra executables across player home, host game install, mod layer, and overlay upper."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(Utils, "is_flatpak", lambda: False)
    home = Config.get_steam_home_path(0)
    game = GameModConfig(INSTALL_DIR="Dragons Dogma 2", ENABLED=True)

    home_launcher = ModLauncherConfig(path="tools/helper.sh", location="home")
    assert mod_launcher_exists(0, game, home_launcher) is False
    target = home / home_launcher.path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.touch()
    assert mod_launcher_exists(0, game, home_launcher) is True

    game_launcher = ModLauncherConfig(path="DD2gether/run.sh", location="game")
    assert mod_launcher_exists(0, game, game_launcher) is False

    # Present only in the mod layer: visible when mods enabled, missing when disabled.
    mod_dir = ensure_game_mod_dir(home, game.library_namespace, game.install_dir)
    mod_exec = mod_dir / game_launcher.path
    mod_exec.parent.mkdir(parents=True, exist_ok=True)
    mod_exec.touch()
    assert mod_launcher_exists(0, game, game_launcher) is True
    assert mod_launcher_exists(0, game.model_copy(update={"enabled": False}), game_launcher) is False

    # Present in host game install: visible even when mod overlay is disabled.
    host_exec = tmp_path / ".local/share/Steam/steamapps/common/Dragons Dogma 2" / game_launcher.path
    host_exec.parent.mkdir(parents=True, exist_ok=True)
    host_exec.touch()
    assert mod_launcher_exists(0, game.model_copy(update={"enabled": False}), game_launcher) is True

    # OverlayFS whiteout in upper hides lower layers.
    upper = home / OVERLAY_DIR_NAME / game.library_namespace / _safe_folder_key(game.install_dir) / "upper"
    upper_exec = upper / game_launcher.path
    upper_exec.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.services.game_mods._is_overlay_whiteout", lambda path: path == upper_exec)
    assert mod_launcher_exists(0, game, game_launcher) is False


def test_launcher_missing_and_not_executable_messages_ignore_ld_preload_noise(monkeypatch, running_player):
    """Surface clean localized errors and filter benign 32-bit ld.so preload warnings."""
    service, _sandbox = running_player
    ld_noise = (
        b"ERROR: ld.so: object '/home/user/.tw-in/lib32/libtwinverse_udev.so' "
        b"from LD_PRELOAD cannot be preloaded (wrong ELF class: ELFCLASS32): ignored.\n"
    )

    def spawn_with(stderr_bytes: bytes):
        def _spawn(_command, **kwargs):
            kwargs["stderr"].write(stderr_bytes)
            return Mock(wait=Mock(return_value=1))

        return _spawn

    monkeypatch.setattr(
        Utils,
        "flatpak_spawn_host",
        spawn_with(b"Executable not found inside this instance: /home/u/tool.sh\n" + ld_noise),
    )
    with pytest.raises(TwinverseError, match=t("mods.launcher_missing")):
        service.run_mod_launcher(0, GameModConfig(install_dir="Game"), ModLauncherConfig(path="tool.sh"))

    monkeypatch.setattr(
        Utils,
        "flatpak_spawn_host",
        spawn_with(b"File is not executable inside this instance: /home/u/tool.sh\n" + ld_noise),
    )
    with pytest.raises(TwinverseError, match=t("mods.launcher_not_executable")):
        service.run_mod_launcher(0, GameModConfig(install_dir="Game"), ModLauncherConfig(path="tool.sh"))


def test_presenter_mod_launcher_error_runs_idle_callback_once_and_never_loops(monkeypatch):
    """Failed or missing extra executables notify once via a non-repeating GLib.idle_add callback."""
    presenter = MainPresenter.__new__(MainPresenter)
    presenter.window = Mock()
    # Even if show_toast returned a truthy object, the GLib callback itself must return False.
    presenter.window.show_toast.return_value = object()
    row = Mock()
    row.get_instance_state.return_value = INSTANCE_RUNNING
    presenter._get_player_row = Mock(return_value=row)
    presenter._instance_service = Mock()

    game = GameModConfig(INSTALL_DIR="Dragons Dogma 2")
    launcher = ModLauncherConfig(path="tools/missing.sh", location="home")

    # 1. Missing executable is caught before launching and notifies once without spawning a worker.
    presenter.on_mod_launcher_run_requested(0, game, launcher)
    presenter._instance_service.run_mod_launcher.assert_not_called()
    row.refresh_mod_launchers.assert_called_once()
    presenter.window.show_toast.assert_called_once()
    assert presenter.window.show_toast.call_args.kwargs["level"] == ERROR
    assert t("mods.launcher_missing") in presenter.window.show_toast.call_args.args[0]

    # 2. If the executable exists on disk but fails to start, the scheduled GLib callback returns False.
    presenter.window.show_toast.reset_mock()
    row.refresh_mod_launchers.reset_mock()
    home = Config.get_steam_home_path(0)
    existing = home / launcher.path
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.touch()
    presenter._instance_service.run_mod_launcher.side_effect = TwinverseError("boom")

    scheduled: list[tuple] = []
    done = threading.Event()

    def fake_idle_add(func, *args):
        scheduled.append((func, args))
        done.set()
        return 1

    monkeypatch.setattr("src.gui.presenters.main_presenter.GLib.idle_add", fake_idle_add)
    presenter.on_mod_launcher_run_requested(0, game, launcher)
    assert done.wait(timeout=5)
    assert len(scheduled) == 1
    callback, args = scheduled[0]
    result = callback(*args)
    assert result is False
    row.refresh_mod_launchers.assert_called_once()
    presenter.window.show_toast.assert_called_once()
    assert presenter.window.show_toast.call_args.kwargs["level"] == ERROR
    assert "boom" in presenter.window.show_toast.call_args.args[0]
