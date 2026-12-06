# src/window.py
import os
import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Gtk, Adw, Gio, GLib, GObject, Pango
from catalog import get_items
from launcher import launch

class GridItem(GObject.GObject):
    name = GObject.Property(type=str, default="")
    icon_name = GObject.Property(type=str, default="")
    command = GObject.Property(type=str, default="")

    def __init__(self, name, icon_name, command):
        super().__init__()
        self.name = name
        self.icon_name = icon_name
        self.command = command

class ControlCenterWindow(Adw.ApplicationWindow):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.set_title("MDEON Control Center")
        self.set_default_size(800, 500)
        self.set_size_request(500, 500)

        css_provider = Gtk.CssProvider()
        css_provider.load_from_string("""
            scrollbar {
                min-width: 18px;
                min-height: 18px;
            }
        """)
        Gtk.StyleContext.add_provider_for_display(
            self.get_display(),
            css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        self.categories = get_items()

        # Sidebar
        self.sidebar = Gtk.ListBox()
        for cat in self.categories:
            row = Gtk.ListBoxRow()
            box = Gtk.Box(spacing=6)
            icon = Gtk.Image.new_from_icon_name(cat["icon"])
            icon.set_pixel_size(24)
            box.append(icon)
            box.append(Gtk.Label(label=cat["name"]))
            row.set_child(box)
            self.sidebar.append(row)

        # Grid model
        self.store = Gio.ListStore.new(GridItem.__gtype__)
        self.selection_model = Gtk.NoSelection(model=self.store)

        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._on_grid_setup)
        factory.connect("bind", self._on_grid_bind)

        self.grid_view = Gtk.GridView(
            model=self.selection_model,
            factory=factory,
            max_columns=5,
            min_columns=1
        )

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_child(self.grid_view)
        scrolled.set_hexpand(True)
        scrolled.set_vexpand(True)

        self.split_view = Adw.NavigationSplitView(
            sidebar=Adw.NavigationPage.new(self.sidebar, "Sidebar"),
            content=Adw.NavigationPage.new(scrolled, "Content")
        )

        header_bar = Gtk.HeaderBar()
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text("Search applications")
        self.search_entry.set_hexpand(True)
        self.search_entry.set_max_width_chars(40)
        header_bar.set_title_widget(self.search_entry)
        self.search_entry.connect("search-changed", self.on_search_changed)
        self.search_entry.connect("stop-search", self.on_search_stopped)

        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(header_bar)
        toolbar_view.set_content(self.split_view)
        toolbar_view.set_hexpand(True)
        toolbar_view.set_vexpand(True)

        self.set_content(toolbar_view)

        self.sidebar.connect("row-selected", self.on_category_selected)
        self.sidebar.select_row(self.sidebar.get_row_at_index(0))

    def on_category_selected(self, listbox, row):
        if row is None:
            return
        if self.search_entry.get_text():
            self.search_entry.set_text("")
        index = row.get_index()
        cat = self.categories[index]
        self.store.remove_all()
        for item_dict in cat["items"]:
            self.store.append(GridItem(
                item_dict["name"],
                item_dict["icon"],
                item_dict["command"]
            ))

    def on_search_changed(self, entry):
        query = entry.get_text().strip().casefold()
        self.store.remove_all()
        if not query:
            row = self.sidebar.get_selected_row()
            if row is not None:
                self.on_category_selected(self.sidebar, row)
            return

        seen_commands = set()
        for category in self.categories:
            for item_dict in category["items"]:
                searchable = " ".join((
                    item_dict["name"],
                    item_dict["command"],
                    category["name"],
                )).casefold()
                command_key = item_dict["command"].casefold()
                if query in searchable and command_key not in seen_commands:
                    seen_commands.add(command_key)
                    self.store.append(GridItem(
                        item_dict["name"],
                        item_dict["icon"],
                        item_dict["command"]
                    ))

    def on_search_stopped(self, entry):
        entry.set_text("")

    def _on_grid_setup(self, factory, list_item):
        btn = Gtk.Button()
        btn.set_size_request(140, 130)
        btn.set_halign(Gtk.Align.CENTER)
        btn.set_valign(Gtk.Align.CENTER)
        btn.set_hexpand(False)
        btn.set_vexpand(False)
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        vbox.set_homogeneous(False)
        icon = Gtk.Image()
        icon.set_pixel_size(64)
        label = Gtk.Label()
        label.set_max_width_chars(12)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.set_wrap(True)
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_justify(Gtk.Justification.CENTER)
        vbox.append(icon)
        vbox.append(label)
        btn.set_child(vbox)
        list_item.set_child(btn)

    def _on_grid_bind(self, factory, list_item):
        item = list_item.get_item()
        btn = list_item.get_child()          # the button from setup
        if btn is None:                      # defensive check
            return
        vbox = btn.get_child()
        icon = vbox.get_first_child()
        label = icon.get_next_sibling()

        if item.icon_name.startswith("/") and os.path.isfile(item.icon_name):
            icon.set_from_file(item.icon_name)
        else:
            icon.set_from_icon_name(item.icon_name)
        label.set_text(item.name)

        btn.command = item.command
        if hasattr(btn, 'click_handler_id') and btn.click_handler_id:
            btn.disconnect(btn.click_handler_id)
        btn.click_handler_id = btn.connect("clicked", self._on_grid_item_clicked)

    def _on_grid_item_clicked(self, btn):
        launch(btn.command)