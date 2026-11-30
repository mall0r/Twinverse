"""Resolve a player's installed Proton launch without asking Steam to start the game."""

from __future__ import annotations

import os
import re
import shlex
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

from src.core.exceptions import TwinverseError
from src.core.utils import Utils
from src.services.game_mods import get_host_steam_root, get_visible_steam_root
from src.services.steam_library import (
    OVERLAY_DIR_NAME,
    STATE_BROKEN_MASK,
    STATE_FULLY_INSTALLED,
    AppManifestInfo,
    _iter_subdirs,
    _safe_folder_key,
    external_library_mirror_dir,
    parse_app_manifest,
    parse_external_library_folders,
    translate_host_path_to_visible,
)

if TYPE_CHECKING:
    from src.models.profile import GameModConfig

_STEAM = Path(".local/share/Steam")
_COMPAT_TOOLS = "compatibilitytools.d"
_SYSTEM_TOOL_DIRS = (Path("/usr/local/share/steam") / _COMPAT_TOOLS, Path("/usr/share/steam") / _COMPAT_TOOLS)
_STEAMPLAY_APPID = 891390
_KV_TOKEN = re.compile(r'//[^\n]*|"(?:\\.|[^"\\])*"|[{}]|[^\s{}"]+|"')
_ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z_0-9]*)=(.*)")
_TOOL_SELECTION_ERROR = (
    "Could not determine this game's Proton tool. Select an installed Proton in this player's Steam."
)
_NATIVE_ERROR = (
    "This game uses a native Linux launch. Select a Proton tool in this player's Steam to run a Windows helper."
)


@dataclass(frozen=True)
class ProtonLaunch:
    """Arguments before the helper EXE, and environment and prefix paths inside Bubblewrap."""

    argv: list[str]
    env: dict[str, str]
    compatdata: Path


@dataclass(frozen=True)
class _Library:
    namespace: str
    source: Path
    private: Path
    sandbox: Path

    def installed_dir(self, name: str) -> Path:
        return self.sandbox / "common" / name


@dataclass(frozen=True)
class _Tool:
    sandbox: Path
    layers: tuple[Path, ...]
    host_only: bool = False

    def _file(self, name: str) -> Path | None:
        for root in self.layers:
            path = root / name
            if path.exists() or path.is_symlink():
                return path if path.is_file() else None
        return None

    def has_file(self, name: str) -> bool:
        if self.host_only:
            return _read_host(["test", "-f", str(self.sandbox / name)]) is not None
        return self._file(name) is not None

    def manifest(self, name: str) -> dict:
        if self.host_only:
            text = _read_host(["cat", "--", str(self.sandbox / name)])
            return _parse_vdf(text, name) if text is not None else {}
        path = self._file(name)
        return _read_vdf(path) if path is not None else {}

    def subdir(self, path: Path) -> _Tool:
        return _Tool(self.sandbox / path, tuple(root / path for root in self.layers), self.host_only)


