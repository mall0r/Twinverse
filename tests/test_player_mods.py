"""Tests for per-player game mod overlays, storage service, and Player Setup UI."""

# flake8: noqa: E402

import os
from pathlib import Path
from unittest.mock import Mock

import gi
import pytest
from pydantic import ValidationError

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, Gtk  # noqa: E402

from src.core import Config, Utils
from src.core.i18n import LANGUAGE_EN, LANGUAGE_PT_BR, TRANSLATIONS, set_language, t
from src.gui.pages.layout_settings_page import LayoutSettingsPage
from src.gui.widgets.game_mod_row import GameModRow
from src.gui.widgets.player_row import (
    INSTANCE_IDLE,
    INSTANCE_RUNNING,
    INSTANCE_STARTING,
    INSTANCE_STOPPING,
    PlayerRow,
)
from src.models import GameModConfig, ModLauncherConfig, PlayerInstanceConfig, Profile
from src.services.cmd_builder import CommandBuilder
from src.services.game_mods import (
    InstalledSteamGame,
    compute_mod_dir_fingerprint,
    discover_installed_steam_games,
    ensure_game_mod_dir,
    get_game_mod_dir,
    has_game_mod_files,
    import_paths_to_mod_dir,
    list_game_mod_files,
    remove_game_mod_dir,
)
from src.services.steam_library import (
    MODS_DIR_NAME,
    OVERLAY_DIR_NAME,
    _safe_folder_key,
    build_shared_steam_mounts,
)


def _sample_manifest(appid: str, name: str, installdir: str, buildid: str = "100") -> str:
    return (
        '"AppState"\n'
        "{\n"
        f'\t"appid"\t\t"{appid}"\n'
        f'\t"name"\t\t"{name}"\n'
        '\t"StateFlags"\t\t"4"\n'
        f'\t"installdir"\t\t"{installdir}"\n'
        '\t"LastUpdated"\t\t"1791588906"\n'
        f'\t"buildid"\t\t"{buildid}"\n'
        "}\n"
    )


def _make_steam_tree(host_home: Path) -> Path:
    steam = host_home / ".local/share/Steam"
    common = steam / "steamapps/common"
    (common / "Dragons Dogma 2").mkdir(parents=True)
    (common / "Dragons Dogma 2/config.ini").write_text("base=1\n", encoding="utf-8")
    (common / "Dragons Dogma 2/DD2.exe").write_bytes(b"exe")

    (common / "Hollow Knight").mkdir(parents=True)
    (common / "Hollow Knight/game.bin").write_bytes(b"v1")

    proton = common / "Proton 11.0"
    proton.mkdir(parents=True)
    (proton / "toolmanifest.vdf").write_text('"manifest"\n{\n}\n', encoding="utf-8")
    (proton / "proton").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (proton / "dist.lock").touch()

    slr = common / "SteamLinuxRuntime_4"
    (slr / "var").mkdir(parents=True)
    (slr / "_v2-entry-point").write_text("#!/bin/sh\n", encoding="utf-8")

    (steam / "steamapps/appmanifest_2054970.acf").write_text(
        _sample_manifest("2054970", "Dragon's Dogma 2", "Dragons Dogma 2"),
        encoding="utf-8",
    )
    (steam / "steamapps/appmanifest_367520.acf").write_text(
        _sample_manifest("367520", "Hollow Knight", "Hollow Knight"),
        encoding="utf-8",
    )
    (steam / "steamapps/appmanifest_4628710.acf").write_text(
        _sample_manifest("4628710", "Proton 11.0", "Proton 11.0"),
        encoding="utf-8",
    )
    return steam


@pytest.fixture
def gtk_display():
    """Initialize GTK/Adwaita when a display is available, otherwise skip."""
    if not Gtk.init_check() or Gdk.Display.get_default() is None:
        pytest.skip("A GTK display is required")
    Adw.init()


