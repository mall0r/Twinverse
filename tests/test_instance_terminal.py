"""Check terminal isolation, live nsenter attach, and host launching."""

import os
import shutil
import subprocess
import time
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from src.core import Config, Utils
from src.core.exceptions import DependencyError, TwinverseError
from src.models import GameModConfig, ModLauncherConfig, PlayerInstanceConfig, Profile
from src.services.instance import (
    _FIND_SANDBOX_PID_SCRIPT,
    _NSENTER_ATTACH_SCRIPT,
    InstanceService,
)
from src.services.instance_registry import NATIVE, InstanceRecord


@pytest.mark.parametrize("flatpak", [False, True])
@pytest.mark.parametrize("steamdeck", [False, True])
def test_terminal_matches_start_except_application(monkeypatch, tmp_path, flatpak, steamdeck):
    """Use the same sandbox for both launches, but give only Steam a private D-Bus session."""
    service = InstanceService.__new__(InstanceService)
    service.logger = Mock()
    service.device_manager = Mock()
    service._virtual_joystick_path = None
    service._virtual_joystick_checked = False
    service.virtual_device = Mock()
    service.virtual_device.create_virtual_joystick.return_value = "/dev/input/virtual-test"
    service.pids = {}
    service.pgids = {}
    service.processes = {}
    service._sync_app_manifests = Mock()
    native_launch = Mock(return_value=(Mock(pid=123), 123))
    flatpak_launch = Mock(return_value=(Mock(pid=456), 456))
    service._launch_natively = native_launch
    service._launch_in_flatpak = flatpak_launch
    host_home = tmp_path / "host"
    monkeypatch.setattr(Path, "home", lambda: host_home)
    monkeypatch.setattr(Config, "get_steam_home_path", lambda i: tmp_path / f"player {i}")
    monkeypatch.setattr(Config, "logs_dir", lambda: tmp_path / "logs")
    monkeypatch.setattr(Config, "cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(Utils, "is_flatpak", lambda: flatpak)
    monkeypatch.setattr("src.services.virtual_uinput.is_input_bridge_available", lambda *a, **kw: False)
    monkeypatch.setattr("src.services.cmd_builder.stage_virtual_uinput", lambda *a, **kw: None)
    run = Mock(return_value=CompletedProcess([], 0, "/usr/bin/konsole\n", ""))
    monkeypatch.setattr("subprocess.run", run)
    value = "spaces; $(touch unexpected)"
    profile = Profile(
        enable_gamescope_wsi=True,
        use_gamescope=True,
        use_steamdeck_tag=steamdeck,
        player_configs=[
            PlayerInstanceConfig(),
            PlayerInstanceConfig(env={"TEST_VALUE": value}, audio_device_id="player-output"),
        ],
    )

    service.open_terminal(profile, 1)
    service._sync_app_manifests.assert_not_called()
    launch = flatpak_launch if flatpak else native_launch
    unused_launch = native_launch if flatpak else flatpak_launch
    _, command, terminal_env = launch.call_args.args
    service.virtual_device.create_virtual_joystick.assert_called_once()
    assert service.processes == {}

    service.launch_instance(profile, 1, use_gamescope_override=False)
    service._sync_app_manifests.assert_called_once_with(tmp_path / "player 1")
    _, start_command, start_env = launch.call_args.args
    application_start = command.index("--") + 1
    assert command[:application_start] == start_command[:application_start]
    assert command[application_start:] == ["/usr/bin/konsole", "--separate", "-e", "bash", "-i"]
    assert start_command[application_start:] == ["dbus-run-session", "--", "steam", "-private_ip_override", "192.0.2.2"]
    assert terminal_env == start_env == {"ENABLE_GAMESCOPE_WSI": "0", "PULSE_SINK": "player-output"}
    assert command[0] == "bwrap"
    assert "--unshare-pid" in command
    assert "/dev/input/virtual-test" in command
    unused_launch.assert_not_called()
    bind = command.index(str(tmp_path / "player 1"))
    assert command[bind - 1 : bind + 2] == ["--bind", str(tmp_path / "player 1"), str(host_home)]
    env = command.index("TEST_VALUE")
    assert command[env - 1 : env + 2] == ["--setenv", "TEST_VALUE", value]
    assert "gamescope" not in command
    assert "steam" not in command
    assert profile.enable_gamescope_wsi is True
    assert profile.use_gamescope is True
    assert (tmp_path / "player 1/.local/share/Steam/steamapps").is_dir()
    assert not (tmp_path / "player 0").exists()


def test_missing_terminal_reports_dependency_error(monkeypatch):
    """Verify missing host terminals raise a dependency error."""
    service = InstanceService.__new__(InstanceService)
    spawn = Mock(return_value=CompletedProcess([], 1, "", ""))
    monkeypatch.setattr(Utils, "flatpak_spawn_host", spawn)

    with pytest.raises(DependencyError, match="No supported terminal"):
        service.open_terminal(Profile(), 0)

    assert spawn.call_count == 1


@pytest.mark.parametrize("flatpak", [False, True])
def test_open_terminal_attaches_to_running_instance(monkeypatch, tmp_path, flatpak):
    """Opening a terminal on an already-running instance must nsenter it, not launch a second bwrap."""
    service = InstanceService.__new__(InstanceService)
    running_proc = Mock()
    running_proc.poll.return_value = None
    service.processes = {1: running_proc}
    service.pgids = {1: 4242}
    service.pids = {1: 4242}
    service.virtual_device = Mock()
    service._prepare_instance_launch = Mock()
    service._launch_natively = Mock()
    service._launch_in_flatpak = Mock()
    service._sync_app_manifests = Mock()

    host_home = tmp_path / "host"
    host_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: host_home)
    monkeypatch.setattr(Utils, "is_flatpak", lambda: flatpak)
    monkeypatch.setenv("PYTHONHOME", "/bad/pyhome")
    monkeypatch.setenv("PYTHONPATH", "/bad/pypath")
    monkeypatch.setattr("time.sleep", lambda *_: None)

    spawned_proc = Mock()
    spawned_proc.poll.return_value = None

    if flatpak:
        spawn_calls = []

        def fake_spawn(command, async_=False, **kwargs):
            spawn_calls.append((command, async_, kwargs))
            if async_:
                return spawned_proc
            if command[:2] == ["sh", "-c"] and "command -v nsenter" in command[2]:
                return CompletedProcess(command, 0, "", "")
            if command[:2] == ["bash", "-c"] and command[3] == "twinverse-find-sandbox":
                assert command[4] == "4242"
                return CompletedProcess(command, 0, "7777\n", "")
            return CompletedProcess(command, 0, "/usr/bin/konsole\n", "")

        monkeypatch.setattr(Utils, "flatpak_spawn_host", fake_spawn)
        popen_mock = Mock()
        monkeypatch.setattr("subprocess.Popen", popen_mock)
    else:
        monkeypatch.setattr(
            Utils,
            "flatpak_spawn_host",
            Mock(return_value=CompletedProcess([], 0, "/usr/bin/konsole\n", "")),
        )
        monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/nsenter" if name == "nsenter" else None)
        monkeypatch.setattr(service, "_find_native_sandbox_pid", Mock(return_value=(7777, False)))
        popen_mock = Mock(return_value=spawned_proc)
        monkeypatch.setattr("subprocess.Popen", popen_mock)

    service.open_terminal(Profile(), 1)

    service._prepare_instance_launch.assert_not_called()
    service._launch_natively.assert_not_called()
    service._launch_in_flatpak.assert_not_called()
    service._sync_app_manifests.assert_not_called()
    service.virtual_device.create_virtual_joystick.assert_not_called()
    assert service.processes == {1: running_proc}
    assert service.pgids == {1: 4242}
    assert service.pids == {1: 4242}

    expected_cmd = [
        "/usr/bin/konsole",
        "--separate",
        "-e",
        "bash",
        "-c",
        _NSENTER_ATTACH_SCRIPT,
        "twinverse-terminal",
        "7777",
        str(host_home),
    ]
    if flatpak:
        popen_mock.assert_not_called()
        async_calls = [(cmd, kw) for cmd, is_async, kw in spawn_calls if is_async]
        assert len(async_calls) == 1
        actual_cmd, kwargs = async_calls[0]
    else:
        popen_mock.assert_called_once()
        actual_cmd = popen_mock.call_args.args[0]
        kwargs = popen_mock.call_args.kwargs

    assert actual_cmd == expected_cmd
    assert kwargs["start_new_session"] is True
    assert kwargs["cwd"] == host_home
    assert "PYTHONHOME" not in kwargs["env"]
    assert "PYTHONPATH" not in kwargs["env"]


