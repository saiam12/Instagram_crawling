from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from src.exporters.instagram_collector import write_xlsx_workbook
from src.reels import android_metric_worker, fashion_beauty_collection, instagram_hashtag_search, instagram_reels_browser
from src.reels.android_reel_metrics import AndroidMetricsError, AndroidReelMetricsEnricher
from src.reels.caption_refresh import (
    drain_caption_refresh_queue,
    enqueue_caption_refresh_job,
    list_pending_caption_refresh_jobs,
)
from src.reels.fashion_beauty_scheduler import DatasetConfig, DueJob, RunConfig
from src.reels.refresh_inbox import RefreshInbox


class Phase2AndroidAndCollectorSpofTests(unittest.TestCase):
    def test_verify_reel_caption_resets_last_caption_modified_on_subsequent_matching_reels(self) -> None:
        driver = SimpleNamespace()
        enricher = AndroidReelMetricsEnricher(driver=driver)
        xml_mismatch = (
            '<hierarchy><node resource-id="com.instagram.android:id/clips_caption_component" '
            'text="완전히 수정된 새 캡션입니다" content-desc="완전히 수정된 새 캡션입니다" /></hierarchy>'
        )
        enricher._verify_reel_caption(
            xml_mismatch,
            author="alice",
            expected_username="alice",
            expected_caption="예전 원본 캡션입니다",
        )
        self.assertTrue(getattr(enricher, "_last_caption_modified", False))

        xml_match = (
            '<hierarchy><node resource-id="com.instagram.android:id/clips_caption_component" '
            'text="정상 일치하는 캡션입니다" content-desc="정상 일치하는 캡션입니다" /></hierarchy>'
        )
        enricher._verify_reel_caption(
            xml_match,
            author="bob",
            expected_username="bob",
            expected_caption="정상 일치하는 캡션입니다",
        )
        self.assertFalse(
            getattr(enricher, "_last_caption_modified", False),
            "_last_caption_modified must reset to False when a subsequent Reel caption matches",
        )

    def test_recover_app_restores_driver_ui_dump_timeout_after_failure(self) -> None:
        class StubDriver:
            def __init__(self) -> None:
                self._ui_dump_timeout_seconds = 15.0

            def restart_instagram(self, reel_url: str) -> None:
                pass

            def dump_ui(self) -> str:
                raise AndroidMetricsError("UI dump timed out")

        driver = StubDriver()
        enricher = AndroidReelMetricsEnricher(driver=driver, ui_delay_seconds=0.1)
        with patch("src.reels.android_reel_metrics.time.sleep"):
            err = enricher.recover_app("https://www.instagram.com/reels/R1/", timeout_seconds=6.0)
        self.assertIn("UI dump timed out", err)
        self.assertEqual(driver._ui_dump_timeout_seconds, 15.0)

    def test_drain_caption_refresh_queue_with_none_page_preserves_jobs_without_incrementing_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            enqueue_caption_refresh_job(
                data_dir,
                url="https://www.instagram.com/reels/NONEPAGE1/",
                shortcode="NONEPAGE1",
                username="creator",
            )
            for _ in range(4):
                drained = asyncio.run(drain_caption_refresh_queue(None, data_dir, cooldown_seconds=0))
                self.assertEqual(drained, 0)

            pending = list_pending_caption_refresh_jobs(data_dir)
            self.assertEqual(len(pending), 1, "Job must remain pending when page is None")
            self.assertEqual(int(pending[0].get("attempts") or 0), 0)
            failed_dir = data_dir / ".collector" / "android_metric_queue" / "caption_refresh_failed"
            self.assertEqual(list(failed_dir.glob("*.json")) if failed_dir.exists() else [], [])

    def test_android_device_busy_waits_without_triggering_emulator_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            android_metric_worker.enqueue_android_metric_job(
                data_dir,
                {"url": "https://www.instagram.com/reels/BUSY1/", "collected_at": "2026-11-01T00:00:00Z", "username": "u"},
            )
            ready_calls = {"count": 0}

            class BusyPeerEnricher:
                def __init__(self) -> None:
                    self.recover_emulator = Mock(return_value="")

                def _ready(self) -> str:
                    ready_calls["count"] += 1
                    if ready_calls["count"] >= 3:
                        instagram_reels_browser.request_collection_stop(
                            data_dir, source="python", reason="test done", consecutive_failures=0
                        )
                    return "Android device busy: another collector owns emulator-5554"

                def reset_connection(self) -> None:
                    pass

                def close(self) -> None:
                    pass

            enricher = BusyPeerEnricher()
            with patch.object(android_metric_worker, "AndroidReelMetricsEnricher", return_value=enricher), \
                 patch.object(android_metric_worker, "ANDROID_DEVICE_RECONNECT_SECONDS", 0.01), \
                 patch.object(android_metric_worker.time, "sleep"):
                android_metric_worker.run_android_metric_worker(data_dir)

            enricher.recover_emulator.assert_not_called()
            self.assertEqual(android_metric_worker.android_metric_queue_counts(data_dir)["pending"], 1)

    def test_recollection_batches_cleanup_temp_url_files_on_prepare_error_and_enforce_hang_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fashion_root = root / ".datasets" / "fashion"
            beauty_root = root / ".datasets" / "beauty"
            fashion_root.mkdir(parents=True)
            beauty_root.mkdir(parents=True)
            config = RunConfig(
                data_root=root,
                domains=("fashion", "beauty"),
                collector_mode="web",
            )
            # Batch 2 has empty URLs -> raises ValueError during preparation; batch 1 temp file must not leak.
            with self.assertRaises(ValueError):
                asyncio.run(
                    fashion_beauty_collection.invoke_generic_recollection_batches(
                        config=config,
                        batches=[("fashion", ["https://www.instagram.com/reels/A1/"]), ("beauty", [])],
                    )
                )
            leaked = list(fashion_root.glob(".fashion_beauty_urls.*.txt"))
            self.assertEqual(leaked, [], f"Leaked temporary URL files: {leaked}")

            # Hung recollection must time out instead of blocking supervisor forever.
            now = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
            deadline = now + timedelta(hours=1)
            stop_event = asyncio.Event()
            job = DueJob(dataset="fashion", url="https://www.instagram.com/reels/HANG1/", due_at=now)

            async def hung_batches(**kwargs):
                await asyncio.sleep(60)
                return [0]

            with patch.object(fashion_beauty_collection, "invoke_generic_recollection_batches", side_effect=hung_batches), \
                 patch.object(fashion_beauty_collection, "RECOLLECTION_BATCH_TIMEOUT_SECONDS", 0.05, create=True):
                outcomes = asyncio.run(
                    asyncio.wait_for(
                        fashion_beauty_collection._invoke_recollection_batches_before_deadline(
                            fashion_beauty_collection.invoke_generic_collector,
                            lambda: now,
                            deadline,
                            config=config,
                            batches=[("fashion", (job,))],
                            stop_event=stop_event,
                        ),
                        timeout=0.5,
                    )
                )
            self.assertEqual(outcomes[0][1], 2)
            self.assertIn("timeout", outcomes[0][2].casefold())

    def test_hashtag_search_acquires_browser_profile_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = Path(tmp) / "profile"
            profile_dir.mkdir(parents=True)
            lock_file = profile_dir / ".instagram-profile.lock"
            lock_file.write_text(
                json.dumps({"pid": os.getppid(), "started_at": datetime.now(timezone.utc).isoformat(), "token": "busy"}),
                encoding="utf-8",
            )
            queue: asyncio.Queue[str | None] = asyncio.Queue()
            queue.put_nowait(None)

            class FakePlaywrightCM:
                async def __aenter__(self):
                    raise AssertionError("Playwright must not launch when profile lock is held")

                async def __aexit__(self, *args):
                    pass

            with patch.object(instagram_hashtag_search, "PROFILE_LOCK_WAIT_SECONDS", 0.1, create=True), \
                 patch.object(instagram_hashtag_search, "load_playwright", return_value=FakePlaywrightCM):
                with self.assertRaises(RuntimeError):
                    asyncio.run(
                        instagram_hashtag_search.collect_python_exact_hashtag_count_stream(
                            queue,
                            profile_dir=profile_dir,
                        )
                    )

    def test_refresh_inbox_drain_releases_mutex_during_publish_and_cleans_staged_workbooks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "input.xlsx"
            write_xlsx_workbook(
                source,
                [("reels", [["url", "collected_at"], ["https://www.instagram.com/reels/INBOX1/", "2026-11-01T00:00:00Z"]])],
            )
            inbox = RefreshInbox(source, root)
            inbox.poll()

            mutex_free_during_export = {"ok": False}
            orig_export = instagram_reels_browser.LongReelStore.export_outputs

            async def checked_export(store_self):
                acquired = inbox.mutex.acquire(blocking=False)
                if acquired:
                    mutex_free_during_export["ok"] = True
                    inbox.mutex.release()
                return await orig_export(store_self)

            with patch.object(instagram_reels_browser.LongReelStore, "export_outputs", checked_export):
                urls = inbox.drain()

            self.assertEqual(urls, ["https://www.instagram.com/reels/INBOX1/"])
            self.assertTrue(mutex_free_during_export["ok"], "RefreshInbox.mutex should not be held during async store publish")
            staged_xlsx = list(inbox.folder.glob("*.xlsx"))
            self.assertEqual(staged_xlsx, [], f"Staged workbooks should be unlinked after registration: {staged_xlsx}")


if __name__ == "__main__":
    unittest.main()