def test_game_mod_config_validation_and_deduplication():
    """Validate path safety, deduplicate per-game entries, and omit empty GAME_MODS."""
    with pytest.raises(ValidationError):
        GameModConfig(INSTALL_DIR="../escape")
    with pytest.raises(ValidationError):
        GameModConfig(INSTALL_DIR="nested/dir")
    with pytest.raises(ValidationError):
        GameModConfig(INSTALL_DIR="Game", LIBRARY_NAMESPACE="../bad")

    player = PlayerInstanceConfig(
        NAME="Mallor",
        GAME_MODS=[
            GameModConfig(INSTALL_DIR="Dragons Dogma 2", NAME="Dragon's Dogma 2", ENABLED=True),
            GameModConfig(INSTALL_DIR="Dragons Dogma 2", NAME="Duplicate", ENABLED=False),
        ],
    )
    assert player.game_mods is not None
    assert len(player.game_mods) == 1
    assert player.game_mods[0].display_name == "Dragon's Dogma 2"
    assert player.game_mods[0].enabled is True

    empty_player = PlayerInstanceConfig(GAME_MODS=[])
    assert empty_player.game_mods is None
    assert "GAME_MODS" not in empty_player.model_dump(by_alias=True, exclude_none=True)

    profile = Profile(player_configs=[player, empty_player])
    assert len(profile.get_game_mods_for_instance(0)) == 1
    assert profile.get_game_mods_for_instance(1) == []
    assert profile.get_game_mods_for_instance(9) == []


