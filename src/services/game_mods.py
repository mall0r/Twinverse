"""Per-player game mod layer storage, file import, and Steam game discovery.

Each player instance stores per-game mod files under::

    <instance_home>/.tw-mods/<library_namespace>/<safe_folder_key>/

When launching a sandbox, enabled mod directories are stacked via Bubblewrap's
``--overlay-src`` between the read-only host Steam installation and the
instance's writable OverlayFS ``upper`` directory.  This keeps host Steam files
untouched, preserves user mods across Steam updates, and lets players maintain
independent mod/config sets without duplicating gigabytes of game data.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Sequence, Tuple

from src.core import Config, Utils
from src.models import GameModConfig, ModLauncherConfig
from src.services.steam_library import (
    MODS_DIR_NAME,
    OVERLAY_DIR_NAME,
    _iter_subdirs,
    _safe_folder_key,
    external_library_mirror_dir,
    is_steam_tool_folder,
    parse_external_library_folders,
    read_library_manifests,
    remove_tree_force,
    translate_host_path_to_visible,
)

logger = logging.getLogger(__name__)
_LAUNCHERS_DIR = ".tw-mod-launchers"


@dataclass(frozen=True)
class InstalledSteamGame:
    """One installed non-tool Steam game discovered on the host."""

    install_dir: str
    display_name: str
    library_namespace: str = "common"
    appid: str = ""

    @property
    def key(self) -> Tuple[str, str]:
        """Return the unique ``(library_namespace, install_dir)`` identifier."""
        return (self.library_namespace, self.install_dir)


def _validate_segment(value: str, label: str) -> str:
    """Validate that ``value`` is a single non-empty, traversal-free path segment."""
    cleaned = (value or "").strip()
    if not cleaned or cleaned in (".", "..") or any(sep in cleaned for sep in ("/", "\\", "\x00")):
        raise ValueError(f"Invalid {label}: {value!r}")
    return cleaned


def _sanitize_relative_subdir(relative_subdir: str) -> Path:
    """Return a clean relative ``Path`` inside a mod directory, rejecting traversal."""
    normalized = (relative_subdir or "").replace("\\", "/").strip()
    if not normalized:
        return Path()
    if normalized.startswith("/") or "\x00" in normalized:
        raise ValueError(f"Relative destination path must not be absolute: {relative_subdir!r}")
    parts: List[str] = []
    for part in normalized.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            raise ValueError(f"Relative destination path must not contain '..': {relative_subdir!r}")
        parts.append(part)
    return Path(*parts) if parts else Path()


def get_game_mod_dir(home_path: Path, library_namespace: str, install_dir: str) -> Path:
    """Return the per-player mod layer root directory for one Steam game."""
    ns = _validate_segment(library_namespace or "common", "library_namespace")
    folder = _validate_segment(install_dir, "install_dir")
    return home_path / MODS_DIR_NAME / ns / _safe_folder_key(folder)


def get_player_game_mod_dir(instance_num: int, library_namespace: str, install_dir: str) -> Path:
    """Return the mod layer directory for ``instance_num`` (0-based) and one game."""
    return get_game_mod_dir(Config.get_steam_home_path(instance_num), library_namespace, install_dir)


def ensure_game_mod_dir(home_path: Path, library_namespace: str, install_dir: str) -> Path:
    """Create and return the per-player mod layer directory for one game."""
    mod_dir = get_game_mod_dir(home_path, library_namespace, install_dir)
    mod_dir.mkdir(parents=True, exist_ok=True)
    return mod_dir


def list_game_mod_files(mod_dir: Path) -> List[str]:
    """Return sorted POSIX relative paths for all files inside ``mod_dir``."""
    if not mod_dir.is_dir():
        return []
    files: List[str] = []
    for root, dirs, filenames in os.walk(mod_dir, topdown=True, followlinks=False):
        root_path = Path(root)
        # Include symlinked directories as leaf entries without descending outside mod_dir.
        kept_dirs: List[str] = []
        for dirname in dirs:
            dir_path = root_path / dirname
            if dir_path.is_symlink():
                files.append(dir_path.relative_to(mod_dir).as_posix())
            else:
                kept_dirs.append(dirname)
        dirs[:] = kept_dirs
        for filename in filenames:
            files.append((root_path / filename).relative_to(mod_dir).as_posix())
    files.sort()
    return files


def has_game_mod_files(mod_dir: Path) -> bool:
    """Return True if ``mod_dir`` exists and contains at least one file."""
    if not mod_dir.is_dir():
        return False
    for root, dirs, filenames in os.walk(mod_dir, topdown=True, followlinks=False):
        if filenames:
            return True
        root_path = Path(root)
        for dirname in dirs:
            if (root_path / dirname).is_symlink():
                return True
    return False


def compute_mod_dir_fingerprint(mod_dir: Path) -> Dict[str, List[int]]:
    """Build a JSON-serializable ``{rel_posix: [size, mtime_ns]}`` map for ``mod_dir``."""
    if not mod_dir.is_dir():
        return {}
    fingerprint: Dict[str, List[int]] = {}
    for rel_posix in list_game_mod_files(mod_dir):
        entry = mod_dir / rel_posix
        try:
            st = entry.lstat()
        except OSError:
            continue
        fingerprint[rel_posix] = [int(st.st_size), int(st.st_mtime_ns)]
    return fingerprint


def _copy_single_entry(source: Path, destination: Path) -> int:
    """Copy a regular file or symlink to ``destination`` and return ``1``."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or destination.is_symlink():
        if destination.is_dir() and not destination.is_symlink():
            remove_tree_force(destination)
        else:
            destination.unlink()
    if source.is_symlink():
        os.symlink(os.readlink(source), destination)
    else:
        shutil.copy2(source, destination)
    return 1


