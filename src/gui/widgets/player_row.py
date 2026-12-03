"""Standalone selected-player inspector."""

# flake8: noqa: E402

import logging
import os
import weakref
from pathlib import Path, PurePosixPath
from typing import Optional, Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from src.core import Config
from src.core.i18n import TRANSLATIONS, ngettext, t
from src.core.utils import format_input_device_name
from src.gui.notifications import ERROR, INFO
from src.gui.widgets.env_variable_row import EnvVariableRow
from src.gui.widgets.game_mod_row import GameModRow
from src.gui.widgets.marquee_label import MarqueeLabel
from src.gui.widgets.spinner import StudioSpinner
from src.models import (
    DEFAULT_PLAYER_NAME,
    GameModConfig,
    ModLauncherConfig,
    PlayerInstanceConfig,
)
from src.services.game_mods import (
    InstalledSteamGame,
    ensure_game_mod_dir,
    get_player_game_mod_dir,
    import_paths_to_mod_dir,
    list_game_mod_files,
    mod_launcher_exists,
    open_directory_in_file_manager,
    register_mod_launcher,
    remove_game_mod_dir,
)

logger = logging.getLogger(__name__)

# Only a confirmed Steam client is running; a pending launch can be cancelled.
INSTANCE_IDLE = "idle"
INSTANCE_STARTING = "starting"
INSTANCE_RUNNING = "running"
INSTANCE_STOPPING = "stopping"

_DEFAULT_PLAYER_NAMES = frozenset({DEFAULT_PLAYER_NAME, *(cat["player.default_name"] for cat in TRANSLATIONS.values())})


class _ControllerOptionRow(Gtk.Box):
    """Dropdown list row with marquee scrolling, selection dot, and plain player-number indicator."""

    def __init__(self, max_width: int = 220):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, hexpand=True)
        self.add_css_class("inspector-controller-option")
        self.label = MarqueeLabel(max_width=max_width)
        self.label.add_css_class("inspector-controller-option-label")
        self.owner_badge = Gtk.Label(xalign=1.0, yalign=0.5, valign=Gtk.Align.CENTER, halign=Gtk.Align.END)
        self.owner_badge.add_css_class("inspector-controller-owner-badge")
        self.owner_badge.set_visible(False)
        self.dot = Gtk.Image.new_from_icon_name("twinverse-dot-symbolic")
        self.dot.set_pixel_size(14)
        self.dot.set_valign(Gtk.Align.CENTER)
        self.dot.set_halign(Gtk.Align.CENTER)
        self.dot.set_accessible_role(Gtk.AccessibleRole.PRESENTATION)
        self.dot.add_css_class("inspector-controller-selected-dot")
        self.dot.set_opacity(0.0)
        self._indicators = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
            valign=Gtk.Align.CENTER,
            halign=Gtk.Align.END,
        )
        self._indicators.append(self.owner_badge)
        self._indicators.append(self.dot)
        self.append(self.label)
        self.append(self._indicators)
        self._selection_handler = 0
        self._bound_item: Optional[GObject.Object] = None
        self._selected = False
        self._disconnected = False
        self._other_players: tuple[int, ...] = ()
        self._blocked = False

    def is_selected_option(self) -> bool:
        """Return whether this row currently shows the selected dot indicator."""
        return self._selected

    def is_disconnected_option(self) -> bool:
        """Return whether this row represents a remembered disconnected device."""
        return self._disconnected

    def other_players(self) -> tuple[int, ...]:
        """Return zero-based indices of other players currently using this device."""
        return self._other_players

    def owner_player(self) -> Optional[int]:
        """Return the first zero-based player index using this device, or None."""
        return self._other_players[0] if self._other_players else None

    def _sync_indicator_visibility(self) -> None:
        has_others = bool(self._other_players)
        self.owner_badge.set_visible(has_others)
        # Keep the dot visible when selected (even alongside shared audio numbers) or when no
        # numbers are shown (preserving alignment); hide it when numbers replace an unselected dot.
        show_dot = (not self._blocked) and (self._selected or not has_others)
        self.dot.set_visible(show_dot)
        self.dot.set_opacity(1.0 if self._selected else 0.0)

    def set_selected(self, selected: bool) -> None:
        """Show or hide the selection dot without shifting option text alignment."""
        self._selected = bool(selected) and not self._blocked
        if self._selected:
            self.add_css_class("is-selected")
        else:
            self.remove_css_class("is-selected")
        self._sync_indicator_visibility()

    def set_disconnected(self, disconnected: bool) -> None:
        """Mark this row as disconnected so its selection dot uses the warning yellow tint."""
        self._disconnected = bool(disconnected)
        if self._disconnected:
            self.add_css_class("is-disconnected")
        else:
            self.remove_css_class("is-disconnected")

    def set_other_players(self, players: Sequence[int], *, blocked: bool = False) -> None:
        """Display other players' numbers on the right, optionally blocking selection."""
        self._other_players = tuple(players)
        self._blocked = bool(blocked) and bool(self._other_players)
        if self._other_players:
            self.owner_badge.set_label(", ".join(f"{player + 1:02d}" for player in self._other_players))
        else:
            self.owner_badge.set_label("")
        if self._blocked:
            self.add_css_class("is-taken")
            self._selected = False
            self.remove_css_class("is-selected")
        else:
            self.remove_css_class("is-taken")
        self._sync_indicator_visibility()

    def set_taken_by(self, player_num: Optional[int]) -> None:
        """Mark a controller row as exclusively owned by another player."""
        self.set_other_players(() if player_num is None else (player_num,), blocked=player_num is not None)

    def sync_selected(self, dropdown: Gtk.DropDown, _pspec=None) -> None:
        """Sync the selection dot against the dropdown's currently selected item."""
        self.set_selected(self._bound_item is not None and dropdown.get_selected_item() == self._bound_item)


