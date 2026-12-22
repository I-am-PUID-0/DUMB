import unittest

from utils.arrangement_catalog import MANUAL_TASKS, SERVICE_NAMES


class ArrangementCatalogBrandingTests(unittest.TestCase):
    def test_clyde_display_name_keeps_legacy_service_key_and_setup_context(self):
        self.assertEqual(SERVICE_NAMES["cli_debrid"], "Clyde")
        self.assertNotIn("clyde", SERVICE_NAMES)

        task_id, label, instructions, required = MANUAL_TASKS["cli_debrid"][0]
        self.assertEqual(task_id, "native_setup")
        self.assertEqual(label, "Complete Clyde setup")
        self.assertIn("Clyde (formerly CLI Debrid)", instructions)
        self.assertIn("older pinned sources", instructions)
        self.assertTrue(required)


if __name__ == "__main__":
    unittest.main()