def import_paths_to_mod_dir(
    mod_dir: Path,
    sources: Sequence[Path],
    relative_subdir: str = "",
) -> int:
    """Copy files and/or directories into ``mod_dir`` (optionally under ``relative_subdir``).

    Returns the number of files imported.
    """
    subdir = _sanitize_relative_subdir(relative_subdir)
    mod_dir.mkdir(parents=True, exist_ok=True)
    mod_root_resolved = mod_dir.resolve()
    dest_root = mod_dir / subdir
    dest_root.mkdir(parents=True, exist_ok=True)
    dest_root_resolved = dest_root.resolve()
    if dest_root_resolved != mod_root_resolved and mod_root_resolved not in dest_root_resolved.parents:
        raise ValueError("Destination path escapes mod directory.")

    imported = 0
    for raw_source in sources:
        source = Path(raw_source)
        if not source.exists() and not source.is_symlink():
            raise FileNotFoundError(f"Source path not found: {source}")

        if source.is_dir() and not source.is_symlink():
            src_resolved = source.resolve()
            if src_resolved == dest_root_resolved or src_resolved in dest_root_resolved.parents:
                raise ValueError(f"Cannot import directory into itself: {source}")
            target_dir = dest_root / source.name
            target_dir.mkdir(parents=True, exist_ok=True)
            for walk_root, dirs, filenames in os.walk(source, topdown=True, followlinks=False):
                walk_path = Path(walk_root)
                rel = walk_path.relative_to(source)
                out_dir = target_dir / rel
                out_dir.mkdir(parents=True, exist_ok=True)
                kept_dirs: List[str] = []
                for dirname in dirs:
                    sub_src = walk_path / dirname
                    if sub_src.is_symlink():
                        imported += _copy_single_entry(sub_src, out_dir / dirname)
                    else:
                        kept_dirs.append(dirname)
                dirs[:] = kept_dirs
                for filename in filenames:
                    imported += _copy_single_entry(walk_path / filename, out_dir / filename)
        else:
            imported += _copy_single_entry(source, dest_root / source.name)

    return imported


