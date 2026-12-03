"""Optional real PipeWire test using only temporary sockets (no Steam or host audio)."""

import itertools
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from array import array
from pathlib import Path

import pytest

CONFIG = Path(__file__).resolve().parents[1] / "res/steam/remote-play"


def _wait_for(probe, *, timeout=6):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(0.1)
    pytest.fail("Timed out waiting for a private media graph or route")


def _pulse_probe(env, *args):
    result = subprocess.run(["pactl", *args], capture_output=True, text=True, env=env, timeout=2)
    return result.stdout.strip() if result.returncode == 0 else ""


def _start_graph(root, name, processes, env, *, mirror="", host_server=None):
    runtime = root / name
    launcher_env = dict(env)
    if host_server:
        launcher_env["PULSE_SERVER"] = host_server
    child = subprocess.Popen(
        [sys.executable, str(CONFIG / "session.py"), str(CONFIG), str(runtime), mirror, "sleep", "45"],
        env=launcher_env,
    )
    processes.append(child)
    private = dict(env, PULSE_SERVER=f"unix:{runtime}/pulse/native", PIPEWIRE_RUNTIME_DIR=str(runtime))

    def ready():
        assert child.poll() is None, f"Media supervisor exited with code {child.returncode}"
        return _pulse_probe(private, "get-default-sink") == "twinverse-playback"

    _wait_for(ready)
    return private


def _get_sine_capture(env, source):
    output = subprocess.run(
        [
            "pw-cat",
            "--record",
            "--raw",
            f"--target={source}",
            "--channels=2",
            "--rate=48000",
            "--format=s16",
            "--properties={ stream.capture.sink = true }",
            "--sample-count=12000",
            "-",
        ],
        capture_output=True,
        env=env,
        timeout=4,
    )
    # pw-cat versions can exit 1 on a normal sample-count stop without reporting an error.
    assert len(output.stdout) >= 12000 * 2, output.stderr.decode(errors="replace")
    samples = array("h", output.stdout)
    return max(map(abs, samples), default=0)


@pytest.mark.skipif(os.getenv("TW_TEST_REMOTE_PLAY_AUDIO") != "1", reason="opt-in private PipeWire integration test")
def test_active_audio_follows_steam_default_sink_and_only_reaches_selected_graph():
    """Capture the live PCM after a Steam-like default change without leaking to another player."""
    required = ("pipewire", "wireplumber", "pactl", "pw-cat", "pacat")
    if not all(shutil.which(tool) for tool in required):
        pytest.skip("Private PipeWire audio tools are required")

    # Keep Unix socket paths short regardless of pytest's base directory.
    with tempfile.TemporaryDirectory(prefix="tw-rp-", dir="/tmp") as directory:
        root = Path(directory)
        host_run = root / "host-runtime"
        host_run.mkdir(mode=0o700)
        env = {"PATH": os.environ["PATH"], "HOME": directory, "XDG_RUNTIME_DIR": str(host_run), "LC_ALL": "C"}
        processes = []
        try:
            host = _start_graph(root, "host", processes, env)
            silent = _start_graph(root, "other-player", processes, env)
            remote = _start_graph(
                root, "remote-player", processes, env, mirror="twinverse-playback", host_server=host["PULSE_SERVER"]
            )
            cycle = (int(8000 * math.sin(2 * math.pi * 440 * i / 48000)) for i in range(48000))
            tone = array("h", itertools.chain.from_iterable((n, n) for n in cycle)) * 15
            with tempfile.TemporaryFile() as samples:
                tone.tofile(samples)
                samples.seek(0)
                play = subprocess.Popen(["pacat", "--playback", "--raw", "--rate=48000"], env=remote, stdin=samples)
                processes.append(play)
            old_input = _wait_for(lambda: _pulse_probe(remote, "list", "short", "sink-inputs")).split()[0]
            assert _get_sine_capture(remote, "twinverse-playback") > 1000

            # Model the sink and default change Steam makes after a stream connects.
            assert _pulse_probe(remote, "load-module", "module-null-sink", "sink_name=steam-streaming-playback")
            subprocess.run(["pactl", "set-default-sink", "steam-streaming-playback"], env=remote, check=True, timeout=2)
            sinks = _pulse_probe(remote, "list", "short", "sinks").splitlines()
            steam_index = next(line.split()[0] for line in sinks if line.split()[1] == "steam-streaming-playback")
            _wait_for(
                lambda: any(
                    line.split()[:2] == [old_input, steam_index]
                    for line in _pulse_probe(remote, "list", "short", "sink-inputs").splitlines()
                )
            )
            assert _get_sine_capture(remote, "steam-streaming-playback") > 1000
            assert _get_sine_capture(host, "twinverse-playback") > 1000
            assert _get_sine_capture(silent, "twinverse-playback") == 0
            assert _pulse_probe(host, "get-default-sink") == "twinverse-playback"
            assert _pulse_probe(silent, "get-default-sink") == "twinverse-playback"
        finally:
            for process in reversed(processes):
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
