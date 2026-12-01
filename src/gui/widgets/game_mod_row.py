"""Compact per-game mod overlay and launcher card for the player setup inspector."""

# flake8: noqa: E402

from pathlib import PurePosixPath
from typing import Optional, Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GObject, Gtk, Pango

from src.core.i18n import ngettext, t
from src.models import GameModConfig, ModLauncherConfig

_MAX_PREVIEW_FILES = 4


class _LauncherRow(Gtk.Box):
    """A compact filename with icon actions and optional missing-file warning."""

    def __init__(self, launcher: ModLauncherConfig, missing: bool = False):
        """Build one entry in the game's list of executables."""
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._name = PurePosixPath(launcher.path).name
        self._missing = bool(missing)

        header = Gtk.Box(spacing=6)
        self.name_label = Gtk.Label(
            label=self._name, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END, max_width_chars=24
        )
        self.name_label.set_tooltip_text(launcher.path)
        self.name_label.add_css_class("inspector-mod-files")
        header.append(self.name_label)

        self.run_button = Gtk.Button(icon_name="twinverse-play-symbolic", valign=Gtk.Align.CENTER)
        self.run_button.add_css_class("inspector-mod-action")
        header.append(self.run_button)

        self.remove_button = Gtk.Button(icon_name="twinverse-close-symbolic", valign=Gtk.Align.CENTER)
        self.remove_button.add_css_class("flat")
        self.remove_button.add_css_class("inspector-env-remove")
        header.append(self.remove_button)
        self.append(header)

        self.missing_label = Gtk.Label(
            label=t("mods.launcher_missing"),
            xalign=0,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            max_width_chars=30,
            visible=self._missing,
        )
        self.missing_label.add_css_class("inspector-mod-launcher-missing")
        self.append(self.missing_label)

    @property
    def is_missing(self) -> bool:
        """Return whether this executable is currently missing on disk."""
        return self._missing

    def set_missing(self, missing: bool, runnable: bool) -> None:
        """Update missing-file warning visibility and Run button sensitivity."""
        self._missing = bool(missing)
        self.sync_actions(runnable)

    def sync_actions(self, runnable: bool) -> None:
        """Update launch availability, missing warning, and localized action labels."""
        self.missing_label.set_text(t("mods.launcher_missing"))
        self.missing_label.set_visible(self._missing)

        can_run = bool(runnable) and not self._missing
        run_label = t("mods.launcher_run", launcher=self._name)
        self.run_button.set_sensitive(can_run)
        if self._missing:
            run_tooltip = t("mods.launcher_missing_tooltip")
        elif runnable:
            run_tooltip = run_label
        else:
            run_tooltip = t("mods.launcher_stopped")
        self.run_button.set_tooltip_text(run_tooltip)
        self.run_button.update_property([Gtk.AccessibleProperty.LABEL], [run_label])

        remove_label = t("mods.launcher_remove", launcher=self._name)
        self.remove_button.set_tooltip_text(remove_label)
        self.remove_button.update_property([Gtk.AccessibleProperty.LABEL], [remove_label])


class GameModRow(Gtk.Box):
    """Manage one game's per-player mod layer and extra executables in the narrow inspector."""

    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "open-folder-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "add-files-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "add-folder-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "remove-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "add-launcher-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "launcher-run-requested": (GObject.SignalFlags.RUN_FIRST, None, (GObject.TYPE_PYOBJECT, GObject.TYPE_PYOBJECT)),
    }

    def __init__(
        self,
        config: GameModConfig,
        files: Sequence[str] = (),
        launcher_availability: Optional[Sequence[bool]] = None,
        **kwargs,
    ):
        """Build the overlay controls and the independent executable list."""
        super().__init__(**kwargs)
        self.set_orientation(Gtk.Orientation.VERTICAL)
        self.set_spacing(8)
        self.add_css_class("inspector-mod-row")

        self._config = config.model_copy(deep=True)
        self._files: list[str] = list(files)
        self._updating = False
        self._launchers_runnable = False
        self._launcher_rows: list[_LauncherRow] = []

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

        self.append(Gtk.Separator())
        self._launchers_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.launcher_add_button = Gtk.Button(halign=Gtk.Align.START)
        self.launcher_add_button.add_css_class("inspector-mod-action")
        self.launcher_add_button.connect("clicked", lambda *_args: self.emit("add-launcher-requested"))
        self._launchers_box.append(self.launcher_add_button)
        self.append(self._launchers_box)
        availability = list(launcher_availability) if launcher_availability is not None else []
        for index, launcher in enumerate(self._config.launchers):
            missing = not availability[index] if index < len(availability) else False
            self._append_launcher_row(launcher, missing=missing)

        self._sync_ui()

    def _append_launcher_row(self, launcher: ModLauncherConfig, missing: bool = False) -> None:
        row = _LauncherRow(launcher, missing=missing)
        row.run_button.connect("clicked", lambda _button, r=row: self._on_launcher_run_clicked(r))
        row.remove_button.connect("clicked", lambda _button, r=row: self._on_launcher_remove_clicked(r))
        row.sync_actions(self._launchers_runnable)
        self._launcher_rows.append(row)
        self._launchers_box.append(row)

    def add_launcher(self, launcher: ModLauncherConfig, missing: bool = False) -> None:
        """Add a registered executable reference without modifying its file."""
        if launcher in self._config.launchers:
            idx = self._config.launchers.index(launcher)
            if idx < len(self._launcher_rows):
                self._launcher_rows[idx].set_missing(missing, self._launchers_runnable)
            return
        launcher = launcher.model_copy(deep=True)
        self._config.launchers.append(launcher)
        self._append_launcher_row(launcher, missing=missing)
        self.emit("changed")

    def refresh_launcher_availability(self, availability: Sequence[bool]) -> None:
        """Update missing-file indicators and Run sensitivity for each configured executable."""
        for row, exists in zip(self._launcher_rows, availability):
            row.set_missing(not exists, self._launchers_runnable)

    def set_launchers_runnable(self, runnable: bool) -> None:
        """Allow manual launches only while the owning player is running."""
        if runnable != self._launchers_runnable:
            self._launchers_runnable = runnable
            for row in self._launcher_rows:
                row.sync_actions(runnable)

    def _on_launcher_run_clicked(self, row: _LauncherRow) -> None:
        if not self._launchers_runnable or row not in self._launcher_rows or row.is_missing:
            return
        config = self.get_config()
        self.emit("launcher-run-requested", config, config.launchers[self._launcher_rows.index(row)])

    def _on_launcher_remove_clicked(self, row: _LauncherRow) -> None:
        if row not in self._launcher_rows:
            return
        self._config.launchers.pop(self._launcher_rows.index(row))
        self._launcher_rows.remove(row)
        self._launchers_box.remove(row)
        self.emit("changed")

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

        self.launcher_add_button.set_label(t("mods.launcher_add"))
        self.launcher_add_button.set_tooltip_text(t("mods.launcher_help"))

        count = len(self._files)
        if count == 0:
            summary = t("mods.files_empty")
        else:
            summary = ngettext("mods.files_count_one", "mods.files_count_many", count)

        if self._config.enabled:
            self.remove_css_class("is-disabled")
        else:
            self.add_css_class("is-disabled")
            summary = t("mods.disabled_prefix", summary=summary)
        self.summary_label.set_text(summary)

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
        for row in self._launcher_rows:
            row.sync_actions(self._launchers_runnable)
