import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from decimal import Decimal

from spend_ledger import BudgetExhausted, SpendLedger


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestSpendLedger(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp_dir.name, "account", "ledger.json")
        self.now = [1000.0]

    def tearDown(self):
        self.temp_dir.cleanup()

    def ledger(self, cap="1.00", **kwargs):
        return SpendLedger(
            self.path,
            None if cap is None else Decimal(cap),
            clock=lambda: self.now[0],
            **kwargs,
        )

    def test_reserve_commit_and_summary(self):
        ledger = self.ledger()
        reservation = ledger.reserve(run_id="run-a", label="grunt", amount_usd=Decimal("0.40"))
        summary = ledger.summary()
        self.assertEqual(summary["reserved_usd"], 0.4)
        self.assertEqual(summary["remaining_usd"], 0.6)
        ledger.commit(reservation, actual_usd=Decimal("0.25"), details={"input_tokens": 10})
        summary = ledger.summary()
        self.assertEqual(summary["cap_usd"], 1.0)
        self.assertEqual(summary["spent_usd"], 0.25)
        self.assertEqual(summary["reserved_usd"], 0.0)
        self.assertEqual(summary["remaining_usd"], 0.75)
        self.assertEqual(summary["calls"], 1)
        self.assertEqual(summary["by_run"], {"run-a": {"spent_usd": 0.25, "calls": 1}})
        self.assertEqual(summary["by_label"], {"grunt": {"spent_usd": 0.25, "calls": 1}})
        with open(self.path, "r", encoding="utf-8") as handle:
            stored = json.load(handle)
        self.assertEqual(stored["spent_usd"], "0.25")
        self.assertEqual(stored["recent"][-1]["details"], {"input_tokens": 10})

    def test_reservation_past_the_cap_is_refused_and_changes_nothing(self):
        ledger = self.ledger()
        first = ledger.reserve(run_id="a", label="x", amount_usd=Decimal("0.70"))
        with self.assertRaisesRegex(BudgetExhausted, "ledger cap reached"):
            ledger.reserve(run_id="b", label="x", amount_usd=Decimal("0.31"))
        ledger.reserve(run_id="b", label="x", amount_usd=Decimal("0.30"))
        ledger.release(first)
        self.assertAlmostEqual(ledger.summary()["reserved_usd"], 0.30)

    def test_cap_is_stored_on_first_use_and_protected(self):
        self.ledger("5")
        self.assertEqual(self.ledger(None).summary()["cap_usd"], 5.0)
        with self.assertRaisesRegex(ValueError, "raise_cap"):
            self.ledger("10")
        self.assertEqual(self.ledger("10", raise_cap=True).summary()["cap_usd"], 10.0)
        self.assertEqual(self.ledger("10").summary()["cap_usd"], 10.0)

    def test_uncapped_ledger_tracks_spend(self):
        ledger = self.ledger(None)
        reservation = ledger.reserve(run_id="a", label="", amount_usd=Decimal("99"))
        ledger.commit(reservation, actual_usd=Decimal("1.5"), details={})
        summary = ledger.summary()
        self.assertIsNone(summary["cap_usd"])
        self.assertIsNone(summary["remaining_usd"])
        self.assertEqual(summary["spent_usd"], 1.5)

    def test_expired_reservation_counts_as_spent_until_committed(self):
        ledger = self.ledger(reservation_ttl_seconds=60)
        reservation = ledger.reserve(run_id="a", label="x", amount_usd=Decimal("0.5"))
        self.now[0] += 61
        summary = ledger.summary()
        self.assertEqual(summary["spent_usd"], 0.5)
        self.assertEqual(summary["reserved_usd"], 0.0)
        self.assertEqual(summary["calls"], 1)
        ledger.commit(reservation, actual_usd=Decimal("0.2"), details={})
        summary = ledger.summary()
        self.assertEqual(summary["spent_usd"], 0.2)
        self.assertEqual(summary["calls"], 1)

    def test_release_of_expired_reservation_reverses_the_charge(self):
        ledger = self.ledger(reservation_ttl_seconds=60)
        reservation = ledger.reserve(run_id="a", label="x", amount_usd=Decimal("0.5"))
        self.now[0] += 61
        ledger.release(reservation)
        summary = ledger.summary()
        self.assertEqual(summary["spent_usd"], 0.0)
        self.assertEqual(summary["calls"], 0)

    def test_unknown_reservation_commit_is_still_counted(self):
        ledger = self.ledger()
        ledger.commit("res_missing", actual_usd=Decimal("0.1"), details={"run_id": "r"})
        self.assertEqual(ledger.summary()["spent_usd"], 0.1)

    def test_invalid_amounts_and_corrupt_files_are_rejected(self):
        ledger = self.ledger()
        for amount in (Decimal("-1"), Decimal("NaN"), "abc"):
            with self.subTest(amount=amount):
                with self.assertRaises(ValueError):
                    ledger.reserve(run_id="a", label="x", amount_usd=amount)
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("{broken")
        with self.assertRaisesRegex(ValueError, "corrupt"):
            ledger.summary()

    def test_two_processes_never_exceed_the_cap(self):
        self.ledger("1.00")
        script = textwrap.dedent(
            """
            import json, sys
            from decimal import Decimal
            sys.path.insert(0, sys.argv[1])
            from spend_ledger import BudgetExhausted, SpendLedger
            ledger = SpendLedger(sys.argv[2])
            committed = []
            while True:
                try:
                    rid = ledger.reserve(run_id=sys.argv[3], label="race", amount_usd=Decimal("0.03"))
                except BudgetExhausted:
                    break
                ledger.commit(rid, actual_usd=Decimal("0.03"), details={"step": len(committed)})
                committed.append("0.03")
            print(json.dumps(committed))
            """
        )
        workers = [
            subprocess.Popen(
                [sys.executable, "-c", script, ROOT, self.path, f"run-{index}"],
                stdout=subprocess.PIPE,
                text=True,
            )
            for index in range(2)
        ]
        outputs = []
        for worker in workers:
            stdout, _ = worker.communicate(timeout=120)
            self.assertEqual(worker.returncode, 0)
            outputs.append(json.loads(stdout))
        committed = sum((Decimal(value) for output in outputs for value in output), Decimal(0))
        summary = SpendLedger(self.path).summary()
        self.assertEqual(Decimal(str(summary["spent_usd"])), committed)
        self.assertLessEqual(committed, Decimal("1.00"))
        self.assertEqual(sum(len(output) for output in outputs), 33)
        self.assertEqual(summary["calls"], 33)
        self.assertEqual(summary["live_reservations"], 0)


if __name__ == "__main__":
    unittest.main()