def remove_game_mod_dir(mod_dir: Path) -> None:
    """Delete a game's per-player mod directory and prune empty parent dirs."""
    remove_tree_force(mod_dir)
    parent = mod_dir.parent
    try:
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass


def get_visible_steam_root() -> Path:
    """Return the Steam root path readable from this process (native or Flatpak)."""
    return Path.home() / ".local/share/Steam"


def get_host_steam_root(visible_steam_root: Optional[Path] = None) -> Path:
    """Return the host Steam root path corresponding to ``visible_steam_root``."""
    visible = visible_steam_root if visible_steam_root is not None else get_visible_steam_root()
    if not Utils.is_flatpak():
        return visible
    host_home = Utils.get_host_home()
    if host_home is None:
        return visible
    return host_home / ".local/share/Steam"


def discover_installed_steam_games(
    visible_steam_root: Optional[Path] = None,
    host_steam_root: Optional[Path] = None,
) -> List[InstalledSteamGame]:
    """Discover installed non-tool Steam games across primary and external libraries."""
    visible_root = visible_steam_root if visible_steam_root is not None else get_visible_steam_root()
    host_root = host_steam_root if host_steam_root is not None else get_host_steam_root(visible_root)

    libraries: List[Tuple[str, Path]] = [("common", visible_root / "steamapps")]

    visible_home = Path.home()
    host_home = Utils.get_host_home() if Utils.is_flatpak() else visible_home
    for host_ext_root in parse_external_library_folders(visible_root, host_root):
        visible_ext_root = translate_host_path_to_visible(host_ext_root, visible_home, host_home)
        ext_steamapps = visible_ext_root / "steamapps"
        if ext_steamapps.is_dir():
            ext_ns = f"ext_{_safe_folder_key(os.path.normpath(str(host_ext_root)))}"
            libraries.append((ext_ns, ext_steamapps))

    games: List[InstalledSteamGame] = []
    seen: set[Tuple[str, str]] = set()

    for namespace, steamapps_dir in libraries:
        common_dir = steamapps_dir / "common"
        if not common_dir.is_dir():
            continue
        manifests = read_library_manifests(steamapps_dir)
        for folder in _iter_subdirs(common_dir):
            if is_steam_tool_folder(folder):
                continue
            key = (namespace, folder.name)
            if key in seen:
                continue
            seen.add(key)
            info = manifests.get(folder.name)
            display_name = (info.name.strip() if info and info.name else "") or folder.name
            appid = info.appid if info else ""
            games.append(
                InstalledSteamGame(
                    install_dir=folder.name,
                    display_name=display_name,
                    library_namespace=namespace,
                    appid=appid,
                )
            )

    games.sort(key=lambda game: (game.display_name.lower(), game.install_dir.lower(), game.library_namespace))
    return games


def _launcher_game_dir(game: GameModConfig) -> Optional[Path]:
    visible = get_visible_steam_root()
    if game.library_namespace == "common":
        return visible / "steamapps/common" / game.install_dir
    host_home = Utils.get_host_home() if Utils.is_flatpak() else None
    for root in parse_external_library_folders(visible, get_host_steam_root(visible)):
        if game.library_namespace == f"ext_{_safe_folder_key(os.path.normpath(str(root)))}":
            return translate_host_path_to_visible(root, Path.home(), host_home) / "steamapps/common" / game.install_dir
    return None


def _private_launcher_game_dir(home: Path, game: GameModConfig) -> Optional[Path]:
    if game.library_namespace == "common":
        return home / ".local/share/Steam/steamapps/common" / game.install_dir
    visible = get_visible_steam_root()
    for root in parse_external_library_folders(visible, get_host_steam_root(visible)):
        if game.library_namespace == f"ext_{_safe_folder_key(os.path.normpath(str(root)))}":
            return external_library_mirror_dir(home, root) / "steamapps/common" / game.install_dir
    return None


