"""First-launch setup wizard."""

import copy
from pathlib import Path
from types import SimpleNamespace

from gi.repository import Adw, Gio, GLib, GObject, Gtk

from .. import auth, sgdb, steam_control, steam_paths
from .sgdb_setup import SgdbKeySetup
from .status_header import StatusHeader
from .steam_key_setup import SteamKeySetup
from .sunshine_status import StreamOptions, SunshineGroup, display_label, status_text

OTHER = "\0other"
AUTO_REGION = "auto"
AUTO_REGION_LABEL = "Automatic"

REGIONS = {
    "AU": "Australia",
    "BR": "Brazil",
    "CA": "Canada",
    "DE": "Germany",
    "ES": "Spain",
    "FR": "France",
    "GB": "United Kingdom",
    "IE": "Ireland",
    "IN": "India",
    "IT": "Italy",
    "JP": "Japan",
    "NL": "Netherlands",
    "NZ": "New Zealand",
    "PL": "Poland",
    "SE": "Sweden",
    "US": "United States",
}


def short_path(path):
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home):] if text.startswith(home + "/") else text


class Choice(GObject.Object):
    # kind is "folder" or "text"; validate(value) returns an error message or None.

    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_FIRST, None, ())}

    def __init__(self, group, title, options, kind, validate, selected=None, other_title=None, other_label="Other…"):
        super().__init__()
        self.options = list(options)
        self.kind = kind
        self.validate = validate
        self.other_value = ""
        self.other_label = other_label

        self.combo = Adw.ComboRow(title=title, model=self._model())
        group.add(self.combo)

        if kind == "folder":
            self.other_row = Adw.ActionRow(use_markup=False, title=other_title or "Folder", subtitle="None chosen")
            button = Gtk.Button(label="Choose…", valign=Gtk.Align.CENTER)
            button.connect("clicked", self._on_choose_folder)
            self.other_row.add_suffix(button)
        else:
            self.other_row = Adw.EntryRow(title=other_title or "Value")
            self.other_row.connect("changed", self._on_entry_changed)
        group.add(self.other_row)

        self.error_label = Gtk.Label(xalign=0, wrap=True, margin_top=6, visible=False)
        self.error_label.add_css_class("error")
        self.error_label.add_css_class("caption")
        group.add(self.error_label)

        values = [value for _label, value in self.options]
        if selected is not None and selected not in values and selected != "":
            self.other_value = str(selected)
            if kind == "folder":
                self.other_row.set_subtitle(short_path(selected))
            else:
                self.other_row.set_text(str(selected))
            self.combo.set_selected(len(self.options))
        elif selected in values:
            self.combo.set_selected(values.index(selected))
        elif not self.options:
            self.combo.set_selected(0)  # Only "Other…" is available.

        self.combo.connect("notify::selected", lambda *_: self._refresh())
        self._refresh()

    @property
    def is_other(self):
        return self.combo.get_selected() >= len(self.options)

    @property
    def value(self):
        if self.is_other:
            return self.other_value
        return self.options[self.combo.get_selected()][1]

    @property
    def error(self):
        if self.is_other and not self.other_value:
            return "Enter a value or choose one of the detected options."
        return self.validate(self.value)

    def _model(self):
        return Gtk.StringList.new([label for label, _value in self.options] + [self.other_label])

    def set_options(self, options):
        self.options = list(options)
        self.combo.set_model(self._model())
        self.combo.set_selected(0)
        self._refresh()

    def select_value(self, value):
        values = [v for _label, v in self.options]
        if value in values:
            self.combo.set_selected(values.index(value))

    def _on_choose_folder(self, _button):
        dialog = Gtk.FileDialog(title="Choose a Folder")
        if self.other_value:
            dialog.set_initial_folder(Gio.File.new_for_path(self.other_value))

        def done(dlg, result):
            try:
                folder = dlg.select_folder_finish(result)
            except Exception:  # Cancelled by the user.
                return
            self.other_value = folder.get_path()
            self.other_row.set_subtitle(short_path(self.other_value))
            self._refresh()

        dialog.select_folder(self.combo.get_root(), None, done)

    def _on_entry_changed(self, entry):
        self.other_value = entry.get_text().strip()
        self._refresh()

    def _refresh(self):
        selected = self.combo.get_selected_item()
        self.combo.set_tooltip_text(selected.get_string() if selected else None)
        self.other_row.set_visible(self.is_other)
        error = self.error if (not self.is_other or self.other_value) else None
        self.error_label.set_label(error or "")
        self.error_label.set_visible(bool(error))
        if self.kind != "folder":
            if error:
                self.other_row.add_css_class("error")
            else:
                self.other_row.remove_css_class("error")
        self.emit("changed")


