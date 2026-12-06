import json
import os
from pathlib import Path
import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Gio', '2.0')
from gi.repository import Gio

def load_static_catalog(path):
    """Load MDEON-defined items from JSON."""
    if not os.path.exists(path):
        return []
    with open(path) as f:
        data = json.load(f)
    # Ensure each item has 'command' and 'icon'
    for cat in data.get("categories", []):
        for item in cat.get("items", []):
            if "comment" in item:
                del item["comment"]   # we don't show it, but could be used as tooltip
    return data.get("categories", [])

def discover_system_settings():
    """Group visible settings and system-administration applications."""
    category_keywords = {
        "Hardware": {
            "icon": "preferences-system",
            "keywords": {"hardware", "hardwaresettings", "settings-hardware"},
        },
        "Connectivity": {
            "icon": "network-workgroup",
            "keywords": {
                "network",
                "settings-network",
                "x-gnome-networksettings",
                "bluetooth",
                "wifi",
                "wireless",
                "wwan",
                "samba",
                "zeroconf",
                "ports",
                "nettool",
            },
        },
        "Personal": {
            "icon": "user-info",
            "keywords": {
                "personal",
                "settings-personal",
                "x-gnome-personalsettings",
                "x-xfce-personalsettings",
                "x-gnome-personalizationsettings",
                "lookandfeel",
                "theme",
                "flatpak",
                "snap",
                "appimage",
                "mime",
            },
        },
        "Administration": {
            "icon": "system-config-users",
            "keywords": {
                "administration",
                "settings-system",
                "x-gnome-systemsettings",
                "system",
                "maintenance",
                "mx-maintenance",
                "recovery",
                "backup",
                "repair",
            },
        },
        "Appearance": {
            "icon": "preferences-desktop-theme",
            "keywords": {"appearance", "lookandfeel"},
        },
    }

    grouped = {
        name: {"name": name, "icon": details["icon"], "items": []}
        for name, details in category_keywords.items()
    }
    grouped["Other"] = {
        "name": "Other",
        "icon": "applications-other",
        "items": [],
    }

    apps = Gio.AppInfo.get_all()
    for app in apps:
        if not app.should_show():
            continue
        categories = {
            category.casefold()
            for category in (app.get_categories() or "").split(";")
            if category
        }
        app_name = (app.get_display_name() or "").casefold()
        app_id = (app.get_id() or "").casefold()
        if "sessionagent" in app_id:
            continue
        personal_terms = (
            "flatpak",
            "snap",
            "appimage",
            "theme",
            "appearance",
            "bash",
            "default application",
            "mime",
            "user",
            "panel",
            "nwg-look",
            "rofi",
        )
        is_personal_app = any(term in app_name or term in app_id for term in personal_terms)
        administration_terms = (
            "timeshift",
            "boot repair",
            "mx boot repair",
            "mx date",
            "mx time",
            "mx user",
            "mx cleanup",
            "mx fix gpg",
            "gpg",
            "backup",
            "maintenance",
            "cleanup",
            "recovery",
            "rescue",
            "repair",
        )
        is_administration_app = any(term in app_name or term in app_id for term in administration_terms)
        if "settings" not in categories and not is_administration_app and not is_personal_app:
            continue

        group_name = next(
            (
                name
                for name, details in category_keywords.items()
                if categories & details["keywords"]
            ),
            "Administration"
            if is_administration_app
            else "Personal"
            if is_personal_app
            else "Other",
        )
        icon = app.get_icon()
        grouped[group_name]["items"].append({
            "name": app.get_display_name(),
            "icon": icon.to_string() if icon else "applications-system",
            "command": app.get_id(),
        })

    result = [category for category in grouped.values() if category["items"]]
    for category in result:
        category["items"].sort(key=lambda item: item["name"].casefold())
    return result

def discover_mdeon_applications():
    """Return installed MDEON applications, excluding this control center."""
    control_center_id = "io.mdeon.ControlCenter.desktop"
    items = []
    seen_ids = set()

    for app in Gio.AppInfo.get_all():
        if not app.should_show():
            continue
        app_id = app.get_id()
        if not app_id or app_id.casefold() == control_center_id.casefold():
            continue
        if app_id.casefold() in seen_ids:
            continue

        name = app.get_display_name() or ""
        executable = app.get_executable() or ""
        if not any(
            "mdeon" in value.casefold()
            for value in (app_id, name, executable)
        ):
            continue

        icon = app.get_icon()
        items.append({
            "name": name or app_id,
            "icon": icon.to_string() if icon else "applications-other",
            "command": app_id,
        })
        seen_ids.add(app_id.casefold())

    items.sort(key=lambda item: item["name"].casefold())
    return {
        "name": "MDEON Desktop",
        "icon": "emblem-system",
        "items": items,
    }

def get_items():
    """Return unified list of categories."""
    app_dir = Path(__file__).resolve().parent.parent
    static_paths = (
        app_dir / "data" / "catalog.json",
        app_dir / "catalog.json",
    )
    static_path = next((path for path in static_paths if path.is_file()), static_paths[0])
    static_cats = load_static_catalog(static_path)

    mdeon_category = discover_mdeon_applications()
    final = [mdeon_category] if mdeon_category["items"] else []

    final.extend(static_cats)
    for auto_category in discover_system_settings():
        existing = next(
            (category for category in final if category["name"] == auto_category["name"]),
            None,
        )
        if existing:
            existing["items"].extend(auto_category["items"])
        else:
            final.append(auto_category)

    seen_commands = set()
    seen_names = set()
    for category in final:
        unique_items = []
        for item in category["items"]:
            command_key = item["command"].casefold()
            name_key = item["name"].casefold()
            if command_key in seen_commands or name_key in seen_names:
                continue
            seen_commands.add(command_key)
            seen_names.add(name_key)
            unique_items.append(item)
        category["items"] = unique_items
        category["items"].sort(key=lambda item: item["name"].casefold())

    final = [category for category in final if category["items"]]
    return final