def _is_existing_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _is_overlay_whiteout(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) == 0 and os.minor(st.st_rdev) == 0


def mod_launcher_exists(instance_num: int, game: GameModConfig, launcher: ModLauncherConfig) -> bool:
    """Return True if the configured extra executable currently exists on disk."""
    rel = PurePosixPath(launcher.path)
    if not rel.parts or ".." in rel.parts or rel.is_absolute():
        return False

    home = Config.get_steam_home_path(instance_num)
    if launcher.location == "home":
        return _is_existing_file(home / launcher.path)

    # For "game" launchers, inspect sandbox layers from top to bottom:
    # overlay upper (honoring whiteouts/overrides) -> enabled mod layer -> host/private game dir.
    upper = home / OVERLAY_DIR_NAME / game.library_namespace / _safe_folder_key(game.install_dir) / "upper"
    if upper.is_dir():
        probe = upper
        for part in rel.parts:
            probe = probe / part
            if _is_overlay_whiteout(probe):
                return False
        if probe.exists() or probe.is_symlink():
            return _is_existing_file(probe)

    if game.enabled:
        mod_dir = get_game_mod_dir(home, game.library_namespace, game.install_dir)
        if _is_existing_file(mod_dir / launcher.path):
            return True

    game_dir = _launcher_game_dir(game)
    if game_dir is not None and _is_existing_file(game_dir / launcher.path):
        return True

    private_dir = _private_launcher_game_dir(home, game)
    if private_dir is not None and _is_existing_file(private_dir / launcher.path):
        return True

    return False


def register_mod_launcher(instance_num: int, game: GameModConfig, source: Path) -> ModLauncherConfig:
    """Register a visible executable in place or copy it into the player's home."""
    source = source.resolve(strict=True)
    if not source.is_file():
        raise ValueError("Choose an executable file, not a directory or special file.")
    if source.suffix.lower() == ".desktop":
        raise ValueError("Select the executable or script itself, not a desktop shortcut.")
    with source.open("rb") as stream:
        windows = source.suffix.lower() in (".exe", ".com") or stream.read(2) == b"MZ"

    home = Config.get_steam_home_path(instance_num).resolve()
    if source.is_relative_to(home):
        return ModLauncherConfig(PATH=source.relative_to(home).as_posix(), WINDOWS=windows)

    game_dir = _launcher_game_dir(game)
    if game_dir is not None:
        game_dir = game_dir.resolve()
        if source.is_relative_to(game_dir):
            return ModLauncherConfig(PATH=source.relative_to(game_dir).as_posix(), LOCATION="game", WINDOWS=windows)

    # The host home (and portal-selected paths) may not be visible inside bwrap.
    # Keep standalone tools out of the overlay so they work even if added mid-session.
    parent = home / _LAUNCHERS_DIR / game.library_namespace / _safe_folder_key(game.install_dir)
    parent.mkdir(parents=True, exist_ok=True)
    copy_dir = Path(tempfile.mkdtemp(dir=parent))
    destination = copy_dir / source.name
    try:
        shutil.copy2(source, destination)
        if not windows:
            destination.chmod(stat.S_IMODE(destination.stat().st_mode) | stat.S_IXUSR)
    except OSError:
        shutil.rmtree(copy_dir, ignore_errors=True)
        raise
    return ModLauncherConfig(PATH=destination.relative_to(home).as_posix(), WINDOWS=windows)


def open_directory_in_file_manager(path: Path) -> bool:
    """Ensure ``path`` exists and open it in the desktop file manager without blocking."""
    path.mkdir(parents=True, exist_ok=True)
    path_str = str(path)
    if sys.platform.startswith("darwin"):
        cmd = ["open", path_str]
    elif sys.platform.startswith("win"):
        cmd = ["explorer", path_str]
    else:
        cmd = ["xdg-open", path_str]

    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except OSError as e:
        logger.warning("Failed to open directory '%s': %s", path_str, e)
        return False
