"""Steam Remote Play in the native Studio, without starting Steam."""

# flake8: noqa: E402

from unittest.mock import Mock

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk

from src.core.i18n import LANGUAGE_PT_BR, set_language, t
from src.gui.pages.layout_settings_page import LayoutSettingsPage
from src.models import PlayerInstanceConfig, Profile

DISPLAYS = [
    {"id": 0, "name": "DP-1", "width": 1920, "height": 1080},
    {"id": 1, "name": "HDMI-1", "width": 1920, "height": 1080},
]


def _drain():
    context = GLib.MainContext.default()
    for _ in range(100):
        if not context.pending():
            break
        super(GLib.MainContext, context).iteration(False)


@pytest.fixture
def studio():
    if not Gtk.init_check() or Gdk.Display.get_default() is None:
        pytest.skip("A native GTK display is required")
    Adw.init()
    page = LayoutSettingsPage()
    window = Gtk.Window(default_width=1120, default_height=800, child=page)
    window.present()
    try:
        yield page
    finally:
        window.destroy()
        _drain()


def _drop(preview, start, end):
    _drain()
    cells = [slot.cell for slot in preview._slots]
    source = next(item for item in cells[start].observe_controllers() if isinstance(item, Gtk.DragSource))
    target = next(item for item in cells[end].observe_controllers() if isinstance(item, Gtk.DropTarget))
    assert source.emit("prepare", 1.0, 1.0) is not None
    assert target.emit("drop", preview._drag_payload, 1.0, 1.0)
    assert [slot.cell for slot in preview._slots] == cells
    assert source.get_widget() is cells[start]
    return source


def test_layout_remote_play_menu_preserves_audio_and_retranslates_without_an_edit(studio):
    """Keep the toggle in the stage and the playback guidance in Audio."""
    changes = Mock()
    studio.connect("settings-changed", changes)
    config = PlayerInstanceConfig(REMOTE_PLAY=True, AUDIO_DEVICE_ID="speakers", AUDIO_DEVICE_NAME="Speakers")
    studio.load_data(
        Profile(player_configs=[config]),
        {"displays": DISPLAYS, "audio": [{"id": "speakers", "name": "Speakers"}]},
        {},
    )
    row = studio.get_player_row(0)
    assert studio.remote_play_menu.get_parent() is studio.stage_header
    assert not hasattr(row, "remote_play_switch")
    assert studio.remote_play_checks[0].get_active()
    assert not studio.remote_play_checks[1].get_active()
    assert row.get_config().model_dump(by_alias=True)["REMOTE_PLAY"] is True
    assert row.get_selected_audio_id() == "speakers"
    assert row._remote_play_audio_help.get_visible()
    set_language(LANGUAGE_PT_BR)
    assert studio._remote_play_help.get_text() == t("stage.remote_play_help")
    assert studio.remote_play_checks[0].get_label() == "01 · Jogador"
    assert row._remote_play_audio_help.get_text() == t("player.remote_play_audio_help")
    assert row.audio_row.get_model().get_string(0) == "Padrão"
    studio.set_gamescope_enabled(False)
    assert not studio.remote_play_menu.get_visible()
    assert not studio.remote_play_menu.get_sensitive()
    assert not row._remote_play_audio_help.get_visible()
    assert row.launch_button.get_visible() and row.launch_button.get_sensitive()
    assert row.get_config().remote_play and row.get_selected_audio_id() == "speakers"
    studio.set_gamescope_enabled(True)
    studio.set_screen_settings_sensitive(False)
    assert not studio.remote_play_menu.get_sensitive()
    studio.set_screen_settings_sensitive(True)
    assert studio.remote_play_menu.get_sensitive()
    changes.assert_not_called()

    row.audio_row.set_selected(0)
    assert row.get_config().remote_play and row.get_selected_audio_id() is None
    studio.remote_play_checks[0].set_active(False)
    assert not studio.get_data()["player_configs"][0].remote_play
    assert not row._remote_play_audio_help.get_visible()
    assert changes.call_count == 2


