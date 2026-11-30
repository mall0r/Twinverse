"""Offline Steam resolver tests with independent source, player and sandbox paths."""

import json
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.core.exceptions import TwinverseError
from src.core.utils import Utils
from src.models.profile import GameModConfig
from src.services import steam_compat
from src.services.steam_library import (
    OVERLAY_DIR_NAME,
    _safe_folder_key,
    external_library_mirror_dir,
)

_GAME_ID = 123456
_GAME = "Example Game"
_STEAM = Path(".local/share/Steam")


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _vdf(path, tree):
    def block(obj, depth=0):
        tabs = "\t" * depth
        lines = []
        for name, value in obj.items():
            key = json.dumps(str(name), ensure_ascii=False)
            if isinstance(value, dict):
                lines.extend((tabs + key, tabs + "{", block(value, depth + 1), tabs + "}"))
            else:
                lines.append(tabs + key + "\t" + json.dumps(str(value), ensure_ascii=False))
        return "\n".join(lines)

    _write(path, block(tree) + "\n")


def _manifest(steamapps, appid, folder):
    _vdf(
        steamapps / f"appmanifest_{appid}.acf",
        {
            "AppState": {"appid": appid, "installdir": folder, "StateFlags": 4, "buildid": 123},
        },
    )


def _appinfo(player, *, tools=None, rules=None, game=None, version=29):
    """Create Valve's length-prefixed records, with either inline or indexed keys."""
    names = {}

    def binary(tree):
        out = bytearray()
        for key, value in tree.items():
            out.append(0 if isinstance(value, dict) else 2 if isinstance(value, int) else 1)
            if version == 29:
                out += struct.pack("<I", names.setdefault(key, len(names)))
            else:
                out += key.encode() + b"\0"
            if isinstance(value, dict):
                out += binary(value)
            elif isinstance(value, int):
                out += struct.pack("<I", value)
            else:
                out += value.encode() + b"\0"
        return out + b"\x08"

    # An unrelated record checks that record lengths are honored when looking up an app.
    catalog = {
        7: {"common": {"name": "Steam"}},
        891390: {
            "extended": {
                "compat_tools": tools or {},
                "app_mappings": rules or {},
                "app_compat_configs": {
                    str(_GAME_ID): {"config": "forcelgadd", "environment": "DXVK_HDR=1 SteamDeck=1"}
                },
            }
        },
    }
    if game is not None:
        catalog[_GAME_ID] = game
    records = bytearray()
    for appid, tree in catalog.items():
        state = bytes(40 if version == 27 else 60) + binary({"appinfo": tree})
        records += struct.pack("<II", appid, len(state)) + state
    records += bytes(4)
    header = struct.pack("<II", 0x07564400 + int(str(version), 16), 1)
    table = b""
    if version == 29:
        header += struct.pack("<Q", len(header) + 8 + len(records))
        table = struct.pack("<I", len(names)) + b"".join(s.encode() + b"\0" for s in names)
    path = player.steam / "appcache/appinfo.vdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + records + table)


def _mappings(player, entries):
    _vdf(
        player.steam / "config/config.vdf",
        {
            "InstallConfigStore": {
                "Software": {
                    "Valve": {
                        "Steam": {
                            "CompatToolMapping": entries,
                        }
                    }
                }
            }
        },
    )


def _options(player, options, account="1"):
    apps = {str(_GAME_ID): {"LaunchOptions": options}}
    _vdf(
        player.steam / "userdata" / account / "config/localconfig.vdf",
        {
            "UserLocalConfigStore": {"Software": {"Valve": {"steam": {"apps": apps}}}},
        },
    )


def _proton(folder, *, runtime=None):
    _write(folder / "proton", "#!/bin/sh\nexit 1\n")
    launch = {"commandline": "/proton %verb%"}
    if runtime is not None:
        launch["require_tool_appid"] = runtime
    _vdf(folder / "toolmanifest.vdf", {"manifest": launch})


