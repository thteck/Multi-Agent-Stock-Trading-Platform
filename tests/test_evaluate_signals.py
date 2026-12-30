import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import evaluate_signals as ev
from dr1 import scan
from tests.test_dr1 import daily_rows, FIXTURE


class EdgeEvaluationTests(unittest.TestCase):
    def test_download_uses_daily_identity_and_regular_session_date_cutoff(self):
        end = date(2024, 1, 5)
        until = (end - date(1970, 1, 1)).days * 86400
        stamps = [until - 2 * 86400, until - 86400, until]
        quote = dict(low=[19] * 3, high=[21] * 3, open=[20] * 3, close=[20] * 3, volume=[500] * 3)
        data = dict(meta=dict(symbol="AAA", instrumentType="EQUITY", currency="USD", dataGranularity="1d"),
                    timestamp=stamps, indicators=dict(quote=[quote]))
        body = json.dumps(dict(chart=dict(result=[data])))
        with patch.object(ev, "read_url", return_value=body) as fetch:
            history = ev.download_history(["aaa"], date(2024, 1, 1), end)
            self.assertEqual([r["time"] for r in history["AAA"]], stamps[:2])
            self.assertIn(f"period2={until}&interval=1d&includePrePost=false", fetch.call_args.args[0])
            with self.assertRaisesRegex(ValueError, "BBB history failed.*identity"):
                ev.download_history(["AAA", "BBB"], date(2024, 1, 1), end)
        data["meta"]["dataGranularity"] = "1wk"
        with patch.object(ev, "read_url", return_value=json.dumps(dict(chart=dict(result=[data])))):
            with self.assertRaisesRegex(ValueError, "daily candles"):
                ev.download_history(["AAA"], date(2024, 1, 1), end)

    def test_screen_sample_uses_recent_snapshot_and_is_insertion_order_independent(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "market.db"
            source = [("OLD", 1, 1e10, 20), ("CHEAP", 2, 1e10, 0.1), ("SMALL", 2, 1e4, 20),
                      ("AAA", 2, 1e10, 20), ("BBB", 2, 1e10, 20), ("CCC", 2, 1e10, 20)]
            db = sqlite3.connect(path)
            self.addCleanup(db.close)
            db.execute("CREATE TABLE daily_market_scan(symbol,screened_at,market_cap,last_price)")
            for ordering in (source, reversed(source)):
                with db:
                    db.execute("DELETE FROM daily_market_scan")
                    db.executemany("INSERT INTO daily_market_scan VALUES (?,?,?,?)", ordering)
                with patch.object(ev, "screen_limits", return_value=(2e9, 10)):
                    selected, metadata = ev.screen_sample(path, 2)
                self.assertEqual(selected, ["AAA", "CCC"])
                self.assertEqual(metadata["screen_eligible"], 3)
            db.close()

    def test_training_rewards_purge_open_trades_and_charge_both_sides(self):
        annotated, signals = scan(daily_rows(FIXTURE))
        by_time = {s["time"]: s for s in signals}
        fee = Decimal(".0005")
        self.assertEqual(list(ev.training_rewards(annotated[:7], by_time, fee)), [])
        self.assertEqual(list(ev.training_rewards(annotated[:9], by_time, fee)), [])
        (signal, reward), = ev.training_rewards(annotated, by_time, fee)
        self.assertEqual(signal, signals[0])
        entry, stop, target = (Decimal(signal[k]) for k in ("entry", "stop", "target"))
        self.assertAlmostEqual(reward, float((target - entry - fee * (entry + target)) / (entry - stop)))
        cancelled = [*annotated[:7], dict(annotated[7], open="98", low="97")]
        self.assertEqual(list(ev.training_rewards(cancelled, by_time, fee)), [(signal, 0.0)])

    def test_unfinished_position_is_marked_and_stale_coverage_reported(self):
        annotated, signals = scan(daily_rows(FIXTURE))
        rows = annotated[:8]
        days = [r["time"] for r in annotated]
        summary, daily, _ = ev.score([(rows, {s["time"]: s for s in signals})], days, None, Decimal(".0005"))
        self.assertEqual((summary["closed_trades"], summary["marked_open"], summary["stale_open_or_pending"]), (0, 1, 1))
        self.assertEqual(daily[rows[-1]["time"]][1], 1)
        signal = signals[0]
        entry, stop = Decimal(signal["entry"]), Decimal(signal["stop"])
        mark = Decimal(rows[-1]["close"])
        self.assertAlmostEqual(summary["net_r"], float((mark - entry - Decimal(".0005") * (mark + entry)) / (entry - stop)))

    def test_global_split_and_frozen_policy_do_not_use_later_prices(self):
        # Two held-out structural setups on the same dates. Changing either outcome
        # cannot supply a training label.
        rows = daily_rows(FIXTURE)
        neutral = dict(rows[0])
        earlier = [dict(neutral, time=(date.fromisoformat(rows[0]["time"]) - timedelta(days=1)).isoformat())]
        history = {"AAA": earlier + rows, "BBB": earlier + rows}
        old = ev.evaluate(history)
        revised = rows[:8] + [dict(r, open="101.00", close="100.00", low="99.00", high="102.00") for r in rows[8:]]
        new = ev.evaluate({"AAA": earlier + revised, "BBB": earlier + revised})
        self.assertEqual(old["training"], new["training"])
        self.assertEqual(old["policy"], new["policy"])
        self.assertEqual(old["validation"]["symbols"], ["AAA", "BBB"])
        self.assertEqual(old["validation"]["candidates"], 2)
        self.assertEqual(old["validation"]["baseline"]["closed_trades"], 2)
        self.assertGreater(old["validation"]["baseline"]["net_r"], 0)
        self.assertLess(new["validation"]["baseline"]["net_r"], 0)
        self.assertFalse(old["validation"]["passes"])

    def test_known_synthetic_edge_can_pass_the_gate_with_a_frozen_policy(self):
        rows, signals = [], []
        for i in range(600):
            day = (date(2020, 1, 1) + timedelta(days=i)).isoformat()
            row = dict(time=day, open="20", high="20.5", low="19.8", close="20",
                       confirmed_entry="", confirmed_stop="", confirmed_target="")
            if i % 2 == 0:
                row.update(confirmed_entry="20", confirmed_stop="19", confirmed_target="22",
                           confirmed_entry_type="breakout")
                signals.append(dict(time=day, close="20", entry_type="breakout",
                                    confirmation_bar=2 if i % 4 == 0 else 3))
            elif i % 4 == 1:
                row.update(high="22", close="21.5")
            else:
                row.update(low="19", close="19.2")
            rows.append(row)
        with patch.object(ev, "scan", return_value=(rows, signals)):
            report = ev.evaluate({"TST": rows})
        validation = report["validation"]
        self.assertTrue(validation["passes"], validation["reasons"])
        self.assertEqual(validation["filtered"]["closed_trades"], 60)
        self.assertEqual(validation["baseline"]["closed_trades"], 120)
        self.assertGreater(validation["lower_95_lift_r_per_candidate"], 0)
        self.assertEqual(ev.validation_reasons(validation), [])

    def test_bootstrap_groups_simultaneous_exits_and_compares_paired_returns(self):
        # A hundred winning trades in one session provide only one independent time cluster.
        observations = [(200.0, 100, 0.0, 100)] + [(0.0, 0, 0.0, 0)] * 199
        self.assertEqual(ev.bootstrap_bounds(observations), (0, 0))
        self.assertEqual(ev.bootstrap_bounds([(2, 2, 1, 4)] * 200), (1.0, 0.25))

    def test_duplicate_timestamps_and_missing_week_are_handled_before_replay(self):
        rows = daily_rows(FIXTURE[:2])
        rows += [dict(rows[-1], time="2026-02-05")]
        segments = list(ev.continuous_segments({"A": [rows[0], *rows]}))
        self.assertEqual([len(bars) for _, bars in segments], [2, 1])
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            list(ev.continuous_segments({"A": [rows[0], dict(rows[0], time=rows[0]["time"] + "T15:00")]}))

    def test_failed_cli_gate_preserves_existing_output_and_reports_status(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            source, target = root / "history.csv", root / "policy.json"
            source.write_text("Date,Symbol,Open,High,Low,Close\n2025-01-01,ABC,20,21,19,20\n"
                              "2025-01-02,ABC,20,21,19,20\n", encoding="utf-8")
            target.write_text("old", encoding="utf-8")
            out = io.StringIO()
            with (patch("sys.argv", ["evaluate_signals.py", str(source), "--output", str(target)]),
                  redirect_stdout(out), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error):
                ev.main()
            self.assertEqual(error.exception.code, 1)
            self.assertEqual(target.read_text(), "old")
            report = json.loads(out.getvalue())
            self.assertFalse(report["validation"]["passes"])
            self.assertEqual(report["validation"]["symbols"], ["ABC"])


if __name__ == "__main__":
    unittest.main()