def where(root):
    if steam_paths.kind_for_root(root) == "flatpak":
        return "Data in the Flatpak's own folder"
    if str(root).startswith(str(Path.home()) + "/"):
        return "Data in your home folder"
    return "Data in a folder of your choosing"


def install_options(installs):
    return [
        (f"{'Flatpak' if i.kind == 'flatpak' else 'Installed Package'}: {short_path(i.root)}", str(i.root))
        for i in installs
    ]


def install_choices(add_group, state):
    # Returns the (folder, command) Choices.
    summary = Adw.PreferencesGroup(title="Steam Installation")
    add_group(summary)
    found = Adw.ActionRow(use_markup=False)
    found.add_prefix(Gtk.Image(icon_name="applications-games-symbolic"))
    change = Gtk.Button(label="Change…", valign=Gtk.Align.CENTER)
    found.add_suffix(change)
    open_steam = Gtk.Button(label="Open Steam", valign=Gtk.Align.CENTER, visible=False)
    found.add_suffix(open_steam)
    summary.add(found)

    group = Adw.PreferencesGroup(
        title="Steam Data Folder", description="Where Steam keeps your accounts, settings and artwork.", visible=False,
    )
    add_group(group)
    folder = Choice(
        group,
        "Folder",
        install_options(steam_paths.find_installs()),
        "folder",
        lambda v: None if steam_paths.is_steam_root(v) else "This folder does not contain Steam's data.",
        selected=state.steam_root,
        other_title="Steam Data Folder",
    )
    command_group = Adw.PreferencesGroup(
        title="Steam Command", description="Used to start, close and restart Steam.", visible=False,
    )
    add_group(command_group)
    command = Choice(
        command_group,
        "Command",
        [(f"{steam_paths.package_type(c)} ({c})", c) for c in steam_paths.command_candidates()],
        "text",
        lambda v: None if steam_paths.is_valid_command(v) else "This command was not found.",
        selected=state.steam_command,
        other_title="Command",
    )

    def show_choices(*_):
        group.set_visible(True)
        command_group.set_visible(True)
        change.set_visible(False)

    def show_summary(*_):
        # Steam creates its data folder the first time it runs.
        never_run = not folder.options and not command.error
        open_steam.set_visible(never_run)
        if never_run:
            found.set_title("Steam Has Not Been Set Up")
            found.set_subtitle("Open Steam and sign in once, and its folder is found here.")
            show_choices()
            change.set_visible(False)
        elif folder.error or command.error:
            found.set_title("Steam Not Found")
            found.set_subtitle("Choose where Steam is installed below.")
            show_choices()
        else:
            found.set_title(f"Steam Found: {steam_paths.package_type(command.value)}")
            found.set_subtitle(where(folder.value))

    timer = 0

    def look():
        installs = steam_paths.find_installs()
        if not installs:
            return GLib.SOURCE_CONTINUE
        nonlocal timer
        timer = 0
        folder.set_options(install_options(installs))
        return GLib.SOURCE_REMOVE

    def watch(on):
        nonlocal timer
        if timer:
            GLib.source_remove(timer)
            timer = 0
        if on and not folder.options:
            timer = GLib.timeout_add_seconds(2, look)

    open_steam.connect("clicked", lambda *_: steam_control.show(SimpleNamespace(steam_command=command.value)))
    summary.connect("map", lambda *_: watch(True))
    summary.connect("unmap", lambda *_: watch(False))

    def on_folder_changed(_choice):
        if not folder.error:
            kind = steam_paths.kind_for_root(folder.value)
            command.select_value(steam_paths.FLATPAK_COMMAND if kind == "flatpak" else steam_paths.NATIVE_COMMAND)
        show_summary()

    change.connect("clicked", show_choices)
    folder.connect("changed", on_folder_changed)
    command.connect("changed", show_summary)
    show_summary()
    return folder, command