def _custom(folder, name="local-proton", *, runtime=None):
    _vdf(
        folder / "compatibilitytool.vdf",
        {
            "compatibilitytools": {
                "compat_tools": {
                    name: {
                        "install_path": ".",
                        "from_oslist": "windows",
                        "to_oslist": "linux",
                    }
                }
            }
        },
    )
    _proton(folder, runtime=runtime)


def _prefix(prefix, tool):
    _write(prefix / "pfx/system.reg", "WINE REGISTRY Version 2\n")
    _write(prefix / "version", "11.0-100\n")
    _write(prefix / "config_info", f"11.0-100\n{tool}/files/share/fonts/\n{tool}/files/lib/\n")


@pytest.fixture
def player(tmp_path, monkeypatch):
    """Build separate library and player trees with intentionally different app IDs."""
    home = tmp_path / "player"
    source = tmp_path / "source" / _STEAM
    sandbox = tmp_path / "sandbox"
    game = GameModConfig(INSTALL_DIR=_GAME)
    monkeypatch.setattr(steam_compat, "get_visible_steam_root", lambda: source)
    monkeypatch.setattr(steam_compat, "_SYSTEM_TOOL_DIRS", ())
    monkeypatch.setattr(Utils, "is_flatpak", lambda: False)
    (source / "steamapps/common" / _GAME).mkdir(parents=True)
    _manifest(source / "steamapps", 999999, _GAME)
    _manifest(home / _STEAM / "steamapps", _GAME_ID, _GAME)
    return SimpleNamespace(home=home, steam=home / _STEAM, source=source, sandbox=sandbox, game=game)


def _resolve(player):
    return steam_compat.resolve_proton_launch(player.home, player.sandbox, player.game)


def test_forced_official_alias_uses_installed_runtime_and_player_appid(player):
    """Prefer the explicit game override and the mounted tool's manifest over catalog defaults."""
    toolid, runtimeid = 4628710, 4183110
    tools = {
        "proton_11": {
            "appid": toolid,
            "aliases": "proton-11,proton-stable",
            "from_oslist": "windows",
            "to_oslist": "linux",
            "require_tool_appid": 1391110,
        },
    }
    _appinfo(
        player,
        tools=tools,
        rules={str(_GAME_ID): {"platform": "linux", "tool": "native"}},
        game={"common": {"oslist": "linux"}},
    )
    _mappings(
        player,
        {
            "0": {"name": "different-default", "priority": 75},
            str(_GAME_ID): {"name": "proton-stable", "priority": 250, "config": "wined3d"},
        },
    )
    source_apps = player.source / "steamapps"
    _manifest(source_apps, toolid, "Proton 11.0")
    _proton(source_apps / "common/Proton 11.0", runtime=1391110)
    upper = player.home / OVERLAY_DIR_NAME / "common" / _safe_folder_key("Proton 11.0") / "upper"
    _vdf(upper / "toolmanifest.vdf", {"manifest": {"commandline": "/proton %verb%", "require_tool_appid": runtimeid}})
    # The player's own runtime is not installed in the desktop library.
    private_apps = player.steam / "steamapps"
    _manifest(private_apps, runtimeid, "SteamLinuxRuntime_4")
    runtime = private_apps / "common/SteamLinuxRuntime_4"
    _write(runtime / "_v2-entry-point", "#!/bin/sh\nexit 1\n")
    _vdf(runtime / "toolmanifest.vdf", {"manifest": {"commandline": "/_v2-entry-point --verb=%verb% --"}})

    launch = _resolve(player)
    apps = player.sandbox / _STEAM / "steamapps"
    proton = apps / "common/Proton 11.0"
    slr = apps / "common/SteamLinuxRuntime_4"
    assert launch.argv == [str(slr / "_v2-entry-point"), "--verb=run", "--", str(proton / "proton"), "run"]
    assert launch.compatdata == apps / "compatdata" / str(_GAME_ID)
    assert not (private_apps / "compatdata").exists()
    assert launch.env["SteamAppId"] == launch.env["SteamGameId"] == launch.env["STEAM_COMPAT_APP_ID"] == str(_GAME_ID)
    assert launch.env["STEAM_COMPAT_DATA_PATH"] == str(launch.compatdata)
    assert launch.env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] == str(apps.parent)
    assert launch.env["STEAM_COMPAT_INSTALL_PATH"] == str(apps / "common" / _GAME)
    assert launch.env["STEAM_COMPAT_LIBRARY_PATHS"] == str(apps)
    assert launch.env["STEAM_COMPAT_TOOL_PATHS"] == launch.env["STEAM_COMPAT_MOUNTS"] == f"{proton}:{slr}"
    assert launch.env["STEAM_COMPAT_CONFIG"] == "forcelgadd,wined3d"
    assert launch.env["DXVK_HDR"] == "1"
    assert launch.env["SteamDeck"] == "1"
    _options(player, "DXVK_HDR=0 %command%")
    assert _resolve(player).env["DXVK_HDR"] == "0"


