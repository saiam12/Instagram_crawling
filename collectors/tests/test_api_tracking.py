from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.instagram_reels_python import main as launcher_main, parse_api_track_command
from src.reels.api_tracking import (
    ApiTrackConfig,
    build_analyzer_args,
    build_crawler_refresh_args,
    build_deepmine_payload,
    due_tracked_urls,
    estimate_api_budget,
    export_due_urls_file,
    record_tracked_snapshot,
    register_discovered_reels,
    remaining_discovery_quota,
    resolve_provider_api_key,
)


class ApiTrackingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.start = datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc)
        self.config = ApiTrackConfig(
            data_dir=Path(tempfile.gettempdir()) / "api_track_unit",
            provider="apify",
            collector_mode="web",
            daily_new_limit=100,
            discovery_days=1,
            max_tracked_reels=100,
            track_days=7,
            track_interval_hours=2.0,
        )

    def test_budget_separates_api_discovery_and_crawler_tracking(self) -> None:
        budget = estimate_api_budget(self.config)
        self.assertEqual(budget["api_discovery_reels"], 100)
        self.assertEqual(budget["snapshots_per_reel"], 84)
        self.assertEqual(budget["crawler_tracking_calls"], 8400)
        self.assertEqual(budget["crawler_peak_daily_calls"], 1200)
        self.assertEqual(budget["total_span_days"], 8)

    def test_discovery_quota_caps_total_at_100_and_stops_after_window(self) -> None:
        state: dict = {"started_at": None, "reels": {}, "daily_discovered": {}}
        urls = [f"https://www.instagram.com/reels/CODE{i:03d}/" for i in range(120)]
        added = register_discovered_reels(state, urls, self.start, self.config)
        self.assertEqual(len(added), 100)
        self.assertEqual(remaining_discovery_quota(state, self.start, self.config), 0)

        # Even on a later day or wider discovery_days, max_tracked_reels=100 stops discovery.
        wider = ApiTrackConfig(
            data_dir=self.config.data_dir,
            daily_new_limit=100,
            discovery_days=7,
            max_tracked_reels=100,
        )
        day2 = self.start + timedelta(days=1)
        self.assertEqual(remaining_discovery_quota(state, day2, wider), 0)
        self.assertEqual(register_discovered_reels(state, urls, day2, wider), [])

    def test_tracking_due_every_2h_and_expires_after_7_days(self) -> None:
        state: dict = {"started_at": None, "reels": {}, "daily_discovered": {}}
        url = "https://www.instagram.com/reels/TRACK001/"
        register_discovered_reels(state, [url], self.start, self.config)

        self.assertEqual(due_tracked_urls(state, self.start + timedelta(hours=1), self.config), [])
        due = due_tracked_urls(state, self.start + timedelta(hours=2), self.config)
        self.assertEqual(due, [url])

        record_tracked_snapshot(state, url, self.start + timedelta(hours=2))
        self.assertEqual(due_tracked_urls(state, self.start + timedelta(hours=3), self.config), [])
        self.assertEqual(due_tracked_urls(state, self.start + timedelta(hours=4), self.config), [url])
        self.assertEqual(due_tracked_urls(state, self.start + timedelta(days=7), self.config), [])

    def test_exports_due_urls_and_builds_existing_crawler_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            cfg = ApiTrackConfig(data_dir=data_dir, collector_mode="web")
            urls_file = export_due_urls_file(data_dir, ["https://www.instagram.com/reels/ABC123/"])
            self.assertEqual(urls_file.read_text(encoding="utf-8"), "https://www.instagram.com/reels/ABC123/\n")
            args = build_crawler_refresh_args(cfg, urls_file, 1)
            self.assertIn("--urls-file", args)
            self.assertIn("--disable-recollect-cooldown", args)
            self.assertIn("--no-android-metrics", args)

            hybrid_cfg = ApiTrackConfig(data_dir=data_dir, collector_mode="hybrid")
            hybrid_args = build_crawler_refresh_args(hybrid_cfg, urls_file, 1)
            self.assertNotIn("--no-android-metrics", hybrid_args)

    def test_api_track_pins_gemini_36_flash_model_for_analysis(self) -> None:
        state: dict = {"started_at": None, "reels": {}, "daily_discovered": {}}
        url = "https://www.instagram.com/reels/MODEL36/"
        register_discovered_reels(state, [url], self.start, self.config)
        self.assertEqual(self.config.analysis_model, "gemini-3.6-flash")
        self.assertEqual(state["reels"][url]["analysis_model"], "gemini-3.6-flash")
        self.assertEqual(build_analyzer_args(self.config, url), ["--url", url, "--model", "gemini-3.6-flash"])

    def test_cli_parse_defaults_to_apify_and_web_tracking(self) -> None:
        cfg = parse_api_track_command(["--dry-run", "--hashtag-query", "패션 OR 오오티디"])
        self.assertEqual(cfg.provider, "apify")
        self.assertEqual(cfg.collector_mode, "web")
        self.assertEqual(cfg.daily_new_limit, 100)
        self.assertEqual(cfg.discovery_days, 1)
        self.assertEqual(cfg.max_tracked_reels, 100)
        self.assertEqual(cfg.track_days, 7)
        self.assertEqual(cfg.track_interval_hours, 2.0)
        self.assertEqual(cfg.hashtags, ("패션", "오오티디"))

        hybrid_cfg = parse_api_track_command(["--collector-mode", "hybrid", "--dry-run"])
        self.assertEqual(hybrid_cfg.collector_mode, "hybrid")

    def test_resolve_provider_api_key_reads_api_keys_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("# comment\nAPIFY_TOKEN=apify_api_from_file\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(resolve_provider_api_key("apify", env_path=env_file), "apify_api_from_file")
                self.assertEqual(resolve_provider_api_key("hikerapi", env_path=env_file), "")
            with mock.patch.dict(os.environ, {"APIFY_TOKEN": "apify_api_from_env"}, clear=True):
                self.assertEqual(resolve_provider_api_key("apify", env_path=env_file), "apify_api_from_env")

    def test_deepmine_payload_and_live_discovery_with_mock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ApiTrackConfig(
                data_dir=Path(tmp),
                provider="apify",
                hashtags=("패션", "오오티디"),
                only_posts_newer_than="2026-12-23",
            )
            payload = build_deepmine_payload(cfg, 10)
            self.assertEqual(payload["keywords"], ["패션", "오오티디"])
            self.assertEqual(payload["maxResults"], 10)
            self.assertEqual(payload["sortBy"], "newest")
            self.assertEqual(payload["onlyPostsNewerThan"], "2026-12-23")
            self.assertTrue(payload["searchCreatorReels"])

            with mock.patch("scripts.instagram_reels_python.run_api_tracking") as mock_run:
                mock_run.return_value = 0
                rc = launcher_main(["api-track", "--data-dir", tmp, "--only-posts-newer-than", "2026-12-23"])
                self.assertEqual(rc, 0)
                self.assertEqual(mock_run.call_args.args[0].only_posts_newer_than, "2026-12-23")

    def test_cli_dry_run_and_live_key_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {}, clear=True):
                with mock.patch("src.reels.api_tracking.API_KEYS_ENV_PATH", Path(tmp) / "missing.env"):
                    self.assertEqual(launcher_main(["api-track", "--data-dir", tmp, "--dry-run"]), 0)
                    self.assertEqual(launcher_main(["api-track", "--data-dir", tmp, "--provider", "apify"]), 1)


if __name__ == "__main__":
    unittest.main()
