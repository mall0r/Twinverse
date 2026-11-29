"""Compact per-game mod overlay card for the player setup inspector."""

# flake8: noqa: E402

from typing import Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GObject, Gtk, Pango

from src.core.i18n import ngettext, t
from src.models import GameModConfig

_MAX_PREVIEW_FILES = 4


class GameModRow(Gtk.Box):
    """Display and manage one game's per-player mod layer inside the narrow inspector."""

    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "open-folder-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "add-files-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "add-folder-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "remove-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, config: GameModConfig, files: Sequence[str] = (), **kwargs):
        """Build a compact card with enable switch, file summary, and folder/import actions."""
        super().__init__(**kwargs)
        self.set_orientation(Gtk.Orientation.VERTICAL)
        self.set_spacing(8)
        self.add_css_class("inspector-mod-row")

        self._config = config.model_copy(deep=True)
        self._files: list[str] = list(files)
        self._updating = False

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.title_label = Gtk.Label(
            label=self._config.display_name,
            xalign=0,
            hexpand=True,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self.title_label.add_css_class("inspector-mod-title")
        header.append(self.title_label)

        self.enable_switch = Gtk.Switch(active=self._config.enabled, valign=Gtk.Align.CENTER)
        self.enable_switch.add_css_class("inspector-switch")
        self.enable_switch.connect("notify::active", self._on_enabled_toggled)
        header.append(self.enable_switch)

        self.remove_button = Gtk.Button.new_from_icon_name("twinverse-trash-symbolic")
        self.remove_button.add_css_class("flat")
        self.remove_button.add_css_class("inspector-env-remove")
        self.remove_button.set_valign(Gtk.Align.CENTER)
        self.remove_button.connect("clicked", lambda *_args: self.emit("remove-requested"))
        header.append(self.remove_button)
        self.append(header)

        self.summary_label = Gtk.Label(xalign=0, wrap=True, hexpand=True)
        self.summary_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.summary_label.set_max_width_chars(28)
        self.summary_label.add_css_class("inspector-help")
        self.summary_label.add_css_class("inspector-mod-summary")
        self.append(self.summary_label)

        self.files_label = Gtk.Label(xalign=0, wrap=True, hexpand=True, visible=False)
        self.files_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.files_label.set_max_width_chars(30)
        self.files_label.add_css_class("inspector-mod-files")
        self.append(self.files_label)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.open_folder_button = Gtk.Button(hexpand=True)
        self._open_folder_content = Adw.ButtonContent(
            icon_name="twinverse-folder-open-symbolic",
            label=t("mods.open_folder"),
        )
        self.open_folder_button.set_child(self._open_folder_content)
        self.open_folder_button.add_css_class("inspector-mod-action")
        self.open_folder_button.connect("clicked", lambda *_args: self.emit("open-folder-requested"))
        actions.append(self.open_folder_button)

        self.add_files_button = Gtk.Button(icon_name="twinverse-add-symbolic")
        self.add_files_button.add_css_class("inspector-mod-action")
        self.add_files_button.connect("clicked", lambda *_args: self.emit("add-files-requested"))
        actions.append(self.add_files_button)

        self.add_folder_button = Gtk.Button(icon_name="twinverse-folder-symbolic")
        self.add_folder_button.add_css_class("inspector-mod-action")
        self.add_folder_button.connect("clicked", lambda *_args: self.emit("add-folder-requested"))
        actions.append(self.add_folder_button)
        self.append(actions)

        self._sync_ui()

    def _on_enabled_toggled(self, switch, _pspec):
        if self._updating:
            return
        self._config.enabled = bool(switch.get_active())
        self._sync_ui()
        self.emit("changed")

    def _sync_ui(self) -> None:
        game = self._config.display_name
        title_tip = game if game == self._config.install_dir else f"{game} ({self._config.install_dir})"
        self.title_label.set_label(game)
        self.title_label.set_tooltip_text(title_tip)

        toggle_tip = t("mods.toggle_tooltip", game=game)
        self.enable_switch.set_tooltip_text(toggle_tip)
        self.enable_switch.update_property([Gtk.AccessibleProperty.LABEL], [toggle_tip])

        remove_tip = t("mods.remove_tooltip", game=game)
        self.remove_button.set_tooltip_text(remove_tip)
        self.remove_button.update_property([Gtk.AccessibleProperty.LABEL], [remove_tip])

        self._open_folder_content.set_label(t("mods.open_folder"))
        open_tip = t("mods.open_folder_tooltip", game=game)
        self.open_folder_button.set_tooltip_text(open_tip)
        self.open_folder_button.update_property([Gtk.AccessibleProperty.LABEL], [open_tip])

        add_files_tip = t("mods.add_files_tooltip", game=game)
        self.add_files_button.set_tooltip_text(add_files_tip)
        self.add_files_button.update_property([Gtk.AccessibleProperty.LABEL], [add_files_tip])

        add_folder_tip = t("mods.add_folder_tooltip", game=game)
        self.add_folder_button.set_tooltip_text(add_folder_tip)
        self.add_folder_button.update_property([Gtk.AccessibleProperty.LABEL], [add_folder_tip])

        count = len(self._files)
        if count == 0:
            summary = t("mods.files_empty")
        else:
            summary = ngettext("mods.files_count_one", "mods.files_count_many", count)

        if self._config.enabled:
            self.remove_css_class("is-disabled")
            self.summary_label.set_text(summary)
        else:
            self.add_css_class("is-disabled")
            self.summary_label.set_text(t("mods.disabled_prefix", summary=summary))

        if count > 0:
            preview = list(self._files[:_MAX_PREVIEW_FILES])
            extra = count - len(preview)
            if extra > 0:
                preview.append(t("mods.more_files", count=extra))
            self.files_label.set_text("\n".join(preview))
            self.files_label.set_tooltip_text("\n".join(self._files))
            self.files_label.set_visible(True)
        else:
            self.files_label.set_text("")
            self.files_label.set_tooltip_text(None)
            self.files_label.set_visible(False)

    def refresh_files(self, files: Sequence[str]) -> None:
        """Update the displayed list and count of staged mod files."""
        self._files = list(files)
        self._sync_ui()

    def get_file_count(self) -> int:
        """Return the number of staged mod files currently displayed."""
        return len(self._files)

    def get_config(self) -> GameModConfig:
        """Return a copy of this row's current ``GameModConfig``."""
        return self._config.model_copy(deep=True)

    def retranslate(self) -> None:
        """Refresh all localized labels, tooltips, and file summaries in place."""
        self._sync_ui()
