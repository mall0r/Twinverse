"""Prepare the host tools and sandbox resources for per-player Steam Remote Play."""

import re
import shutil
import socket
import subprocess

from src.core.config import Config, ensure_private_dir
from src.core.exceptions import DependencyError
from src.core.i18n import t
from src.core.utils import Utils

REMOTE_PLAY_CONFIG = "/tmp/twinverse-remote-play/config"
REMOTE_PLAY_RUNTIME = "/tmp/twinverse-remote-play/run"
REMOTE_PLAY_ENV = "TWINVERSE_REMOTE_PLAY"


def check_remote_play_host(*, virtual_display: bool, local_audio: bool) -> None:
    """Check the tools where Steam will actually run, including for Flatpak."""
    tools = ["gamescope", "python3", "pipewire", "wireplumber", "pactl"]
    if local_audio:
        tools.extend(("pw-cat", "pacat"))

    def run(command: list[str]) -> subprocess.CompletedProcess:
        try:
            return Utils.flatpak_spawn_host(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=5
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise DependencyError(t("error.remote_play_host_check")) from error

    find_missing = r'for tool do command -v "$tool" >/dev/null 2>&1 || printf "%s\n" "$tool"; done'
    probe = run(["sh", "-c", find_missing, "sh", *tools])
    missing = [tool for tool in probe.stdout.splitlines() if tool in tools]
    if missing:
        raise DependencyError(t("error.remote_play_tools", tools=", ".join(missing)))
    if probe.returncode:
        raise DependencyError(t("error.remote_play_host_check"))

    wireplumber = run(["wireplumber", "--version"])
    versions = re.findall(r"\b(\d+)\.(\d+)\.\d+\b", wireplumber.stdout)
    if not versions or min(tuple(map(int, version)) for version in versions) < (0, 5) or wireplumber.returncode:
        raise DependencyError(t("error.remote_play_wireplumber"))
    if virtual_display:
        help_text = run(["gamescope", "--help"]).stdout
        if "--backend" not in help_text or "headless" not in help_text:
            raise DependencyError(t("error.remote_play_headless"))


def stage_remote_play(instance_num: int) -> list[str]:
    """Stage resources on a host-visible path and identify the Steam Link host."""
    source = Utils.get_base_path() / "res" / "steam" / "remote-play"
    cache = ensure_private_dir(Config.cache_dir() / "steam-remote-play" / f"instance_{instance_num + 1}")
    shutil.copytree(source, cache, dirs_exist_ok=True)
    host = re.sub(r"[^a-zA-Z0-9-]+", "-", socket.gethostname().split(".")[0])[:40].strip("-")
    name = f"{host + '-' if host else ''}twinverse-p{instance_num + 1}"
    return [
        "--unshare-uts",
        "--hostname",
        name,
        "--ro-bind",
        str(cache),
        REMOTE_PLAY_CONFIG,
        "--setenv",
        REMOTE_PLAY_ENV,
        "1",
    ]


def remote_play_command(local_sink: str) -> list[str]:
    """Start Gamescope only after its private audio and capture server is ready."""
    return ["python3", f"{REMOTE_PLAY_CONFIG}/session.py", REMOTE_PLAY_CONFIG, REMOTE_PLAY_RUNTIME, local_sink]
