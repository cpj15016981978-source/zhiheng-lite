# -*- coding: utf-8 -*-
import unittest
from pai import capability_registry as CR

class CapabilityRegistryTest(unittest.TestCase):
    def test_cards_exist_and_are_unique(self):
        cards = CR.list_capabilities()
        self.assertGreater(len(cards), 50)
        ids = [c["id"] for c in cards]
        self.assertEqual(len(ids), len(set(ids)))

    def test_kinds_and_risk(self):
        o = CR.overview()
        self.assertGreater(o["modules"], 0)
        self.assertGreaterEqual(o["skills"], 0)
        for c in o["cards"]:
            self.assertIn(c["kind"], ("module", "skill"))
            self.assertIn(c["risk"], ("low", "medium", "high"))

    def test_filter(self):
        cards = CR.list_capabilities(kind="skill")
        self.assertTrue(all(c["kind"] == "skill" for c in cards))