def test_valve_title_rule_before_recommendation_and_global_default(player):
    """Fall back from the Valve title rule to the recommendation, then to the global tool."""
    compat = player.source / "compatibilitytools.d"
    for role in ("valve", "recommended", "global"):
        _custom(compat / role, role)
    _mappings(player, {"0": {"name": "global", "priority": 75}})
    game = {
        "common": {
            "oslist": "windows",
            "steam_deck_compatibility": {
                "configuration": {"recommended_runtime": "recommended"},
            },
        }
    }
    valve = {str(_GAME_ID): {"appid": _GAME_ID, "platform": "linux", "tool": "valve"}}
    apps = player.sandbox / _STEAM / "compatibilitytools.d"
    _appinfo(player, rules=valve, game=game, version=28)
    assert _resolve(player).argv == [str(apps / "valve/proton"), "run"]
    _appinfo(player, game=game)
    assert _resolve(player).argv == [str(apps / "recommended/proton"), "run"]
    _appinfo(player, game={"config": {"launch": {"0": {"config": {"oslist": "windows"}}}}})
    assert _resolve(player).argv == [str(apps / "global/proton"), "run"]


def test_native_launch_does_not_use_global_tool_or_historical_prefix(player):
    """Keep a native choice authoritative even when the game has an old Proton prefix."""
    _mappings(player, {"0": {"name": "local-proton", "priority": 75}})
    _appinfo(player, game={"common": {"oslist": "windows,linux"}})
    _custom(player.source / "compatibilitytools.d/Local Proton")
    sandbox_steam = player.sandbox / _STEAM
    _prefix(player.steam / "steamapps/compatdata" / str(_GAME_ID), sandbox_steam / "compatibilitytools.d/Local Proton")
    assert steam_compat.resolve_game_install_path(player.home, player.sandbox, player.game) == (
        sandbox_steam / "steamapps/common" / _GAME
    )
    with pytest.raises(TwinverseError, match="native Linux"):
        _resolve(player)


def test_only_an_initialized_prefix_with_matching_tool_paths_can_supply_a_fallback(player):
    """Require tool paths rather than a prefix version alone and honor newer explicit settings."""
    root = player.steam / "steamapps/compatdata" / str(_GAME_ID)
    _proton(player.source / "steamapps/common/Proton Historical")
    _write(root / "version", "11.0-100\n")
    with pytest.raises(TwinverseError, match="determine this game's Proton"):
        _resolve(player)
    tool = player.sandbox / _STEAM / "steamapps/common/Proton Historical"
    _prefix(root, tool)
    assert _resolve(player).argv == [str(tool / "proton"), "run"]
    _mappings(player, {str(_GAME_ID): {"name": "missing-tool", "priority": 250}})
    with pytest.raises(TwinverseError, match="missing-tool"):
        _resolve(player)