def apply_install(state, folder, command):
    if folder.value != state.steam_root:
        # A different installation has its own accounts and libraries.
        state.account_id = 0
        state.disabled_libraries = []
    state.steam_root = folder.value
    state.steam_command = command.value


class AccountChoice(Choice):
    # Until someone signs in to Steam there are no accounts, so it watches for one.

    def __init__(self, group, state):
        self.root = state.steam_root
        self.state = state
        accounts = steam_paths.find_accounts(self.root)
        if not state.account_id and accounts:
            state.account_id = accounts[0].account_id
        self.empty = Adw.ActionRow(
            title="No Steam Accounts Yet",
            subtitle="Sign in to Steam once on this computer and your account appears here. "
                     "You can also carry on and choose it later in Preferences.",
        )
        open_steam = Gtk.Button(label="Open Steam", valign=Gtk.Align.CENTER)
        open_steam.connect("clicked", lambda *_: steam_control.show(self.state))
        self.empty.add_suffix(open_steam)
        group.add(self.empty)
        super().__init__(
            group,
            "Account",
            [(a.label, str(a.account_id)) for a in accounts],
            "text",
            self._check,
            selected=str(state.account_id) if state.account_id else None,
            other_title="SteamID64 or Account ID",
            other_label="Enter an Account ID…",
        )
        self._timer = 0
        group.connect("map", lambda *_: self._watch(not self.options))
        group.connect("unmap", lambda *_: self._watch(False))
        self._show_empty()

    @property
    def error(self):
        return None if not self.options else super().error

    @property
    def value(self):
        return super().value if self.options else ""

    def _check(self, value):
        account_id = steam_paths.parse_account_id(str(value))
        if account_id is None:
            return "Enter a SteamID64 or an account ID (digits only)."
        if not steam_paths.userdata_dir(self.root, account_id).is_dir():
            return "This account has no data folder in the selected Steam installation."
        return None

    def _show_empty(self):
        empty = not self.options
        self.empty.set_visible(empty)
        self.combo.set_visible(not empty)
        if empty:
            self.other_row.set_visible(False)
            self.error_label.set_visible(False)

    def _watch(self, on):
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        if on:
            self._timer = GLib.timeout_add_seconds(2, self._look)

    def _look(self):
        accounts = steam_paths.find_accounts(self.root)
        if not accounts:
            return GLib.SOURCE_CONTINUE
        self._timer = 0
        self.set_options([(a.label, str(a.account_id)) for a in accounts])
        self._show_empty()
        return GLib.SOURCE_REMOVE

    def _refresh(self):
        super()._refresh()
        if not self.options:
            self._show_empty()


def account_choice(add_group, state):
    group = Adw.PreferencesGroup(
        title="Steam Account", description="Launch options and play history are stored per account."
    )
    add_group(group)
    return AccountChoice(group, state)


def region_choice(add_group, state):
    group = Adw.PreferencesGroup(
        title="Store Region",
        description=(
            "Sets the currency and prices shown in the store. Automatic uses your "
            "Steam account's country once you sign in, and your system language's country until then."
        ),
    )
    add_group(group)
    return Choice(
        group,
        "Region",
        [(AUTO_REGION_LABEL, AUTO_REGION)] + [(f"{REGIONS[c]} ({c})", c) for c in sorted(REGIONS, key=REGIONS.get)],
        "text",
        lambda v: None if v == AUTO_REGION or (len(v) == 2 and v.isalpha()) else "Enter a two-letter country code, such as GB.",
        selected=AUTO_REGION if state.region_auto else state.region,
        other_title="Country Code",
    )


def apply_account(state, account, region):
    if account is not None:
        state.account_id = steam_paths.parse_account_id(str(account.value)) or 0
    state.region_auto = region.value == AUTO_REGION
    if not state.region_auto:
        state.region = region.value.upper()


def item_count(count):
    return f"{count} installed item{'s' if count != 1 else ''}"


