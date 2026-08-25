"""
Lumix G7 Vision — Setting-value tests

Exercises the public export of ``shutter_seconds`` and its underlying Panasonic
shutter-value conversion contract. The tests verify that the package re-exports
the original implementation directly and that common display values map to the
expected exposure times.

This is intentionally a narrow API-regression test: conversion logic itself is
covered in the setting-value module, while this file protects the public package
surface expected by user-facing tools.

Author: Roberto Moscetti
Version: 0.2.0
"""

import unittest

import lumix_g7
import lumix_g7._setting_values


class PublicShutterSecondsTests(unittest.TestCase):
    """Verify the public ``shutter_seconds`` export and representative conversions."""
    def test_reexported_without_wrapper(self):
        self.assertIn("shutter_seconds", lumix_g7.__all__)
        self.assertIs(lumix_g7.shutter_seconds, lumix_g7._setting_values.shutter_seconds)

    def test_display_to_seconds(self):
        self.assertEqual(lumix_g7.shutter_seconds("1000"), 0.001)
        self.assertEqual(lumix_g7.shutter_seconds("1"), 1.0)
        self.assertEqual(lumix_g7.shutter_seconds("2s"), 2.0)
        self.assertIsNone(lumix_g7.shutter_seconds("B"))


if __name__ == "__main__":
    unittest.main()
