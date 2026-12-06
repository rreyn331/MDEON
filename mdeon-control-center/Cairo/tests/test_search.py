import unittest

from window import ControlCenterWindow


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.window = ControlCenterWindow.__new__(ControlCenterWindow)
        self.window.categories = [{
            "name": "System Tools",
            "items": [
                {
                    "name": "Snapshot Tool",
                    "icon": "snapshot-tool",
                    "command": "snapshot.desktop",
                    "description": "Capture screenshots and save images",
                    "executable": "snapshot",
                    "search_categories": "System Tools Graphics",
                },
                {
                    "name": "Backup Manager",
                    "icon": "backup",
                    "command": "backup.desktop",
                    "description": "Manage system backups",
                    "executable": "backup-manager",
                    "search_categories": "System Tools",
                },
                {
                    "name": "File Manager",
                    "icon": "folder",
                    "command": "files.desktop",
                    "description": "Organize backup files",
                    "executable": "file-manager",
                    "search_categories": "System Tools",
                },
            ],
        }]

    def search(self, query):
        self.window.search_query = query
        return self.window._get_search_results()

    def test_matches_multiple_terms_in_description(self):
        results = self.search("save images")

        self.assertEqual([item["name"] for item in results], ["Snapshot Tool"])

    def test_name_matches_rank_above_description_matches(self):
        results = self.search("backup")

        self.assertEqual(
            [item["name"] for item in results],
            ["Backup Manager", "File Manager"],
        )

    def test_supports_ordered_fuzzy_name_matches(self):
        results = self.search("flmgr")

        self.assertEqual([item["name"] for item in results], ["File Manager"])

    def test_whitespace_query_returns_unique_items(self):
        results = self.search("   ")

        self.assertEqual(
            [item["name"] for item in results],
            ["Snapshot Tool", "Backup Manager", "File Manager"],
        )


if __name__ == "__main__":
    unittest.main()