def test_open_terminal_attaches_to_recovered_instance_from_registry(monkeypatch, tmp_path):
    """Instances recovered via the registry also attach directly instead of starting a new bwrap."""
    service = InstanceService.__new__(InstanceService)
    service.processes = {}
    service.pgids = {}
    service.pids = {}
    record = InstanceRecord(instance=0, pgid=5555, mode=NATIVE, home=str(tmp_path / "player 0"))
    service._registry = Mock()
    service._registry.load.return_value = [record]
    service._probe = Mock()
    service._probe.alive.return_value = True
    service._prepare_instance_launch = Mock()

    host_home = tmp_path / "host"
    host_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: host_home)
    monkeypatch.setattr(Utils, "is_flatpak", lambda: False)
    monkeypatch.setattr(
        Utils,
        "flatpak_spawn_host",
        Mock(return_value=CompletedProcess([], 0, "/usr/bin/kitty\n", "")),
    )
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/nsenter" if name == "nsenter" else None)
    monkeypatch.setattr(service, "_find_native_sandbox_pid", Mock(return_value=(8888, False)))
    monkeypatch.setattr("time.sleep", lambda *_: None)
    spawned_proc = Mock()
    spawned_proc.poll.return_value = None
    popen_mock = Mock(return_value=spawned_proc)
    monkeypatch.setattr("subprocess.Popen", popen_mock)

    service.open_terminal(Profile(), 0)

    service._prepare_instance_launch.assert_not_called()
    popen_mock.assert_called_once()
    assert popen_mock.call_args.args[0][:3] == ["/usr/bin/kitty", "bash", "-c"]
    assert popen_mock.call_args.args[0][-2:] == ["8888", str(host_home)]


