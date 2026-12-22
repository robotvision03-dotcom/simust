"""Display labels must be C#.T#, never A-T* or raw S*."""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import app as simust_app  # noqa: E402


class ComponentLabelTests(unittest.TestCase):
    def test_activated_legacy_a_t_becomes_c2(self):
        self.assertEqual(
            simust_app.format_operator_component_label("L02-Activated/A-T5"),
            "C2.T5",
        )
        self.assertEqual(
            simust_app.format_operator_component_label("A-T5"),
            "C2.T5",
        )

    def test_s_series_maps_to_c(self):
        self.assertEqual(
            simust_app.format_operator_component_label("L02-Activated/S2.T4"),
            "C3.T4",
        )
        self.assertEqual(
            simust_app.format_operator_component_label("L01-Entry/S0.T1"),
            "C1.T1",
        )
        self.assertEqual(
            simust_app.format_operator_component_label("L02-Activated/S1.T4"),
            "C2.T4",
        )

    def test_already_c_passthrough(self):
        self.assertEqual(
            simust_app.format_operator_component_label("C2.T4"),
            "C2.T4",
        )


if __name__ == "__main__":
    unittest.main()