def test_external_library_resolves_private_manifest_and_prefix(player, tmp_path):
    """Map private storage to the external mount and reject ambiguous prefix locations."""
    ext = tmp_path / "external disk" / "SteamLibrary"
    source_apps = ext / "steamapps"
    mirror = external_library_mirror_dir(player.home, ext) / "steamapps"
    _vdf(
        player.source / "steamapps/libraryfolders.vdf",
        {
            "libraryfolders": {
                "0": {"path": player.source},
                "1": {"path": ext},
            }
        },
    )
    (source_apps / "common" / _GAME).mkdir(parents=True)
    _manifest(mirror, _GAME_ID, _GAME)
    player.game = GameModConfig(INSTALL_DIR=_GAME, LIBRARY_NAMESPACE=f"ext_{_safe_folder_key(str(ext))}")
    _custom(player.source / "compatibilitytools.d/Local Proton")
    _mappings(player, {str(_GAME_ID): {"name": "local-proton"}})
    private = mirror / "compatdata" / str(_GAME_ID)
    _write(private / "pfx/system.reg", "")
    launch = _resolve(player)
    assert launch.env["STEAM_COMPAT_INSTALL_PATH"] == str(source_apps / "common" / _GAME)
    assert launch.env["STEAM_COMPAT_LIBRARY_PATHS"].split(":")[0] == str(source_apps)
    assert launch.compatdata == source_apps / "compatdata" / str(_GAME_ID)
    assert not (source_apps / "compatdata").exists()

    primary = player.steam / "steamapps/compatdata" / str(_GAME_ID)
    _write(primary / "pfx/system.reg", "")
    with pytest.raises(TwinverseError, match="Multiple player prefixes"):
        _resolve(player)
    _options(player, f'STEAM_COMPAT_DATA_PATH="{private}" %command%')
    assert _resolve(player).compatdata == launch.compatdata


def test_custom_player_tool_and_literal_launch_options(player):
    """Forward literal compatibility options without executing wrappers or shell expansions."""
    compat = player.steam / "compatibilitytools.d/Personal Proton"
    _custom(compat)
    _mappings(player, {str(_GAME_ID): {"name": "local-proton"}})
    prefix = player.home / "My Prefix"
    prefix.mkdir()
    for path in (str(prefix), "$HOME/My Prefix", str(player.sandbox / "My Prefix")):
        _options(
            player,
            f'env PROTON_LOG=1 WINEDLLOVERRIDES="x=n,b;y=b" DXVK_LOG_LEVEL=none '
            f'WINEDEBUG=$FLAGS PROTON_REMOTE_DEBUG_CMD="echo no" LD_PRELOAD=ignore '
            f'STEAM_COMPAT_DATA_PATH="{path}" gamemoderun %command% --not-for-the-helper',
        )
        launch = _resolve(player)
        assert launch.compatdata == player.sandbox / "My Prefix"
        assert launch.env["STEAM_COMPAT_DATA_PATH"] == str(launch.compatdata)
        assert launch.env["WINEDLLOVERRIDES"] == "x=n,b;y=b"
        assert launch.env["DXVK_LOG_LEVEL"] == "none"
        assert launch.env["PROTON_LOG"] == "1"
        assert all(key not in launch.env for key in ("LD_PRELOAD", "PROTON_REMOTE_DEBUG_CMD", "WINEDEBUG"))
        assert launch.argv == [str(player.sandbox / _STEAM / "compatibilitytools.d/Personal Proton/proton"), "run"]


def test_rejects_host_path_and_symlinked_default_prefix(player):
    """Reject both explicit host paths and symlinks out of the player's prefix store."""
    _custom(player.source / "compatibilitytools.d/Local Proton")
    _mappings(player, {str(_GAME_ID): {"name": "local-proton"}})
    host = player.source / "steamapps/compatdata" / str(_GAME_ID)
    host.mkdir(parents=True)
    _options(player, f'STEAM_COMPAT_DATA_PATH="{host}" %command%')
    with pytest.raises(TwinverseError, match="existing compatdata directory in this player's"):
        _resolve(player)
    _options(player, "")
    private = player.steam / "steamapps/compatdata" / str(_GAME_ID)
    private.parent.mkdir(parents=True)
    private.symlink_to(host, target_is_directory=True)
    with pytest.raises(TwinverseError, match="not a private directory"):
        _resolve(player)