def show_folder_status(row, folder, duplicate_of):
    # Returns a function that checks the folder again and updates row.
    # duplicate_of(folder) gives the folder used instead of this one, or None.
    icon = Gtk.Image(icon_name="dialog-warning-symbolic", tooltip_text="Not available")
    icon.add_css_class("warning")
    row.add_prefix(icon)

    def update():
        kept = duplicate_of(folder)
        reachable = steam_paths.is_library_folder(folder)
        icon.set_visible(not reachable and kept is None)
        if kept is not None:
            row.set_subtitle(f"Same library as {short_path(kept)}, so its games are shown from there")
        elif reachable:
            row.set_subtitle(item_count(steam_paths.count_manifests(folder)))
        else:
            row.set_subtitle("Not available: the drive may not be connected")

    update()
    return update


def library_groups(add_group, state, get_parent, on_rescan=None, show_games=None, held=None, relaunching=None):
    # Returns collect(state), which writes the choices into state and returns True
    # if a folder was removed from Steam, which changes Steam's files but not state.
    # held() returns why Steam's files cannot be changed now, if they cannot.
    # relaunching(flag) tells the window a Steam relaunch has started or ended.
    group = Adw.PreferencesGroup(
        title="Library Folders", description="Games in folders that are turned off are hidden."
    )
    add_group(group)
    rescan_button = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Rescan", valign=Gtk.Align.CENTER)
    rescan_button.add_css_class("flat")
    group.set_header_suffix(rescan_button)
    steam_error = Gtk.Label(xalign=0, wrap=True, margin_top=6, visible=False)
    steam_error.add_css_class("error")
    steam_error.add_css_class("caption")
    switches = {}
    disabled = set(state.disabled_libraries)
    removed = []

    def add_show_games(row, folder):
        if show_games:
            button = Gtk.Button(icon_name="go-next-symbolic", tooltip_text="Show Games", valign=Gtk.Align.CENTER)
            button.add_css_class("flat")
            button.connect("clicked", lambda *_: show_games(Path(folder)))
            row.add_suffix(button)

    def fill_steam():
        for path, row in switches.items():
            if not row.get_active():
                disabled.add(path)
            else:
                disabled.discard(path)
            group.remove(row)
        switches.clear()
        if steam_error.get_parent() is not None:
            group.remove(steam_error)
        main = Path(state.steam_root).resolve()
        for folder, _count in steam_paths.find_libraries(state.steam_root):
            row = Adw.SwitchRow(use_markup=False, active=str(folder) not in disabled)
            row.set_title(short_path(folder))
            show_folder_status(row, folder, duplicate_of)
            if Path(folder).resolve() != main:
                remove = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Remove From Steam", valign=Gtk.Align.CENTER)
                remove.add_css_class("flat")
                remove.connect("clicked", lambda _b, f=folder: confirm_unregister(f))
                row.add_suffix(remove)
            add_show_games(row, folder)
            switches[str(folder)] = row
            group.add(row)
        group.add(steam_error)

    def confirm_unregister(folder):
        reason = held and held()
        if reason:
            dialog = Adw.AlertDialog(heading="Library Folder Cannot Be Removed", body=reason)
            dialog.add_response("close", "Close")
            dialog.present(get_parent())
            return
        running = steam_control.is_running(state)
        body = (
            f"Steam will stop using {short_path(folder)}. The games in it stay on the drive, "
            "and the folder can be added to Steam again later."
        )
        if running:
            body += " Steam will be closed and started again."
        dialog = Adw.AlertDialog(heading="Remove Library Folder?", body=body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("remove", "Close Steam and Remove" if running else "Remove")
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect("response", lambda _d, response: response == "remove" and unregister(folder, running))
        dialog.present(get_parent())

    def unregister(folder, running):
        def done(error):
            if not error:
                removed.append(folder)
            steam_error.set_label(error or "")
            steam_error.set_visible(bool(error))
            rescan()

        if running:
            def finished(error):
                relaunching and relaunching(False)
                done(error)

            relaunching and relaunching(True)
            steam_control.relaunch(state, lambda: steam_paths.unregister_library(state.steam_root, folder), finished)
            return
        try:
            steam_paths.unregister_library(state.steam_root, folder)
        except (OSError, ValueError) as exc:
            done(f"The folder could not be removed: {exc}")
            return
        done(None)

    extra_group = Adw.PreferencesGroup(
        title="Other Folders", description="Library folders that Steam does not list, such as an old drive."
    )
    add_group(extra_group)
    extras = list(state.extra_libraries)

    def duplicate_of(folder):
        return steam_paths.duplicate_libraries(state.steam_root, extras).get(str(folder))

    error_label = Gtk.Label(xalign=0, wrap=True, margin_top=6, visible=False)
    error_label.add_css_class("error")
    error_label.add_css_class("caption")
    rows = {}
    updates = {}

    def add_extra_row(path):
        row = Adw.ActionRow(use_markup=False)
        row.set_title(short_path(path))
        updates[path] = show_folder_status(row, path, duplicate_of)
        remove = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Remove", valign=Gtk.Align.CENTER)
        remove.add_css_class("flat")

        def on_remove(*_):
            extras.remove(path)
            updates.pop(path)
            extra_group.remove(rows.pop(path))

        remove.connect("clicked", on_remove)
        row.add_suffix(remove)
        add_show_games(row, path)
        rows[path] = row
        extra_group.add(row)

    add_button = Adw.ButtonRow(title="Add Other Folder…", start_icon_name="list-add-symbolic")
    extra_group.add(add_button)
    extra_group.add(error_label)
    for path in extras:
        add_extra_row(path)

    def on_add(*_):
        dialog = Gtk.FileDialog(title="Choose a Library Folder")

        def done(dlg, result):
            try:
                path = dlg.select_folder_finish(result).get_path()
            except Exception:  # Cancelled by the user.
                return
            if not steam_paths.is_library_folder(path):
                error_label.set_label("This folder is not a Steam library: it has no steamapps folder.")
                error_label.set_visible(True)
                return
            kept = steam_paths.duplicate_libraries(state.steam_root, extras + [path]).get(str(Path(path)))
            if kept is not None:
                error_label.set_label(f"This folder is the same library as {short_path(kept)}, which is already used.")
                error_label.set_visible(True)
                return
            error_label.set_visible(False)
            if path not in extras and path not in switches:
                extras.append(path)
                add_extra_row(path)

        dialog.select_folder(get_parent(), None, done)

    add_button.connect("activated", on_add)

    def rescan(*_):
        fill_steam()
        for update in updates.values():
            update()
        if on_rescan:
            on_rescan()

    rescan_button.connect("clicked", rescan)
    fill_steam()

    def collect(target):
        target.disabled_libraries = [p for p, row in switches.items() if not row.get_active()]
        target.extra_libraries = list(extras)
        return bool(removed)

    return collect


class WizardPage(Adw.NavigationPage):
    def __init__(self, title, next_label="Next"):
        super().__init__(title=title)
        self.header = Adw.HeaderBar()
        self.next_button = Gtk.Button(label=next_label)
        self.next_button.add_css_class("suggested-action")
        self.header.pack_end(self.next_button)
        self.prefs = Adw.PreferencesPage()
        toolbar = Adw.ToolbarView(content=self.prefs)
        toolbar.add_top_bar(self.header)
        self.set_child(toolbar)

    def set_valid(self, valid):
        self.next_button.set_sensitive(valid)


class SetupWizard(Adw.Dialog):
    """Collects a Config; emits "finished" with the result in self.result."""

    __gsignals__ = {"finished": (GObject.SignalFlags.RUN_FIRST, None, ())}

    def __init__(self, start_config, window, first_run=False):
        super().__init__(title="Setup", content_width=600, content_height=680)
        self.state = copy.deepcopy(start_config)
        self.result = None
        self.first_run = first_run
        self.window = window
        self.set_can_close(not first_run)

        self.nav = Adw.NavigationView()
        self.set_child(self.nav)
        self.nav.add(self._welcome_page())

    def _push(self, builder):
        page = builder()
        if self.first_run:
            # Setup must be completed on first launch, so no close button is offered.
            page.header.set_show_end_title_buttons(False)
        self.nav.push(page)

    def _welcome_page(self):
        page = WizardPage("Welcome")
        page.header.set_show_end_title_buttons(not self.first_run)
        status = StatusHeader(
            "applications-games-symbolic",
            "Welcome to Superlion",
            "Superlion shows your Steam library using Steam's own files on this computer. "
            + ("Your Steam installation, account and libraries have been found "
               "automatically. The next pages let you check or change them."
               if steam_paths.find_installs() else
               "The next pages help you find your Steam installation, account and libraries."),
            icon_size=128,
        )
        page.prefs.add(self._status_group(status))
        page.next_button.connect("clicked", lambda *_: self._push(self._install_page))
        return page

    def _install_page(self):
        page = WizardPage("Steam Installation")
        folder, command = install_choices(page.prefs.add, self.state)

        def validate(*_):
            page.set_valid(not folder.error and not command.error)

        folder.connect("changed", validate)
        command.connect("changed", validate)
        validate()

        def next_page(*_):
            apply_install(self.state, folder, command)
            self._push(self._account_page)

        page.next_button.connect("clicked", next_page)
        return page

    def _account_page(self):
        page = WizardPage("Account and Region")
        account = account_choice(page.prefs.add, self.state)
        region = region_choice(page.prefs.add, self.state)

        def validate(*_):
            page.set_valid(not account.error and not region.error)

        account.connect("changed", validate)
        region.connect("changed", validate)
        validate()

        def next_page(*_):
            apply_account(self.state, account, region)
            self._push(self._libraries_page)

        page.next_button.connect("clicked", next_page)
        return page

    def _libraries_page(self):
        page = WizardPage("Libraries")
        collect = library_groups(page.prefs.add, self.state, self.get_root)

        def next_page(*_):
            collect(self.state)
            self._push(self._sunshine_page)

        page.next_button.connect("clicked", next_page)
        return page

    def _sunshine_page(self):
        page = WizardPage("Moonlight Streaming")
        page.prefs.add(SunshineGroup())
        page.prefs.add(StreamOptions(self.state, self.window.toast))
        page.next_button.connect("clicked", lambda *_: self._push(self._sign_in_page))
        return page

    def _sign_in_page(self):
        page = WizardPage("Steam Account")
        setup = SteamKeySetup(self.window, self.state)
        setup.set_margin_top(12)
        setup.set_margin_bottom(24)
        clamp = Adw.Clamp(child=setup, maximum_size=520, margin_start=12, margin_end=12)
        page.prefs.add(self._status_group(clamp))

        def show_state(*_):
            page.next_button.set_label("Next" if auth.load_key() else "Skip")

        setup.connect("saved", lambda *_: (self.window._on_connected(), show_state()))
        show_state()

        def next_page(*_):
            self.state.sign_in_skipped = not auth.load_key()
            self._push(self._artwork_page)

        page.next_button.connect("clicked", next_page)
        return page

    def _artwork_page(self):
        page = WizardPage("Artwork")
        setup = SgdbKeySetup(self.window)
        setup.set_margin_top(12)
        setup.set_margin_bottom(24)
        clamp = Adw.Clamp(child=setup, maximum_size=520, margin_start=12, margin_end=12)
        page.prefs.add(self._status_group(clamp))

        def show_state(*_):
            page.next_button.set_label("Next" if sgdb.load_key() else "Skip")

        setup.connect("saved", show_state)
        show_state()
        page.next_button.connect("clicked", lambda *_: self._push(self._done_page))
        return page

    def _done_page(self):
        page = WizardPage("Ready", next_label="Start")
        status = StatusHeader(
            "object-select-symbolic",
            "Setup Complete",
            "You can change these settings later from Preferences in the main menu.",
        )
        page.prefs.add(self._status_group(status))

        group = Adw.PreferencesGroup(title="Summary")
        state = self.state
        accounts = {a.account_id: a.label for a in steam_paths.find_accounts(state.steam_root)}
        for title, value in [
            ("Steam Installation", steam_paths.package_type(state.steam_command)),
            ("Steam Data Folder", short_path(state.steam_root)),
            ("Account", accounts.get(state.account_id, "Not chosen yet")),
            ("Store Region", AUTO_REGION_LABEL if state.region_auto
             else f"{REGIONS.get(state.region, state.region)} ({state.region})"),
            ("Library Folders", "\n".join(short_path(p) for p in state.library_folders()) or "None"),
            ("Sunshine", status_text()),
            ("Stream Display", display_label(state.stream_display)),
        ]:
            row = Adw.ActionRow(use_markup=False, title=title)
            row.set_subtitle(value)
            row.add_css_class("property")
            group.add(row)
        page.prefs.add(group)

        def finish(*_):
            self.result = self.state
            self.emit("finished")
            self.force_close()

        page.next_button.connect("clicked", finish)
        return page

    @staticmethod
    def _status_group(status):
        group = Adw.PreferencesGroup()
        group.add(status)
        return group
