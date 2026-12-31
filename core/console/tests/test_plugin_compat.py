"""``requires_corvinos`` — which CorvinOS a marketplace plugin needs (T-0010)."""
from __future__ import annotations

import unittest

from corvin_console import plugin_compat as pc


class PluginCompat(unittest.TestCase):
    def test_no_requirement_asks_nothing(self):
        self.assertIsNone(pc.unmet({}, "2.0.0"))
        self.assertIsNone(pc.unmet({"requires_corvinos": ""}, "2.0.0"))

    def test_older_installation_is_refused_newer_or_equal_is_not(self):
        m = {"requires_corvinos": ">=2.1.0"}
        self.assertIn("needs CorvinOS 2.1.0 or newer", pc.unmet(m, "2.0.0"))
        self.assertIn("this installation is 2.0.0", pc.unmet(m, "2.0.0"))
        self.assertIsNone(pc.unmet(m, "2.1.0"))
        self.assertIsNone(pc.unmet(m, "2.10.0"))
        self.assertIn("needs", pc.unmet({"requires_corvinos": ">=2"}, "1.9.9"))
        self.assertIsNone(pc.unmet({"requires_corvinos": ">=2"}, "2.0.0"))

    def test_an_unreadable_requirement_fails_closed(self):
        for bad in ("2.1.0", "~=2.1", ">2.1", ">=abc", ">=2.1.0,<3"):
            self.assertIn("not understood", pc.unmet({"requires_corvinos": bad}, "9.9.9") or "", bad)

    def test_a_bare_checkout_is_not_refused(self):
        self.assertIsNone(pc.unmet({"requires_corvinos": ">=99.0.0"}, "0.0.0+unknown"))


if __name__ == "__main__":
    unittest.main()
