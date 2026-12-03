"""Run a private media graph as part of the Gamescope sandbox's lifetime."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

PLAYBACK_SINK = "twinverse-playback"
STARTUP_TIMEOUT = 8


def _server_env(runtime):
    env = os.environ.copy()
    for name in (
        "PIPEWIRE_CONFIG_DIR",
        "PIPEWIRE_CONFIG_NAME",
        "PIPEWIRE_CONFIG_PREFIX",
        "PIPEWIRE_NODE",
        "PIPEWIRE_PROPS",
        "PULSE_RUNTIME_PATH",
        "PULSE_SINK",
        "PULSE_SOURCE",
    ):
        env.pop(name, None)
    env.update(
        PIPEWIRE_RUNTIME_DIR=str(runtime),
        PIPEWIRE_REMOTE="pipewire-0",
        PULSE_SERVER=f"unix:{runtime}/pulse/native",
        # Pressure Vessel does not generally share the outer sandbox's /tmp.
        PRESSURE_VESSEL_FILESYSTEMS_RO=":".join(
            part for part in (env.get("PRESSURE_VESSEL_FILESYSTEMS_RO"), str(runtime)) if part
        ),
    )
    return env


def _wait_ready(test, children, deadline):
    while time.monotonic() < deadline:
        if any(child.poll() is not None for child in children):
            raise RuntimeError("PipeWire or WirePlumber exited during audio setup. Check the instance log.")
        if test():
            return
        time.sleep(0.1)
    raise RuntimeError("Timed out waiting for the private PipeWire/PulseAudio server and playback sink.")


def _default_sink_ready(env):
    try:
        probe = subprocess.run(
            ["pactl", "get-default-sink"], capture_output=True, text=True, env=env, timeout=1, check=False
        )
    except subprocess.TimeoutExpired:
        return False
    return probe.returncode == 0 and probe.stdout.strip() == PLAYBACK_SINK


def _stop(children):
    for child in reversed(children):
        if child.poll() is None:
            child.terminate()
    for child in reversed(children):
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def _mirror_audio(env, sink):
    """Copy the private default sink's mix to a specific host PulseAudio output."""
    host_env = os.environ.copy()
    host_env.pop("PULSE_SINK", None)
    host_env.pop("PULSE_SOURCE", None)
    host_server = host_env.get("PULSE_SERVER")
    # A Flatpak client can inherit the proxy address even though this helper runs on the host.
    if not host_server or (
        host_server == "unix:/run/flatpak/pulse/native" and not Path("/run/flatpak/pulse/native").is_socket()
    ):
        host_runtime = host_env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        host_env["PULSE_SERVER"] = f"unix:{host_runtime}/pulse/native"
    check = subprocess.run(
        ["pactl", "get-sink-mute", sink], stdout=subprocess.DEVNULL, env=host_env, timeout=2, check=False
    )
    if check.returncode != 0:
        raise RuntimeError("The selected host output is unavailable.")
    record = subprocess.Popen(
        [
            "pw-cat",
            "--record",
            "--target=auto",
            "--rate=48000",
            "--channels=2",
            "--format=s16",
            "--latency=40ms",
            "--properties={ stream.capture.sink = true }",
            "-",
        ],
        stdout=subprocess.PIPE,
        env=env,
    )
    try:
        assert record.stdout is not None
        with record.stdout:
            play = subprocess.Popen(
                [
                    "pacat",
                    "--playback",
                    "--raw",
                    f"--device={sink}",
                    "--rate=48000",
                    "--channels=2",
                    "--format=s16le",
                    "--latency-msec=60",
                    "--client-name=Twinverse Remote Play",
                    "--property=node.dont-fallback=true",
                    "--property=node.dont-move=true",
                ],
                stdin=record.stdout,
                env=host_env,
            )
    except BaseException:
        _stop([record])
        raise
    return [record, play]


def run_session(config, runtime, local_sink, command):
    """Supervise the compositor and its private media graph until either stops."""
    # A fresh runtime directory prevents a stale socket from pointing to another session.
    runtime.mkdir(mode=0o700)
    (runtime / "pulse").mkdir(mode=0o700)
    env = _server_env(runtime)
    children = []
    mirror = []
    try:
        core_env = dict(env, PIPEWIRE_CONFIG_DIR=str(config), PULSE_RUNTIME_PATH=str(runtime / "pulse"))
        core = subprocess.Popen(["pipewire", "-c", "pipewire.conf"], env=core_env)
        children.append(core)
        deadline = time.monotonic() + STARTUP_TIMEOUT
        _wait_ready(lambda: (runtime / "pipewire-0").is_socket(), children, deadline)
        policy_env = dict(env, XDG_CONFIG_HOME=str(config), XDG_STATE_HOME=str(runtime))
        policy_env.pop("WIREPLUMBER_CONFIG_DIR", None)
        policy = subprocess.Popen(["wireplumber", "--profile=twinverse-remote-play"], env=policy_env)
        children.append(policy)
        _wait_ready(lambda: _default_sink_ready(env), children, deadline)
        print("Twinverse Remote Play: private media graph ready", file=sys.stderr, flush=True)

        if local_sink:
            try:
                mirror = _mirror_audio(env, local_sink)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                print(f"Twinverse Remote Play: local monitoring unavailable: {error}", file=sys.stderr, flush=True)
        launch = subprocess.Popen(command, env=env)
        children.append(launch)
        while launch.poll() is None:
            if core.poll() is not None or policy.poll() is not None:
                raise RuntimeError("Private media graph stopped; closing the Remote Play instance.")
            if mirror and any(child.poll() is not None for child in mirror):
                _stop(mirror)
                mirror.clear()
                print("Twinverse Remote Play: local monitoring stopped; streaming remains active", file=sys.stderr)
            time.sleep(0.2)
        return launch.returncode
    finally:
        _stop(children + mirror)


def _terminate(signum, _frame):
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGINT, _terminate)
    config_dir, runtime_dir, sink, *application = sys.argv[1:]
    try:
        code = run_session(Path(config_dir), Path(runtime_dir), sink, application)
    except (OSError, RuntimeError) as error:
        print(f"Twinverse Remote Play: {error}", file=sys.stderr, flush=True)
        code = 1
    sys.exit(128 - code if code < 0 else code)