@pytest.mark.parametrize("flatpak", [False, True])
def test_open_terminal_running_instance_missing_nsenter_raises(monkeypatch, flatpak):
    """Missing host nsenter fails cleanly without spawning a conflicting second sandbox."""
    service = InstanceService.__new__(InstanceService)
    running_proc = Mock()
    running_proc.poll.return_value = None
    service.processes = {0: running_proc}
    service.pgids = {0: 3333}
    service._prepare_instance_launch = Mock()

    monkeypatch.setattr(Utils, "is_flatpak", lambda: flatpak)
    if flatpak:

        def fake_spawn(command, async_=False, **kwargs):
            if command[:2] == ["sh", "-c"] and "command -v nsenter" in command[2]:
                return CompletedProcess(command, 1, "", "")
            return CompletedProcess(command, 0, "/usr/bin/konsole\n", "")

        monkeypatch.setattr(Utils, "flatpak_spawn_host", fake_spawn)
    else:
        monkeypatch.setattr(
            Utils,
            "flatpak_spawn_host",
            Mock(return_value=CompletedProcess([], 0, "/usr/bin/konsole\n", "")),
        )
        monkeypatch.setattr(shutil, "which", lambda _name: None)

    with pytest.raises(DependencyError, match="nsenter"):
        service.open_terminal(Profile(), 0)

    service._prepare_instance_launch.assert_not_called()


@pytest.mark.parametrize(
    ("find_result", "match"),
    [
        ((None, False), "Could not locate the running sandbox"),
        ((None, True), "does not use a user namespace"),
    ],
)
def test_open_terminal_running_instance_unresolvable_sandbox_raises(monkeypatch, find_result, match):
    """If the running sandbox PID cannot be attached, raise TwinverseError instead of launching a duplicate bwrap."""
    service = InstanceService.__new__(InstanceService)
    running_proc = Mock()
    running_proc.poll.return_value = None
    service.processes = {0: running_proc}
    service.pgids = {0: 3333}
    service._ATTACH_PID_TIMEOUT = 0.0
    service._prepare_instance_launch = Mock()

    monkeypatch.setattr(Utils, "is_flatpak", lambda: False)
    monkeypatch.setattr(
        Utils,
        "flatpak_spawn_host",
        Mock(return_value=CompletedProcess([], 0, "/usr/bin/konsole\n", "")),
    )
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/nsenter" if name == "nsenter" else None)
    monkeypatch.setattr(service, "_find_native_sandbox_pid", Mock(return_value=find_result))

    with pytest.raises(TwinverseError, match=match):
        service.open_terminal(Profile(), 0)

    service._prepare_instance_launch.assert_not_called()


