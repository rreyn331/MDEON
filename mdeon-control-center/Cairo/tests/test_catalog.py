import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import catalog


class StaticCatalogTests(unittest.TestCase):
    def test_loads_catalog_from_source_checkout_layout(self):
        self.assert_loads_catalog("data")

    def test_loads_catalog_from_installed_package_layout(self):
        self.assert_loads_catalog(".")

    def assert_loads_catalog(self, catalog_directory):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_dir = Path(temporary_directory)
            source_dir = app_dir / "src"
            source_dir.mkdir()
            catalog_dir = app_dir / catalog_directory
            catalog_dir.mkdir(exist_ok=True)
            (catalog_dir / "catalog.json").write_text(json.dumps({
                "categories": [{
                    "name": "Hardware",
                    "icon": "preferences-system",
                    "items": [{
                        "name": "GParted",
                        "icon": "gparted",
                        "command": "gparted.desktop",
                        "description": "Partition editor",
                        "executable": "gparted",
                        "search_categories": "",
                    }],
                }],
            }))

            with (
                patch.object(catalog, "__file__", str(source_dir / "catalog.py")),
                patch.object(catalog, "discover_mdeon_applications", return_value={"items": []}),
                patch.object(catalog, "discover_system_settings", return_value=[]),
            ):
                items = catalog.get_items()

        self.assertEqual(items[0]["items"][0]["name"], "GParted")


if __name__ == "__main__":
    unittest.main()
