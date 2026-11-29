"""Sanitize Twinverse sandbox environment variables when invoking host desktop openers.

Inside a Bubblewrap sandbox that shares the host session D-Bus, desktop openers
such as ``xdg-open``, ``kde-open``, ``kioclient`` and ``gio`` forward the
calling process's environment to host services (for example KDE Plasma 6's
``systemd --user`` transient units). Without sanitization, newly launched host
apps inherit sandbox-only variables such as ``LD_PRELOAD`` (``~/.tw-in/...``),
``BASH_ENV`` (``/tmp/twinverse-webhelper/gate.sh``), ``TWINVERSE_*``, and
``steam_master_ipc_name_override``.

This module stages lightweight POSIX ``/bin/sh`` wrappers into Twinverse's
cache directory and bind-mounts them over the canonical host opener binaries
inside the sandbox mount namespace only.
"""

import logging
import os
import shlex
import shutil
import tempfile
from pathlib import Path
from typing import Optional

from src.core import Config, Utils
from src.core.config import ensure_private_dir

logger = logging.getLogger(__name__)

HOST_OPENER_NAMES: tuple[str, ...] = (
    "xdg-open",
    "kde-open",
    "kde-open5",
    "kioclient",
    "kioclient5",
    "gio",
)
REAL_OPENERS_DIR = "/tmp/twinverse-openers/real"

_DISCOVER_HOST_OPENERS_SCRIPT = r"""
for name do
    p=$(command -v "$name" 2>/dev/null || true)
    if [ -z "$p" ] && [ -x "/usr/bin/$name" ]; then
        p="/usr/bin/$name"
    fi
    [ -n "$p" ] || continue
    real=$(readlink -f -- "$p" 2>/dev/null || true)
    [ -n "$real" ] && [ -f "$real" ] && [ -x "$real" ] || continue
    printf '%s\t%s\n' "$name" "$real"
done
"""

_WRAPPER_TEMPLATE = r"""#!/bin/sh
# Strip Twinverse sandbox-only variables before invoking the real desktop opener.
if [ -n "${LD_PRELOAD:-}" ]; then
    _tw_clean_preload=""
    _tw_old_ifs=$IFS
    IFS=': 	'
    set -f
    for _tw_entry in $LD_PRELOAD; do
        case "$_tw_entry" in
            ""|*/.tw-in/*|*libtwinverse_uinput.so*|*libtwinverse_udev.so*)
                continue
                ;;
        esac
        _tw_clean_preload="${_tw_clean_preload:+${_tw_clean_preload}:}$_tw_entry"
    done
    set +f
    IFS=$_tw_old_ifs
    if [ -n "$_tw_clean_preload" ]; then
        export LD_PRELOAD="$_tw_clean_preload"
    else
        unset LD_PRELOAD
    fi
fi
case "${BASH_ENV:-}" in
    /tmp/twinverse-webhelper/*)
        if [ -n "${TWINVERSE_ORIGINAL_BASH_ENV:-}" ]; then
            export BASH_ENV="$TWINVERSE_ORIGINAL_BASH_ENV"
        else
            unset BASH_ENV
        fi
        ;;
esac
case "${MANGOHUD_CONFIGFILE:-}" in
    */.config/twinverse/mangoapp.conf)
        unset MANGOHUD_CONFIGFILE
        ;;
esac
if [ -n "${GAMESCOPE_LIMITER_FILE:-}" ] && [ -n "${PRESSURE_VESSEL_FILESYSTEMS_RO:-}" ]; then
    _tw_clean_pv=""
    _tw_old_ifs=$IFS
    IFS=':'
    set -f
    for _tw_entry in $PRESSURE_VESSEL_FILESYSTEMS_RO; do
        [ -n "$_tw_entry" ] || continue
        [ "$_tw_entry" = "$GAMESCOPE_LIMITER_FILE" ] && continue
        _tw_clean_pv="${_tw_clean_pv:+${_tw_clean_pv}:}$_tw_entry"
    done
    set +f
    IFS=$_tw_old_ifs
    if [ -n "$_tw_clean_pv" ]; then
        export PRESSURE_VESSEL_FILESYSTEMS_RO="$_tw_clean_pv"
    else
        unset PRESSURE_VESSEL_FILESYSTEMS_RO
    fi
fi
unset \
    TWINVERSE_VIRTUAL_UINPUT \
    TWINVERSE_VIRTUAL_UINPUT_PRELOAD \
    TWINVERSE_UINPUT_SOCKET_DIR \
    TWINVERSE_PHYSICAL_BRIDGE \
    TWINVERSE_HIDRAW_FILTER \
    TWINVERSE_INSTANCE \
    TWINVERSE_ORIGINAL_BASH_ENV \
    steam_master_ipc_name_override \
    gamescope_touch_click_mode \
    GAMESCOPE_LIMITER_FILE \
    ENABLE_GAMESCOPE_WSI \
    _tw_clean_preload \
    _tw_clean_pv \
    _tw_old_ifs \
    _tw_entry
exec __REAL_TARGET__ "$@"
"""