def _make_fake_proc_entry(proc_root: Path, pid: int, comm: str, state: str, ppid: int, pgrp: int, mnt: str, user: str):
    """Populate a synthetic ``/proc/<pid>`` entry for sandbox-discovery unit tests."""
    pdir = proc_root / str(pid)
    nsdir = pdir / "ns"
    nsdir.mkdir(parents=True)
    fields = " ".join(["0"] * 18)
    (pdir / "stat").write_text(f"{pid} ({comm}) {state} {ppid} {pgrp} {fields} 100\n", encoding="utf-8")
    os.symlink(mnt, nsdir / "mnt")
    os.symlink(user, nsdir / "user")


def test_find_native_sandbox_pid_prefers_outer_bwrap_over_nested_sandbox(tmp_path):
    """BFS discovery picks the outer bwrap child (parent in host mntns), skipping zombies and nested srt-bwrap."""
    fake_proc = tmp_path / "proc"
    (fake_proc / "self" / "ns").mkdir(parents=True)
    os.symlink("mnt:[1]", fake_proc / "self" / "ns" / "mnt")
    os.symlink("user:[1]", fake_proc / "self" / "ns" / "user")

    # Host input bridge -> bwrap (still host mntns) -> gamescope (outer sandbox) -> srt-bwrap (nested, lower PID)
    _make_fake_proc_entry(fake_proc, 100, "input-bridge", "S", 1, 100, "mnt:[1]", "user:[1]")
    _make_fake_proc_entry(fake_proc, 101, "bwrap", "S", 100, 100, "mnt:[1]", "user:[1]")
    _make_fake_proc_entry(fake_proc, 201, "exited-child", "Z", 101, 100, "mnt:[2]", "user:[2]")
    _make_fake_proc_entry(fake_proc, 200, "gamescope", "S", 101, 100, "mnt:[2]", "user:[2]")
    _make_fake_proc_entry(fake_proc, 150, "srt-bwrap", "S", 200, 150, "mnt:[3]", "user:[3]")

    assert InstanceService._find_native_sandbox_pid(100, proc_root=fake_proc, euid=1000) == (200, False)

    # Setuid bwrap (different mntns, same host userns) under unprivileged user reports missing_userns=True.
    setuid_proc = tmp_path / "proc_setuid"
    (setuid_proc / "self" / "ns").mkdir(parents=True)
    os.symlink("mnt:[1]", setuid_proc / "self" / "ns" / "mnt")
    os.symlink("user:[1]", setuid_proc / "self" / "ns" / "user")
    _make_fake_proc_entry(setuid_proc, 101, "bwrap", "S", 1, 101, "mnt:[1]", "user:[1]")
    _make_fake_proc_entry(setuid_proc, 200, "steam", "S", 101, 101, "mnt:[2]", "user:[1]")

    assert InstanceService._find_native_sandbox_pid(101, proc_root=setuid_proc, euid=1000) == (None, True)
    assert InstanceService._find_native_sandbox_pid(101, proc_root=setuid_proc, euid=0) == (200, False)


