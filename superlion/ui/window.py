"""Main window: navigation, banners and the library grid."""

from gi.repository import Adw, Gio, GLib, GObject, Gtk

from .. import (
    appinfo, auth, game_collections, installer, launcher, library, mod_managers, owned, pending, protontricks,
    steam_control, steam_match, steam_settings, sunshine,
)
from .. import config as config_mod
from .. import display
from . import images
from .details import GameDetailsPage
from .downloads_view import DownloadsView
from .install_dialog import install_game
from .launch_options_editor import LaunchOptionsEditor
from .library_view import GROUP_TITLES, LibraryView
from .mover import Mover
from .store import StoreAppPage, StoreView
from .steam_key_setup import SteamKeyDialog
from .webview import SteamWebPage, clear_sign_in
from .wizard import SetupWizard

CSS = """
.cover-frame { border-radius: 10px; }
.cover-placeholder { background-color: alpha(currentColor, 0.08); }
.game-tile { padding: 6px; }
.store-capsule { padding: 6px; }
.store-badge { padding: 4px 10px; border-radius: 999px; font-weight: bold; }
.download-badge { padding: 8px 10px; border-radius: 10px; }
/* Adwaita gives progress bars a 150 px minimum, wider than the space on a cover. */
.download-badge progressbar trough, .download-badge progressbar progress { min-width: 0; }
/* Header buttons over a game's banner: light by default, dark over bright artwork. */
headerbar.hero-header button { color: white; }
headerbar.hero-header.start-light button.hero-back,
headerbar.hero-header.start-light windowcontrols.start button,
headerbar.hero-header.end-light windowcontrols.end button { color: rgba(0, 0, 0, 0.8); }
"""


def will_close_text(names):
    if len(names) > 1:
        listed = ", ".join(names[:-1]) + " and " + names[-1]
    else:
        listed = names[0]
    return f"{listed} will close if Steam restarts now."



def locale_country():
    """The country of the system language, such as "DE" for de_DE.UTF-8, or ""."""
    for name in GLib.get_language_names():
        territory = name.split(".")[0].split("@")[0].partition("_")[2]
        if len(territory) == 2 and territory.isalpha():
            return territory.upper()
    return ""

