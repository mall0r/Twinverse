"""Tests for sanitizing Twinverse sandbox env vars and routing Steam URIs locally."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from src.core import Config, Utils
from src.models import Profile
from src.services.cmd_builder import CommandBuilder
from src.services.host_opener_guard import (
    REAL_OPENERS_DIR,
    build_host_opener_mounts,
    discover_host_openers,
    render_opener_wrapper,
)


def _make_env_dumper(path: Path) -> None:
    """Create a small executable script that prints its argv and env as JSON."""
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        'print(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ)}))\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def test_wrapper_strips_twinverse_vars_and_preserves_user_entries(tmp_path):
    """Sanitizer removes Twinverse preload/env entries while keeping unrelated user settings and args."""
    real_opener = tmp_path / "real-opener"
    _make_env_dumper(real_opener)

    wrapper = tmp_path / "wrapper-opener"
    wrapper.write_text(render_opener_wrapper(str(real_opener), opener_name="xdg-open"), encoding="utf-8")
    wrapper.chmod(0o755)

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": "/home/player",
        "KEEP_ME": "unchanged",
        "LD_PRELOAD": (
            "/usr/lib/user_preload.so:"
            "/home/player/.tw-in/lib64/libtwinverse_uinput.so:"
            "/home/player/.tw-in/lib64/libtwinverse_udev.so "
            "/home/player/.tw-in/lib32/libtwinverse_uinput.so:"
            "/home/player/.tw-in/lib32/libtwinverse_udev.so"
        ),
        "BASH_ENV": "/tmp/twinverse-webhelper/gate.sh",
        "TWINVERSE_ORIGINAL_BASH_ENV": "/home/player/.custom_bash_env",
        "TWINVERSE_VIRTUAL_UINPUT": "1",
        "TWINVERSE_VIRTUAL_UINPUT_PRELOAD": "/home/player/.tw-in/lib64/libtwinverse_uinput.so",
        "TWINVERSE_UINPUT_SOCKET_DIR": "/home/player/.tw-in/sock",
        "TWINVERSE_PHYSICAL_BRIDGE": "1",
        "TWINVERSE_HIDRAW_FILTER": "1",
        "TWINVERSE_SHARE_REMOTE_PLAY_PORT": "1",
        "TWINVERSE_REMOTE_PLAY": "1",
        "PULSE_SERVER": "unix:/run/pressure-vessel/pulse/native",
        "PIPEWIRE_REMOTE": "pipewire-0",
        "PIPEWIRE_RUNTIME_DIR": "/tmp/twinverse-remote-play/run",
        "TWINVERSE_INSTANCE": "2",
        "steam_master_ipc_name_override": "127.0.0.1:61116",
        "gamescope_touch_click_mode": "lua-hook",
        "GAMESCOPE_LIMITER_FILE": "/run/user/1000/gamescope-limiter-1",
        "PRESSURE_VESSEL_FILESYSTEMS_RO": (
            "/opt/user:/run/user/1000/gamescope-limiter-1:/tmp/twinverse-remote-play/run:/srv/extra"
        ),
        "ENABLE_GAMESCOPE_WSI": "0",
        "MANGOHUD_CONFIGFILE": "/home/player/.config/twinverse/mangoapp.conf",
    }
    args = ["/mnt/Games/Dragons Dogma 2/OnlineFix.ini", "arg with $(no-eval) & spaces"]
    result = subprocess.run([str(wrapper), *args], env=env, capture_output=True, text=True, check=True)
    payload = json.loads(result.stdout)

    assert payload["argv"] == args
    out_env = payload["env"]
    assert out_env["KEEP_ME"] == "unchanged"
    assert out_env["LD_PRELOAD"] == "/usr/lib/user_preload.so"
    assert out_env["BASH_ENV"] == "/home/player/.custom_bash_env"
    assert out_env["PRESSURE_VESSEL_FILESYSTEMS_RO"] == "/opt/user:/srv/extra"
    for removed in (
        "TWINVERSE_VIRTUAL_UINPUT",
        "TWINVERSE_VIRTUAL_UINPUT_PRELOAD",
        "TWINVERSE_UINPUT_SOCKET_DIR",
        "TWINVERSE_PHYSICAL_BRIDGE",
        "TWINVERSE_HIDRAW_FILTER",
        "TWINVERSE_SHARE_REMOTE_PLAY_PORT",
        "TWINVERSE_REMOTE_PLAY",
        "PULSE_SERVER",
        "PIPEWIRE_REMOTE",
        "PIPEWIRE_RUNTIME_DIR",
        "TWINVERSE_INSTANCE",
        "TWINVERSE_ORIGINAL_BASH_ENV",
        "steam_master_ipc_name_override",
        "gamescope_touch_click_mode",
        "GAMESCOPE_LIMITER_FILE",
        "ENABLE_GAMESCOPE_WSI",
        "MANGOHUD_CONFIGFILE",
    ):
        assert removed not in out_env


def test_wrapper_unsets_ld_preload_and_bash_env_when_only_twinverse_entries_present(tmp_path):
    """Empty results after stripping are unset cleanly instead of leaving empty env strings."""
    real_opener = tmp_path / "real-opener"
    _make_env_dumper(real_opener)

    wrapper = tmp_path / "wrapper-opener"
    wrapper.write_text(render_opener_wrapper(str(real_opener), opener_name="kde-open"), encoding="utf-8")
    wrapper.chmod(0o755)

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LD_PRELOAD": "/home/player/.tw-in/lib64/libtwinverse_uinput.so:/home/player/.tw-in/lib32/libtwinverse_udev.so",
        "BASH_ENV": "/tmp/twinverse-webhelper/gate.sh",
        "GAMESCOPE_LIMITER_FILE": "/run/user/1000/gamescope-limiter-1",
        "PRESSURE_VESSEL_FILESYSTEMS_RO": "/run/user/1000/gamescope-limiter-1",
        "MANGOHUD_CONFIGFILE": "/home/player/.config/MangoHud/custom.conf",
    }
    result = subprocess.run([str(wrapper)], env=env, capture_output=True, text=True, check=True)
    out_env = json.loads(result.stdout)["env"]

    assert "LD_PRELOAD" not in out_env
    assert "BASH_ENV" not in out_env
    assert "PRESSURE_VESSEL_FILESYSTEMS_RO" not in out_env
    assert out_env["MANGOHUD_CONFIGFILE"] == "/home/player/.config/MangoHud/custom.conf"


@pytest.mark.parametrize(
    ("opener_name", "args", "expected_url"),
    [
        ("xdg-open", ["steam://rungameid/2054970"], "steam://rungameid/2054970"),
        ("kde-open", ["--", "Steam://open/games"], "Steam://open/games"),
        ("kioclient", ["exec", "steamlink://rungameid/480"], "steamlink://rungameid/480"),
        ("gio", ["open", "--", "STEAM://rungameid/2054970"], "STEAM://rungameid/2054970"),
    ],
)
def test_wrapper_routes_steam_urls_to_sandbox_steam_remote(tmp_path, opener_name, args, expected_url):
    """Steam URIs go straight to the sandbox's steam-runtime-steam-remote without calling host openers."""
    fake_home = tmp_path / "home"
    steam_dir = fake_home / ".steam"
    remote_dir = fake_home / ".steam/root/ubuntu12_32/steam-runtime/amd64/usr/bin"
    steam_dir.mkdir(parents=True)
    remote_dir.mkdir(parents=True)
    os.mkfifo(steam_dir / "steam.pipe")

    remote_log = tmp_path / "remote.json"
    remote_bin = remote_dir / "steam-runtime-steam-remote"
    remote_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(remote_log)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'env': dict(os.environ)}}))\n",
        encoding="utf-8",
    )
    remote_bin.chmod(0o755)

    real_opener = tmp_path / "real-opener"
    real_opener.write_text("#!/bin/sh\necho HOST_OPENER_SHOULD_NOT_RUN >&2\nexit 99\n", encoding="utf-8")
    real_opener.chmod(0o755)

    wrapper = tmp_path / opener_name
    wrapper.write_text(render_opener_wrapper(str(real_opener), opener_name=opener_name), encoding="utf-8")
    wrapper.chmod(0o755)

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(fake_home),
        "LD_PRELOAD": "/home/player/.tw-in/lib64/libtwinverse_uinput.so",
        "LD_AUDIT": "/home/player/.local/share/SLSsteam/SLSsteam.so",
        "TWINVERSE_VIRTUAL_UINPUT": "1",
    }
    result = subprocess.run([str(wrapper), *args], env=env, capture_output=True, text=True, check=True)
    assert "HOST_OPENER_SHOULD_NOT_RUN" not in result.stderr

    payload = json.loads(remote_log.read_text(encoding="utf-8"))
    assert payload["argv"] == [expected_url]
    assert "LD_PRELOAD" not in payload["env"]
    assert "LD_AUDIT" not in payload["env"]
    assert payload["env"]["HOME"] == str(fake_home)