class PlayerRow(Gtk.Box):
    """Configure and control one player independently of the player roster."""

    __gsignals__ = {
        "settings-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "status-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "launch-clicked": (GObject.SignalFlags.RUN_FIRST, None, (int,)),
        "refresh-devices-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "mods-refresh-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "mod-launcher-run-requested": (
            GObject.SignalFlags.RUN_FIRST,
            None,
            (int, GObject.TYPE_PYOBJECT, GObject.TYPE_PYOBJECT),
        ),
        "toast-requested": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
    }

    def __init__(self, player_num: int, devices_info: dict, **kwargs):
        """Create an inspector; its unparented checkbox belongs in the roster."""
        super().__init__(**kwargs)
        self.set_orientation(Gtk.Orientation.VERTICAL)
        self.set_size_request(300, -1)
        self.set_hexpand(True)
        self.set_valign(Gtk.Align.START)
        self.add_css_class("inspector-player")

        self._player_num = player_num
        self._custom_name: Optional[str] = None
        self._player_name = t("player.default_name")
        self._editing_name = False
        self._devices_info = {kind: list(devices_info.get(kind, [])) for kind in ("joystick", "audio")}
        self._joystick_options, _ = self._build_joystick_options(self._devices_info["joystick"])
        self._audio_options, _ = self._build_audio_options(self._devices_info["audio"])
        self._other_player_controllers: dict[str, int] = {}
        self._other_player_audio: dict[str, list[int]] = {}
        self._last_valid_joystick_idx = 0
        self._joystick_item_to_option: dict[GObject.Object, dict] = {}
        self._bound_controller_items: dict[_ControllerOptionRow, Gtk.ListItem] = {}
        self._audio_item_to_option: dict[GObject.Object, dict] = {}
        self._bound_audio_items: dict[_ControllerOptionRow, Gtk.ListItem] = {}
        self._parent_page = None
        self._is_loading = False
        self._is_verified = False
        self._is_running = False
        self._gamescope_enabled = True
        self._remote_play_enabled = False
        self.virtual_resolution: tuple[int, int] | None = None
        self._network_isolation_enabled = False
        self._state = INSTANCE_IDLE
        self._status_detail = ""
        self._update_progress: Optional[tuple[str, Optional[int]]] = None
        self._installed_games: list[InstalledSteamGame] = []
        self._available_mod_games: list[InstalledSteamGame] = []
        self._mod_rows: list[GameModRow] = []
        self._env_rows: list[EnvVariableRow] = []
        self._build_ui()
        self._update_button_state()
        self._update_status_icon()

    def _build_ui(self):
        self.checkbox = Gtk.CheckButton(active=True)
        self.checkbox.add_css_class("player-checkbox")
        self._sync_checkbox_accessibility()
        self.checkbox.connect("toggled", self._on_checkbox_toggled)

        self._content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
        self._content.add_css_class("inspector-content")
        self._content.set_margin_start(16)
        self._content.set_margin_end(16)
        self._content.set_margin_top(20)
        self._content.set_margin_bottom(20)
        self.append(self._content)

        self._create_header()
        self._content.append(Gtk.Separator())
        self._create_device_rows()
        self._content.append(Gtk.Separator())
        self._create_mods_section()
        self._content.append(Gtk.Separator())
        self._create_env_section()

    def _create_header(self):
        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        header.add_css_class("inspector-header")
        identity = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        avatar = Gtk.Label(label=f"{self._player_num + 1:02d}", valign=Gtk.Align.START)
        avatar.set_size_request(44, 44)
        avatar.add_css_class("inspector-avatar")
        avatar.add_css_class("party-avatar")
        avatar.add_css_class(f"player-color-{self._player_num % 8}")
        identity.append(avatar)

        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        self._name_stack = Gtk.Stack(vhomogeneous=False, hhomogeneous=False, hexpand=True)
        self._name_display_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, hexpand=True)
        self.title_label = Gtk.Label(
            label=self._player_name,
            xalign=0,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self.title_label.add_css_class("inspector-title")
        self._name_display_box.append(self.title_label)

        self.edit_name_button = Gtk.Button(icon_name="twinverse-edit-symbolic", valign=Gtk.Align.CENTER)
        self.edit_name_button.add_css_class("flat")
        self.edit_name_button.add_css_class("inspector-edit-name-button")
        self.edit_name_button.set_tooltip_text(t("player.edit_name_tooltip"))
        self.edit_name_button.update_property([Gtk.AccessibleProperty.LABEL], [t("player.edit_name_tooltip")])
        self.edit_name_button.connect("clicked", lambda *_: self.start_name_edit())
        self._name_display_box.append(self.edit_name_button)

        self.name_entry = Gtk.Entry(placeholder_text=t("player.default_name"), max_length=32, hexpand=True)
        self.name_entry.set_width_chars(1)
        self.name_entry.add_css_class("inspector-entry")
        self.name_entry.add_css_class("inspector-name-entry")
        self.name_entry.connect("activate", lambda *_: self.commit_name_edit())
        key_controller = Gtk.EventControllerKey()
        key_controller.connect("key-pressed", self._on_name_entry_key_pressed)
        self.name_entry.add_controller(key_controller)
        focus_controller = Gtk.EventControllerFocus()
        focus_controller.connect("leave", lambda *_: self.commit_name_edit())
        self.name_entry.add_controller(focus_controller)

        self._name_stack.add_named(self._name_display_box, "display")
        self._name_stack.add_named(self.name_entry, "edit")
        self._name_stack.set_visible_child_name("display")
        titles.append(self._name_stack)

        self._status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._status_box.add_css_class("inspector-status-line")
        self.status_icon = Gtk.Image()
        self.status_icon.add_css_class("inspector-status-icon")
        self.status_spinner = StudioSpinner(size=14)
        self.status_spinner.add_css_class("inspector-status-icon")
        self.status_label = Gtk.Label(xalign=0, wrap=True)
        self.status_label.add_css_class("inspector-status")
        self._status_box.append(self.status_icon)
        self._status_box.append(self.status_spinner)
        self._status_box.append(self.status_label)
        titles.append(self._status_box)
        identity.append(titles)
        header.append(identity)

        self.status_detail_label = Gtk.Label(
            label="",
            xalign=0,
            wrap=False,
            single_line_mode=True,
            ellipsize=Pango.EllipsizeMode.END,
            hexpand=True,
            visible=False,
        )
        self.status_detail_label.add_css_class("inspector-detail")
        self.status_detail_label.add_css_class("inspector-console-log")
        header.append(self.status_detail_label)

        self.launch_button = Gtk.Button(label=t("player.action.install"))
        self.launch_button.set_size_request(-1, 40)
        self.launch_button.add_css_class("inspector-action")
        self.launch_button.connect("clicked", self._on_launch_clicked)
        header.append(self.launch_button)
        self._content.append(header)

    def _sync_checkbox_accessibility(self):
        label = f"{self._player_name} {self._player_num + 1:02d}"
        self.checkbox.set_tooltip_text(t("player.include_tooltip", label=label))
        self.checkbox.update_property([Gtk.AccessibleProperty.LABEL], [t("player.include_a11y", label=label)])

    def get_player_name(self) -> str:
        """Return the display name for this player (defaults to localized 'Player')."""
        return self._player_name

    def set_player_name(self, name: Optional[str]):
        """Update the player's display name without reporting a configuration edit."""
        cleaned = (name or "").strip()
        if not cleaned or cleaned in _DEFAULT_PLAYER_NAMES:
            self._custom_name = None
            normalized = t("player.default_name")
        else:
            self._custom_name = cleaned
            normalized = cleaned
        self._editing_name = False
        self._player_name = normalized
        self.title_label.set_label(normalized)
        self.title_label.set_tooltip_text(self._custom_name)
        self._name_stack.set_visible_child_name("display")
        self._sync_checkbox_accessibility()

    def start_name_edit(self):
        """Switch the player title into inline edit mode."""
        self._editing_name = True
        self.name_entry.set_text(self._player_name)
        self._name_stack.set_visible_child_name("edit")
        self.name_entry.grab_focus()
        self.name_entry.select_region(0, -1)

    def commit_name_edit(self):
        """Save the edited player name and return to display mode."""
        if not self._editing_name:
            return
        self._editing_name = False
        cleaned = self.name_entry.get_text().strip()
        if not cleaned or cleaned in _DEFAULT_PLAYER_NAMES:
            new_custom = None
            normalized = t("player.default_name")
        else:
            new_custom = cleaned
            normalized = cleaned
        changed = new_custom != self._custom_name or normalized != self._player_name
        self._custom_name = new_custom
        self._player_name = normalized
        self.title_label.set_label(normalized)
        self.title_label.set_tooltip_text(self._custom_name)
        self._name_stack.set_visible_child_name("display")
        self._sync_checkbox_accessibility()
        if changed:
            self._on_setting_changed()

    def cancel_name_edit(self):
        """Discard in-progress name edits and return to display mode."""
        if not self._editing_name:
            return
        self._editing_name = False
        self._name_stack.set_visible_child_name("display")

    def _on_name_entry_key_pressed(self, _controller, keyval, _keycode, _state):
        if keyval == Gdk.KEY_Escape:
            self.cancel_name_edit()
            return True
        return False

    def _create_device_rows(self):
        self.refresh_controllers_button = Gtk.Button(icon_name="twinverse-refresh-symbolic", valign=Gtk.Align.CENTER)
        self.refresh_controllers_button.add_css_class("flat")
        self.refresh_controllers_button.add_css_class("inspector-refresh-button")
        self.refresh_controllers_button.set_tooltip_text(t("player.refresh_controllers"))
        self.refresh_controllers_button.update_property(
            [Gtk.AccessibleProperty.LABEL], [t("player.refresh_controllers")]
        )
        self.refresh_controllers_button.connect("clicked", self._on_refresh_joysticks_clicked)

        controls, self._controls_heading_label = self._create_section(
            t("player.controls_section"), "twinverse-gamepad-symbolic", action=self.refresh_controllers_button
        )
        self.joystick_row = self._create_dropdown(
            self._joystick_dropdown_labels(), on_selected=self._on_joystick_selected
        )
        self._sync_joystick_item_map()
        self.joystick_row.set_list_factory(self._create_controller_list_factory(self.joystick_row))
        self.joystick_row.set_tooltip_text(t("player.controller_tooltip"))
        self.joystick_row.update_property([Gtk.AccessibleProperty.LABEL], [t("player.controller_label")])
        controls.append(self.joystick_row)

        self._content.append(Gtk.Separator())
        self.grab_input_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.grab_input_switch.add_css_class("inspector-switch")
        self.grab_input_switch.connect("notify::active", self._on_grab_input_toggled)
        grab_section, self._grab_heading_label = self._create_section(
            t("player.grab_mouse_label"), "mouse-wireless-symbolic", action=self.grab_input_switch
        )
        self._grab_heading_label.set_use_underline(True)
        self._grab_heading_label.set_mnemonic_widget(self.grab_input_switch)
        self._grab_help = self._help_label(t("player.grab_mouse_help"))
        grab_section.append(self._grab_help)

        self._content.append(Gtk.Separator())
        audio_section, self._audio_heading_label = self._create_section(
            t("player.audio_section"), "twinverse-audio-symbolic"
        )
        self.audio_row = self._create_dropdown(self._audio_dropdown_labels(), on_selected=self._on_audio_selected)
        self._sync_audio_item_map()
        self.audio_row.set_list_factory(self._create_audio_list_factory(self.audio_row))
        audio_field, self._audio_label = self._create_field(t("player.output_device_label"), self.audio_row)
        self._remote_play_audio_help = self._help_label(t("player.remote_play_audio_help"))
        self._remote_play_audio_help.set_visible(False)
        audio_field.append(self._remote_play_audio_help)
        audio_section.append(audio_field)

        self._content.append(Gtk.Separator())
        network_section, self._network_heading_label = self._create_section(
            t("player.network_section"), "twinverse-network-symbolic"
        )
        self.guest_ip_row = Gtk.Entry(placeholder_text=t("player.guest_ip_placeholder"), hexpand=True)
        self.guest_ip_row.set_width_chars(1)
        self.guest_ip_row.set_max_width_chars(24)
        self.guest_ip_row.add_css_class("inspector-entry")
        self.guest_ip_row.set_tooltip_text(t("player.guest_ip_tooltip"))
        self.guest_ip_row.connect("changed", self._on_setting_changed)
        guest_field, self._guest_ip_label = self._create_field(t("player.guest_ip_label"), self.guest_ip_row)
        self._guest_ip_help = self._help_label(t("player.guest_ip_help"))
        guest_field.append(self._guest_ip_help)
        network_section.append(guest_field)
        self.set_network_isolation_enabled(self._network_isolation_enabled)

    def _create_section(self, title: str, icon_name: str, action: Optional[Gtk.Widget] = None):
        section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        section.add_css_class("inspector-section")
        heading, heading_label = self._section_heading(title, icon_name, action=action)
        section.append(heading)
        self._content.append(section)
        return section, heading_label

    @staticmethod
    def _section_heading(title: str, icon_name: str, action: Optional[Gtk.Widget] = None):
        heading = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        heading.add_css_class("inspector-section-heading")
        icon = Gtk.Image.new_from_icon_name(icon_name)
        icon.add_css_class("inspector-section-icon")
        label = Gtk.Label(label=title, xalign=0, hexpand=True)
        label.add_css_class("inspector-section-title")
        heading.append(icon)
        heading.append(label)
        if action is not None:
            heading.append(action)
        return heading, label

    @staticmethod
    def _help_label(text: str):
        label = Gtk.Label(label=text, xalign=0, wrap=True, hexpand=True)
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_max_width_chars(28)
        label.add_css_class("inspector-help")
        return label

    @staticmethod
    def _create_field(title: str, control, mnemonic_widget=None):
        field = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        field.add_css_class("inspector-field")
        label = Gtk.Label(label=title, use_underline=True, xalign=0)
        label.add_css_class("inspector-field-label")
        label.set_mnemonic_widget(mnemonic_widget if mnemonic_widget is not None else control)
        field.append(label)
        field.append(control)
        return field, label

    def _create_dropdown(self, labels: list[str], on_selected=None):
        dropdown = Gtk.DropDown(model=Gtk.StringList.new(labels), hexpand=True, enable_search=True)
        dropdown.add_css_class("inspector-dropdown")
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._setup_dropdown_item)
        factory.connect("bind", self._bind_dropdown_item)
        dropdown.set_factory(factory)
        dropdown.connect("notify::selected", on_selected if on_selected is not None else self._on_setting_changed)
        return dropdown

    def _create_controller_list_factory(self, dropdown: Gtk.DropDown) -> Gtk.SignalListItemFactory:
        # Use weak references so factory closures never form reference cycles with the dropdown or row.
        dropdown_ref = weakref.ref(dropdown)
        owner_ref = weakref.ref(self)
        list_factory = Gtk.SignalListItemFactory()
        list_factory.connect("setup", self._setup_controller_list_item)
        list_factory.connect("bind", self._bind_controller_list_item, dropdown_ref, owner_ref)
        list_factory.connect("unbind", self._unbind_controller_list_item, dropdown_ref, owner_ref)
        return list_factory

    @staticmethod
    def _setup_controller_list_item(_factory, item):
        item.set_child(_ControllerOptionRow())

    @staticmethod
    def _bind_controller_list_item(_factory, item, dropdown_ref, owner_ref):
        dropdown = dropdown_ref()
        owner = owner_ref()
        row = item.get_child()
        if dropdown is None or not isinstance(row, _ControllerOptionRow):
            return
        if row._selection_handler:
            dropdown.disconnect(row._selection_handler)
            row._selection_handler = 0
        list_obj = item.get_item()
        text = list_obj.get_string() if list_obj is not None else ""
        row._bound_item = list_obj
        row.label.set_text(text)
        row.set_tooltip_text(text)
        if owner is not None:
            owner._bound_controller_items[row] = item
            option = owner._joystick_item_to_option.get(list_obj)
            owner._apply_controller_option_state(item, row, option)
        else:
            item.set_activatable(True)
            item.set_selectable(True)
            row.set_disconnected(False)
            row.set_taken_by(None)
            row.sync_selected(dropdown)
        row._selection_handler = dropdown.connect("notify::selected-item", row.sync_selected)

    @staticmethod
    def _unbind_controller_list_item(_factory, item, dropdown_ref, owner_ref):
        dropdown = dropdown_ref()
        owner = owner_ref()
        row = item.get_child()
        if not isinstance(row, _ControllerOptionRow):
            return
        if owner is not None:
            owner._bound_controller_items.pop(row, None)
        if dropdown is not None and row._selection_handler:
            dropdown.disconnect(row._selection_handler)
        row._selection_handler = 0
        row._bound_item = None
        item.set_activatable(True)
        item.set_selectable(True)
        row.set_disconnected(False)
        row.set_taken_by(None)
        row.set_selected(False)
        row.label.stop()

    @staticmethod
    def _canonical_controller_id(device_id: Optional[str]) -> Optional[str]:
        cleaned = (device_id or "").strip()
        if not cleaned:
            return None
        return os.path.realpath(cleaned) if os.path.isabs(cleaned) else cleaned

    def _controller_owner_for_id(self, device_id: Optional[str]) -> Optional[int]:
        cleaned = (device_id or "").strip()
        if not cleaned or not self._other_player_controllers:
            return None
        if cleaned in self._other_player_controllers:
            return self._other_player_controllers[cleaned]
        canonical = self._canonical_controller_id(cleaned)
        if canonical is not None and canonical in self._other_player_controllers:
            return self._other_player_controllers[canonical]
        return None

    def _sync_joystick_item_map(self) -> None:
        self._joystick_item_to_option.clear()
        model = self.joystick_row.get_model()
        if not isinstance(model, Gtk.StringList):
            return
        for idx, opt in enumerate(self._joystick_options):
            item_obj = model.get_item(idx + 1)
            if item_obj is not None:
                self._joystick_item_to_option[item_obj] = opt

    def _apply_controller_option_state(
        self, item: Gtk.ListItem, row: _ControllerOptionRow, option: Optional[dict]
    ) -> None:
        is_disconnected = bool(option and option.get("disconnected"))
        owner_num = self._controller_owner_for_id(option.get("id")) if option is not None else None
        taken = owner_num is not None
        item.set_activatable(not taken)
        item.set_selectable(not taken)
        row.set_disconnected(is_disconnected)
        row.set_taken_by(owner_num)
        row.sync_selected(self.joystick_row)

    def _refresh_bound_controller_items(self) -> None:
        for row, item in list(self._bound_controller_items.items()):
            list_obj = item.get_item()
            option = self._joystick_item_to_option.get(list_obj)
            self._apply_controller_option_state(item, row, option)

    def _create_audio_list_factory(self, dropdown: Gtk.DropDown) -> Gtk.SignalListItemFactory:
        dropdown_ref = weakref.ref(dropdown)
        owner_ref = weakref.ref(self)
        list_factory = Gtk.SignalListItemFactory()
        list_factory.connect("setup", self._setup_controller_list_item)
        list_factory.connect("bind", self._bind_audio_list_item, dropdown_ref, owner_ref)
        list_factory.connect("unbind", self._unbind_audio_list_item, dropdown_ref, owner_ref)
        return list_factory

    @staticmethod
    def _bind_audio_list_item(_factory, item, dropdown_ref, owner_ref):
        dropdown = dropdown_ref()
        owner = owner_ref()
        row = item.get_child()
        if dropdown is None or not isinstance(row, _ControllerOptionRow):
            return
        if row._selection_handler:
            dropdown.disconnect(row._selection_handler)
            row._selection_handler = 0
        list_obj = item.get_item()
        text = list_obj.get_string() if list_obj is not None else ""
        row._bound_item = list_obj
        row.label.set_text(text)
        row.set_tooltip_text(text)
        item.set_activatable(True)
        item.set_selectable(True)
        if owner is not None:
            owner._bound_audio_items[row] = item
            option = owner._audio_item_to_option.get(list_obj)
            owner._apply_audio_option_state(row, option)
        else:
            row.set_disconnected(False)
            row.set_other_players((), blocked=False)
            row.sync_selected(dropdown)
        row._selection_handler = dropdown.connect("notify::selected-item", row.sync_selected)

    @staticmethod
    def _unbind_audio_list_item(_factory, item, dropdown_ref, owner_ref):
        dropdown = dropdown_ref()
        owner = owner_ref()
        row = item.get_child()
        if not isinstance(row, _ControllerOptionRow):
            return
        if owner is not None:
            owner._bound_audio_items.pop(row, None)
        if dropdown is not None and row._selection_handler:
            dropdown.disconnect(row._selection_handler)
        row._selection_handler = 0
        row._bound_item = None
        row.set_disconnected(False)
        row.set_other_players((), blocked=False)
        row.set_selected(False)
        row.label.stop()

    def _sync_audio_item_map(self) -> None:
        self._audio_item_to_option.clear()
        model = self.audio_row.get_model()
        if not isinstance(model, Gtk.StringList):
            return
        for idx, opt in enumerate(self._audio_options):
            item_obj = model.get_item(idx + 1)
            if item_obj is not None:
                self._audio_item_to_option[item_obj] = opt

    def _apply_audio_option_state(self, row: _ControllerOptionRow, option: Optional[dict]) -> None:
        is_disconnected = bool(option and option.get("disconnected"))
        others = self._other_player_audio.get(option["id"], []) if option is not None else []
        row.set_disconnected(is_disconnected)
        row.set_other_players(others, blocked=False)
        row.sync_selected(self.audio_row)

    def _refresh_bound_audio_items(self) -> None:
        for row, item in list(self._bound_audio_items.items()):
            list_obj = item.get_item()
            option = self._audio_item_to_option.get(list_obj)
            self._apply_audio_option_state(row, option)

    @staticmethod
    def _setup_dropdown_item(_factory, item):
        # Long option labels must not force the entire inspector wider.
        label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=20)
        item.set_child(label)

    @staticmethod
    def _bind_dropdown_item(_factory, item):
        text = item.get_item().get_string()
        item.get_child().set_text(text)
        item.get_child().set_tooltip_text(text)

    @staticmethod
    def _format_joystick_label(option: dict) -> str:
        name = (option.get("name") or "").strip() or format_input_device_name(option.get("id") or "")
        if option.get("disconnected"):
            return t("player.controller_disconnected_label", name=name)
        return name

    def _joystick_dropdown_labels(self) -> list[str]:
        return [t("player.controller_none")] + [self._format_joystick_label(opt) for opt in self._joystick_options]

    @staticmethod
    def _find_connected_device_index(device_list: list[dict], device_id: str) -> Optional[int]:
        canonical_id = os.path.realpath(device_id) if os.path.isabs(device_id) else None
        for index, device in enumerate(device_list):
            if device["id"] == device_id or (
                canonical_id is not None and os.path.realpath(device["id"]) == canonical_id
            ):
                return index
        return None

    @classmethod
    def _build_joystick_options(
        cls,
        connected_devices: list[dict],
        remembered_id: Optional[str] = None,
        remembered_name: Optional[str] = None,
    ) -> tuple[list[dict], int]:
        options = [
            {
                "id": device["id"],
                "name": (device.get("name") or "").strip() or format_input_device_name(device["id"]),
                "disconnected": False,
            }
            for device in connected_devices
        ]
        cleaned_id = (remembered_id or "").strip()
        if not cleaned_id:
            return options, 0

        connected_idx = cls._find_connected_device_index(connected_devices, cleaned_id)
        if connected_idx is not None:
            return options, connected_idx + 1

        display_name = (remembered_name or "").strip() or format_input_device_name(cleaned_id) or cleaned_id
        options.append({"id": cleaned_id, "name": display_name, "disconnected": True})
        return options, len(options)

    def _rebuild_joystick_model(self, device_id: Optional[str], device_name: Optional[str] = None) -> None:
        self._joystick_options, selected_idx = self._build_joystick_options(
            self._devices_info["joystick"], device_id, device_name
        )
        self._last_valid_joystick_idx = selected_idx
        self.joystick_row.set_model(Gtk.StringList.new(self._joystick_dropdown_labels()))
        self._sync_joystick_item_map()
        self.joystick_row.set_selected(selected_idx)
        self._sync_joystick_disconnected_style()
        self._refresh_bound_controller_items()

    def _selected_joystick_option(self) -> Optional[dict]:
        selected_idx = self.joystick_row.get_selected()
        if 0 < selected_idx <= len(self._joystick_options):
            return self._joystick_options[selected_idx - 1]
        return None

    def _prune_unselected_disconnected_joystick(self) -> None:
        if not self._joystick_options or not self._joystick_options[-1].get("disconnected"):
            return
        if self.joystick_row.get_selected() == len(self._joystick_options):
            return
        self._joystick_options.pop()
        model = self.joystick_row.get_model()
        if isinstance(model, Gtk.StringList) and model.get_n_items() == len(self._joystick_options) + 2:
            was_loading = self._is_loading
            self._is_loading = True
            try:
                model.remove(model.get_n_items() - 1)
            finally:
                self._is_loading = was_loading
            self._sync_joystick_item_map()

    def _sync_joystick_disconnected_style(self) -> None:
        opt = self._selected_joystick_option()
        if opt is not None and opt.get("disconnected"):
            self.joystick_row.add_css_class("controller-disconnected")
        else:
            self.joystick_row.remove_css_class("controller-disconnected")

    def _on_joystick_selected(self, *_args):
        if self._is_loading:
            return
        opt = self._selected_joystick_option()
        if opt is not None and self._controller_owner_for_id(opt.get("id")) is not None:
            fallback = self._last_valid_joystick_idx
            model = self.joystick_row.get_model()
            if not isinstance(model, Gtk.StringList) or not (0 <= fallback < model.get_n_items()):
                fallback = 0
            fallback_opt = self._joystick_options[fallback - 1] if 0 < fallback <= len(self._joystick_options) else None
            if fallback_opt is not None and self._controller_owner_for_id(fallback_opt.get("id")) is not None:
                fallback = 0
            was_loading = self._is_loading
            self._is_loading = True
            try:
                self.joystick_row.set_selected(fallback)
            finally:
                self._is_loading = was_loading
            return
        selected_idx = self.joystick_row.get_selected()
        if selected_idx == self._last_valid_joystick_idx:
            return
        self._last_valid_joystick_idx = selected_idx
        self._prune_unselected_disconnected_joystick()
        self._sync_joystick_disconnected_style()
        if self._parent_page is not None and hasattr(self._parent_page, "_sync_controller_exclusivity"):
            self._parent_page._sync_controller_exclusivity()
        self._on_setting_changed()

    @staticmethod
    def _format_audio_label(option: dict) -> str:
        name = (option.get("name") or "").strip() or (option.get("id") or "")
        if option.get("disconnected"):
            return t("player.controller_disconnected_label", name=name)
        return name

    def _audio_dropdown_labels(self) -> list[str]:
        return [t("player.audio_default")] + [self._format_audio_label(opt) for opt in self._audio_options]

    @classmethod
    def _build_audio_options(
        cls,
        connected_devices: list[dict],
        remembered_id: Optional[str] = None,
        remembered_name: Optional[str] = None,
    ) -> tuple[list[dict], int]:
        options = [
            {
                "id": device["id"],
                "name": (device.get("name") or "").strip() or device["id"],
                "disconnected": False,
            }
            for device in connected_devices
        ]
        cleaned_id = (remembered_id or "").strip()
        if not cleaned_id:
            return options, 0

        connected_idx = cls._find_connected_device_index(connected_devices, cleaned_id)
        if connected_idx is not None:
            return options, connected_idx + 1

        display_name = (remembered_name or "").strip() or cleaned_id
        options.append({"id": cleaned_id, "name": display_name, "disconnected": True})
        return options, len(options)

    def _rebuild_audio_model(self, device_id: Optional[str], device_name: Optional[str] = None) -> None:
        self._audio_options, selected_idx = self._build_audio_options(
            self._devices_info["audio"], device_id, device_name
        )
        self.audio_row.set_model(Gtk.StringList.new(self._audio_dropdown_labels()))
        self._sync_audio_item_map()
        self.audio_row.set_selected(selected_idx)
        self._sync_audio_disconnected_style()
        self._refresh_bound_audio_items()

    def _selected_audio_option(self) -> Optional[dict]:
        selected_idx = self.audio_row.get_selected()
        if 0 < selected_idx <= len(self._audio_options):
            return self._audio_options[selected_idx - 1]
        return None

    def _prune_unselected_disconnected_audio(self) -> None:
        if not self._audio_options or not self._audio_options[-1].get("disconnected"):
            return
        if self.audio_row.get_selected() == len(self._audio_options):
            return
        self._audio_options.pop()
        model = self.audio_row.get_model()
        if isinstance(model, Gtk.StringList) and model.get_n_items() == len(self._audio_options) + 2:
            was_loading = self._is_loading
            self._is_loading = True
            try:
                model.remove(model.get_n_items() - 1)
            finally:
                self._is_loading = was_loading
            self._sync_audio_item_map()

    def _sync_audio_disconnected_style(self) -> None:
        opt = self._selected_audio_option()
        if opt is not None and opt.get("disconnected"):
            self.audio_row.add_css_class("controller-disconnected")
        else:
            self.audio_row.remove_css_class("controller-disconnected")

    def _on_audio_selected(self, *_args):
        if self._is_loading:
            return
        self._prune_unselected_disconnected_audio()
        self._sync_audio_disconnected_style()
        if self._parent_page is not None and hasattr(self._parent_page, "_sync_audio_assignments"):
            self._parent_page._sync_audio_assignments()
        self._on_setting_changed()

    def _create_mods_section(self):
        self.mods_expander = Gtk.Expander()
        self.mods_expander.add_css_class("inspector-env-expander")
        self.mods_expander.add_css_class("inspector-mods-expander")
        self.mods_expander.connect("notify::expanded", self._on_mods_expander_toggled)

        self.refresh_mods_button = Gtk.Button(icon_name="twinverse-refresh-symbolic", valign=Gtk.Align.CENTER)
        self.refresh_mods_button.add_css_class("flat")
        self.refresh_mods_button.add_css_class("inspector-refresh-button")
        self.refresh_mods_button.set_tooltip_text(t("player.mods_refresh_tooltip"))
        self.refresh_mods_button.update_property([Gtk.AccessibleProperty.LABEL], [t("player.mods_refresh_tooltip")])
        self.refresh_mods_button.connect("clicked", self._on_refresh_mods_clicked)

        mods_heading, self._mods_heading_label = self._section_heading(
            t("player.mods_section"), "twinverse-folder-symbolic", action=self.refresh_mods_button
        )
        self.mods_expander.set_label_widget(mods_heading)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        body.set_margin_top(12)
        self._mods_help = self._help_label(t("player.mods_help"))
        body.append(self._mods_help)

        picker_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.mods_game_dropdown = self._create_dropdown([t("player.mods_no_games")], on_selected=lambda *_args: None)
        self.mods_game_dropdown.update_property(
            [Gtk.AccessibleProperty.LABEL], [t("player.mods_game_label").replace("_", "")]
        )
        picker_row.append(self.mods_game_dropdown)

        self.mods_add_button = Gtk.Button(label=t("player.mods_add_game"), valign=Gtk.Align.CENTER)
        self.mods_add_button.add_css_class("inspector-env-add")
        self.mods_add_button.connect("clicked", self._on_add_mod_game_clicked)
        picker_row.append(self.mods_add_button)
        body.append(picker_row)

        self._mods_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self._mods_box.add_css_class("inspector-mods-list")
        body.append(self._mods_box)

        self.mods_expander.set_child(body)
        self._content.append(self.mods_expander)
        self._rebuild_mods_game_dropdown()

    def _create_env_section(self):
        self.env_expander = Gtk.Expander()
        self.env_expander.add_css_class("inspector-env-expander")
        env_heading, self._env_heading_label = self._section_heading(
            t("player.env_section"), "twinverse-terminal-symbolic"
        )
        self.env_expander.set_label_widget(env_heading)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        body.set_margin_top(12)
        self._env_help = self._help_label(t("player.env_help"))
        body.append(self._env_help)
        self._env_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self._env_box.add_css_class("inspector-env-list")
        body.append(self._env_box)
        self._env_add_button = Gtk.Button(label=t("player.env_add"), halign=Gtk.Align.START)
        self._env_add_button.add_css_class("inspector-env-add")
        self._env_add_button.connect("clicked", self._on_add_env_clicked)
        body.append(self._env_add_button)
        self.env_expander.set_child(body)
        self._content.append(self.env_expander)

    def retranslate(self):
        """Update all inspector text, placeholders, tooltips, and default options in place."""
        was_loading = self._is_loading
        self._is_loading = True
        try:
            if self._custom_name is None:
                self._player_name = t("player.default_name")
                self.title_label.set_label(self._player_name)
                self.title_label.set_tooltip_text(None)
            self.name_entry.set_placeholder_text(t("player.default_name"))
            self.edit_name_button.set_tooltip_text(t("player.edit_name_tooltip"))
            self.edit_name_button.update_property([Gtk.AccessibleProperty.LABEL], [t("player.edit_name_tooltip")])
            self._sync_checkbox_accessibility()

            self.refresh_controllers_button.set_tooltip_text(t("player.refresh_controllers"))
            self.refresh_controllers_button.update_property(
                [Gtk.AccessibleProperty.LABEL], [t("player.refresh_controllers")]
            )
            self._controls_heading_label.set_label(t("player.controls_section"))
            self.joystick_row.set_tooltip_text(t("player.controller_tooltip"))
            self.joystick_row.update_property([Gtk.AccessibleProperty.LABEL], [t("player.controller_label")])
            self._grab_heading_label.set_label(t("player.grab_mouse_label"))
            self._grab_help.set_text(t("player.grab_mouse_help"))

            self._audio_heading_label.set_label(t("player.audio_section"))
            self._audio_label.set_label(t("player.output_device_label"))
            self._remote_play_audio_help.set_text(t("player.remote_play_audio_help"))

            self._network_heading_label.set_label(t("player.network_section"))
            self.guest_ip_row.set_placeholder_text(t("player.guest_ip_placeholder"))
            self.guest_ip_row.set_tooltip_text(t("player.guest_ip_tooltip"))
            self._guest_ip_label.set_label(t("player.guest_ip_label"))
            self.set_network_isolation_enabled(self._network_isolation_enabled)

            self._mods_heading_label.set_label(t("player.mods_section"))
            self.refresh_mods_button.set_tooltip_text(t("player.mods_refresh_tooltip"))
            self.refresh_mods_button.update_property([Gtk.AccessibleProperty.LABEL], [t("player.mods_refresh_tooltip")])
            self._mods_help.set_text(t("player.mods_help"))
            self.mods_add_button.set_label(t("player.mods_add_game"))
            self.mods_game_dropdown.update_property(
                [Gtk.AccessibleProperty.LABEL], [t("player.mods_game_label").replace("_", "")]
            )
            self._rebuild_mods_game_dropdown()
            for mod_row in self._mod_rows:
                mod_row.retranslate()

            self._env_heading_label.set_label(t("player.env_section"))
            self._env_help.set_text(t("player.env_help"))
            self._env_add_button.set_label(t("player.env_add"))
            for env_row in self._env_rows:
                env_row.retranslate()

            joystick_model = self.joystick_row.get_model()
            expected_joystick_labels = self._joystick_dropdown_labels()
            if isinstance(joystick_model, Gtk.StringList) and joystick_model.get_n_items() == len(
                expected_joystick_labels
            ):
                selected_idx = self.joystick_row.get_selected()
                for idx, label in enumerate(expected_joystick_labels):
                    if joystick_model.get_string(idx) != label:
                        joystick_model.splice(idx, 1, [label])
                if self.joystick_row.get_selected() != selected_idx:
                    self.joystick_row.set_selected(selected_idx)
                self._sync_joystick_item_map()
                self._refresh_bound_controller_items()
            else:
                selected_joystick = self._selected_joystick_option()
                self._rebuild_joystick_model(
                    selected_joystick["id"] if selected_joystick is not None else None,
                    selected_joystick.get("name") if selected_joystick is not None else None,
                )

            audio_model = self.audio_row.get_model()
            expected_audio_labels = self._audio_dropdown_labels()
            if isinstance(audio_model, Gtk.StringList) and audio_model.get_n_items() == len(expected_audio_labels):
                selected_idx = self.audio_row.get_selected()
                for idx, label in enumerate(expected_audio_labels):
                    if audio_model.get_string(idx) != label:
                        audio_model.splice(idx, 1, [label])
                if self.audio_row.get_selected() != selected_idx:
                    self.audio_row.set_selected(selected_idx)
                self._sync_audio_item_map()
                self._refresh_bound_audio_items()
            else:
                selected_audio = self._selected_audio_option()
                self._rebuild_audio_model(
                    selected_audio["id"] if selected_audio is not None else None,
                    selected_audio.get("name") if selected_audio is not None else None,
                )

            self._update_button_state()
            self._update_status_icon()
        finally:
            self._is_loading = was_loading

    def set_installed_games(self, games: Sequence[InstalledSteamGame]) -> None:
        """Update the list of installed Steam games available for per-player mods."""
        self._installed_games = list(games)
        self._rebuild_mods_game_dropdown()
        self.refresh_mod_files()

    def _launcher_availability(self, config: GameModConfig) -> list[bool]:
        return [mod_launcher_exists(self._player_num, config, launcher) for launcher in config.launchers]

    def refresh_mod_launchers(self) -> None:
        """Re-check whether configured extra executables exist on disk."""
        for mod_row in self._mod_rows:
            cfg = mod_row.get_config()
            mod_row.refresh_launcher_availability(self._launcher_availability(cfg))

    def _on_mods_expander_toggled(self, expander, _pspec) -> None:
        if expander.get_expanded():
            self.refresh_mod_launchers()

    def refresh_mod_files(self) -> None:
        """Reload staged mod file counts, previews, and launcher availability from disk."""
        for mod_row in self._mod_rows:
            cfg = mod_row.get_config()
            mod_dir = get_player_game_mod_dir(self._player_num, cfg.library_namespace, cfg.install_dir)
            mod_row.refresh_files(list_game_mod_files(mod_dir))
            mod_row.refresh_launcher_availability(self._launcher_availability(cfg))

    def _configured_mod_keys(self) -> set[tuple[str, str]]:
        return {(row.get_config().library_namespace, row.get_config().install_dir) for row in self._mod_rows}

    def _rebuild_mods_game_dropdown(self) -> None:
        configured = self._configured_mod_keys()
        available = [game for game in self._installed_games if game.key not in configured]
        self._available_mod_games = available
        labels = [game.display_name for game in available] if available else [t("player.mods_no_games")]
        self.mods_game_dropdown.set_model(Gtk.StringList.new(labels))
        self.mods_game_dropdown.set_selected(0)
        has_available = bool(available)
        self.mods_game_dropdown.set_sensitive(has_available)
        self.mods_add_button.set_sensitive(has_available)

    def _on_refresh_mods_clicked(self, _button):
        self.refresh_mod_files()
        self.emit("mods-refresh-requested")

    def _on_add_mod_game_clicked(self, _button):
        selected_idx = self.mods_game_dropdown.get_selected()
        if not isinstance(selected_idx, int) or not 0 <= selected_idx < len(self._available_mod_games):
            return
        game = self._available_mod_games[selected_idx]
        config = GameModConfig(
            INSTALL_DIR=game.install_dir,
            NAME=game.display_name,
            LIBRARY_NAMESPACE=game.library_namespace,
            ENABLED=True,
        )
        mod_dir = ensure_game_mod_dir(
            Config.get_steam_home_path(self._player_num),
            config.library_namespace,
            config.install_dir,
        )
        self._add_mod_row(config, list_game_mod_files(mod_dir))
        self._rebuild_mods_game_dropdown()
        self.mods_expander.set_expanded(True)
        self._on_setting_changed()

    def _add_mod_row(self, config: GameModConfig, files: Optional[Sequence[str]] = None) -> GameModRow:
        if files is None:
            mod_dir = get_player_game_mod_dir(self._player_num, config.library_namespace, config.install_dir)
            files = list_game_mod_files(mod_dir)
        mod_row = GameModRow(config, files, launcher_availability=self._launcher_availability(config))
        mod_row.connect("changed", self._on_mod_row_changed)
        mod_row.connect("open-folder-requested", self._on_mod_open_folder_requested)
        mod_row.connect("add-files-requested", self._on_mod_add_files_requested)
        mod_row.connect("add-folder-requested", self._on_mod_add_folder_requested)
        mod_row.connect("remove-requested", self._on_mod_remove_requested)
        mod_row.connect("add-launcher-requested", self._on_mod_add_launcher_requested)
        mod_row.connect("launcher-run-requested", self._on_mod_launcher_run_requested)
        mod_row.set_launchers_runnable(self._state == INSTANCE_RUNNING)
        self._mods_box.append(mod_row)
        self._mod_rows.append(mod_row)
        return mod_row

    def _mod_dir_for_row(self, mod_row: GameModRow) -> Path:
        cfg = mod_row.get_config()
        return get_player_game_mod_dir(self._player_num, cfg.library_namespace, cfg.install_dir)

    def _on_mod_open_folder_requested(self, mod_row: GameModRow):
        cfg = mod_row.get_config()
        mod_dir = self._mod_dir_for_row(mod_row)
        if not open_directory_in_file_manager(mod_dir):
            self.emit("toast-requested", t("mods.open_error", game=cfg.display_name), ERROR)

    def _on_mod_add_files_requested(self, mod_row: GameModRow):
        cfg = mod_row.get_config()
        dialog = Gtk.FileDialog(title=t("mods.file_dialog_title", game=cfg.display_name), modal=True)
        root = self.get_root()
        parent = root if isinstance(root, Gtk.Window) else None
        dialog.open_multiple(parent, None, self._on_mod_files_selected, mod_row)

    def _on_mod_files_selected(self, dialog, result, mod_row: GameModRow):
        cfg = mod_row.get_config()
        try:
            file_list = dialog.open_multiple_finish(result)
        except GLib.Error as err:
            if err.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                return
            logger.warning("Failed to select mod files: %s", err)
            self.emit("toast-requested", t("mods.import_error", game=cfg.display_name, error=str(err)), ERROR)
            return

        if file_list is None:
            return
        sources: list[Path] = []
        for idx in range(file_list.get_n_items()):
            item = file_list.get_item(idx)
            path_str = item.get_path() if item is not None else None
            if path_str:
                sources.append(Path(path_str))
        if sources:
            self._import_mod_sources(mod_row, sources)

    def _on_mod_add_folder_requested(self, mod_row: GameModRow):
        cfg = mod_row.get_config()
        dialog = Gtk.FileDialog(title=t("mods.folder_dialog_title", game=cfg.display_name), modal=True)
        root = self.get_root()
        parent = root if isinstance(root, Gtk.Window) else None
        dialog.select_folder(parent, None, self._on_mod_folder_selected, mod_row)

    def _on_mod_folder_selected(self, dialog, result, mod_row: GameModRow):
        cfg = mod_row.get_config()
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error as err:
            if err.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                return
            logger.warning("Failed to select mod folder: %s", err)
            self.emit("toast-requested", t("mods.import_error", game=cfg.display_name, error=str(err)), ERROR)
            return

        path_str = folder.get_path() if folder is not None else None
        if path_str:
            self._import_mod_sources(mod_row, [Path(path_str)])

    def _has_current_mod_row(self, mod_row: GameModRow) -> bool:
        return mod_row in self._mod_rows and (
            self._parent_page is None or self._parent_page.get_player_row(self._player_num) is self
        )

    def _on_mod_add_launcher_requested(self, mod_row: GameModRow):
        if not self._has_current_mod_row(mod_row):
            return
        game = mod_row.get_config()
        dialog = Gtk.FileDialog(title=t("mods.launcher_select_title", game=game.display_name), modal=True)
        mod_dir = self._mod_dir_for_row(mod_row)
        if mod_dir.is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(str(mod_dir)))
        root = self.get_root()
        parent = root if isinstance(root, Gtk.Window) else None
        dialog.open(parent, None, self._on_mod_launcher_selected, mod_row)

    def _on_mod_launcher_selected(self, dialog, result, mod_row: GameModRow):
        if not self._has_current_mod_row(mod_row):
            return
        try:
            selected = dialog.open_finish(result)
            if selected is None:
                return
            path = selected.get_path()
            if path is None:
                raise ValueError(t("mods.launcher_local_only"))
            launcher = register_mod_launcher(self._player_num, mod_row.get_config(), Path(path))
        except (GLib.Error, OSError, ValueError) as err:
            if isinstance(err, GLib.Error) and (
                err.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED)
                or err.matches(Gtk.DialogError.quark(), Gtk.DialogError.CANCELLED)
            ):
                return
            logger.warning("Failed to add mod launcher: %s", err)
            self.emit("toast-requested", t("mods.launcher_add_error", error=str(err)), ERROR)
            return
        mod_row.add_launcher(launcher)

    def _on_mod_row_changed(self, mod_row: GameModRow) -> None:
        if self._has_current_mod_row(mod_row):
            mod_row.refresh_launcher_availability(self._launcher_availability(mod_row.get_config()))
        self._on_setting_changed()

    def _on_mod_launcher_run_requested(self, mod_row: GameModRow, game: GameModConfig, launcher: ModLauncherConfig):
        if self._state != INSTANCE_RUNNING or not self._has_current_mod_row(mod_row):
            return
        if not mod_launcher_exists(self._player_num, game, launcher):
            mod_row.refresh_launcher_availability(self._launcher_availability(game))
            message = t(
                "mods.launcher_run_error",
                launcher=PurePosixPath(launcher.path).name,
                error=t("mods.launcher_missing"),
            )
            self.emit("toast-requested", message, ERROR)
            return
        self.emit("mod-launcher-run-requested", self._player_num, game, launcher)

    def _import_mod_sources(self, mod_row: GameModRow, sources: Sequence[Path]) -> None:
        cfg = mod_row.get_config()
        mod_dir = self._mod_dir_for_row(mod_row)
        try:
            count = import_paths_to_mod_dir(mod_dir, sources)
        except Exception as exc:
            logger.warning("Failed to import mod sources into '%s': %s", mod_dir, exc)
            self.emit("toast-requested", t("mods.import_error", game=cfg.display_name, error=str(exc)), ERROR)
            return
        mod_row.refresh_files(list_game_mod_files(mod_dir))
        mod_row.refresh_launcher_availability(self._launcher_availability(cfg))
        if count > 0:
            self.emit(
                "toast-requested",
                ngettext("mods.import_success_one", "mods.import_success_many", count, game=cfg.display_name),
                INFO,
            )

    def _on_mod_remove_requested(self, mod_row: GameModRow):
        if mod_row not in self._mod_rows:
            return
        cfg = mod_row.get_config()
        mod_dir = self._mod_dir_for_row(mod_row)
        file_count = len(list_game_mod_files(mod_dir))
        root = self.get_root()
        if file_count > 0 and isinstance(root, Gtk.Window):
            dialog = Adw.AlertDialog(
                heading=t("mods.confirm_remove_heading", game=cfg.display_name),
                body=t("mods.confirm_remove_body", game=cfg.display_name, count=file_count),
            )
            dialog.add_response("cancel", t("common.cancel"))
            dialog.add_response("remove", t("mods.confirm_remove_button"))
            dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")
            dialog.connect("response", self._on_mod_remove_confirmed, mod_row)
            dialog.present(root)
            return
        self._finalize_mod_row_removal(mod_row)

    def _on_mod_remove_confirmed(self, _dialog, response: str, mod_row: GameModRow):
        if response == "remove":
            self._finalize_mod_row_removal(mod_row)

    def _finalize_mod_row_removal(self, mod_row: GameModRow) -> None:
        if mod_row not in self._mod_rows:
            return
        mod_dir = self._mod_dir_for_row(mod_row)
        try:
            remove_game_mod_dir(mod_dir)
        except OSError as exc:
            logger.warning("Could not remove mod directory '%s': %s", mod_dir, exc)
        self._mods_box.remove(mod_row)
        self._mod_rows.remove(mod_row)
        self._rebuild_mods_game_dropdown()
        self._on_setting_changed()

    def _on_add_env_clicked(self, _button):
        self._add_env_row().key_entry.grab_focus()

    def _add_env_row(self, key: str = "", value: str = ""):
        env_row = EnvVariableRow(key, value)
        env_row.connect("remove-requested", self._on_env_row_remove_requested)
        env_row.connect("changed", self._on_setting_changed)
        self._env_box.append(env_row)
        self._env_rows.append(env_row)
        self._on_setting_changed()
        return env_row

    def _on_env_row_remove_requested(self, env_row):
        if env_row in self._env_rows:
            self._env_box.remove(env_row)
            self._env_rows.remove(env_row)
            self._on_setting_changed()

    def _on_setting_changed(self, *_args):
        if not self._is_loading:
            self.emit("settings-changed")

    def _on_refresh_joysticks_clicked(self, _button):
        self.emit("refresh-devices-requested")

    def _on_launch_clicked(self, _button):
        self.emit("launch-clicked", self._player_num)

    def _on_checkbox_toggled(self, *_args):
        self._on_setting_changed()

    def set_selected(self, selected: bool):
        """Set roster participation without reporting a configuration edit."""
        was_loading = self._is_loading
        self._is_loading = True
        try:
            self.checkbox.set_active(selected)
        finally:
            self._is_loading = was_loading

    def is_selected(self) -> bool:
        """Return whether this player participates in the session."""
        return self.checkbox.get_active()

    def has_controller_selected(self) -> bool:
        """Return whether this player currently has a controller assigned (connected or remembered)."""
        return self._selected_joystick_option() is not None

    def is_controller_connected(self) -> bool:
        """Return whether this player's assigned controller is currently connected."""
        opt = self._selected_joystick_option()
        return opt is not None and not opt.get("disconnected", False)

    def get_selected_controller_id(self) -> Optional[str]:
        """Return the physical device ID currently assigned to this player, or None."""
        opt = self._selected_joystick_option()
        return opt["id"] if opt is not None else None

    def clear_selected_controller(self) -> None:
        """Reset controller selection to None without emitting a configuration edit."""
        was_loading = self._is_loading
        self._is_loading = True
        try:
            self._last_valid_joystick_idx = 0
            self.joystick_row.set_selected(0)
            self._prune_unselected_disconnected_joystick()
            self._sync_joystick_item_map()
            self._sync_joystick_disconnected_style()
            self._refresh_bound_controller_items()
        finally:
            self._is_loading = was_loading

    def set_other_player_controllers(self, owners: dict[str, int]) -> None:
        """Mark controllers assigned to other players as non-selectable with their owner badge."""
        normalized: dict[str, int] = {}
        for dev_id, owner_num in owners.items():
            if owner_num == self._player_num:
                continue
            cleaned = (dev_id or "").strip()
            if not cleaned:
                continue
            normalized[cleaned] = owner_num
            canonical = self._canonical_controller_id(cleaned)
            if canonical is not None:
                normalized[canonical] = owner_num
        self._other_player_controllers = normalized
        self._refresh_bound_controller_items()

    def get_selected_audio_id(self) -> Optional[str]:
        """Return the audio device ID currently assigned to this player, or None for Default."""
        opt = self._selected_audio_option()
        return opt["id"] if opt is not None else None

    def set_other_player_audio(self, assignments: dict[str, list[int]]) -> None:
        """Display other players' numbers on shared audio devices without blocking selection."""
        normalized: dict[str, list[int]] = {}
        for dev_id, players in assignments.items():
            cleaned = (dev_id or "").strip()
            others = [player for player in players if player != self._player_num]
            if cleaned and others:
                normalized[cleaned] = others
        self._other_player_audio = normalized
        self._refresh_bound_audio_items()

    def get_selected_controller_name(self) -> Optional[str]:
        """Return the display label of the controller currently assigned to this player."""
        opt = self._selected_joystick_option()
        if opt is None:
            return None
        return self._format_joystick_label(opt) or opt.get("id") or None

    def has_grab_mouse(self) -> bool:
        """Return whether this player currently has mouse capture enabled."""
        return bool(self.grab_input_switch.get_active())

    def _on_grab_input_toggled(self, _switch, _gparam):
        if self._is_loading:
            return
        if self._parent_page is not None:
            self._parent_page._handle_grab_input_exclusivity(self._player_num)
        self._on_setting_changed()

    def is_remote_play_enabled(self) -> bool:
        """Return the saved setting regardless of Gamescope availability."""
        return self._remote_play_enabled

    def set_remote_play_enabled(self, enabled: bool):
        """Apply the Session Layout toggle and update the audio guidance."""
        if self._remote_play_enabled != enabled:
            self._remote_play_enabled = enabled
            self._sync_remote_play_audio_help()
            self._on_setting_changed()

    def _sync_remote_play_audio_help(self):
        self._remote_play_audio_help.set_visible(self._gamescope_enabled and self.is_remote_play_enabled())

    def set_remote_play_availability(self, gamescope_enabled: bool):
        """Show the audio hint only when Gamescope Remote Play can apply."""
        self._gamescope_enabled = gamescope_enabled
        self._sync_remote_play_audio_help()

    def set_parent_page(self, parent_page):
        """Delegate mouse-grab exclusivity to the page that owns all players."""
        self._parent_page = parent_page

    def update_devices(self, devices_info: dict):
        """Replace device models when changed while retaining assignments by ID, even when disconnected."""
        selected_joystick = self._selected_joystick_option()
        current_joystick_id = selected_joystick["id"] if selected_joystick is not None else None
        current_joystick_name = selected_joystick.get("name") if selected_joystick is not None else None
        selected_audio = self._selected_audio_option()
        current_audio_id = selected_audio["id"] if selected_audio is not None else None
        current_audio_name = selected_audio.get("name") if selected_audio is not None else None
        was_loading = self._is_loading
        self._is_loading = True
        try:
            new_joysticks = list(devices_info.get("joystick", []))
            new_audio = list(devices_info.get("audio", []))
            joysticks_changed = new_joysticks != self._devices_info["joystick"]
            audio_model = self.audio_row.get_model()
            audio_model_missing = not isinstance(audio_model, Gtk.StringList) or audio_model.get_n_items() == 0
            audio_changed = new_audio != self._devices_info["audio"] or audio_model_missing
            self._devices_info = {"joystick": new_joysticks, "audio": new_audio}
            if joysticks_changed:
                self._rebuild_joystick_model(current_joystick_id, current_joystick_name)
            if audio_changed:
                self._rebuild_audio_model(current_audio_id, current_audio_name)
        finally:
            self._is_loading = was_loading

    def load_config(self, config: PlayerInstanceConfig):
        """Restore settings silently, retaining remembered devices even when disconnected."""
        was_loading = self._is_loading
        self._is_loading = True
        try:
            self.set_player_name(config.name)
            self.grab_input_switch.set_active(config.grab_input_devices)
            self.set_remote_play_enabled(config.remote_play)
            self.virtual_resolution = config.virtual_resolution
            self._rebuild_joystick_model(config.physical_device_id, config.physical_device_name)
            self._rebuild_audio_model(config.audio_device_id, config.audio_device_name)
            self.guest_ip_row.set_text(config.guest_ip or "")
            for mod_row in self._mod_rows:
                self._mods_box.remove(mod_row)
            self._mod_rows.clear()
            for game_mod in config.game_mods or ():
                self._add_mod_row(game_mod)
            self._rebuild_mods_game_dropdown()
            self.mods_expander.set_expanded(bool(self._mod_rows))
            for env_row in self._env_rows:
                self._env_box.remove(env_row)
            self._env_rows.clear()
            for key, value in (config.env or {}).items():
                self._add_env_row(key, value)
            self.env_expander.set_expanded(bool(self._env_rows))
        finally:
            self._is_loading = was_loading

    def get_config(self) -> PlayerInstanceConfig:
        """Read settings; environment values are deliberately not stripped."""
        selected_joystick = self._selected_joystick_option()
        joystick_id = selected_joystick["id"] if selected_joystick is not None else None
        joystick_name = (selected_joystick.get("name") or "").strip() or None if selected_joystick is not None else None
        selected_audio = self._selected_audio_option()
        audio_id = selected_audio["id"] if selected_audio is not None else None
        audio_name = (selected_audio.get("name") or "").strip() or None if selected_audio is not None else None
        game_mods = [row.get_config() for row in self._mod_rows] or None
        return PlayerInstanceConfig(
            NAME=self._custom_name,
            PHYSICAL_DEVICE_ID=joystick_id,
            PHYSICAL_DEVICE_NAME=joystick_name,
            GRAB_INPUT_DEVICES=self.grab_input_switch.get_active(),
            AUDIO_DEVICE_ID=audio_id,
            AUDIO_DEVICE_NAME=audio_name,
            REMOTE_PLAY=self.is_remote_play_enabled(),
            VIRTUAL_RESOLUTION=self.virtual_resolution,
            ENV=self._collect_env_vars(),
            GUEST_IP=self.guest_ip_row.get_text().strip() or None,
            GAME_MODS=game_mods,
        )

    def set_network_isolation_enabled(self, enabled: bool):
        """Enable or disable the Guest IP field to match the network isolation setting."""
        self._network_isolation_enabled = bool(enabled)
        self.guest_ip_row.set_sensitive(enabled)
        if enabled:
            self._guest_ip_help.set_text(t("player.guest_ip_help"))
        else:
            self._guest_ip_help.set_text(t("player.guest_ip_help_disabled"))

    def set_running_state(self, is_running: bool):
        """Keep the legacy running flag and the instance state in sync."""
        self.set_instance_state(INSTANCE_RUNNING if is_running else INSTANCE_IDLE)

    def set_instance_state(self, state: str):
        """Update runtime presentation without dirtying the profile."""
        changed = self._state != state
        self._state = state
        self._is_running = state == INSTANCE_RUNNING
        for mod_row in self._mod_rows:
            mod_row.refresh_launcher_availability(self._launcher_availability(mod_row.get_config()))
            mod_row.set_launchers_runnable(self._is_running)
        self._update_button_state()
        self._update_status_icon()
        if changed:
            self.emit("status-changed")

    def get_instance_state(self) -> str:
        """Return the current instance state."""
        return self._state

    def set_status_detail(self, detail: str):
        """Show launch or failure details as readable text, not just a tooltip."""
        detail = detail or ""
        if detail != self._status_detail:
            self._status_detail = detail
            self._update_status_icon()
            self.emit("status-changed")

    def get_status_detail(self) -> str:
        """Return the latest launch detail supplied by the presenter."""
        return self._status_detail

    def get_status_text(self) -> str:
        """Return a short, human-readable status suitable for the roster."""
        if self._state == INSTANCE_STOPPING:
            return t("status.stopping")
        if self._update_progress is not None:
            percent = self._update_progress[1]
            return t("status.updating") if percent is None else t("status.updating_percent", percent=percent)
        if self._state == INSTANCE_STARTING:
            return t("status.starting")
        if self._state == INSTANCE_RUNNING:
            return t("status.running")
        return t("status.ready") if self._is_verified else t("status.not_installed")

    def set_update_progress(self, detail: str, percent: Optional[int] = None):
        """Record Steam update progress for the status text and observers."""
        percent = None if percent is None else max(0, min(100, percent))
        progress = (detail or "", percent)
        changed = self._update_progress != progress
        self._update_progress = progress
        self._update_status_icon()
        if changed:
            self.emit("status-changed")

    def clear_update_progress(self):
        """Clear Steam update progress when the update finishes."""
        changed = self._update_progress is not None
        self._update_progress = None
        self._update_status_icon()
        if changed:
            self.emit("status-changed")

    def set_verification_status(self, is_verified: bool):
        """Update installation readiness and notify roster status observers."""
        changed = self._is_verified != is_verified
        self._is_verified = is_verified
        self._update_button_state()
        self._update_status_icon()
        if changed:
            self.emit("status-changed")

    def _update_button_state(self):
        self.launch_button.remove_css_class("suggested-action")
        self.launch_button.remove_css_class("destructive-action")
        if self._state == INSTANCE_RUNNING:
            label = t("player.action.stop")
            tooltip = t("player.action.stop_tooltip")
            style = "destructive-action"
        elif self._state == INSTANCE_STARTING:
            label = t("player.action.cancel")
            tooltip = t("player.action.cancel_tooltip")
            style = None
        elif self._state == INSTANCE_STOPPING:
            label = t("player.action.stopping")
            tooltip = t("player.action.stopping_tooltip")
            style = None
        elif self._is_verified:
            label = t("player.action.start")
            tooltip = t("player.action.start_tooltip")
            style = "suggested-action"
        else:
            label = t("player.action.install")
            tooltip = t("player.action.install_tooltip")
            style = "suggested-action"
        self.launch_button.set_label(label)
        self.launch_button.set_tooltip_text(tooltip)
        self.launch_button.set_sensitive(self._state != INSTANCE_STOPPING)
        if style:
            self.launch_button.add_css_class(style)

    def _update_status_icon(self):
        busy = self._state in (INSTANCE_STARTING, INSTANCE_STOPPING) or self._update_progress is not None
        self.status_spinner.set_spinning(busy)
        self.status_spinner.set_visible(busy)
        self.status_icon.set_visible(not busy)
        if self._state in (INSTANCE_STARTING, INSTANCE_STOPPING):
            style = self._state
        elif self._update_progress is not None:
            style = "starting"
        elif self._state == INSTANCE_RUNNING:
            style = "running"
        else:
            style = "ready" if self._is_verified else "unverified"
        for state in ("starting", "running", "stopping", "ready", "unverified"):
            self._status_box.remove_css_class(f"inspector-{state}")
        self._status_box.add_css_class(f"inspector-{style}")
        icon = "twinverse-play-symbolic" if self._is_running else "twinverse-check-symbolic"
        self.status_icon.set_from_icon_name(
            icon if self._is_verified or self._is_running else "twinverse-download-symbolic"
        )
        self.status_label.set_text(self.get_status_text())
        detail = self._status_detail or (self._update_progress[0] if self._update_progress is not None else "")
        self.status_detail_label.set_text(detail)
        self.status_detail_label.set_tooltip_text(detail)
        self.status_detail_label.set_visible(bool(detail))
        self._status_box.set_tooltip_text(detail or self.get_status_text())

    def _set_combo_selection(self, combo_row, device_list, device_id):
        """Restore a connected device selection, or fall back to the default option."""
        if not device_id:
            combo_row.set_selected(0)
            return
        index = self._find_connected_device_index(device_list, device_id)
        combo_row.set_selected(index + 1 if index is not None else 0)

    def _get_combo_device_id(self, combo_row, device_list):
        selected_idx = combo_row.get_selected()
        if 0 < selected_idx <= len(device_list):
            return device_list[selected_idx - 1]["id"]
        return None

    def set_grab_input_sensitive(self, sensitive: bool):
        """Allow the owning page to enforce exclusive mouse capture."""
        self.grab_input_switch.set_sensitive(sensitive)

    def set_grab_input_active(self, active: bool):
        """Apply exclusivity without recursively reporting a settings edit."""
        was_loading = self._is_loading
        self._is_loading = True
        try:
            self.grab_input_switch.set_active(active)
        finally:
            self._is_loading = was_loading

    def set_checkbox_sensitive(self, sensitive: bool):
        """Allow the page to lock roster participation during a session."""
        self.checkbox.set_sensitive(sensitive)

    def _collect_env_vars(self) -> dict:
        env = {}
        for env_row in self._env_rows:
            key, value = env_row.get_values()
            if key:
                env[key] = value
        return env