def _home_prefixes() -> list[Path]:
    """Return resolved home directories whose files must never be bind-overlaid."""
    prefixes: list[Path] = []
    for candidate in (Path.home(), Utils.get_host_home()):
        if candidate is None:
            continue
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if resolved not in prefixes:
            prefixes.append(resolved)
    return prefixes


def _is_under_any(path: Path, prefixes: list[Path]) -> bool:
    """Return True when ``path`` is inside or equal to any path in ``prefixes``."""
    for prefix in prefixes:
        if path == prefix or prefix in path.parents:
            return True
    return False


def discover_host_openers(names: tuple[str, ...] = HOST_OPENER_NAMES) -> list[str]:
    """Return deduplicated canonical host paths of installed desktop openers."""
    homes = _home_prefixes()
    seen: set[str] = set()
    resolved_paths: list[str] = []

    if Utils.is_flatpak():
        try:
            result = Utils.flatpak_spawn_host(
                ["sh", "-c", _DISCOVER_HOST_OPENERS_SCRIPT, "twinverse-openers", *names],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception:
            logger.debug("Failed to probe host desktop openers from Flatpak", exc_info=True)
            return []
        if result.returncode != 0:
            return []
        valid_names = set(names)
        for line in result.stdout.splitlines():
            if "\t" not in line:
                continue
            name, real_str = line.split("\t", 1)
            real_str = real_str.strip()
            if name not in valid_names or not real_str.startswith("/"):
                continue
            real_path = Path(real_str)
            if _is_under_any(real_path, homes) or real_str in seen:
                continue
            seen.add(real_str)
            resolved_paths.append(real_str)
        return resolved_paths

    for name in names:
        found = shutil.which(name)
        if not found:
            fallback = Path("/usr/bin") / name
            if fallback.is_file() and os.access(fallback, os.X_OK):
                found = str(fallback)
        if not found:
            continue
        try:
            real_path = Path(found).resolve(strict=True)
        except OSError:
            continue
        if not real_path.is_file() or not os.access(real_path, os.X_OK):
            continue
        if _is_under_any(real_path, homes):
            continue
        real_str = str(real_path)
        if real_str in seen:
            continue
        seen.add(real_str)
        resolved_paths.append(real_str)
    return resolved_paths


def render_opener_wrapper(real_target: str) -> str:
    """Render the POSIX ``/bin/sh`` wrapper script executing ``real_target``."""
    return _WRAPPER_TEMPLATE.replace("__REAL_TARGET__", shlex.quote(real_target))


def _write_executable_if_changed(target: Path, content: str) -> None:
    """Atomically write ``content`` to ``target`` with ``0o755`` permissions when needed."""
    data = content.encode("utf-8")
    try:
        if target.is_file() and target.read_bytes() == data:
            if (target.stat().st_mode & 0o777) != 0o755:
                target.chmod(0o755)
            return
    except OSError:
        pass

    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(data)
        tmp_path.chmod(0o755)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def build_host_opener_mounts(cache_dir: Optional[Path] = None) -> list[str]:
    """Build ``bwrap`` read-only bind arguments wrapping host desktop openers."""
    openers = discover_host_openers()
    if not openers:
        return []

    try:
        staging_dir = ensure_private_dir((cache_dir if cache_dir is not None else Config.cache_dir()) / "host-openers")
    except OSError:
        logger.warning("Could not create host-openers cache directory; skipping opener guard", exc_info=True)
        return []

    mounts: list[str] = []
    used_names: set[str] = set()
    for index, host_binary in enumerate(openers):
        base_name = Path(host_binary).name
        unique_name = base_name if base_name not in used_names else f"{base_name}_{index}"
        used_names.add(unique_name)

        real_target = f"{REAL_OPENERS_DIR}/{unique_name}"
        wrapper_path = staging_dir / unique_name
        try:
            _write_executable_if_changed(wrapper_path, render_opener_wrapper(real_target))
        except OSError:
            logger.warning("Could not write wrapper for '%s'; skipping", host_binary, exc_info=True)
            continue

        mounts.extend(
            [
                "--ro-bind",
                host_binary,
                real_target,
                "--ro-bind",
                str(wrapper_path),
                host_binary,
            ]
        )

    return mounts