class SuperlionWindow(Adw.ApplicationWindow):
    def __init__(self, **kwargs):
        super().__init__(default_width=1100, default_height=760, title="Superlion", **kwargs)
        if config_mod.DEVEL and not config_mod.SCREENSHOTS:
            self.add_css_class("devel")
        self.config = None
        self.api_key = ""  # The user's Steam Web API key, when connected.
        self.account_country = ""
        self.installed = []
        self.owned_entries = []
        self._appinfo_loading = False
        self._reload_serial = 0
        self.family_entries = []

        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            self.get_display(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        self._build_actions()

        self.toasts = Adw.ToastOverlay()
        self.nav = Adw.NavigationView()
        self.toasts.set_child(self.nav)
        self.set_content(self.toasts)

        # Banners follow the visible page so they show under its header bar.
        self.setup_banner = Adw.Banner(use_markup=False, button_label="Open Preferences")
        self.setup_banner.connect(
            "button-clicked", lambda *_: self.get_application().activate_action("preferences", None)
        )
        self.pending_banner = Adw.Banner(button_label="Relaunch Steam")
        self.pending_banner.connect("button-clicked", lambda *_: self.relaunch_steam())
        self.banners = [self.setup_banner, self.pending_banner]
        self._pending_watch = 0
        self.relaunching = False
        self.mover = Mover(self)
        self._quitting = False
        self.connect("close-request", self._on_close_request)
        self.nav.connect("notify::visible-page", self._attach_banners)
        self.nav.connect("popped", lambda _nav, page: getattr(page, "release", lambda: None)())

        self.nav.add(self._build_main_page())
        self._attach_banners()

    def _build_actions(self):
        for name, default, handler in (
            ("sort", "name", self._on_sort_changed),
            ("group", "none", self._on_group_changed),
        ):
            action = Gio.SimpleAction.new_stateful(
                name, GLib.VariantType.new("s"), GLib.Variant("s", default)
            )
            action.connect("change-state", handler)
            self.add_action(action)

        for name, callback in [
            ("refresh", lambda *_: self.reload()),
            ("sign-in", lambda *_: self.sign_in()),
            ("sign-out", lambda *_: self.sign_out()),
            ("client-store", lambda *_: self.open_client_store()),
        ]:
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            self.add_action(action)

        for name, callback in [
            ("rename-collection", self.rename_collection),
            ("delete-collection", self.delete_collection),
        ]:
            action = Gio.SimpleAction.new(name, GLib.VariantType.new("s"))
            action.connect("activate", lambda _a, value, cb=callback: cb(value.get_string()))
            self.add_action(action)

    def _on_sort_changed(self, action, value):
        action.set_state(value)
        self.library.sort_mode = value.get_string()
        self.library.changed()

    def _on_group_changed(self, action, value):
        action.set_state(value)
        self.library.group_mode = value.get_string()
        self.library.changed()

    def on_library_view_changed(self):
        """Grouping by installed state only makes sense when both kinds are shown."""
        view = self.library.view
        self.lookup_action("group").set_state(GLib.Variant("s", self.library.group_mode))
        self._group_installed_item_allowed = view not in ("installed", "not_installed")
        self._rebuild_view_menu()

    def _build_main_page(self):
        header = Adw.HeaderBar()
        self.view_stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self.view_stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)
        switcher_bar = Adw.ViewSwitcherBar(stack=self.view_stack)

        # Below 550 px the switcher moves from the header bar to the bottom.
        breakpoint = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 550sp"))
        breakpoint.add_setter(switcher, "visible", False)
        breakpoint.add_setter(switcher_bar, "reveal", True)
        self.add_breakpoint(breakpoint)

        self.search_button = Gtk.ToggleButton(
            icon_name="system-search-symbolic", tooltip_text="Search"
        )
        header.pack_start(self.search_button)
        self.cart_button = Gtk.Button(icon_name="superlion-cart-symbolic", tooltip_text="Cart", visible=False)
        self.cart_button.connect(
            "clicked", lambda *_: self.store_view.show_cart()
        )
        header.pack_start(self.cart_button)

        main_menu = Gio.Menu()
        section = Gio.Menu()
        section.append("Refresh", "win.refresh")
        section.append("Preferences", "app.preferences")
        main_menu.append_section(None, section)
        section = Gio.Menu()
        for label, action in [("Connect Steam Account…", "win.sign-in"), ("Disconnect Steam Account", "win.sign-out")]:
            item = Gio.MenuItem.new(label, action)
            item.set_attribute_value("hidden-when", GLib.Variant("s", "action-disabled"))
            section.append_item(item)
        main_menu.append_section(None, section)
        section = Gio.Menu()
        section.append("Open Store in Steam Client", "win.client-store")
        section.append("In Memory of John Wharton", "app.dedication")
        section.append("About Superlion", "app.about")
        main_menu.append_section(None, section)
        header.pack_end(
            Gtk.MenuButton(
                icon_name="open-menu-symbolic", menu_model=main_menu, tooltip_text="Main Menu"
            )
        )

        self.sort_button = Gtk.MenuButton(
            icon_name="view-sort-descending-symbolic", tooltip_text="Sort and Group"
        )
        header.pack_end(self.sort_button)
        self._group_installed_item_allowed = False

        self.library = LibraryView(self)
        self.search_bar = self.library.search_bar
        self.search_bar.set_key_capture_widget(self)
        self.search_bar.bind_property(
            "search-mode-enabled",
            self.search_button,
            "active",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE,
        )
        self.sidebar_button = Gtk.ToggleButton(
            icon_name="sidebar-show-symbolic", tooltip_text="Show Sidebar"
        )
        self.split = Adw.OverlaySplitView(sidebar=self.library.sidebar)
        # Whether the user wants the sidebar open in the Library on a wide window.
        # Kept separately because the Store and narrow windows hide it temporarily.
        self._sidebar_wanted = True
        self._sidebar_changing = False
        self.split.connect("notify::show-sidebar", self._on_sidebar_toggled)
        self.library.split = self.split
        self.split.bind_property(
            "show-sidebar",
            self.sidebar_button,
            "active",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE,
        )
        # The sidebar button goes first, so the search and cart buttons are re-packed after it.
        header.remove(self.search_button)
        header.remove(self.cart_button)
        for button in (self.sidebar_button, self.search_button, self.cart_button):
            header.pack_start(button)
        sidebar_breakpoint = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 760sp"))
        sidebar_breakpoint.add_setter(self.split, "collapsed", True)
        sidebar_breakpoint.connect("apply", lambda *_: self._show_sidebar(False))
        sidebar_breakpoint.connect("unapply", lambda *_: self._restore_sidebar())
        self.add_breakpoint(sidebar_breakpoint)
        self._rebuild_view_menu()

        self.view_stack.add_titled_with_icon(
            self.library, "library", "Library", "applications-games-symbolic"
        )

        self.store_view = StoreView(self)
        self.view_stack.add_titled_with_icon(
            self.store_view, "store", "Store", "superlion-store-symbolic"
        )
        self.downloads_view = DownloadsView(self)
        self.downloads_view.page = self.view_stack.add_titled_with_icon(
            self.downloads_view, "downloads", "Downloads", "folder-download-symbolic"
        )
        self.downloads_view.set_visible_section(False)  # Keeps the badge up to date.
        self.view_stack.connect("notify::visible-child-name", self._on_section_changed)

        toolbar = Adw.ToolbarView(content=self.view_stack)
        toolbar.add_top_bar(header)
        toolbar.add_bottom_bar(switcher_bar)
        self.split.set_content(toolbar)
        return Adw.NavigationPage(child=self.split, title="Superlion", tag="main")

    def _restore_sidebar(self):
        self._show_sidebar(self._sidebar_wanted and self.view_stack.get_visible_child_name() != "downloads")

    def _show_sidebar(self, show):
        # Not recorded as the user's choice.
        self._sidebar_changing = True
        self.split.set_show_sidebar(show)
        self._sidebar_changing = False

    def _on_sidebar_toggled(self, split, _pspec):
        # Only the user's own toggles in the Library or Store on a wide window count as a choice.
        with_sidebar = self.view_stack.get_visible_child_name() != "downloads"
        if not self._sidebar_changing and with_sidebar and not split.get_collapsed():
            self._sidebar_wanted = split.get_show_sidebar()

    def _on_section_changed(self, *_):
        section = self.view_stack.get_visible_child_name()
        in_library, in_store = section == "library", section == "store"
        self.search_button.set_visible(in_library)
        self.sort_button.set_visible(in_library)
        self.sidebar_button.set_visible(in_library or in_store)
        if in_library or in_store:
            self.split.set_sidebar(self.library.sidebar if in_library else self.store_view.sidebar)
        if not (in_library or in_store):
            self._show_sidebar(False)
        elif not self.split.get_collapsed():
            self._show_sidebar(self._sidebar_wanted)
        self.cart_button.set_visible(in_store)
        # Typing searches the Library only; the Store has its own search entry.
        self.search_bar.set_key_capture_widget(self if in_library else None)
        if not in_library:
            self.search_bar.set_search_mode(False)
        if in_store:
            self.store_view.load()
        self.downloads_view.set_visible_section(section == "downloads")

    def _rebuild_view_menu(self):
        menu = Gio.Menu()
        sort = Gio.Menu()
        for label, mode in (("Name", "name"), ("Size", "size"), ("Last Played", "last_played"),
                            ("Release Date", "release_date")):
            sort.append(label, f"win.sort::{mode}")
        menu.append_section("Sort By", sort)
        group = Gio.Menu()
        group.append("None", "win.group::none")
        for mode, label in GROUP_TITLES.items():
            if mode == "installed" and not self._group_installed_item_allowed:
                continue
            group.append(label, f"win.group::{mode}")
        menu.append_section("Group By", group)
        self.sort_button.set_menu_model(menu)

    def open_game(self, game):
        self.nav.push(GameDetailsPage(self, game))

    def set_config(self, config):
        self.config = config
        pending.use_account(config)
        self._remove_legacy_sign_in()
        self.api_key = ""
        if config is None:
            self._update_sign_in_state()
        if config and sunshine.kind():
            sunshine.set_output(config.stream_display)
            if config.stream_display and config.stream_display_off:
                try:
                    display.turn_off(config.stream_display)
                except GLib.Error:
                    pass  # Not running under GNOME.
        self.reload()
        if config:
            # Looked up in the background: a locked keyring waits for its unlock prompt.
            def loaded(key, _error):
                if self.config is not config:
                    return
                self.api_key = key or ""
                self._update_sign_in_state()
                if self.api_key:
                    self._load_owned()

            auth.run_async(auth.load_key, loaded)

    def _remove_legacy_sign_in(self):
        """Delete what the QR sign-in of earlier versions left behind, once."""
        marker = config_mod.data_dir() / "legacy-sign-in-removed"
        if marker.exists():
            return
        auth.remove_legacy_sign_in()
        clear_sign_in()  # Clears the store cookie that sign-in created.
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()

    def update_setup_banner(self):
        self._show_problems(self.config.problems() if self.config else [])

    def _show_problems(self, problems):
        self.setup_banner.set_title(problems[0] if problems else "")
        self.setup_banner.set_revealed(bool(problems))

    def reload(self):
        if self.config is None:
            self.library.set_games([])
            return
        self._apply_pending_if_closed()
        self.library.refresh_sidebar()
        config = self.config
        self._reload_serial += 1
        serial = self._reload_serial

        # Read in the background: a network or sleeping drive can take minutes to answer.
        def scan():
            installed = library.load_installed(config) + library.load_shortcuts(config) if config.root.is_dir() else []
            return config.problems(), installed

        def done(result, error):
            if serial != self._reload_serial or self.config is not config:
                return  # A newer reload or another configuration took over.
            if error:
                self.toast(f"The library could not be read: {getattr(error, 'strerror', None) or error}")
                return
            problems, self.installed = result
            self._show_problems(problems)
            self._load_owned()

        auth.run_async(scan, done)

    def _load_owned(self):
        if config_mod.SCREENSHOTS and not self.api_key:
            self.owned_entries, self.family_entries = owned.SAMPLE_GAMES, []
            self._show_games()
            return
        steamid = auth.steamid64(self.config)
        self.owned_entries = owned.load_cached(steamid) if self.api_key else []
        self.family_entries = owned.load_cached(steamid, "family") if self.api_key else []
        self._show_games()
        if self.api_key:
            self._refresh_owned()
            self._refresh_family()

    def _show_games(self):
        installed_ids = {g.props.appid for g in self.installed}
        owned_ids = {int(e.get("appid", 0)) for e in self.owned_entries}
        entries = self.owned_entries + [e for e in self.family_entries if e["appid"] not in owned_ids]
        games = self.installed + owned.to_games(self.config, entries, installed_ids)
        # Removals waiting for Steam to close are shown as if already written.
        games = [g for g in games if not (g.props.non_steam and pending.get(g.props.appid).get("remove"))]
        library.apply_metadata(games, self._appinfo())
        GLib.idle_add(lambda: (self.downloads_view.refresh(), GLib.SOURCE_REMOVE)[-1])  # Covers show download state.
        for game in games:
            # Names waiting for Steam to close are shown as if already written.
            waiting = pending.get(game.props.appid).get("name") if game.props.non_steam else None
            if waiting:
                game.props.name = waiting
        for game in games:
            if not game.props.non_steam:
                game.props.store_appid = game.props.appid
        self._match_shortcuts([g for g in games if g.props.non_steam])
        self.library.set_games(games)
        self.store_view.sort_genres(games)

    def _appinfo(self):
        """Steam's app metadata if already loaded, otherwise {} while it loads in the background."""
        known = appinfo.peek(self.config.root)
        if known is not None:
            return known
        if not self._appinfo_loading:
            self._appinfo_loading = True
            root = self.config.root

            def done(apps, _error):
                self._appinfo_loading = False
                if apps is None or self.config is None or self.config.root != root:
                    return
                games = list(self.library.store)
                library.apply_metadata(games, apps)
                self.library.changed()
                self.store_view.sort_genres(games)
                self.downloads_view.refresh()

            auth.run_async(lambda: appinfo.load(root), done)
        return {}

    def _match_shortcuts(self, shortcuts):
        # Nothing is written to Steam, and custom artwork always takes priority.
        if not shortcuts:
            return
        region = self.store_region
        known = self._appinfo()

        def work():
            matches = steam_match.match_games(shortcuts, region)
            metadata = {}
            for steam_appid in set(matches.values()) - {0}:
                if steam_appid in known:
                    metadata[steam_appid] = known[steam_appid]
                else:
                    try:
                        metadata[steam_appid] = steam_match.store_metadata(steam_appid, region)
                    except Exception:  # Offline or rate-limited; artwork and matching still apply.
                        pass
            return matches, metadata

        def done(result, error):
            if error or not result:
                return
            matches, metadata = result
            for game in shortcuts:
                self.apply_store_match(game, matches.get(game.props.appid, 0), metadata)
            self.library.changed()

        auth.run_async(work, done)

    def open_match_dialog(self, game):
        from .match_dialog import MatchDialog

        dialog = MatchDialog(self, game)
        dialog.connect("chosen", lambda _d, appid: self.set_store_match(game, appid))
        dialog.present(self)

    def set_store_match(self, game, steam_appid):
        steam_match.set_override(game.props.appid, steam_appid)
        # Drop artwork that came from the previous match; custom artwork is kept.
        art = library.find_art(self.config.root, self.config.userdata, game.props.appid)
        for kind in library.ART_LABELS:
            game.set_property(kind, art[kind])
        game.props.release_date, game.props.genres, game.props.vr = 0, [], 0
        region = self.store_region
        known = self._appinfo()

        def done(info, _error):
            self.apply_store_match(game, steam_appid, {steam_appid: info} if info else None)
            self.library.changed()
            if steam_appid:
                self._use_steam_artwork(game, steam_appid)
            page = self.nav.get_visible_page()
            if getattr(page, "game", None) is game:
                self.nav.pop()
                self.open_game(game)

        def fetch():
            if not steam_appid:
                return None
            return known.get(steam_appid) or steam_match.store_metadata(steam_appid, region)

        auth.run_async(fetch, done)
        self.toast("Match removed" if not steam_appid else "Matched to the Steam store")

    def _use_steam_artwork(self, game, steam_appid):
        def download():
            return {kind: owned.download_steam_art(steam_appid, kind) for kind in library.ART_LABELS}

        def done(paths, error):
            if error or not paths:
                return
            available = {kind: path for kind, path in paths.items() if path}
            custom = [k for k in available if library.custom_art(self.config, game.props.appid, k)]
            filled = [k for k in available if k not in custom]
            for kind in filled:
                self.set_artwork(game, kind, available[kind], quiet=True)
            if filled:
                self.toast(f"Steam artwork added to {game.props.name}")
            if custom:
                self._ask_replace_artwork(game, {k: available[k] for k in custom})

        auth.run_async(download, done)

    def _ask_replace_artwork(self, game, replacements):
        labels = [library.ART_LABELS[k].lower() for k in replacements]
        listed = labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]
        dialog = Adw.AlertDialog(
            heading="Replace Custom Artwork?",
            body=(
                f"“{game.props.name}” already has a custom {listed}. Replace "
                f"{'it' if len(labels) == 1 else 'them'} with the original Steam artwork?"
            ),
        )
        dialog.add_response("keep", "Keep Mine")
        dialog.add_response("replace", "Use Steam's")
        dialog.set_response_appearance("replace", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("replace")
        dialog.set_close_response("keep")

        def on_response(_dialog, response):
            if response == "replace":
                for kind, path in replacements.items():
                    self.set_artwork(game, kind, path, quiet=True)
                self.toast(f"Steam artwork used for {game.props.name}")

        dialog.connect("response", on_response)
        dialog.present(self)

    def apply_store_match(self, game, steam_appid, metadata=None):
        game.props.store_appid = steam_appid
        info = (metadata or {}).get(steam_appid)
        if info:
            game.props.release_date = info.get("release", 0)
            game.props.genres = info.get("genres", [])
            game.props.vr = info.get("vr", 0)
        if steam_appid:
            for kind in library.ART_LABELS:
                owned.ensure_art(game, kind, source_appid=steam_appid)

    def _refresh_owned(self):
        # Falls back to the store's list when the Web API returns nothing.
        key, steamid = self.api_key, auth.steamid64(self.config)

        def done(entries, error):
            if key != self.api_key:
                return  # Disconnected while loading.
            if isinstance(error, auth.AuthError):
                self.toast("Valve no longer accepts your Steam Web API key. Connect your Steam account again.")
                return
            if error:
                self.toast("Your owned games could not be updated. Showing saved results.")
                return
            if entries:
                self.owned_entries = entries
                self._show_games()
            else:
                self._owned_from_store()

        auth.run_async(lambda: owned.fetch(key, steamid), done)

    def _owned_from_store(self):
        from .store_owned import fetch_owned_appids, owned_entries

        def done(appids, other_account):
            if other_account:
                self.toast("The Steam store here is signed in to another account, so its games were not used")
            if not appids:
                return  # Not signed in to the Steam website here; installed games still show.
            entries = owned_entries(appids, self.config.root)
            owned.save_cache(entries, auth.steamid64(self.config))
            self.owned_entries = entries
            self._show_games()

        fetch_owned_appids(auth.steamid64(self.config), done)

    def _refresh_family(self):
        from .store_owned import fetch_family_entries

        key = self.api_key

        def done(entries):
            if entries is None or key != self.api_key:
                return  # Not signed in to the Steam website here, or disconnected.
            owned.save_cache(entries, auth.steamid64(self.config), "family")
            self.family_entries = entries
            self._show_games()

        fetch_family_entries(auth.steamid64(self.config), done)

    @property
    def store_region(self):
        if self.config is not None and not self.config.region_auto and self.config.region:
            return self.config.region
        return self.account_country or locale_country() or "GB"

    def _load_account_country(self):
        key = self.api_key
        if not key:
            self.account_country = ""
            return
        steamid = auth.steamid64(self.config)

        def done(country, error):
            if key == self.api_key and not error and country and country != self.account_country:
                self.account_country = country
                self.store_view.load(force=True)  # Show prices in the account's currency.

        auth.run_async(lambda: auth.account_country(key, steamid), done)

    def _update_sign_in_state(self):
        signed_in = bool(self.api_key)
        self.lookup_action("sign-in").set_enabled(not signed_in)
        self.lookup_action("sign-out").set_enabled(signed_in)
        self.library.signed_in = signed_in or config_mod.SCREENSHOTS
        self.library.refresh_sidebar()
        self._load_account_country()

    def sign_in(self, parent=None):
        dialog = SteamKeyDialog(self)
        dialog.connect("signed-in", lambda _d: self._on_connected())
        dialog.present(parent or self)
        return dialog

    def _on_connected(self):
        self.api_key = auth.load_key()
        self._update_sign_in_state()
        self.reload()

    def sign_out(self):
        # The Steam website sign-in is separate and stays.
        auth.clear_key()
        owned.clear_cache()
        self.api_key = ""
        self._update_sign_in_state()
        self.reload()

    def _collections_changed(self):
        self.library.refresh_sidebar()
        self.library.changed()
        page = self.nav.get_visible_page()
        if hasattr(page, "_update_collections_row"):
            page._update_collections_row()

    def set_collection_member(self, collection_id, appid, member):
        collection = self.library.collections.get(collection_id)
        if collection is not None and collection.source == "steam":
            game_collections.set_steam_member(collection.steam_id, appid, member)
            self.queue_steam_sync()
        else:
            game_collections.set_member(collection_id, appid, member)
        self._collections_changed()

    def rename_game(self, game):
        def rename(name, steam_appid):
            game.props.name = name
            pending.add(game.props.appid, {"name": name})
            if steam_control.is_running(self.config):
                self.update_pending()
            elif not self._hold_for_mover():
                try:
                    pending.apply_now(self.config)
                except (OSError, ValueError) as error:
                    self.toast(f"The new name could not be saved: {error}")
                self.update_pending()
            self.library.changed()  # Re-sort and re-filter under the new name.
            page = self.nav.get_visible_page()
            if getattr(page, "game", None) is game:
                page.set_title(name)
            if steam_appid and steam_appid != game.props.store_appid:
                self.set_store_match(game, steam_appid)

        from .rename_dialog import ask_game_name

        ask_game_name(self, game, rename)

    def set_hidden(self, game, hidden):
        game_collections.set_steam_member("hidden", game.props.appid, hidden)
        self.queue_steam_sync(quiet=True)
        self._collections_changed()
        self.toast(f"{game.props.name} {'hidden' if hidden else 'shown again'}")

    def hide_games(self, games):
        for game in games:
            game_collections.set_steam_member("hidden", game.props.appid, True)
        self.queue_steam_sync(quiet=True)
        self._collections_changed()
        self.toast(f"{games[0].props.name} hidden" if len(games) == 1 else f"{len(games)} games hidden")

    def add_games_to_collection(self, games, collection_id):
        collection = self.library.collections.get(collection_id)
        if collection is None:
            return
        for game in games:
            if collection.source == "steam":
                game_collections.set_steam_member(collection.steam_id, game.props.appid, True)
            else:
                game_collections.set_member(collection_id, game.props.appid, True)
        if collection.source == "steam":
            self.queue_steam_sync(quiet=True)
        self._collections_changed()
        what = games[0].props.name if len(games) == 1 else f"{len(games)} games"
        self.toast(f"{what} added to “{collection.name}”")

    def set_favourite(self, game, favourite):
        game_collections.set_steam_member("favorite", game.props.appid, favourite)
        self.queue_steam_sync()
        self._collections_changed()

    def queue_steam_sync(self, quiet=False):
        # Unlike sync_collections, this never sends Superlion's own collections and never asks.
        pending.add_collections_sync(include_own=False)
        if self._hold_for_mover(quiet):
            return
        if steam_control.is_running(self.config):
            self.update_pending()
            return
        try:
            pending.apply_now(self.config)
        except (OSError, ValueError) as error:
            self.toast(f"Steam's collections could not be updated: {error}")
        self.update_pending()

    def _ask_name(self, heading, body, confirm, initial, callback):
        dialog = Adw.AlertDialog(heading=heading, body=body)
        entry = Gtk.Entry(text=initial, activates_default=True)
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("confirm", confirm)
        dialog.set_response_appearance("confirm", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("confirm")
        dialog.set_close_response("cancel")
        entry.connect("changed", lambda e: dialog.set_response_enabled("confirm", bool(e.get_text().strip())))
        dialog.set_response_enabled("confirm", bool(initial.strip()))

        def on_response(_dialog, response):
            name = entry.get_text().strip()
            if response == "confirm" and name:
                callback(name)

        dialog.connect("response", on_response)
        dialog.present(self)
        dialog.set_focus(entry)
        entry.select_region(0, -1)

    def new_collection(self, game=None):
        def create(name):
            collection = game_collections.create(name)
            if game is not None:
                game_collections.set_member(collection.id, game.props.appid, True)
            self._collections_changed()
            self.toast(f"Created “{name}”")

        body = f"“{game.props.name}” will be added to it." if game else "Add games by right-clicking them."
        self._ask_name("New Collection", body, "Create", "", create)

    def rename_collection(self, collection_id):
        collection = self.library.collections.get(collection_id)
        if collection is None:
            return

        steam = collection.source == "steam"

        def rename(name):
            if steam:
                game_collections.rename_steam(collection.steam_id, name)
            else:
                game_collections.rename(collection_id, name)
            self.library.refresh_sidebar()
            if steam:
                self.queue_steam_sync()  # Steam's own collections change only through a sync.

        body = "The new name is written to Steam now, or when Steam next closes if it is running." if steam else ""
        self._ask_name("Rename Collection", body, "Rename", collection.name, rename)

    def delete_collection(self, collection_id):
        collection = self.library.collections.get(collection_id)
        if collection is None:
            return
        steam = collection.source == "steam"
        body = "The games stay in your library."
        if steam:
            body += " The collection is removed from Steam, and from your other devices, when it syncs."
        elif collection.steam_id:
            body += " The collection is also removed from Steam the next time collections are synced."
        dialog = Adw.AlertDialog(heading=f"Delete “{collection.name}”?", body=body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("cancel")

        def on_response(_dialog, response):
            if response == "delete":
                if steam:
                    game_collections.delete_steam(collection.steam_id)
                else:
                    game_collections.delete(collection_id)
                self.library.refresh_sidebar()
                self.library.changed()
                if steam:
                    self.queue_steam_sync()

        dialog.connect("response", on_response)
        dialog.present(self)

    def sync_collections(self):
        self.write_to_steam(
            pending.add_collections_sync,
            saved_message="Collections synced. Steam uploads them to Steam Cloud when it next starts.",
            later_label="Sync When Steam Closes",
            reason="Steam keeps collections in memory and overwrites changes made while it is running.",
        )

    def find_game(self, appid):
        store = self.library.store
        for i in range(store.get_n_items()):
            game = store.get_item(i)
            if game.props.appid == appid:
                return game
        return None

    def open_store_app(self, appid, name=""):
        self.nav.push(StoreAppPage(self, appid, name))

    def open_web(self, url, title="Steam Store"):
        self.nav.push(SteamWebPage(self, url, title))

    def launch(self, uri, message):
        if self.steam_held():
            return
        try:
            steam_control.open_uri(self.config, uri)
            self.toast(message)
        except GLib.Error as error:
            self.toast(f"Steam could not be opened: {error.message}")

    def open_website(self, url):
        Gtk.UriLauncher(uri=url).launch(self, None, self._launched)

    def _launched(self, launcher, result):
        try:
            launcher.launch_finish(result)
        except GLib.Error as error:
            if not error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                self.toast(f"It could not be opened: {error.message}")

    def refresh_updates(self):
        if self.config:
            library.apply_metadata(self.installed, self._appinfo())

    def edit_launch_options(self, game):
        appid = game.props.appid
        options = pending.get(appid).get("launch_options")
        if options is None:
            try:
                options = steam_settings.read_launch_options(self.config, appid)
            except OSError:
                options = ""
        LaunchOptionsEditor(self, options, game_name=game.props.name, appid=appid).present(self)

    def set_in_sunshine(self, game, add):
        name = game.props.name
        try:
            restarted = sunshine.add(self.config, game) if add else sunshine.remove(game)
        except OSError as error:
            self.toast(f"{name} could not be {'added to' if add else 'removed from'} Sunshine: {error.strerror}")
            return
        if restarted or not sunshine.is_running():
            self.toast(f"{name} {'added to' if add else 'removed from'} Sunshine")
        elif add:
            self.toast(f"{name} added. Restart Sunshine after this stream to see it in Moonlight.")
        else:
            self.toast(f"{name} removed. Restart Sunshine after this stream to remove it from Moonlight.")

    def add_to_launcher(self, game):
        name = game.props.name

        def done(_path, error):
            if error:
                self.toast(f"{name} could not be added to the launcher: {getattr(error, 'strerror', None) or error}")
            else:
                self.toast(f"{name} added to the launcher")

        auth.run_async(lambda: launcher.add(self.config, game), done)

    def open_artwork_picker(self, game, kind):
        from .artwork_picker import ArtworkPicker

        picker = ArtworkPicker(self, game, kind)
        if kind == "icon":
            picker.connect("chosen", lambda _p, path: self.set_launcher_icon(game, path))
        else:
            picker.connect("chosen", lambda _p, path: self.set_artwork(game, kind, path))
        picker.present(self)

    def set_launcher_icon(self, game, source):
        def done(changed, error):
            if error:
                self.toast(f"The icon could not be saved: {getattr(error, 'strerror', None) or error}")
            elif changed:
                self.toast("Icon updated")
            else:
                self.toast("Icon saved for the launcher")

        auth.run_async(lambda: launcher.set_icon(game, source), done)

    def set_artwork(self, game, kind, source, quiet=False):
        try:
            target = str(library.set_custom_art(self.config, game.props.appid, kind, source))
        except OSError as error:
            self.toast(f"The image could not be saved: {error.strerror}")
            return
        images.forget(target)
        # Clear first so covers and banners reload even when the file name is unchanged.
        game.set_property(kind, "")
        game.set_property(kind, target)
        page = self.nav.get_visible_page()
        if getattr(page, "game", None) is game and hasattr(page, "refresh_artwork"):
            page.refresh_artwork(kind)
        if not quiet:
            self.toast(f"{library.ART_LABELS[kind]} updated")

    def launch_mod_manager(self, manager):
        if manager.is_app:
            app = mod_managers.app_info(manager)
            if app is None:
                self.toast(f"{manager.name} is no longer installed")
                return
            try:
                app.launch([], self.get_display().get_app_launch_context())
                self.toast(f"Opening {manager.name}")
            except GLib.Error as error:
                self.toast(f"{manager.name} could not be opened: {error.message}")
            return
        game = self.find_game(manager.shortcut_appid)
        if game is None:
            self.toast(f"{manager.name} is no longer in your Steam library")
            return
        self.launch(game.run_uri, f"Opening {manager.name}")

    def add_app_mod_manager(self):
        from .app_chooser import AppChooser

        def chosen(_dialog, desktop_id, name):
            mod_managers.add(f"app:{desktop_id}", name)
            self.library.refresh_sidebar()
            self.library.changed()
            self.toast(f"{name} added as a mod manager")

        dialog = AppChooser()
        dialog.connect("chosen", chosen)
        dialog.present(self)

    def set_mod_manager_shortcut(self, game, is_manager):
        mod_managers.set_shortcut(game.props.appid, game.props.name, is_manager)
        self.library.refresh_sidebar()
        self.library.changed()

    def add_to_steam(self, paths):
        if self.config is None or self.config.problems():
            self.toast("Finish setting up Superlion before adding programs to Steam")
            return
        from .add_shortcut import AddShortcutDialog

        dialog = AddShortcutDialog(self, paths)
        dialog.connect("add", lambda _d, changes: self.apply_settings(changes, reload=True))
        dialog.present(self)

    def open_folder(self, path):
        Gtk.FileLauncher(file=Gio.File.new_for_path(str(path))).launch(self, None, self._launched)

    def run_protontricks(self, game):
        try:
            protontricks.run(self.config, game.props.appid)
        except OSError as error:
            self.toast(f"Protontricks could not be started: {error.strerror}")

    def open_client_store(self):
        if self.steam_held():
            return
        try:
            steam_control.open_uri(self.config, "steam://store")
        except GLib.Error as error:
            self.toast(f"Steam could not be opened: {error.message}")

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(use_markup=False, title=text))

    def run_setup(self, first_run=False):
        if self.moving:
            self.toast(f"Setup can be run once the {self.mover.what} finishes")
            return
        start = self.config or config_mod.detect()
        wizard = SetupWizard(start, self, first_run=first_run)
        wizard.connect("finished", self._on_setup_finished)
        wizard.present(self)

    def _on_setup_finished(self, wizard):
        config_mod.save(wizard.result)
        self.set_config(wizard.result)
        if wizard.result.start_steam:
            steam_control.start_if_needed(wizard.result)

    def update_pending(self, watch=True):
        count = pending.count()
        if count and pending.only_tools_waiting():
            self.pending_banner.set_title("Steam will find your changed Proton builds when it restarts")
        elif count:
            self.pending_banner.set_title(
                f"{count} change{'s' if count != 1 else ''} will be written to Steam when it closes"
            )
        self.pending_banner.set_revealed(bool(count))
        if watch and count and not self._pending_watch:
            self._pending_watch = GLib.timeout_add_seconds(5, self._on_pending_watch)

    @property
    def moving(self):
        return self.mover.busy

    def steam_held(self):
        if self.moving:
            if self.mover.was_running:
                self.toast(f"Steam starts when the {self.mover.what} finishes")
            else:
                self.toast(f"Steam can be started once the {self.mover.what} finishes")
        return self.moving

    def _hold_for_mover(self, quiet=False):
        # Steam is closed during a move, but its files must not change until the move finishes.
        if self.moving:
            self.update_pending(watch=False)
            if not quiet:
                self.toast(f"Saved. Steam gets this when the {self.mover.what} finishes.")
        return self.moving

    def ask_quit(self):
        several = len(self.mover.jobs) > 1
        if self.mover.what == "move" and several:
            heading = "Games Are Being Moved"
            body = ("Quitting stops after the game being moved now. If it is still being copied, it stays "
                    "where it was. Games already moved stay in their new library. If Steam has not yet closed, "
                    "nothing is moved.")
        elif self.mover.what == "move":
            heading = "A Game Is Being Moved"
            body = ("If it is still being copied, quitting stops the copy and it stays where it was. "
                    "If Steam has not yet closed, nothing is moved. Otherwise the move finishes first.")
        elif several:
            heading = "Games Are Being Uninstalled"
            body = ("Quitting stops once the game being uninstalled now is removed. The rest stay installed. "
                    "If Steam has not yet closed, nothing is removed.")
        else:
            heading = "A Game Is Being Uninstalled"
            body = "Superlion quits once the game is removed. If Steam has not yet closed, nothing is removed."
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("quit", "Quit")
        dialog.set_response_appearance("quit", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(_dialog, response):
            if response != "quit" or self._quitting:
                return
            if not self.moving:
                self.get_application().quit()
                return
            self._quitting = True
            self.mover.connect("finished", lambda *_: self.get_application().quit())
            self.mover.cancel()

        dialog.connect("response", on_response)
        dialog.present(self)

    def _on_close_request(self, _window):
        if self.moving:
            self.ask_quit()
            return True
        return False

    def _on_pending_watch(self):
        if self.relaunching or self.moving:
            return GLib.SOURCE_CONTINUE
        if self._apply_pending_if_closed() and pending.count():
            return GLib.SOURCE_CONTINUE
        self._pending_watch = 0
        return GLib.SOURCE_REMOVE

    def _apply_pending_if_closed(self):
        if self.moving:
            return True
        try:
            applied = pending.apply_if_closed(self.config)
        except Exception as error:  # A corrupt Steam file must not stop the library loading.
            # Stop watching so the toast is not repeated; the next reload or change retries.
            self.toast(f"Waiting changes could not be saved: {getattr(error, 'strerror', None) or error}")
            self.update_pending(watch=False)
            return False
        if applied:
            self.toast("Steam closed, so your waiting changes were written to Steam")
            self.library.refresh_sidebar()
        self.update_pending()
        return True

    def apply_game_settings(self, appid, changes, on_applied=None, parent=None):
        # on_applied(changes) runs once they are saved or queued for when Steam closes.
        self.apply_settings({appid: changes}, on_applied and (lambda: on_applied(changes)), parent)

    def apply_settings(self, changes, on_applied=None, parent=None, reload=False):
        # changes is {appid: settings}; reload is for changes that add games.
        def queue():
            # Queue first so older queued values for these games cannot overwrite these.
            for appid, game_changes in changes.items():
                pending.add(appid, game_changes)

        self.write_to_steam(queue, on_applied, parent, reload)

    def write_to_steam(self, queue, on_applied=None, parent=None, reload=False,
                       saved_message="Settings saved", later_label="Apply When Steam Closes",
                       start=False,
                       reason="Steam keeps these settings in memory and overwrites any changes made "
                              "while it is running."):
        # queue() adds the changes to pending. Steam closed: write now. Steam running with no
        # games under it: restart it without asking. Otherwise ask, naming what would close.
        # start: when Steam was closed, start it hidden after writing (a restart already does).
        if self.moving:
            queue()
            if on_applied:
                on_applied()
            self._hold_for_mover()
            return
        if not steam_control.is_running(self.config):
            queue()
            try:
                pending.apply_now(self.config)
            except (OSError, ValueError) as error:
                self.toast(f"The changes could not be saved: {getattr(error, 'strerror', None) or error}")
                self.update_pending()
                return
            if on_applied:
                on_applied()
            self.library.refresh_sidebar()
            self.update_pending()
            self.toast(saved_message)
            if start:
                steam_control.start(self.config)
            if reload:
                self.reload()
            return

        running = steam_control.running_games()
        if not running:
            queue()
            if on_applied:
                on_applied()
            self.relaunch_steam(reload=reload, message="Restarting Steam to apply your changes")
            return

        dialog = Adw.AlertDialog(
            heading="Steam Must Be Closed",
            body=f"{reason} {will_close_text(self.running_game_names(running))}",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("later", later_label)
        dialog.add_response("relaunch", "Relaunch Steam Now")
        dialog.set_response_appearance("relaunch", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("relaunch")
        dialog.set_close_response("cancel")

        def on_response(_dialog, response):
            if response == "cancel":
                return
            queue()
            if on_applied:
                on_applied()
            if response == "relaunch":
                self.relaunch_steam(reload=reload)
            else:
                self.update_pending()

        dialog.connect("response", on_response)
        dialog.present(parent or self)

    def running_game_names(self, appids):
        games = [self.find_game(appid) for appid in appids]
        names = [game.props.name for game in games if game]
        unknown = len(games) - len(names)
        if unknown == 1:
            names.append("another game" if names else "a game")
        elif unknown:
            names.append(f"{unknown} other games" if names else f"{unknown} games")
        return names

    def start_updates(self, appids):
        if self.steam_held():
            return

        def queue():
            for appid in appids:
                pending.add(appid, {"start_update": True})

        self.write_to_steam(queue, saved_message="Starting updates",
                            later_label="Update When Steam Closes", start=True,
                            reason="Steam only starts updates it finds when it launches.")

    def remove_shortcut(self, game):
        appid, name = game.props.appid, game.props.name
        dialog = Adw.AlertDialog(
            heading="Remove from Library?",
            body=f"Remove {name} from your Steam library? Its files and compatibility files are kept.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("remove", "Remove")
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def queue():
            pending.replace(appid, {"remove": True})
            mod_managers.remove(f"shortcut:{appid}")
            mod_managers.link(appid, None)
            steam_match.clear_override(appid)
            game_collections.forget(appid)

        def applied():
            store = self.library.store
            for i in range(store.get_n_items()):
                if store.get_item(i) is game:
                    store.remove(i)
                    break
            self.library.update_counts()
            self.library.changed()
            if getattr(self.nav.get_visible_page(), "game", None) is game:
                self.nav.pop()

        def on_response(_dialog, response):
            if response == "remove":
                self.write_to_steam(
                    queue, applied, saved_message=f"{name} removed",
                    reason="Steam overwrites changes to its library made while it is running.",
                )

        dialog.connect("response", on_response)
        dialog.present(self)

    def install_game(self, appid, name=""):
        if self.steam_held():
            return
        install_game(self, appid, name)

    def uninstall_game(self, game):
        if self.steam_held():
            return
        appid, name = game.props.appid, game.props.name
        self.launch(f"steam://uninstall/{appid}", "Opening Steam's uninstall dialog")
        waited = 0

        def check():
            nonlocal waited
            waited += 2
            if installer.is_installed_anywhere(self.config, appid):
                return waited < 60
            if getattr(self.nav.get_visible_page(), "game", None) is game:
                self.nav.pop()
            self.reload()
            self.toast(f"{name} uninstalled")
            return GLib.SOURCE_REMOVE

        GLib.timeout_add_seconds(2, check)

    def relaunch_steam(self, reload=False, message="Closing Steam…"):
        if self.relaunching or self.steam_held():
            return
        self.relaunching = True
        self.pending_banner.set_button_label("Relaunching…")
        self.toast(message)

        def done(error):
            self.relaunching = False
            self.pending_banner.set_button_label("Relaunch Steam")
            self.toast(error or "Changes written and Steam restarted")
            self.library.refresh_sidebar()
            self.update_pending()
            if reload and not error:
                self.reload()

        steam_control.relaunch(self.config, lambda: pending.apply_now(self.config), done)

    def _attach_banners(self, *_args):
        page = self.nav.get_visible_page()
        toolbar = page.get_child() if page else None
        if isinstance(toolbar, Adw.OverlaySplitView):
            toolbar = toolbar.get_content()  # Banners belong over the content, not the sidebar.
        if not isinstance(toolbar, Adw.ToolbarView):
            return
        for banner in self.banners:
            current = banner.get_ancestor(Adw.ToolbarView)
            if current is toolbar:
                continue
            if current is not None:
                current.remove(banner)
            toolbar.add_top_bar(banner)