def test_find_native_sandbox_pid_steps_past_unshare_pid_bwrap_reaper(tmp_path):
    """With --unshare-pid, step past bwrap's PID-1 reaper into the sandbox app child."""
    fake_proc = tmp_path / "proc"
    (fake_proc / "self" / "ns").mkdir(parents=True)
    os.symlink("mnt:[1]", fake_proc / "self" / "ns" / "mnt")
    os.symlink("user:[1]", fake_proc / "self" / "ns" / "user")

    # Host bwrap -> PID-1 bwrap reaper (mnt:[2]) -> gamescope (mnt:[2]) -> nested srt-bwrap (mnt:[3])
    _make_fake_proc_entry(fake_proc, 100, "bwrap", "S", 1, 100, "mnt:[1]", "user:[1]")
    _make_fake_proc_entry(fake_proc, 101, "bwrap", "S", 100, 100, "mnt:[2]", "user:[2]")
    _make_fake_proc_entry(fake_proc, 199, "exited", "Z", 101, 100, "mnt:[2]", "user:[2]")
    _make_fake_proc_entry(fake_proc, 200, "gamescope", "S", 101, 100, "mnt:[2]", "user:[2]")
    _make_fake_proc_entry(fake_proc, 150, "srt-bwrap", "S", 101, 100, "mnt:[3]", "user:[3]")

    assert InstanceService._find_native_sandbox_pid(100, proc_root=fake_proc, euid=1000) == (200, False)

    # Without an app child yet, fall back to the bwrap PID-1 reaper rather than failing or picking srt-bwrap.
    fallback_proc = tmp_path / "proc_fallback"
    (fallback_proc / "self" / "ns").mkdir(parents=True)
    os.symlink("mnt:[1]", fallback_proc / "self" / "ns" / "mnt")
    os.symlink("user:[1]", fallback_proc / "self" / "ns" / "user")
    _make_fake_proc_entry(fallback_proc, 100, "bwrap", "S", 1, 100, "mnt:[1]", "user:[1]")
    _make_fake_proc_entry(fallback_proc, 101, "bwrap", "S", 100, 100, "mnt:[2]", "user:[2]")
    _make_fake_proc_entry(fallback_proc, 150, "srt-bwrap", "S", 101, 100, "mnt:[3]", "user:[3]")

    assert InstanceService._find_native_sandbox_pid(100, proc_root=fallback_proc, euid=1000) == (101, False)
    assert "pid:pid" in _NSENTER_ATTACH_SCRIPT