def _read_host(argv: list[str]) -> str | None:
    """Read metadata for a system tool that's outside the Flatpak file view."""
    try:
        result = Utils.flatpak_spawn_host(argv, capture_output=True, encoding="utf-8-sig", errors="replace", timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _section(data: dict, *keys: str) -> dict:
    for key in keys:
        child = data.get(key)
        if not isinstance(child, dict):
            return {}
        data = child
    return data


def _text(data: dict, key: str) -> str:
    value = data.get(key)
    return value if isinstance(value, str) else ""


def _read_vdf(path: Path) -> dict:
    """Read Steam's text KV1 subset, including quoted escapes and inline comments."""
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise TwinverseError(f"Cannot read Steam's {path.name}. Check this player's Steam files.") from exc

    return _parse_vdf(text, path.name)


def _parse_vdf(text: str, filename: str) -> dict:
    tokens = (m[0] for m in _KV_TOKEN.finditer(text) if not m[0].startswith("//"))

    def scalar(token: str) -> str:
        if token in ("{", "}", '"'):
            raise ValueError("Expected a KeyValues string")
        return re.sub(r'\\(["\\])', r"\1", token[1:-1]) if token.startswith('"') else token

    def block(nested: bool = False) -> dict:
        result: dict[str, dict | str] = {}
        for key in tokens:
            if key == "}" and nested:
                return result
            name = scalar(key).casefold()
            value = next(tokens)
            result[name] = block(True) if value == "{" else scalar(value)
        if nested:
            raise ValueError("Unclosed KeyValues block")
        return result

    try:
        return block()
    except (ValueError, StopIteration, RecursionError) as exc:
        raise TwinverseError(f"Cannot parse Steam's {filename}. Refresh this player's Steam settings.") from exc


def _read_appinfo(path: Path, appids: set[int]) -> dict[int, dict]:
    """Read only the requested app records from Steam's binary appinfo cache."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise TwinverseError("Cannot read this player's Steam app cache. Check the Steam installation.") from exc

    def u32(pos: int) -> int:
        return struct.unpack_from("<I", data, pos)[0]

    def string(pos: int, limit: int) -> tuple[str, int]:
        end = data.index(b"\0", pos, limit)
        return data[pos:end].decode("utf-8", errors="replace"), end + 1

    keys: list[bytes] | None = None

    def block(pos: int, limit: int) -> tuple[dict, int]:
        result: dict[str, dict | str | int] = {}
        while pos < limit:
            kind = data[pos]
            pos += 1
            if kind == 8:
                return result, pos
            if keys is None:
                name, pos = string(pos, limit)
            else:
                name = keys[u32(pos)].decode("utf-8", errors="replace")
                pos += 4
            value: dict | str | int
            if kind == 0:
                value, pos = block(pos, limit)
            elif kind == 1:
                value, pos = string(pos, limit)
            elif kind in (2, 3, 4, 6):
                value = u32(pos)
                pos += 4
            elif kind in (7, 10):
                value = struct.unpack_from("<Q", data, pos)[0]
                pos += 8
            else:
                raise ValueError("Unsupported appinfo value type")
            result[name.casefold()] = value
        raise ValueError("Unclosed appinfo record")

    try:
        magic = u32(0)
        pos, limit = 8, len(data)
        if magic == 0x07564429:
            limit = struct.unpack_from("<Q", data, 8)[0]
            pos = 16
            if not pos <= limit <= len(data) - 4:
                raise ValueError("Invalid appinfo string table")
            keys = data[limit + 4 :].split(b"\0")
            if keys[-1] != b"" or len(keys) - 1 != u32(limit):
                raise ValueError("Invalid appinfo string table")
            keys.pop()
        elif magic not in (0x07564427, 0x07564428):
            raise ValueError("Unknown appinfo version")

        # v28 and v29 add a 20-byte hash to the fixed v27 record header.
        header_size = 48 if magic == 0x07564427 else 68
        records: dict[int, dict] = {}
        while pos + 4 <= limit:
            appid = u32(pos)
            if appid == 0:
                return records
            end = pos + 8 + u32(pos + 4)
            if not pos + header_size < end <= limit:
                raise ValueError("Invalid appinfo record size")
            if appid in appids:
                record, consumed = block(pos + header_size, end)
                if consumed != end:
                    raise ValueError("Invalid appinfo record length")
                records[appid] = _section(record, "appinfo")
            pos = end
        raise ValueError("Missing appinfo terminator")
    except (ValueError, struct.error, IndexError, RecursionError) as exc:
        raise TwinverseError(
            "Cannot parse this player's Steam app cache. Refresh their Steam Library and retry."
        ) from exc


def _libraries(instance_home: Path, sandbox_home: Path) -> list[_Library]:
    if any(not path.is_absolute() or ".." in path.parts for path in (instance_home, sandbox_home)):
        raise TwinverseError("Provide absolute paths for the player and sandbox homes.")
    visible = get_visible_steam_root()
    libraries = [
        _Library(
            "common", visible / "steamapps", instance_home / _STEAM / "steamapps", sandbox_home / _STEAM / "steamapps"
        )
    ]
    host_root = get_host_steam_root(visible)
    host_home = Utils.get_host_home() if Utils.is_flatpak() else None
    for root in parse_external_library_folders(visible, host_root):
        source = translate_host_path_to_visible(root, Path.home(), host_home) / "steamapps"
        private = external_library_mirror_dir(instance_home, root) / "steamapps"
        if root.is_absolute() and source.is_dir() and private.is_dir():
            namespace = f"ext_{_safe_folder_key(os.path.normpath(str(root)))}"
            sandbox = translate_host_path_to_visible(root, sandbox_home, host_home) / "steamapps"
            libraries.append(_Library(namespace, source, private, sandbox))
    return libraries


def _segment(value: str) -> bool:
    return bool(value) and value not in (".", "..") and not any(c in value for c in "/\\\x00")


def _manifest(path: Path) -> AppManifestInfo | None:
    try:
        info = parse_app_manifest(path.read_text(encoding="utf-8-sig", errors="replace"))
    except OSError:
        return None
    if (
        info
        and re.fullmatch(r"[1-9][0-9]{0,9}", info.appid)
        and path.name == f"appmanifest_{info.appid}.acf"
        and _segment(info.installdir)
        and info.state_flags & STATE_FULLY_INSTALLED
        and not info.state_flags & STATE_BROKEN_MASK
    ):
        return info
    return None


def _installed_game(libraries: list[_Library], game: GameModConfig) -> tuple[_Library, AppManifestInfo]:
    library = next((lib for lib in libraries if lib.namespace == game.library_namespace), None)
    if library is None:
        raise TwinverseError("This player's Steam library is unavailable. Reconnect it and restart the player.")
    matches = [
        info
        for path in library.private.glob("appmanifest_*.acf")
        if (info := _manifest(path)) is not None and info.installdir == game.install_dir
    ]
    if len(matches) != 1:
        raise TwinverseError(
            "Cannot identify the game's install in this player. Verify it in Steam and restart the player."
        )
    name = matches[0].installdir
    if not any((root / "common" / name).is_dir() for root in (library.source, library.private)):
        raise TwinverseError("The game's files are missing. Verify its installation in Steam.")
    return library, matches[0]


def resolve_game_install_path(instance_home: Path, sandbox_home: Path, game: GameModConfig) -> Path:
    """Find the sandbox game directory, including for native games."""
    library, info = _installed_game(_libraries(instance_home, sandbox_home), game)
    return library.installed_dir(info.installdir)


def _mounted_tool(instance_home: Path, namespace: str, source: Path, private: Path, sandbox: Path) -> _Tool:
    if source.is_dir():
        upper = instance_home / OVERLAY_DIR_NAME / namespace / _safe_folder_key(source.name) / "upper"
        return _Tool(sandbox, (upper, source))
    return _Tool(sandbox, (private,))


def _library_tool(instance_home: Path, library: _Library, name: str) -> _Tool:
    return _mounted_tool(
        instance_home,
        library.namespace,
        library.source / "common" / name,
        library.private / "common" / name,
        library.installed_dir(name),
    )


def _depot_tool(instance_home: Path, libraries: list[_Library], appid: str) -> _Tool:
    manifest = f"appmanifest_{appid}.acf"
    for location in ("private", "source"):
        matches = [(lib, getattr(lib, location) / manifest) for lib in libraries]
        matches = [(lib, path) for lib, path in matches if path.exists() or path.is_symlink()]
        if not matches:
            continue
        if len(matches) == 1:
            library, path = matches[0]
            if (info := _manifest(path)) is not None:
                return _library_tool(instance_home, library, info.installdir)
        break
    raise TwinverseError(
        f"Steam tool {appid} is missing or installed in multiple libraries. Check this player's Steam tools."
    )


def _custom_tools(instance_home: Path, primary: _Library) -> Iterator[tuple[str, dict, _Tool]]:
    visible, private, sandbox = (
        steamapps.parent / _COMPAT_TOOLS for steamapps in (primary.source, primary.private, primary.sandbox)
    )
    names = {path.name for root in (visible, private) for path in _iter_subdirs(root)}
    folders = [
        _mounted_tool(instance_home, "compat", visible / name, private / name, sandbox / name) for name in sorted(names)
    ]
    for root in _SYSTEM_TOOL_DIRS:
        if Utils.is_flatpak():
            # /usr in Flatpak belongs to its runtime, not the distro that runs Steam.
            listing = (
                _read_host(
                    [
                        "sh",
                        "-c",
                        'for dir in "$1"/*; do [ -d "$dir" ] && printf "%s\\0" "${dir##*/}"; done; exit 0',
                        "twinverse-system-proton",
                        str(root),
                    ]
                )
                or ""
            )
            folders.extend(_Tool(root / name, (), host_only=True) for name in listing.split("\0") if _segment(name))
        else:
            folders.extend(_Tool(path, (path,)) for path in _iter_subdirs(root))
    for tool in folders:
        try:
            entries = _section(tool.manifest("compatibilitytool.vdf"), "compatibilitytools", "compat_tools")
        except TwinverseError:
            continue
        for name, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            path = Path(_text(entry, "install_path") or ".")
            if not path.is_absolute() and ".." not in path.parts and "\x00" not in str(path):
                yield name, entry, tool.subdir(path)


def _os_list(value: str) -> set[str]:
    return set(re.findall(r"[a-z]+", value.casefold()))


def _proton_entry(entry: dict) -> bool:
    source, target = (_os_list(_text(entry, key)) for key in ("from_oslist", "to_oslist"))
    return (not source or "windows" in source) and (not target or "linux" in target)


def _names_match(name: str, key: str, entry: dict) -> bool:
    return name == key or name in {alias.strip().casefold() for alias in _text(entry, "aliases").split(",")}


def _registered_tool(instance_home: Path, libraries: list[_Library], registry: dict, name: str) -> tuple[_Tool, dict]:
    name = name.casefold()
    if name == "native":
        raise TwinverseError(_NATIVE_ERROR)
    official = _section(registry, "compat_tools")
    entries = [
        entry
        for key, entry in official.items()
        if isinstance(entry, dict) and (key == name if name in official else _names_match(name, key, entry))
    ]
    if len(entries) == 1:
        entry = entries[0]
        if not _proton_entry(entry):
            raise TwinverseError(_NATIVE_ERROR)
        appid = str(entry.get("appid", ""))
        if re.fullmatch(r"[1-9][0-9]{0,9}", appid):
            return _depot_tool(instance_home, libraries, appid), entry
    elif not entries:
        custom = {
            tool.sandbox: (tool, entry)
            for key, entry, tool in _custom_tools(instance_home, libraries[0])
            if _names_match(name, key, entry)
        }
        if len(custom) == 1:
            tool, entry = next(iter(custom.values()))
            if not _proton_entry(entry):
                raise TwinverseError(_NATIVE_ERROR)
            return tool, entry
    raise TwinverseError(
        f"Cannot resolve Steam compatibility tool '{name}'. Select an installed Proton in this player's Steam."
    )


def _is_compat_env(name: str, value: str) -> bool:
    return (
        (
            name.startswith(("PROTON_", "WINE", "DXVK_", "VKD3D_"))
            or name
            in {
                "STEAM_COMPAT_CONFIG",
                "SteamDeck",
                "DISABLE_GAMESCOPE_WSI",
                "vk_x11_override_min_image_count",
                "radv_zero_vram",
            }
        )
        and name not in {"WINEPREFIX", "WINELOADER", "WINESERVER", "PROTON_REMOTE_DEBUG_CMD"}
        and not any(char in value for char in "$`\x00")
    )


def _launch_options_env(options: str) -> dict[str, str]:
    lexer = shlex.shlex(options, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    prefix = []
    path_option = "STEAM_COMPAT_DATA_PATH="
    path_error = "Use a literal STEAM_COMPAT_DATA_PATH assignment before %command% in Steam Launch Options."
    try:
        for word in lexer:
            if word == "%command%":
                break
            prefix.append(word)
        else:
            return {}
    except ValueError as exc:
        if path_option in options.partition("%command%")[0]:
            raise TwinverseError(path_error) from exc
        return {}

    # Do not treat assignments belonging to another shell command as game settings.
    if any(word and all(char in lexer.punctuation_chars for char in word) for word in prefix):
        if any(word.startswith(path_option) for word in prefix):
            raise TwinverseError(path_error)
        return {}
    if prefix and prefix[0] == "env":
        prefix.pop(0)
    result = {}
    for n, word in enumerate(prefix):
        match = _ASSIGNMENT.fullmatch(word)
        if not match:
            if any(token.startswith(path_option) for token in prefix[n:]):
                raise TwinverseError(path_error)
            break
        name, value = match.groups()
        if name == "STEAM_COMPAT_DATA_PATH":
            result[name] = value
        elif _is_compat_env(name, value):
            result[name] = value
    return result


def _user_launch_settings(steam: Path, appid: str) -> tuple[dict[str, str], bool]:
    accounts = [
        p / "config"
        for p in (steam / "userdata").glob("[0-9]*")
        if p.name.isdecimal()
        and p.name != "0"
        and any((p / "config" / name).is_file() for name in ("compat.vdf", "localconfig.vdf"))
    ]
    if accounts:
        users = _section(_read_vdf(steam / "config/loginusers.vdf"), "users")
        recent = {
            str(int(key) & 0xFFFFFFFF)
            for key, entry in users.items()
            if re.fullmatch(r"[0-9]{1,20}", key) and isinstance(entry, dict) and entry.get("mostrecent") == "1"
        }
        if len(recent) == 1:
            accounts = [p for p in accounts if p.parent.name in recent]

    settings = []
    for config in accounts:
        store = _read_vdf(config / "localconfig.vdf")
        app = _section(store, "userlocalconfigstore", "software", "valve", "steam", "apps", appid)
        platform = _section(_read_vdf(config / "compat.vdf"), "platform_overrides", appid)
        windows = platform.get("src") == "windows" and platform.get("dest") == "linux"
        settings.append((_launch_options_env(_text(app, "launchoptions")), windows))
    if not settings:
        return {}, False
    if any(entry != settings[0] for entry in settings[1:]):
        raise TwinverseError(
            "Steam accounts disagree on this game's launch options. Sign in to the intended player's account."
        )
    return settings[0]


def _check_prefix(private: Path, instance_home: Path) -> None:
    # An absolute symlink might resolve to the desktop Steam on this side of the mount.
    path = instance_home
    for part in (*private.relative_to(instance_home).parts, "pfx"):
        path /= part
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise TwinverseError(
                "The game's compatdata path is not a private directory. Check it in the player's home."
            )


def _compatdata(
    instance_home: Path,
    sandbox_home: Path,
    libraries: list[_Library],
    library: _Library,
    appid: str,
    override: str | None,
) -> tuple[Path, Path]:
    if override is not None:
        for marker in ("~/", "$HOME/", "${HOME}/"):
            if override.startswith(marker):
                override = str(sandbox_home / override[len(marker) :])
                break
        path = Path(override)
        if path.is_absolute() and ".." not in path.parts and not any(c in override for c in "$`\x00"):
            # Translate either spelling of a private mount. Match library mounts before the wider home mount.
            roots = [(lib.private, lib.sandbox) for lib in libraries] + [(instance_home, sandbox_home)]
            for private_root, sandbox_root in roots:
                root = next((root for root in (private_root, sandbox_root) if path.is_relative_to(root)), None)
                if root is None:
                    continue
                relative = path.relative_to(root)
                private, sandbox = private_root / relative, sandbox_root / relative
                if any(sandbox.is_relative_to(lib.sandbox / "common") for lib in libraries):
                    break
                if sandbox.is_relative_to(libraries[0].sandbox.parent / _COMPAT_TOOLS):
                    break
                _check_prefix(private, instance_home)
                if relative.parts and private.is_dir() and not (private / "system.reg").is_file():
                    return private, sandbox
                break
        raise TwinverseError(
            "Set STEAM_COMPAT_DATA_PATH to an existing compatdata directory in this player's home or library."
        )

    # A prefix can remain in the primary library after a game's files move to another drive.
    locations = (library,) if library == libraries[0] else (library, libraries[0])
    relative = Path("compatdata") / appid
    candidates = [(lib.private / relative, lib.sandbox / relative) for lib in locations]
    initialized = []
    for private, sandbox in candidates:
        _check_prefix(private, instance_home)
        if (private / "pfx").is_dir():
            initialized.append((private, sandbox))
    if len(initialized) > 1:
        raise TwinverseError(
            "Multiple player prefixes exist for this game. Set STEAM_COMPAT_DATA_PATH in Steam Launch Options."
        )
    return initialized[0] if initialized else candidates[0]


def _prefix_tool(instance_home: Path, libraries: list[_Library], prefix: Path) -> tuple[_Tool, dict] | None:
    info, version = prefix / "config_info", prefix / "version"
    if not (prefix / "pfx/system.reg").is_file() or not info.is_file() or info.is_symlink() or version.is_symlink():
        return None
    try:
        lines = info.read_text(encoding="utf-8", errors="replace").splitlines()
        if (
            len(lines) < 3
            or not lines[0]
            or (version.is_file() and version.read_text(encoding="utf-8").strip() != lines[0])
        ):
            return None
    except (OSError, UnicodeError):
        return None

    fonts, libs = Path(lines[1]), Path(lines[2])
    for layout in ("files", "dist"):
        if fonts.parts[-3:] == (layout, "share", "fonts") and libs.parts[-2:] == (layout, "lib"):
            root = fonts.parents[2]
            if root == libs.parents[1] and root.is_absolute() and ".." not in root.parts:
                for library in libraries:
                    if root.parent == library.sandbox / "common":
                        tool = _library_tool(instance_home, library, root.name)
                        if tool.has_file("proton") and tool.has_file("toolmanifest.vdf"):
                            return tool, {}
                for _, entry, tool in _custom_tools(instance_home, libraries[0]):
                    if tool.sandbox == root and _proton_entry(entry) and tool.has_file("proton"):
                        return tool, entry
    return None


def _priority(entry: dict, fallback: int) -> int:
    try:
        return int(entry.get("priority", fallback))
    except (ValueError, TypeError):
        return fallback


def _select_tool(
    mapping: dict, registry: dict, game_info: dict, appid: str, windows_override: bool
) -> tuple[dict, dict]:
    user = _section(mapping, appid)
    valve = _section(registry, "app_mappings", appid)
    deck = _section(game_info, "common", "steam_deck_compatibility", "configuration")
    platforms = _os_list(_text(_section(game_info, "common"), "oslist"))
    for launch in _section(game_info, "config", "launch").values():
        if isinstance(launch, dict):
            platforms.update(_os_list(_text(_section(launch, "config"), "oslist")))

    # The desktop client records Valve rules, recommendations and native defaults at 100, 85 and 75.
    candidates = [(user, _priority(user, 250))]
    if "linux" in _os_list(_text(valve, "platform") or "linux"):
        candidates.append(({"name": _text(valve, "tool"), "config": _text(valve, "config")}, _priority(valve, 100)))
    recommended = _text(deck, "recommended_runtime")
    if not windows_override or recommended != "native":
        candidates.append(({"name": recommended, "config": _text(deck, "proton_compat_config")}, 85))
    if not windows_override and "linux" in platforms:
        candidates.append(({"name": "native"}, 75))
    choices = [(entry, priority) for entry, priority in candidates if _text(entry, "name").strip()]
    default = _section(mapping, "0")
    if choices:
        return max(choices, key=lambda choice: choice[1])[0], default
    return (default if "windows" in platforms or windows_override else {}), default


def _tool_manifest(tool: _Tool) -> dict:
    data = tool.manifest("toolmanifest.vdf")
    if not data:
        return {}
    manifest = data.get("manifest")
    if not isinstance(manifest, dict):
        raise TwinverseError("Invalid Steam tool manifest. Verify the compatibility tool in Steam.")
    return manifest


def _proton_argv(
    instance_home: Path, libraries: list[_Library], tool: _Tool, entry: dict
) -> tuple[list[str], list[Path]]:
    if not tool.has_file("proton"):
        raise TwinverseError(
            "This compatibility tool has no installed Proton launcher. Verify it or select Proton in Steam."
        )
    manifest = _tool_manifest(tool)
    proton_command = _text(manifest, "commandline").split()
    if proton_command and (
        proton_command[0] not in ("/proton", "proton")
        or proton_command[1:] not in ([], ["%verb%"], ["run"], ["waitforexitandrun"])
    ):
        raise TwinverseError(
            "This Proton tool declares an unsupported launcher. Select a standard Proton tool in Steam."
        )
    argv, paths = [str(tool.sandbox / "proton"), "run"], [tool.sandbox]
    dependency = str(manifest.get("require_tool_appid", entry.get("require_tool_appid", "")))
    if dependency in ("", "0"):
        return argv, paths
    if not re.fullmatch(r"[1-9][0-9]{0,9}", dependency):
        raise TwinverseError("Invalid Steam Linux Runtime dependency. Verify the Proton installation in Steam.")
    runtime = _depot_tool(instance_home, libraries, dependency)
    runtime_manifest = _tool_manifest(runtime)
    command = _text(runtime_manifest, "commandline").split()
    if (
        not runtime.has_file("_v2-entry-point")
        or str(runtime_manifest.get("require_tool_appid", "0")) not in ("", "0")
        or (
            command
            and command
            not in (["/_v2-entry-point", "--verb=%verb%", "--"], ["/_v2-entry-point", "--verb", "%verb%", "--"])
        )
    ):
        raise TwinverseError(f"Steam tool {dependency} is not a supported Steam Linux Runtime. Verify it in Steam.")
    return [str(runtime.sandbox / "_v2-entry-point"), "--verb=run", "--", *argv], [*paths, runtime.sandbox]


def resolve_proton_launch(instance_home: Path, sandbox_home: Path, game: GameModConfig) -> ProtonLaunch:
    """Resolve a helper launch in a running player. The caller appends the EXE and creates missing default compatdata."""
    libraries = _libraries(instance_home, sandbox_home)
    library, info = _installed_game(libraries, game)
    appid = info.appid
    steam = libraries[0].private.parent
    config_store = _read_vdf(steam / "config/config.vdf")
    mapping = _section(config_store, "installconfigstore", "software", "valve", "steam", "compattoolmapping")
    apps = _read_appinfo(steam / "appcache/appinfo.vdf", {_STEAMPLAY_APPID, int(appid)})
    registry = _section(apps.get(_STEAMPLAY_APPID, {}), "extended")
    env, windows_override = _user_launch_settings(steam, appid)
    selected, default = _select_tool(mapping, registry, apps.get(int(appid), {}), appid, windows_override)
    name = _text(selected, "name").strip()
    if name == "native":
        raise TwinverseError(_NATIVE_ERROR)
    private, compatdata = _compatdata(
        instance_home, sandbox_home, libraries, library, appid, env.pop("STEAM_COMPAT_DATA_PATH", None)
    )
    if name:
        tool, entry = _registered_tool(instance_home, libraries, registry, name)
    else:
        fallback = _prefix_tool(instance_home, libraries, private)
        if fallback is None:
            raise TwinverseError(_TOOL_SELECTION_ERROR)
        tool, entry = fallback
        default_name = _text(default, "name").strip()
        if default_name:
            default_tool, entry = _registered_tool(instance_home, libraries, registry, default_name)
            if default_tool.sandbox != tool.sandbox:
                raise TwinverseError(_TOOL_SELECTION_ERROR)
            selected = default
    argv, tool_paths = _proton_argv(instance_home, libraries, tool, entry)

    title = _section(registry, "app_compat_configs", appid)
    overrides = _launch_options_env(f"{_text(title, 'environment')} %command%")
    for key, value in overrides.items():
        if _is_compat_env(key, value):
            env.setdefault(key, value)
    config = ",".join(filter(None, (_text(title, "config"), _text(selected, "config"))))
    if config:
        env.setdefault("STEAM_COMPAT_CONFIG", config)
    library_paths = [library.sandbox, *(lib.sandbox for lib in libraries if lib != library)]
    if any(":" in str(path) for path in (*library_paths, *tool_paths)):
        raise TwinverseError("A Steam library or tool path contains ':'. Move it to a path without colons.")
    mounts = ":".join(map(str, tool_paths))
    env.update(
        {
            "SteamAppId": appid,
            "SteamGameId": appid,
            "STEAM_COMPAT_APP_ID": appid,
            "STEAM_COMPAT_CLIENT_INSTALL_PATH": str(libraries[0].sandbox.parent),
            "STEAM_COMPAT_DATA_PATH": str(compatdata),
            "STEAM_COMPAT_INSTALL_PATH": str(library.installed_dir(info.installdir)),
            "STEAM_COMPAT_LIBRARY_PATHS": ":".join(map(str, library_paths)),
            "STEAM_COMPAT_TOOL_PATHS": mounts,
            "STEAM_COMPAT_MOUNTS": mounts,
        }
    )
    return ProtonLaunch(argv, env, compatdata)