def test_virtual_displays_share_the_real_monitor_wall(studio):
    """Render virtual cards for participating remotes, without exporting bogus connectors."""
    profile = Profile(
        mode="fullscreen",
        num_players=4,
        selected_players=[0, 2, 3],
        player_configs=[PlayerInstanceConfig(REMOTE_PLAY=True) for _ in range(3)],
    )
    studio.load_data(profile, {"displays": DISPLAYS[:1]}, {})
    preview = studio.layout_preview
    assert preview.instances == [3, 0, 2]
    assert preview.monitor_names == ["DP-1"]
    assert set(preview.virtual_resolution_pickers) == {0, 2}
    assert studio.display_summary.get_text() == "3 displays"
    assert preview.monitor_wall.get_child_at(1, 0) is preview.monitor_cards[1]
    assert preview.monitor_wall.get_child_at(0, 1) is preview.monitor_cards[2]
    for card in preview.monitor_cards:
        assert card.has_css_class("canvas-monitor")
        assert card.get_last_child().has_css_class("canvas-monitor-frame")
    assert list(preview.get_monitor_layouts()) == ["DP-1"]
    assert studio.get_layout_error() is None
    assert studio.get_data()["monitor_layouts"] == {}

    preview._slots[2].button.emit("clicked")
    assert studio._active_player == 2
    assert studio.inspector_split.get_show_sidebar()
    set_language(LANGUAGE_PT_BR)
    assert studio.display_summary.get_text() == "3 monitores"
    assert preview.virtual_resolution_pickers[2].get_tooltip_text() == "Resolução de Monitor virtual 03"
    studio.get_player_row(2).checkbox.set_active(False)
    assert set(preview.virtual_resolution_pickers) == {0}
    studio.set_gamescope_enabled(False)
    assert not preview.virtual_resolution_pickers
    studio.set_gamescope_enabled(True)
    assert set(preview.virtual_resolution_pickers) == {0}

    studio.get_player_row(3).checkbox.set_active(False)
    studio.update_devices_info({"displays": []})
    assert preview.instances == [0]
    assert not preview.monitor_names
    assert len(preview.monitor_cards) == 1
    assert studio.get_layout_error() is None


def test_no_monitor_studio_can_choose_fullscreen(studio):
    """Expose a fullscreen choice when there is no physical template picker."""
    profile = Profile(mode="splitscreen", num_players=1, player_configs=[PlayerInstanceConfig(REMOTE_PLAY=True)])
    studio.load_data(profile, {"displays": []}, {})
    assert studio._headless_mode_field.get_parent() is studio.gamescope_settings_group
    assert studio.get_layout_error() is not None
    studio.screen_mode_row.set_selected(0)
    assert studio.get_layout_error() is None
    assert set(studio.layout_preview.virtual_resolution_pickers) == {0}
    assert studio.get_data()["mode"] == "fullscreen"
    studio.update_devices_info({"displays": DISPLAYS})
    assert studio._headless_mode_field.get_parent() is None
    assert not studio.layout_preview.virtual_resolution_pickers


def test_remote_overflow_extends_party_capacity_in_a_fullscreen_layout(studio):
    """Allow more than four players on one display when virtual fullscreen slots are available."""
    profile = Profile(
        mode="splitscreen",
        num_players=4,
        player_configs=[PlayerInstanceConfig(REMOTE_PLAY=True) for _ in range(4)],
        monitor_layouts={"DP-1": {"template": "fullscreen"}},
    )
    studio.load_data(profile, {"displays": DISPLAYS[:1]}, {})
    assert studio.add_player_button.get_sensitive()
    assert studio.get_layout_error() is None
    assert set(studio.layout_preview.virtual_resolution_pickers) == {1, 2, 3}


def test_automatic_fullscreen_swap_saves_only_real_monitor_slots(studio):
    profile = Profile(mode="fullscreen", num_players=3, player_configs=[PlayerInstanceConfig(REMOTE_PLAY=True)])
    studio.load_data(profile, {"displays": DISPLAYS}, {})
    changes = Mock()
    studio.connect("settings-changed", changes)
    preview = studio.layout_preview
    assert preview.instances == [1, 2, 0]
    assert studio.get_data()["monitor_layouts"] == {}

    source = _drop(preview, 0, 1)
    assert preview.instances == [2, 1, 0]
    assert studio.placement_mode_row.get_selected() == 1
    assert studio.get_data()["layout_order"] == [2, 1, 0]
    assert studio.get_data()["monitor_layouts"] == {
        "DP-1": {"template": "fullscreen", "players": [2]},
        "HDMI-1": {"template": "fullscreen", "players": [1]},
    }
    assert set(preview.virtual_resolution_pickers) == {0}
    changes.assert_called_once()
    source.emit("drag-end", None, False)


def test_replacing_reserved_remote_player_defers_tray_rebuild_until_drag_end(studio):
    profile = Profile(
        mode="fullscreen",
        player_configs=[PlayerInstanceConfig(REMOTE_PLAY=True)],
        monitor_layouts={"DP-1": {"template": "fullscreen", "players": [0]}},
    )
    studio.load_data(profile, {"displays": DISPLAYS[:1]}, {})
    preview = studio.layout_preview
    assert preview.instances == [0, 1]
    assert studio.get_layout_error() == t("stage.layout_error", players="2")
    assert not preview.virtual_resolution_pickers

    source = _drop(preview, 1, 0)
    assert preview.instances == [1, 0]
    assert studio.get_layout_error() is None
    assert not preview.virtual_resolution_pickers
    assert studio.get_data()["monitor_layouts"]["DP-1"]["players"] == [1]
    source.emit("drag-end", None, False)
    _drain()
    assert preview.instances == [1, 0]
    assert set(preview.virtual_resolution_pickers) == {0}