def test_real_bwrap_overlayfs_attach_enters_running_sandbox_without_ebusy(monkeypatch, tmp_path):
    """Attach two shells and a mod helper to the same running bwrap+OverlayFS sandbox."""
    if not (shutil.which("bwrap") and shutil.which("nsenter")):
        pytest.skip("bwrap and nsenter are required for live sandbox attach integration test")

    # Verify unprivileged bwrap works in this environment (e.g. CI containers may disable userns).
    probe = subprocess.run(
        ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--", "true"],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        pytest.skip(f"unprivileged bwrap unavailable: {probe.stderr.strip()}")

    host_home = tmp_path / "host_home"
    inst_home = tmp_path / "inst_home"
    lower = tmp_path / "lower"
    upper = tmp_path / "upper"
    work = tmp_path / "work"
    merged = host_home / "shared"
    for directory in (host_home, inst_home, lower, upper, work, inst_home / "shared"):
        directory.mkdir(parents=True, exist_ok=True)
    (inst_home / "marker.txt").write_text("instance-home-ok\n", encoding="utf-8")
    (lower / "base.txt").write_text("lower-layer-ok\n", encoding="utf-8")
    special_value = "hello world; $(echo should_not_run)"

    bwrap_cmd = [
        "bwrap",
        "--dev-bind",
        "/",
        "/",
        "--dev-bind",
        "/dev",
        "/dev",
        "--proc",
        "/proc",
        "--unshare-pid",
        "--tmpfs",
        "/tmp",
        "--unshare-ipc",
        "--die-with-parent",
        "--bind",
        str(inst_home),
        str(host_home),
        "--overlay-src",
        str(lower),
        "--overlay",
        str(upper),
        str(work),
        str(merged),
        "--setenv",
        "HOME",
        str(host_home),
        "--setenv",
        "TEST_SPECIAL",
        special_value,
        "--setenv",
        "LD_PRELOAD",
        "/nonexistent/lib32/libtwinverse_uinput.so",
        "--",
        "sh",
        "-c",
        "printf 'live-tmp-ok\\n' > /tmp/from_instance; exec sleep 30",
    ]
    instance_proc = subprocess.Popen(bwrap_cmd, preexec_fn=os.setpgrp, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        target_pid = None
        for _ in range(30):
            pid, missing_userns = InstanceService._find_native_sandbox_pid(instance_proc.pid)
            assert not missing_userns
            if pid is not None:
                target_pid = pid
                break
            time.sleep(0.1)
        assert target_pid is not None, f"sandbox PID not found; stderr={instance_proc.stderr.read().decode()}"

        # Verify the Flatpak host bash discovery script resolves the same PID.
        flatpak_probe = subprocess.run(
            ["bash", "-c", _FIND_SANDBOX_PID_SCRIPT, "twinverse-find-sandbox", str(instance_proc.pid)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert flatpak_probe.returncode == 0
        assert int(flatpak_probe.stdout.strip()) == target_pid

        # Wait briefly for the sandbox child to finish writing /tmp/from_instance.
        time.sleep(0.15)

        # Attach two interactive shells simultaneously into the running sandbox.
        shell_cmds = [
            (
                "pwd\n"
                "cat marker.txt\n"
                "cat /tmp/from_instance\n"
                "cat shared/base.txt\n"
                f"printf 'from-term-{idx}\\n' > shared/term_{idx}.txt\n"
                "printf 'SPECIAL=%s\\n' \"$TEST_SPECIAL\"\n"
                "printf 'PRELOAD=%s\\n' \"${LD_PRELOAD:-UNSET}\"\n"
                "printf 'PIDNS=%s\\n' \"$(readlink /proc/self/ns/pid)\"\n"
                "exit 0\n"
            )
            for idx in (1, 2)
        ]
        clean_host_env = {k: v for k, v in os.environ.items() if k not in {"LD_PRELOAD", "BASH_ENV"}}
        attach_procs = [
            subprocess.Popen(
                ["bash", "-c", _NSENTER_ATTACH_SCRIPT, "twinverse-terminal", str(target_pid), str(host_home)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=clean_host_env,
                text=True,
            )
            for _ in shell_cmds
        ]
        outputs = [proc.communicate(script, timeout=10) for proc, script in zip(attach_procs, shell_cmds)]

        expected_pidns = os.readlink(f"/proc/{target_pid}/ns/pid")
        assert expected_pidns != os.readlink("/proc/self/ns/pid")
        for idx, (proc, (stdout, stderr)) in enumerate(zip(attach_procs, outputs), start=1):
            assert proc.returncode == 0, f"attached terminal {idx} failed: stderr={stderr!r}"
            assert str(host_home) in stdout
            assert "instance-home-ok" in stdout
            assert "live-tmp-ok" in stdout
            assert "lower-layer-ok" in stdout
            assert f"SPECIAL={special_value}" in stdout
            assert "PRELOAD=UNSET" in stdout
            assert f"PIDNS={expected_pidns}" in stdout
            assert "cannot be preloaded" not in stderr
            assert (upper / f"term_{idx}.txt").read_text(encoding="utf-8") == f"from-term-{idx}\n"
            assert not (lower / f"term_{idx}.txt").exists()

        # A native mod helper can join the same namespace without a terminal.
        tools = inst_home / "Mod Tools"
        tools.mkdir()
        helper = tools / "launcher; tool.sh"
        helper.write_text(
            "#!/bin/sh\ncat /tmp/from_instance > started\n"
            'printf "%s\\n" "$TEST_SPECIAL" > "$HOME/shared/helper.txt"\n',
            encoding="utf-8",
        )
        helper.chmod(0o700)
        monkeypatch.setattr(Path, "home", lambda: host_home)
        monkeypatch.setattr(Config, "get_steam_home_path", lambda _: inst_home)
        monkeypatch.setattr(Utils, "is_flatpak", lambda: False)
        service = InstanceService.__new__(InstanceService)
        service.processes = {0: instance_proc}
        service.pgids = {0: instance_proc.pid}
        service.run_mod_launcher(
            0, GameModConfig(install_dir="Game"), ModLauncherConfig(path=helper.relative_to(inst_home).as_posix())
        )
        assert (tools / "started").read_text() == "live-tmp-ok\n"
        assert (upper / "helper.txt").read_text() == f"{special_value}\n"
        assert not (host_home / "Mod Tools").exists()

        # Closing attached programs must leave the running instance alive.
        assert instance_proc.poll() is None
    finally:
        instance_proc.terminate()
        try:
            instance_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            instance_proc.kill()
            instance_proc.wait(timeout=5)