def test_discover_installed_steam_games_includes_external_and_excludes_tools(monkeypatch, tmp_path):
    """Discover non-tool games across primary and external Steam libraries sorted by display name."""
    host_home = tmp_path / "host"
    steam = _make_steam_tree(host_home)
    ext_root = tmp_path / "mnt/Games/Steam"
    (ext_root / "steamapps/common/Elden Ring").mkdir(parents=True)
    (ext_root / "steamapps/appmanifest_1245620.acf").write_text(
        _sample_manifest("1245620", "ELDEN RING", "Elden Ring"),
        encoding="utf-8",
    )
    (steam / "steamapps/libraryfolders.vdf").write_text(
        '"libraryfolders"\n'
        "{\n"
        f'\t"0"\n\t{{\n\t\t"path"\t\t"{steam}"\n\t}}\n'
        f'\t"1"\n\t{{\n\t\t"path"\t\t"{ext_root}"\n\t}}\n'
        "}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(Utils, "is_flatpak", lambda: False)
    monkeypatch.setattr(Path, "home", lambda: host_home)

    games = discover_installed_steam_games(steam, steam)
    names = [g.display_name for g in games]
    assert names == ["Dragon's Dogma 2", "ELDEN RING", "Hollow Knight"]
    assert all("Proton" not in g.install_dir and "SteamLinuxRuntime" not in g.install_dir for g in games)
    assert games[0].library_namespace == "common"
    assert games[1].library_namespace == f"ext_{_safe_folder_key(os.path.normpath(str(ext_root)))}"


def test_import_list_fingerprint_and_remove_mod_files(tmp_path):
    """Import individual files and nested folders safely while blocking traversal and self-copy."""
    home = tmp_path / "home_1"
    mod_dir = ensure_game_mod_dir(home, "common", "Dragons Dogma 2")
    assert mod_dir == home / MODS_DIR_NAME / "common" / _safe_folder_key("Dragons Dogma 2")
    assert not has_game_mod_files(mod_dir)

    src_root = tmp_path / "downloads"
    (src_root / "reframework/data").mkdir(parents=True)
    (src_root / "reframework/data/coop_config.json").write_text('{"relay_port": 9091}\n', encoding="utf-8")
    (src_root / "dinput8.dll").write_bytes(b"DLL")

    imported = import_paths_to_mod_dir(mod_dir, [src_root / "dinput8.dll", src_root / "reframework"])
    assert imported == 2
    assert has_game_mod_files(mod_dir)
    assert list_game_mod_files(mod_dir) == ["dinput8.dll", "reframework/data/coop_config.json"]

    fp = compute_mod_dir_fingerprint(mod_dir)
    assert set(fp.keys()) == {"dinput8.dll", "reframework/data/coop_config.json"}
    assert fp["dinput8.dll"][0] == 3

    with pytest.raises(ValueError):
        import_paths_to_mod_dir(mod_dir, [src_root / "dinput8.dll"], relative_subdir="../escape")
    with pytest.raises(ValueError):
        import_paths_to_mod_dir(mod_dir, [home])

    remove_game_mod_dir(mod_dir)
    assert not mod_dir.exists()


def test_build_shared_steam_mounts_stacks_per_player_mod_overlay_and_prunes_shadows(monkeypatch, tmp_path):
    """Stack host -> player mod --overlay-src -> upper and unshadow stale upper entries on mod edits."""
    host_home = tmp_path / "host"
    steam = _make_steam_tree(host_home)
    home_1 = tmp_path / "twinverse/home_1"
    home_2 = tmp_path / "twinverse/home_2"
    home_1.mkdir(parents=True)
    home_2.mkdir(parents=True)
    monkeypatch.setattr("src.services.steam_library.bwrap_supports_overlay", lambda _p: True)

    mod_dir_1 = ensure_game_mod_dir(home_1, "common", "Dragons Dogma 2")
    (mod_dir_1 / "reframework/data").mkdir(parents=True)
    cfg_1 = mod_dir_1 / "reframework/data/coop_config.json"
    cfg_1.write_text('{"relay_port": 9091, "recv_port": 9092}\n', encoding="utf-8")

    mod_dir_2 = ensure_game_mod_dir(home_2, "common", "Dragons Dogma 2")
    (mod_dir_2 / "reframework/data").mkdir(parents=True)
    cfg_2 = mod_dir_2 / "reframework/data/coop_config.json"
    cfg_2.write_text('{"relay_port": 9093, "recv_port": 9094}\n', encoding="utf-8")

    # Pre-seed a stale upper file for Player 2 that would otherwise shadow the new mod file.
    game_key = _safe_folder_key("Dragons Dogma 2")
    upper_2 = home_2 / OVERLAY_DIR_NAME / "common" / game_key / "upper"
    (upper_2 / "reframework/data").mkdir(parents=True)
    stale_upper_cfg = upper_2 / "reframework/data/coop_config.json"
    stale_upper_cfg.write_text('{"relay_port": 9091}\n', encoding="utf-8")
    unrelated_save = upper_2 / "reframework/data/dd2gether/save_session.json"
    unrelated_save.parent.mkdir(parents=True)
    unrelated_save.write_text('{"profile_name": "Lucy"}\n', encoding="utf-8")

    mod_cfg_enabled = [GameModConfig(INSTALL_DIR="Dragons Dogma 2", ENABLED=True)]
    mod_cfg_disabled = [GameModConfig(INSTALL_DIR="Dragons Dogma 2", ENABLED=False)]

    plan_1 = build_shared_steam_mounts(home_1, host_home, steam, steam, player_game_mods=mod_cfg_enabled)
    plan_2 = build_shared_steam_mounts(home_2, host_home, steam, steam, player_game_mods=mod_cfg_enabled)
    plan_disabled = build_shared_steam_mounts(home_1, host_home, steam, steam, player_game_mods=mod_cfg_disabled)

    host_dd2 = str(steam / "steamapps/common/Dragons Dogma 2")
    idx_1 = plan_1.bwrap_args.index(host_dd2)
    assert plan_1.bwrap_args[idx_1 - 1 : idx_1 + 4] == [
        "--overlay-src",
        host_dd2,
        "--overlay-src",
        str(mod_dir_1),
        "--overlay",
    ]
    assert str(mod_dir_2) in plan_2.bwrap_args
    assert str(mod_dir_1) not in plan_disabled.bwrap_args

    # Stale upper file shadowed by the newly added mod was pruned, while Lucy's save was preserved.
    assert not stale_upper_cfg.exists()
    assert unrelated_save.is_file()

    # If the game writes to the modded file at runtime, it stays while the mod itself is unchanged.
    stale_upper_cfg.parent.mkdir(parents=True, exist_ok=True)
    stale_upper_cfg.write_text('{"relay_port": 9093, "runtime": true}\n', encoding="utf-8")
    build_shared_steam_mounts(home_2, host_home, steam, steam, player_game_mods=mod_cfg_enabled)
    assert stale_upper_cfg.is_file()

    # Once the user edits the mod file, the runtime upper copy is pruned so the edit takes effect.
    cfg_2.write_text('{"relay_port": 9095, "recv_port": 9096}\n', encoding="utf-8")
    future_ns = cfg_2.stat().st_mtime_ns + 5_000_000_000
    os.utime(cfg_2, ns=(future_ns, future_ns))
    build_shared_steam_mounts(home_2, host_home, steam, steam, player_game_mods=mod_cfg_enabled)
    assert not stale_upper_cfg.exists()
    assert cfg_2.is_file()


def test_ro_bind_fallback_binds_existing_mod_files_and_skips_new_ones(monkeypatch, tmp_path):
    """When OverlayFS is unavailable, --ro-bind existing modded files without crashing on new ones."""
    host_home = tmp_path / "host"
    steam = _make_steam_tree(host_home)
    home = tmp_path / "twinverse/home_1"
    home.mkdir(parents=True)
    monkeypatch.setattr("src.services.steam_library.bwrap_supports_overlay", lambda _p: False)

    mod_dir = ensure_game_mod_dir(home, "common", "Dragons Dogma 2")
    (mod_dir / "config.ini").write_text("modded=1\n", encoding="utf-8")
    (mod_dir / "new_only_mod.dll").write_bytes(b"new")

    plan = build_shared_steam_mounts(
        home,
        host_home,
        steam,
        steam,
        player_game_mods=[GameModConfig(INSTALL_DIR="Dragons Dogma 2", ENABLED=True)],
    )
    args = plan.bwrap_args
    assert "--overlay-src" not in args
    assert str(mod_dir / "config.ini") in args
    idx = args.index(str(mod_dir / "config.ini"))
    assert args[idx - 1 : idx + 2] == [
        "--ro-bind",
        str(mod_dir / "config.ini"),
        str(steam / "steamapps/common/Dragons Dogma 2/config.ini"),
    ]
    assert str(mod_dir / "new_only_mod.dll") not in args


def test_command_builder_injects_player_mods_and_preserves_invariants(monkeypatch, tmp_path):
    """CommandBuilder passes the player's game_mods while keeping bwrap/MangoHud/KWin invariants."""
    host_home = tmp_path / "host"
    steam = _make_steam_tree(host_home)
    home_1 = tmp_path / "twinverse/home_1"
    home_1.mkdir(parents=True)
    mod_dir = ensure_game_mod_dir(home_1, "common", "Dragons Dogma 2")
    (mod_dir / "dinput8.dll").write_bytes(b"MOD")

    monkeypatch.setattr(Path, "home", lambda: host_home)
    monkeypatch.setattr(Utils, "is_flatpak", lambda: False)
    monkeypatch.setattr("src.services.cmd_builder.stage_virtual_uinput", lambda *a, **kw: None)
    monkeypatch.setattr("src.services.steam_library.bwrap_supports_overlay", lambda _p: True)

    profile = Profile(
        use_gamescope=True,
        use_steamdeck_tag=True,
        player_configs=[
            PlayerInstanceConfig(
                game_mods=[GameModConfig(INSTALL_DIR="Dragons Dogma 2", ENABLED=True)],
            )
        ],
    )
    cmd = CommandBuilder(profile, {}, Mock(), 0, home_1, None)._build_bwrap_command(0)
    assert cmd[0] == "bwrap"
    assert str(mod_dir) in cmd
    assert cmd[-3:] == ["--setenv", "TWINVERSE_KWIN_INSTANCE", "0"]


def test_player_row_mods_section_lifecycle_and_retranslation(gtk_display, tmp_path):
    """Add, toggle, inspect, retranslate, serialize, and remove per-player game mods in PlayerRow."""
    games = [
        InstalledSteamGame(install_dir="Dragons Dogma 2", display_name="Dragon's Dogma 2", library_namespace="common"),
        InstalledSteamGame(install_dir="Hollow Knight", display_name="Hollow Knight", library_namespace="common"),
    ]
    devices = {"joystick": [], "audio": []}
    row = PlayerRow(0, devices)
    row.set_installed_games(games)

    changed_events: list[int] = []
    row.connect("settings-changed", lambda *_: changed_events.append(1))

    assert row.mods_add_button.get_sensitive() is True
    assert len(row._mod_rows) == 0

    # Add the first selected game (Dragon's Dogma 2).
    row.mods_add_button.emit("clicked")
    assert len(row._mod_rows) == 1
    assert len(changed_events) == 1
    mod_row = row._mod_rows[0]
    assert isinstance(mod_row, GameModRow)
    assert mod_row.get_config().install_dir == "Dragons Dogma 2"
    assert mod_row.get_config().enabled is True

    # Import a file into its mod folder and refresh.
    src_file = tmp_path / "coop_config.json"
    src_file.write_text('{"relay_port": 9091}\n', encoding="utf-8")
    row._import_mod_sources(mod_row, [src_file])
    assert mod_row.get_file_count() == 1
    assert "coop_config.json" in mod_row.files_label.get_text()

    # Toggle disabled and check serialized PlayerInstanceConfig.
    mod_row.enable_switch.set_active(False)
    cfg = row.get_config()
    assert cfg.game_mods is not None
    assert len(cfg.game_mods) == 1
    assert cfg.game_mods[0].install_dir == "Dragons Dogma 2"
    assert cfg.game_mods[0].enabled is False

    # Reload into a fresh PlayerRow and verify state + live PT-BR retranslation.
    reloaded = PlayerRow(0, devices)
    reloaded.set_installed_games(games)
    reloaded.load_config(cfg)
    assert len(reloaded._mod_rows) == 1
    assert reloaded.mods_expander.get_expanded() is True
    assert reloaded._mod_rows[0].get_file_count() == 1

    set_language(LANGUAGE_PT_BR)
    reloaded.retranslate()
    assert reloaded.mods_add_button.get_label() == t("player.mods_add_game")
    assert reloaded._mod_rows[0]._open_folder_content.get_label() == t("mods.open_folder")
    set_language(LANGUAGE_EN)

    # Remove the mod row (headless, no root window -> removes directory directly).
    reloaded._on_mod_remove_requested(reloaded._mod_rows[0])
    assert len(reloaded._mod_rows) == 0
    assert reloaded.get_config().game_mods is None
    assert not get_game_mod_dir(Config.get_steam_home_path(0), "common", "Dragons Dogma 2").exists()


def test_player_mod_launcher_lifecycle_and_retranslation(gtk_display, monkeypatch):
    """Save executable references and forward Run only for a running player, even with its overlay off."""
    instance_num = 1
    game = GameModConfig(INSTALL_DIR="Hollow Knight", ENABLED=False)
    launcher = ModLauncherConfig(path="tools/coop-helper.sh", location="home")
    home = Config.get_steam_home_path(instance_num)
    mod_dir = ensure_game_mod_dir(home, game.library_namespace, game.install_dir)
    source = home / launcher.path
    source.parent.mkdir()
    source.touch()

    dialog = Mock()
    dialog.open_finish.return_value = Gio.File.new_for_path(str(source))
    make_dialog = Mock(return_value=dialog)
    monkeypatch.setattr(Gtk, "FileDialog", make_dialog)
    register = Mock(return_value=launcher)
    monkeypatch.setattr("src.gui.widgets.player_row.register_mod_launcher", register)

    page = LayoutSettingsPage()
    profile = Profile(player_configs=[PlayerInstanceConfig(), PlayerInstanceConfig(GAME_MODS=[game])])
    page.load_data(profile, {"joystick": [], "audio": []}, {})
    player = page.get_player_row(instance_num)
    mod_row = player._mod_rows[0]
    saves, runs = [], []
    page.connect("settings-changed", lambda page: saves.append(page.get_data()["player_configs"][instance_num]))
    page.connect("mod-launcher-run-requested", lambda _page, *request: runs.append(request))

    mod_row.launcher_add_button.emit("clicked")
    make_dialog.assert_called_once_with(title=t("mods.launcher_select_title", game=game.display_name), modal=True)
    assert dialog.set_initial_folder.call_args.args[0].get_path() == str(mod_dir)
    callback, callback_row = dialog.open.call_args.args[2:]
    callback(dialog, None, callback_row)
    register.assert_called_once_with(instance_num, game, source)
    assert len(saves) == 1
    saved_game = saves[0].game_mods[0]
    assert saved_game.launchers == [launcher]
    assert not saved_game.enabled
    assert game.launchers == []

    launcher_row = mod_row._launcher_rows[0]
    assert launcher_row.name_label.get_text() == source.name
    assert not launcher_row.missing_label.get_visible()
    assert not launcher_row.run_button.get_sensitive()
    assert launcher_row.run_button.get_tooltip_text() == t("mods.launcher_stopped")
    for state in (INSTANCE_STARTING, INSTANCE_RUNNING, INSTANCE_STOPPING, INSTANCE_IDLE):
        player.set_instance_state(state)
        assert launcher_row.run_button.get_sensitive() == (state == INSTANCE_RUNNING)
        launcher_row.run_button.emit("clicked")
        if state != INSTANCE_RUNNING:
            mod_row.emit("launcher-run-requested", saved_game, launcher)
    assert runs == [(instance_num, saved_game, launcher)]

    player.set_instance_state(INSTANCE_RUNNING)
    player.load_config(saves[0])
    mod_row = player._mod_rows[0]
    launcher_row = mod_row._launcher_rows[0]
    assert launcher_row.run_button.get_sensitive()
    translated_add = f"{mod_row.launcher_add_button.get_label()} [PT]"
    monkeypatch.setitem(TRANSLATIONS[LANGUAGE_PT_BR], "mods.launcher_add", translated_add)
    set_language(LANGUAGE_PT_BR)
    assert mod_row.launcher_add_button.get_label() == translated_add
    assert launcher_row.run_button.get_tooltip_text() == t("mods.launcher_run", launcher=source.name)
    assert launcher_row.remove_button.get_tooltip_text() == t("mods.launcher_remove", launcher=source.name)

    launcher_row.remove_button.emit("clicked")
    assert len(saves) == 2
    assert saves[-1].game_mods[0].launchers == []
    assert saved_game.launchers == [launcher]
    assert mod_row._launcher_rows == []
    assert source.is_file() and mod_dir.is_dir()


def test_layout_settings_page_propagates_installed_games_to_players(gtk_display):
    """LayoutSettingsPage propagates discovered Steam games to existing and newly added players."""
    page = LayoutSettingsPage()
    games = [InstalledSteamGame(install_dir="Dragons Dogma 2", display_name="Dragon's Dogma 2")]
    page.set_installed_games(games)
    profile = Profile(num_players=2)
    devices = {"joystick": [], "audio": [], "displays": [{"id": 0, "name": "HDMI-1", "width": 1920, "height": 1080}]}
    page.load_data(profile, devices, {0: True, 1: True})

    assert len(page.player_rows) == 2
    for row in page.player_rows:
        assert len(row._installed_games) == 1
        assert row._installed_games[0].install_dir == "Dragons Dogma 2"


def test_missing_mod_launcher_shows_warning_disables_run_and_recovers(gtk_display):
    """Missing extra executables show a red warning below them and cannot be launched."""
    instance_num = 0
    launcher = ModLauncherConfig(path="tools/start_dd2gether_lan.sh", location="home")
    game = GameModConfig(INSTALL_DIR="Dragons Dogma 2", NAME="Dragon's Dogma 2", LAUNCHERS=[launcher])
    home = Config.get_steam_home_path(instance_num)
    executable = home / launcher.path
    assert not executable.exists()

    page = LayoutSettingsPage()
    profile = Profile(num_players=1, player_configs=[PlayerInstanceConfig(GAME_MODS=[game])])
    page.load_data(profile, {"joystick": [], "audio": []}, {0: True})
    player = page.get_player_row(instance_num)
    mod_row = player._mod_rows[0]
    launcher_row = mod_row._launcher_rows[0]

    runs: list[tuple] = []
    toasts: list[tuple[str, str]] = []
    page.connect("mod-launcher-run-requested", lambda _page, *req: runs.append(req))
    page.connect("toast-requested", lambda _page, msg, level: toasts.append((msg, level)))

    # Missing executable shows the red label below it and disables Run even while running.
    assert launcher_row.is_missing is True
    assert launcher_row.missing_label.get_visible() is True
    assert launcher_row.missing_label.get_text() == t("mods.launcher_missing")
    assert launcher_row.missing_label.has_css_class("inspector-mod-launcher-missing")
    assert launcher_row.run_button.get_sensitive() is False
    assert launcher_row.run_button.get_tooltip_text() == t("mods.launcher_missing_tooltip")

    player.set_instance_state(INSTANCE_RUNNING)
    assert launcher_row.run_button.get_sensitive() is False
    launcher_row.run_button.emit("clicked")
    assert runs == []

    # Retranslation updates the red warning label and tooltip.
    set_language(LANGUAGE_PT_BR)
    assert launcher_row.missing_label.get_text() == t("mods.launcher_missing")
    assert launcher_row.run_button.get_tooltip_text() == t("mods.launcher_missing_tooltip")
    set_language(LANGUAGE_EN)

    # Restoring the file and refreshing hides the warning and re-enables Run.
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.touch()
    page.refresh_mod_launchers()
    assert launcher_row.is_missing is False
    assert launcher_row.missing_label.get_visible() is False
    assert launcher_row.run_button.get_sensitive() is True

    # Deleting the file externally before the UI refreshes still blocks launch and notifies once.
    executable.unlink()
    launcher_row.run_button.emit("clicked")
    assert runs == []
    assert launcher_row.is_missing is True
    assert launcher_row.missing_label.get_visible() is True
    assert launcher_row.run_button.get_sensitive() is False
    assert len(toasts) == 1
    assert toasts[0][1] == "error"
    assert t("mods.launcher_missing") in toasts[0][0]