def _resolution_index(picker, label):
    model = picker.get_model()
    return next(pos for pos in range(model.get_n_items()) if model.get_string(pos) == label)


def test_mixed_aspect_picker_resizes_in_place_and_persists_per_player(studio):
    """A single selector updates one display, and survives moving the player to and from a monitor."""
    profile = Profile(
        mode="fullscreen",
        num_players=3,
        instance_width=1800,
        instance_height=1000,
        player_configs=[
            PlayerInstanceConfig(),
            PlayerInstanceConfig(REMOTE_PLAY=True),
            PlayerInstanceConfig(REMOTE_PLAY=True, VIRTUAL_RESOLUTION=(1280, 800)),
        ],
    )
    studio.load_data(profile, {"displays": DISPLAYS[:1]}, {})
    changes = Mock()
    studio.connect("settings-changed", changes)
    preview = studio.layout_preview
    picker = preview.virtual_resolution_pickers[1]
    other = preview.virtual_resolution_pickers[2]
    physical, virtual, other_card = preview.monitor_cards
    frame = virtual.get_last_child()
    assert frame.get_ratio() == pytest.approx(1.8)
    assert picker.get_selected_item().get_string() == "1800 × 1000 · 9:5"
    assert other.get_selected_item().get_string() == "1280 × 800 · 16:10"
    _resolution_index(picker, "1920 × 1080 · 16:9")
    _resolution_index(picker, "1920 × 1200 · 16:10")
    square = _resolution_index(picker, "1024 × 768 · 4:3")
    ultrawide = _resolution_index(picker, "3440 × 1440 · 21:9")
    picker.set_selected(ultrawide)
    assert preview.monitor_cards == [physical, virtual, other_card]
    assert preview.virtual_resolution_pickers[1] is picker
    assert frame.get_ratio() == pytest.approx(3440 / 1440)
    assert "3440 × 1440" in virtual.get_first_child()._metadata_label.get_label()
    assert "3440 × 1440" in preview._slots[1].dimensions.get_label()
    assert "3440 by 1440 pixels" in preview._slots[1].button.get_tooltip_text()
    assert other.get_selected_item().get_string() == "1280 × 800 · 16:10"
    saved = studio.get_data()["player_configs"]
    assert saved[1].virtual_resolution == (3440, 1440)
    assert saved[2].virtual_resolution == (1280, 800)
    changes.assert_called_once()

    studio.set_screen_settings_sensitive(False)
    assert not picker.get_sensitive()
    picker.set_selected(square)
    assert picker.get_selected() == ultrawide
    changes.assert_called_once()
    studio.set_screen_settings_sensitive(True)
    studio.update_devices_info({"displays": DISPLAYS})
    assert set(preview.virtual_resolution_pickers) == {2}
    assert studio.get_data()["player_configs"][1].virtual_resolution == (3440, 1440)
    studio.update_devices_info({"displays": DISPLAYS[:1]})
    assert preview.virtual_resolution_pickers[1].get_selected_item().get_string() == "3440 × 1440 · 21:9"


def test_swap_physical_and_virtual_players_keeps_resolution_with_player(studio):
    """Allow swaps between remotes, but forbid sending a local player to a virtual screen."""
    profile = Profile(
        mode="fullscreen",
        num_players=3,
        player_configs=[
            PlayerInstanceConfig(),
            PlayerInstanceConfig(REMOTE_PLAY=True, VIRTUAL_RESOLUTION=(1024, 768)),
            PlayerInstanceConfig(REMOTE_PLAY=True, VIRTUAL_RESOLUTION=(3440, 1440)),
        ],
    )
    studio.load_data(profile, {"displays": DISPLAYS}, {})
    preview = studio.layout_preview
    assert preview.instances == [0, 1, 2]
    assert not preview.assign_player(0, 2)
    assert not preview.assign_player(2, 0)
    source = _drop(preview, 1, 2)
    assert set(preview.virtual_resolution_pickers) == {2}
    assert preview.instances == [0, 2, 1]
    assert studio.get_data()["monitor_layouts"]["HDMI-1"]["players"] == [2]
    source.emit("drag-end", None, False)
    _drain()
    assert set(preview.virtual_resolution_pickers) == {1}
    assert preview.virtual_resolution_pickers[1].get_selected_item().get_string() == "1024 × 768 · 4:3"
