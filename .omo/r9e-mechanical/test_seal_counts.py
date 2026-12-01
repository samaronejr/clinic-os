"""Exercise the seal's impacted receipt with both broker modes."""

import unittest
from pathlib import Path
from unittest.mock import Mock

from seal_counts import impacted_total


class ImpactedSealTests(unittest.TestCase):
    def setUp(self):
        self.receipt = Mock(spec=Path)
        self.receipt.read_text.return_value = (
            "ci-pytest serial census: {'memory': 365, 'broker': 1}\n"
        )

    def test_accepts_both_verified_partitions(self):
        self.assertEqual(impacted_total(self.receipt, {"memory": 365, "broker": 1}), 366)

    def test_rejects_zero_broker_assumption_and_same_total_wrong_partition(self):
        for counts in ({"memory": 365, "broker": 0}, {"memory": 366, "broker": 0}):
            with self.subTest(counts=counts), self.assertRaises(ValueError):
                impacted_total(self.receipt, counts)

    def test_rejects_malformed_and_missing_receipts(self):
        self.receipt.read_text.return_value += "unexpected\n"
        with self.assertRaisesRegex(ValueError, "malformed"):
            impacted_total(self.receipt, {"memory": 365, "broker": 1})
        self.receipt.read_text.side_effect = FileNotFoundError
        with self.assertRaises(FileNotFoundError):
            impacted_total(self.receipt, {"memory": 365, "broker": 1})
