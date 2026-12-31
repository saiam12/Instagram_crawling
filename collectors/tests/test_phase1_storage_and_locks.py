from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from src.exporters.instagram_collector import write_xlsx_workbook
from src.reels import api_tracking, fashion_analyzer, fashion_beauty_collection
from src.reels.android_metric_queue import _android_metric_queue_paths
from src.reels.instagram_reels_browser import merge_follower_data_into_long_reels
from src.reels.korean_classification import save_korean_override
from src.reels.process_lock import AtomicProcessLock
from src.reels.reel_history import _merge_external_android_metrics
from src.reels.reel_store import open_csv_snapshot, write_csv_records


class Phase1StorageAndLocksTests(unittest.TestCase):
    def test_gitignore_blocks_nested_relative_collectors_data(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            ["git", "check-ignore", "collectors/collectors/data/reels.csv"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, f"Expected nested collectors data to be gitignored: {result.stderr}")

    def test_save_korean_override_updates_public_reel_analysis_and_never_writes_null_to_domain_analysis(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            public_root = Path(tmp)
            fashion_dir = public_root / ".datasets" / "fashion"
            beauty_dir = public_root / ".datasets" / "beauty"
            for dataset_dir, code in ((fashion_dir, "ABC123"), (beauty_dir, "BTY123")):
                history = dataset_dir / ".collector" / "reels_history_active.csv"
                history.parent.mkdir(parents=True, exist_ok=True)
                write_csv_records(
                    history,
                    [{"url": f"https://www.instagram.com/reels/{code}/", "collected_at": "2026-11-01T00:00:00Z", "korean": "false"}],
                    ["url", "collected_at", "korean"],
                )

            fashion_analysis = public_root / "reel_analysis.json"
            fashion_analysis.write_text(
                json.dumps([{"reel_id": "ABC123", "reel_url": "https://www.instagram.com/reels/ABC123/", "korean": False, "analysis": {"korean": False}}]),
                encoding="utf-8",
            )
            beauty_analysis = public_root / "beauty_reel_analysis.json"
            beauty_analysis.write_text(
                json.dumps([{"reel_id": "BTY123", "reel_url": "https://www.instagram.com/reels/BTY123/", "korean": False, "analysis": {"korean": False}}]),
                encoding="utf-8",
            )

            save_korean_override(fashion_dir, "https://www.instagram.com/reels/ABC123/", True)
            save_korean_override(beauty_dir, "https://www.instagram.com/reels/BTY123/", True)

            fashion_payload = json.loads(fashion_analysis.read_text(encoding="utf-8"))
            self.assertIsInstance(fashion_payload, list)
            self.assertIs(fashion_payload[0]["korean"], True)
            self.assertIs(fashion_payload[0]["analysis"]["korean"], True)

            beauty_payload = json.loads(beauty_analysis.read_text(encoding="utf-8"))
            self.assertIsInstance(beauty_payload, list, "Domain analysis file must never be overwritten with null")
            self.assertIs(beauty_payload[0]["korean"], True)
            self.assertIs(beauty_payload[0]["analysis"]["korean"], True)

    def test_fashion_analyzer_preserves_concurrent_analysis_additions_during_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            history = root / ".collector" / "reels_history_active.csv"
            history.parent.mkdir(parents=True, exist_ok=True)
            write_csv_records(
                history,
                [{"url": "https://www.instagram.com/reels/ONE111/", "reaction_rate": "95", "collected_at": "2026-11-01T00:00:00Z"}],
                ["url", "reaction_rate", "collected_at"],
            )
            analysis_path = root / "reel_analysis.json"
            analysis_path.write_text("[]\n", encoding="utf-8")

            async def fake_run_analyzer(*, url, output_file, **kwargs):
                # Simulate another writer appending a record while this subprocess was running.
                analysis_path.write_text(
                    json.dumps([{"reel_id": "EXT999", "reel_url": "https://www.instagram.com/reels/EXT999/", "analysis": {"summary": "ext"}}]),
                    encoding="utf-8",
                )
                output_file.write_text(json.dumps([{"reel_id": "ONE111", "analysis": {"summary": "one"}}]), encoding="utf-8")
                return url, output_file, 0, ""

            fake_repo = root / "repo"
            (fake_repo / "analyzers").mkdir(parents=True)
            (fake_repo / "analyzers" / "reel_analyzer.py").write_text("# stub\n", encoding="utf-8")

            with patch.object(fashion_analyzer, "_run_analyzer", fake_run_analyzer), \
                 patch.object(fashion_analyzer, "_run_reel_insights", new=AsyncMock()):
                summary = asyncio.run(fashion_analyzer.analyze_qualifying_fashion_reels(root, repo_root=fake_repo))
                self.assertEqual(summary["succeeded"], 1)

            saved = json.loads(analysis_path.read_text(encoding="utf-8"))
            saved_urls = {item.get("reel_url") for item in saved}
            self.assertEqual(saved_urls, {"https://www.instagram.com/reels/EXT999/", "https://www.instagram.com/reels/ONE111/"})

    def test_atomic_process_lock_recovers_stale_corrupt_lock_and_recycled_pid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "history.lock.json"
            # Case A: Corrupt 0-byte lock file older than grace window.
            lock_path.write_bytes(b"")
            old_ts = datetime.now(timezone.utc).timestamp() - 15.0
            os.utime(lock_path, (old_ts, old_ts))

            lock = AtomicProcessLock(lock_path, wait_seconds=0.3)
            self.assertTrue(lock.acquire(), "Stale corrupt lock file should be recovered")
            lock.release()

            # Case B: Recycled PID (parent process is alive, but lock started_at predates parent creation by 10 years).
            parent_pid = os.getppid()
            if parent_pid > 0 and parent_pid != os.getpid():
                lock_path.write_text(
                    json.dumps({"pid": parent_pid, "started_at": "2010-01-01T00:00:00+00:00", "token": "stale-recycled"}),
                    encoding="utf-8",
                )
                os.utime(lock_path, (old_ts, old_ts))
                lock2 = AtomicProcessLock(lock_path, wait_seconds=0.3)
                self.assertTrue(lock2.acquire(), "Lock with PID created after started_at (PID reuse) should be recovered")
                lock2.release()

    @unittest.skipUnless(os.name == "nt", "Windows snapshot retry behavior")
    def test_open_csv_snapshot_retries_transient_permission_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history = Path(tmp) / ".collector" / "reels_history_active.csv"
            history.parent.mkdir(parents=True)
            history.write_text('"url"\r\n"https://www.instagram.com/reels/OK/"\r\n', encoding="utf-8-sig")

            real_open = Path.open
            attempts = {"count": 0}

            def flaky_open(self_path, *args, **kwargs):
                if self_path == history and attempts["count"] < 2:
                    attempts["count"] += 1
                    raise PermissionError("WinError 5 transient replace lock")
                return real_open(self_path, *args, **kwargs)

            with patch.object(Path, "open", flaky_open):
                with open_csv_snapshot(history, wait_seconds=1.0) as stream:
                    text = stream.read()
            self.assertIn("https://www.instagram.com/reels/OK/", text)
            self.assertEqual(attempts["count"], 2)

    def test_exporters_and_api_tracking_retry_transient_os_replace_permission_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xlsx_dest = root / "out.xlsx"
            copy_src = root / "src.txt"
            copy_src.write_text("hello", encoding="utf-8")
            copy_dest = root / "copied.txt"
            csv_dest = root / "out.csv"
            api_dir = root / "api_track"

            real_replace = os.replace
            seen: dict[str, int] = {}

            def flaky_replace(src, dst):
                key = str(dst)
                if seen.get(key, 0) < 1:
                    seen[key] = seen.get(key, 0) + 1
                    raise PermissionError("Transient antivirus scan lock")
                return real_replace(src, dst)

            with patch("os.replace", side_effect=flaky_replace):
                write_xlsx_workbook(xlsx_dest, [("Sheet1", [["url"], ["https://www.instagram.com/reels/A/"]])])
                fashion_beauty_collection._atomic_copy(copy_src, copy_dest)
                fashion_beauty_collection._atomic_write_csv(csv_dest, ["url"], [{"url": "https://www.instagram.com/reels/A/"}])
                api_tracking.save_state(api_dir, {"started_at": "2026-12-28T00:00:00Z", "reels": {}, "daily_discovered": {}})

            self.assertTrue(xlsx_dest.is_file())
            self.assertEqual(copy_dest.read_text(encoding="utf-8"), "hello")
            self.assertTrue(csv_dest.is_file())
            self.assertTrue((api_dir / "api_tracking_state.json").is_file())

    def test_merge_external_android_metrics_preserves_refreshed_captions_followers_and_extra_disk_rows(self) -> None:
        local_rows = [
            {
                "url": "https://www.instagram.com/reels/CAP1/",
                "collected_at": "2026-11-01T00:00:00Z",
                "title": "old caption",
                "hashtags": "#old",
                "follower_count": "",
                "like_count": "10",
            }
        ]
        disk_rows = [
            {
                "url": "https://www.instagram.com/reels/CAP1/",
                "collected_at": "2026-11-01T00:00:00Z",
                "title": "refreshed caption #new",
                "hashtags": "#new",
                "follower_count": "54321",
                "like_count": "10",
                "share_count": "7",
            },
            {
                "url": "https://www.instagram.com/reels/EXTRA2/",
                "collected_at": "2026-11-01T01:00:00Z",
                "title": "external row",
                "hashtags": "",
                "follower_count": "100",
                "like_count": "5",
            },
        ]
        merged, changed = _merge_external_android_metrics(local_rows, disk_rows)
        by_url = {row["url"]: row for row in merged}
        self.assertIn("https://www.instagram.com/reels/EXTRA2/", by_url)
        self.assertEqual(by_url["https://www.instagram.com/reels/CAP1/"]["title"], "refreshed caption #new")
        self.assertEqual(by_url["https://www.instagram.com/reels/CAP1/"]["hashtags"], "#new")
        self.assertEqual(by_url["https://www.instagram.com/reels/CAP1/"]["follower_count"], "54321")
        self.assertEqual(str(by_url["https://www.instagram.com/reels/CAP1/"]["share_count"]), "7")
        self.assertGreater(changed, 0)

    def test_merge_follower_data_into_long_reels_respects_history_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            history = root / ".collector" / "reels_history_active.csv"
            users = root / "users.csv"
            write_csv_records(history, [{"url": "https://www.instagram.com/reels/LOCK1/", "username": "alice", "follower_count": ""}], ["url", "username", "follower_count"])
            write_csv_records(users, [{"username": "alice", "follower_count": "999", "collected_at": "2026-11-01T00:00:00Z"}], ["username", "follower_count", "collected_at"])

            lock_path = _android_metric_queue_paths(root)["history_lock"]
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            parent_pid = os.getppid()
            now_iso = datetime.now(timezone.utc).isoformat()
            lock_path.write_text(json.dumps({"pid": parent_pid, "started_at": now_iso, "token": "held"}), encoding="utf-8")

            with patch("src.reels.instagram_reels_browser.HISTORY_LOCK_WAIT_SECONDS", 0.1, create=True):
                with self.assertRaises(RuntimeError):
                    merge_follower_data_into_long_reels(history, users)


if __name__ == "__main__":
    unittest.main()