def test_rejects_nonliteral_compatdata_options(player):
    """Reject a prefix assignment that would require evaluating a shell command."""
    _custom(player.source / "compatibilitytools.d/Local Proton")
    _mappings(player, {str(_GAME_ID): {"name": "local-proton"}})
    _options(player, 'STEAM_COMPAT_DATA_PATH="$(printf /prefix)" %command%')
    with pytest.raises(TwinverseError, match="existing compatdata directory"):
        _resolve(player)
    _options(player, f'STEAM_COMPAT_DATA_PATH="{player.home}"; %command%')
    with pytest.raises(TwinverseError, match="literal STEAM_COMPAT_DATA_PATH"):
        _resolve(player)


def test_does_not_run_proton_bare_when_declared_runtime_is_missing(player):
    """Treat an unavailable runtime dependency as an error rather than dropping the wrapper."""
    _custom(player.source / "compatibilitytools.d/Local Proton", runtime=4183110)
    _mappings(player, {str(_GAME_ID): {"name": "local-proton"}})
    with pytest.raises(TwinverseError, match="Steam tool 4183110 is missing"):
        _resolve(player)


def test_ignores_another_accounts_launch_options(player):
    """Use the most recent account instead of guessing between conflicting launch settings."""
    _custom(player.source / "compatibilitytools.d/Local Proton")
    _mappings(player, {str(_GAME_ID): {"name": "local-proton"}})
    _options(player, "PROTON_LOG=1 %command%", account="1")
    _options(player, "PROTON_LOG=0 %command%", account="2")
    with pytest.raises(TwinverseError, match="accounts disagree"):
        _resolve(player)
    _vdf(player.steam / "config/loginusers.vdf", {"users": {76561197960265730: {"MostRecent": 1}}})
    assert _resolve(player).env["PROTON_LOG"] == "0"


def test_system_registrations_are_discovered(player, tmp_path, monkeypatch):
    """Resolve a distro-provided Proton tool without a duplicate in the user library."""
    system = tmp_path / "system/compatibilitytools.d"
    _custom(system / "Packaged Proton", "distro-proton")
    monkeypatch.setattr(steam_compat, "_SYSTEM_TOOL_DIRS", (system,))
    _mappings(player, {str(_GAME_ID): {"name": "distro-proton"}})
    assert _resolve(player).argv == [str(system / "Packaged Proton/proton"), "run"]


def test_flatpak_reads_system_registrations_on_the_host(player, tmp_path, monkeypatch):
    """Read distro tool manifests from the host when resolving inside Flatpak."""
    system = tmp_path / "system/compatibilitytools.d"
    _custom(system / "Packaged Proton", "distro-proton")
    monkeypatch.setattr(steam_compat, "_SYSTEM_TOOL_DIRS", (system,))
    monkeypatch.setattr(Utils, "is_flatpak", lambda: True)
    monkeypatch.setattr(Utils, "flatpak_spawn_host", subprocess.run)
    _mappings(player, {str(_GAME_ID): {"name": "distro-proton"}})
    assert _resolve(player).argv == [str(system / "Packaged Proton/proton"), "run"]


def test_windows_platform_override_keeps_the_configured_proton_on_a_native_title(player):
    """Honor the account's Windows preference even when the catalog lists a Linux build."""
    _appinfo(player, game={"common": {"oslist": "windows,linux"}})
    _custom(player.source / "compatibilitytools.d/Packaged Proton")
    _mappings(player, {"0": {"name": "local-proton"}})
    _vdf(
        player.steam / "userdata/1/config/compat.vdf",
        {
            "platform_overrides": {str(_GAME_ID): {"src": "windows", "dest": "linux"}},
        },
    )
    assert _resolve(player).argv == [
        str(player.sandbox / _STEAM / "compatibilitytools.d/Packaged Proton/proton"),
        "run",
    ]


def test_player_manifest_is_required_even_when_host_has_the_game(player):
    """Require a player-private manifest rather than inferring an app ID from the host alone."""
    (player.steam / "steamapps" / f"appmanifest_{_GAME_ID}.acf").unlink()
    with pytest.raises(TwinverseError, match="identify the game's install in this player"):
        steam_compat.resolve_game_install_path(player.home, player.sandbox, player.game)