def test_wrapper_steam_url_falls_back_to_sandbox_steam_preserving_env(tmp_path):
    """When steam-runtime-steam-remote reports Steam is not running, fall back to sandbox ``steam`` with full env."""
    fake_home = tmp_path / "home"
    steam_dir = fake_home / ".steam"
    remote_dir = fake_home / ".steam/root/ubuntu12_32/steam-runtime/amd64/usr/bin"
    bin_dir = tmp_path / "bin"
    for directory in (steam_dir, remote_dir, bin_dir):
        directory.mkdir(parents=True)
    os.mkfifo(steam_dir / "steam.pipe")

    # Simulate stale steam.pipe where steam-runtime-steam-remote fails with ENXIO.
    remote_bin = remote_dir / "steam-runtime-steam-remote"
    remote_bin.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    remote_bin.chmod(0o755)

    fake_steam = bin_dir / "steam"
    _make_env_dumper(fake_steam)

    real_opener = tmp_path / "real-opener"
    real_opener.write_text("#!/bin/sh\necho HOST_OPENER_SHOULD_NOT_RUN >&2\nexit 99\n", encoding="utf-8")
    real_opener.chmod(0o755)

    wrapper = tmp_path / "xdg-open"
    wrapper.write_text(render_opener_wrapper(str(real_opener), opener_name="xdg-open"), encoding="utf-8")
    wrapper.chmod(0o755)

    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(fake_home),
        "LD_PRELOAD": "/home/player/.tw-in/lib64/libtwinverse_uinput.so",
        "TWINVERSE_VIRTUAL_UINPUT": "1",
        "steam_master_ipc_name_override": "127.0.0.1:61116",
    }
    result = subprocess.run(
        [str(wrapper), "steam://rungameid/2054970"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(result.stdout)
    assert payload["argv"] == ["steam://rungameid/2054970"]
    assert payload["env"]["TWINVERSE_VIRTUAL_UINPUT"] == "1"
    assert payload["env"]["steam_master_ipc_name_override"] == "127.0.0.1:61116"
    assert payload["env"]["LD_PRELOAD"] == "/home/player/.tw-in/lib64/libtwinverse_uinput.so"


@pytest.mark.parametrize(
    ("opener_name", "args"),
    [
        ("kioclient", ["copy", "steam://rungameid/2054970", "/tmp/out"]),
        ("gio", ["info", "steam://rungameid/2054970"]),
        ("xdg-open", ["https://store.steampowered.com/"]),
    ],
)
def test_wrapper_does_not_hijack_non_open_subcommands_or_http_urls(tmp_path, opener_name, args):
    """Non-open subcommands and non-Steam URLs still sanitize env and reach the real host opener."""
    real_opener = tmp_path / "real-opener"
    _make_env_dumper(real_opener)

    wrapper = tmp_path / opener_name
    wrapper.write_text(render_opener_wrapper(str(real_opener), opener_name=opener_name), encoding="utf-8")
    wrapper.chmod(0o755)

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "TWINVERSE_VIRTUAL_UINPUT": "1",
    }
    result = subprocess.run([str(wrapper), *args], env=env, capture_output=True, text=True, check=True)
    payload = json.loads(result.stdout)
    assert payload["argv"] == args
    assert "TWINVERSE_VIRTUAL_UINPUT" not in payload["env"]


def test_discover_host_openers_native_deduplicates_symlinks_and_skips_home(monkeypatch, tmp_path):
    """Native discovery resolves symlinks, deduplicates targets, and ignores files under HOME."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    sys_bin = tmp_path / "usr_bin"
    sys_bin.mkdir()

    home_xdg = fake_home / "xdg-open"
    home_xdg.write_text("#!/bin/sh\n", encoding="utf-8")
    home_xdg.chmod(0o755)

    kioclient = sys_bin / "kioclient"
    kioclient.write_text("#!/bin/sh\n", encoding="utf-8")
    kioclient.chmod(0o755)
    kioclient5 = sys_bin / "kioclient5"
    os.symlink(kioclient, kioclient5)

    kde_open = sys_bin / "kde-open"
    kde_open.write_text("#!/bin/sh\n", encoding="utf-8")
    kde_open.chmod(0o755)

    mapping = {
        "xdg-open": str(home_xdg),
        "kde-open": str(kde_open),
        "kioclient": str(kioclient),
        "kioclient5": str(kioclient5),
    }
    monkeypatch.setattr(Utils, "is_flatpak", lambda: False)
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(Utils, "get_host_home", lambda: fake_home)
    monkeypatch.setattr(shutil, "which", lambda name: mapping.get(name))

    discovered = discover_host_openers(("xdg-open", "kde-open", "kioclient", "kioclient5"))
    assert discovered == [str(kde_open.resolve()), str(kioclient.resolve())]


def test_discover_host_openers_flatpak_parses_strictly(monkeypatch, tmp_path):
    """Flatpak discovery probes the host once and ignores unexpected stdout lines."""
    fake_home = tmp_path / "host_home"
    fake_home.mkdir()
    monkeypatch.setattr(Utils, "is_flatpak", lambda: True)
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(Utils, "get_host_home", lambda: fake_home)

    stdout = (
        "/usr/bin/konsole\n"
        "xdg-open\t/usr/bin/xdg-open\n"
        "kioclient\t/usr/bin/kioclient\n"
        "kioclient5\t/usr/bin/kioclient\n"
        f"gio\t{fake_home}/.local/bin/gio\n"
        "unknown\t/usr/bin/unknown\n"
    )
    monkeypatch.setattr(
        Utils,
        "flatpak_spawn_host",
        Mock(return_value=CompletedProcess([], 0, stdout, "")),
    )

    assert discover_host_openers() == ["/usr/bin/xdg-open", "/usr/bin/kioclient"]


def test_build_host_opener_mounts_emits_ro_bind_pairs_and_wires_into_cmd_builder(monkeypatch, tmp_path):
    """Staged wrappers emit backup+overlay --ro-bind pairs and are included by CommandBuilder."""
    monkeypatch.setattr(
        "src.services.host_opener_guard.discover_host_openers",
        lambda: ["/usr/bin/xdg-open", "/usr/bin/kde-open"],
    )
    cache_dir = tmp_path / "cache"
    mounts = build_host_opener_mounts(cache_dir=cache_dir)

    xdg_wrapper = cache_dir / "host-openers" / "xdg-open"
    kde_wrapper = cache_dir / "host-openers" / "kde-open"
    assert xdg_wrapper.is_file() and os.access(xdg_wrapper, os.X_OK)
    assert kde_wrapper.is_file() and os.access(kde_wrapper, os.X_OK)
    assert mounts == [
        "--ro-bind",
        "/usr/bin/xdg-open",
        f"{REAL_OPENERS_DIR}/xdg-open",
        "--ro-bind",
        str(xdg_wrapper),
        "/usr/bin/xdg-open",
        "--ro-bind",
        "/usr/bin/kde-open",
        f"{REAL_OPENERS_DIR}/kde-open",
        "--ro-bind",
        str(kde_wrapper),
        "/usr/bin/kde-open",
    ]

    monkeypatch.setattr(Config, "cache_dir", lambda: cache_dir)
    monkeypatch.setattr("src.services.cmd_builder.stage_virtual_uinput", lambda *a, **kw: None)
    monkeypatch.setattr("src.services.cmd_builder.build_webhelper_mounts", lambda *a, **kw: [])
    monkeypatch.setattr(
        "src.services.cmd_builder.build_shared_steam_mounts",
        lambda *a, **kw: Mock(bwrap_args=[], extra_env={}),
    )
    builder = CommandBuilder(Profile(use_gamescope=False), {}, Mock(), 0, tmp_path / "home_1", None)
    cmd = builder._build_bwrap_command(0)
    assert str(xdg_wrapper) in cmd
    assert f"{REAL_OPENERS_DIR}/xdg-open" in cmd


def test_real_bwrap_opener_guard_sanitizes_env_and_routes_steam_uri(monkeypatch, tmp_path):
    """Integration test: inside real bwrap, host files sanitize env while steam:// routes to the sandbox."""
    if not shutil.which("bwrap"):
        pytest.skip("bwrap is required for live opener-guard integration test")

    probe = subprocess.run(
        ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--", "true"],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        pytest.skip(f"unprivileged bwrap unavailable: {probe.stderr.strip()}")

    fake_opener = tmp_path / "xdg-open"
    _make_env_dumper(fake_opener)

    host_home = tmp_path / "host_home"
    inst_home = tmp_path / "inst_home"
    host_home.mkdir()
    remote_dir = inst_home / ".steam/root/ubuntu12_32/steam-runtime/amd64/usr/bin"
    remote_dir.mkdir(parents=True)
    os.mkfifo(inst_home / ".steam/steam.pipe")

    remote_bin = remote_dir / "steam-runtime-steam-remote"
    remote_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        'print(json.dumps({"via": "steam-remote", "argv": sys.argv[1:], "preload": os.environ.get("LD_PRELOAD")}))\n',
        encoding="utf-8",
    )
    remote_bin.chmod(0o755)

    monkeypatch.setattr("src.services.host_opener_guard.discover_host_openers", lambda: [str(fake_opener)])
    mounts = build_host_opener_mounts(cache_dir=tmp_path / "cache")

    base_bwrap = [
        "bwrap",
        "--dev-bind",
        "/",
        "/",
        "--dev-bind",
        "/dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
        "--bind",
        str(inst_home),
        str(host_home),
        *mounts,
        "--setenv",
        "HOME",
        str(host_home),
        "--setenv",
        "LD_PRELOAD",
        "/home/mallor/.tw-in/lib64/libtwinverse_uinput.so:/home/mallor/.tw-in/lib32/libtwinverse_udev.so",
        "--setenv",
        "BASH_ENV",
        "/tmp/twinverse-webhelper/gate.sh",
        "--setenv",
        "TWINVERSE_VIRTUAL_UINPUT",
        "1",
        "--setenv",
        "steam_master_ipc_name_override",
        "127.0.0.1:61116",
        "--setenv",
        "ENABLE_GAMESCOPE_WSI",
        "0",
        "--",
        str(fake_opener),
    ]

    # 1. Non-Steam target reaches the real host opener with Twinverse vars stripped.
    file_result = subprocess.run([*base_bwrap, "/tmp/test file.ini"], capture_output=True, text=True, check=True)
    file_payload = json.loads(file_result.stdout)
    assert file_payload["argv"] == ["/tmp/test file.ini"]
    out_env = file_payload["env"]
    assert "LD_PRELOAD" not in out_env
    assert "BASH_ENV" not in out_env
    assert "TWINVERSE_VIRTUAL_UINPUT" not in out_env
    assert "steam_master_ipc_name_override" not in out_env
    assert "ENABLE_GAMESCOPE_WSI" not in out_env

    # 2. steam:// URI stays inside the sandbox and hits the instance's steam-runtime-steam-remote.
    steam_result = subprocess.run(
        [*base_bwrap, "steam://rungameid/2054970"],
        capture_output=True,
        text=True,
        check=True,
    )
    steam_payload = json.loads(steam_result.stdout)
    assert steam_payload == {
        "via": "steam-remote",
        "argv": ["steam://rungameid/2054970"],
        "preload": None,
    }
