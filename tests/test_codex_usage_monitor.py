from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import codex_usage_monitor as monitor


FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


class CodexUsageMonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.sessions_dir = self.root / "sessions"
        self.data_dir = self.root / "data"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def copy_fixture(self, fixture_name: str, target_name: str, mtime: int) -> Path:
        target = self.sessions_dir / target_name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text((FIXTURES_DIR / fixture_name).read_text(encoding="utf-8"), encoding="utf-8")
        os.utime(target, (mtime, mtime))
        return target

    def load_snapshot_rows(self) -> list[dict]:
        snapshots_path = self.data_dir / "snapshots.ndjson"
        if not snapshots_path.exists():
            return []
        return [
            json.loads(line)
            for line in snapshots_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def write_config(self, plus_multiplier: float) -> None:
        config = monitor.DEFAULT_CONFIG.copy()
        config["plus_multiplier"] = plus_multiplier
        (self.data_dir / "config.json").write_text(
            json.dumps(config, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def test_check_creates_snapshots_for_both_windows_and_dedupes(self) -> None:
        self.copy_fixture("near_reset.jsonl", "2026/04/17/sample.jsonl", 100)

        result = monitor.run_check(self.sessions_dir, self.data_dir, now_epoch=1800)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["new_snapshots"]), 2)

        rows = self.load_snapshot_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["used_plus_units"], 7.0)
        self.assertEqual(rows[0]["remaining_plus_units"], 13.0)

        second_result = monitor.run_check(self.sessions_dir, self.data_dir, now_epoch=1800)
        self.assertEqual(second_result["new_snapshots"], [])
        self.assertEqual(len(self.load_snapshot_rows()), 2)

    def test_check_records_both_windows_when_only_one_window_triggers(self) -> None:
        session = self.sessions_dir / "2026/04/17/weekly-only.jsonl"
        session.parent.mkdir(parents=True, exist_ok=True)
        session.write_text(
            (
                '{"timestamp":"2026-04-17T12:00:00.000Z","type":"event_msg","payload":{"type":"token_count","info":null,'
                '"rate_limits":{"limit_id":"codex","limit_name":null,'
                '"primary":{"used_percent":10.0,"window_minutes":300,"resets_at":5000},'
                '"secondary":{"used_percent":20.0,"window_minutes":10080,"resets_at":2500},'
                '"credits":null,"plan_type":"pro"}}}\n'
            ),
            encoding="utf-8",
        )

        result = monitor.run_check(self.sessions_dir, self.data_dir, now_epoch=1800)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["new_snapshots"]), 2)

        rows = self.load_snapshot_rows()
        self.assertEqual({row["window"] for row in rows}, {"primary", "secondary"})
        self.assertEqual({tuple(row["trigger_windows"]) for row in rows}, {("secondary",)})

    def test_invalid_and_null_events_are_skipped(self) -> None:
        self.copy_fixture("mixed_noise.jsonl", "2026/04/17/noise.jsonl", 100)

        result = monitor.run_check(self.sessions_dir, self.data_dir, now_epoch=1800)
        self.assertEqual(result["status"], "no_rate_limits")
        self.assertEqual(self.load_snapshot_rows(), [])

    def test_report_shows_codex_style_summary_and_history(self) -> None:
        self.copy_fixture("near_reset.jsonl", "2026/04/17/sample.jsonl", 100)
        self.copy_fixture("next_cycle.jsonl", "2026/04/17/sample-next.jsonl", 200)

        monitor.run_check(self.sessions_dir, self.data_dir, now_epoch=1800)
        monitor.run_check(self.sessions_dir, self.data_dir, now_epoch=3900)

        output = monitor.render_report(self.data_dir, history_limit=4, sessions_dir=self.sessions_dir)
        self.assertIn("OpenAI Codex Usage", output)
        self.assertIn("5h limit", output)
        self.assertIn("Weekly limit", output)
        self.assertIn("Recent history", output)
        self.assertIn("pre-reset", output)
        self.assertIn("5h limit                  Weekly limit", output)

    def test_report_summary_prefers_latest_local_rate_limits(self) -> None:
        self.copy_fixture("near_reset.jsonl", "2026/04/17/sample.jsonl", 100)
        monitor.run_bootstrap(self.sessions_dir, self.data_dir, now_epoch=1000)

        newer_session = self.sessions_dir / "2026/04/17/live-now.jsonl"
        newer_session.parent.mkdir(parents=True, exist_ok=True)
        newer_session.write_text(
            (
                '{"timestamp":"2026-04-17T12:00:00.000Z","type":"event_msg","payload":{"type":"token_count","info":null,'
                '"rate_limits":{"limit_id":"codex","limit_name":null,'
                '"primary":{"used_percent":22.0,"window_minutes":300,"resets_at":5000},'
                '"secondary":{"used_percent":33.0,"window_minutes":10080,"resets_at":6000},'
                '"credits":null,"plan_type":"pro"}}}\n'
            ),
            encoding="utf-8",
        )
        os.utime(newer_session, (200, 200))

        output = monitor.render_report(self.data_dir, history_limit=4, sessions_dir=self.sessions_dir)
        self.assertIn("Latest local event", output)
        self.assertIn("78% left", output)
        self.assertIn("67% left", output)

    def test_bootstrap_creates_initial_snapshots_outside_reset_window(self) -> None:
        self.copy_fixture("near_reset.jsonl", "2026/04/17/sample.jsonl", 100)

        result = monitor.run_bootstrap(self.sessions_dir, self.data_dir, now_epoch=1000)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["new_snapshots"]), 2)

        rows = self.load_snapshot_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["capture_reason"] for row in rows}, {"install"})

    def test_bootstrap_skips_when_snapshots_already_exist(self) -> None:
        self.copy_fixture("near_reset.jsonl", "2026/04/17/sample.jsonl", 100)

        monitor.run_bootstrap(self.sessions_dir, self.data_dir, now_epoch=1000)
        result = monitor.run_bootstrap(self.sessions_dir, self.data_dir, now_epoch=1001)

        self.assertEqual(result["status"], "skipped_existing_snapshots")
        self.assertEqual(len(self.load_snapshot_rows()), 2)

    def test_new_multiplier_only_affects_new_snapshots(self) -> None:
        self.copy_fixture("near_reset.jsonl", "2026/04/17/sample.jsonl", 100)

        self.write_config(20.0)
        monitor.run_check(self.sessions_dir, self.data_dir, now_epoch=1800)

        self.copy_fixture("next_cycle.jsonl", "2026/04/17/sample-next.jsonl", 200)
        self.write_config(40.0)
        monitor.run_check(self.sessions_dir, self.data_dir, now_epoch=3900)

        rows = self.load_snapshot_rows()
        primary_rows = [row for row in rows if row["window"] == "primary"]
        self.assertEqual(len(primary_rows), 2)
        self.assertEqual(primary_rows[0]["used_plus_units"], 7.0)
        self.assertEqual(primary_rows[1]["used_plus_units"], 14.0)


if __name__ == "__main__":
    unittest.main()
