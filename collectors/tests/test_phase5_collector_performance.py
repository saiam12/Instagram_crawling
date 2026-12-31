"""Phase 5 TDD tests: collector & Android P1 performance optimizations and safe retention."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree

from src.reels import android_metric_worker, android_reel_metrics, collection_pause, fashion_beauty_collection
from src.reels.android_metric_queue import REEL_HISTORY_DIRECTORY, _android_metric_queue_paths
from src.reels.android_reel_metrics import AndroidMetricResult, AndroidReelMetricsEnricher, parse_ui_xml
from src.reels.collection_settings import REEL_HISTORY_FILENAME
from src.reels.fashion_beauty_scheduler import DatasetConfig
from src.reels.reel_history import LongReelStore
from src.reels.reel_records import filter_new_urls
from src.reels.reel_store import write_csv_records


SAMPLE_REEL_XML = """<hierarchy>
  <node text="creator" resource-id="com.instagram.android:id/clips_author_username" bounds="[0,0][100,40]" />
  <node text="" resource-id="com.instagram.android:id/clips_video_container" bounds="[0,40][1080,1800]" />
  <node text="123" content-desc="Like number is 123" resource-id="com.instagram.android:id/like_count" bounds="[900,1000][1040,1080]" />
  <node text="45" content-desc="Comment number is 45" resource-id="com.instagram.android:id/comment_count" bounds="[900,1100][1040,1180]" />
  <node text="12" content-desc="Share count 12" resource-id="com.instagram.android:id/share_count" bounds="[900,1200][1040,1280]" />
  <node text="7" content-desc="Save number is 7" resource-id="com.instagram.android:id/save_count" bounds="[900,1300][1040,1380]" />
  <node text="hello #fashion" resource-id="com.instagram.android:id/clips_caption_component" bounds="[40,1500][800,1600]" />
</hierarchy>"""


class Phase5CollectorPerformanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_reel_store_maintains_url_index_and_scoped_enrichment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / REEL_HISTORY_DIRECTORY / REEL_HISTORY_FILENAME
            store = await LongReelStore.create(csv_path, flush_record_count=100, disable_recollect_cooldown=True)
            for idx in range(50):
                await store.append({
                    "collected_at": "2026-04-01T00:00:00.000Z",
                    "url": f"https://www.instagram.com/reels/CODE{idx:03d}/",
                    "username": f"user{idx}",
                    "view_count": 1000 + idx,
                    "follower_count": 500,
                })

            self.assertTrue(store.has_url("https://www.instagram.com/reel/CODE025/"))
            self.assertFalse(store.has_url("https://www.instagram.com/reel/CODE999/"))
            self.assertEqual(
                filter_new_urls(
                    [
                        "https://www.instagram.com/reel/CODE010/",
                        "https://www.instagram.com/reel/CODE999/",
                    ],
                    store,
                ),
                ["https://www.instagram.com/reel/CODE999/"],
            )

            target_record = {
                "collected_at": "2026-04-01T00:00:00.000Z",
                "url": "https://www.instagram.com/reels/CODE049/",
            }
            with patch(
                "src.reels.reel_records.calculate_reel_derived_fields",
                wraps=android_metric_worker.enrich_reel_collection_rows.__globals__["calculate_reel_derived_fields"],
            ) as calc_spy:
                updated = await store.enrich_latest_snapshot(
                    target_record,
                    android_result=AndroidMetricResult(metrics={"like_count": 777, "share_count": 33}),
                )
            self.assertTrue(updated)
            # Scoped enrichment should only recompute snapshots for CODE049 (1 row), not all 50 URLs.
            self.assertLessEqual(calc_spy.call_count, 2)
            self.assertEqual(store.rows_by_url["https://www.instagram.com/reels/CODE049/"][-1]["like_count"], 777)

    async def test_parse_ui_xml_lru_cache_avoids_repeated_elementtree_parses(self) -> None:
        if hasattr(android_reel_metrics, "_parse_ui_xml_cached"):
            android_reel_metrics._parse_xml_root.cache_clear()
        android_reel_metrics._parse_ui_xml_cached.cache_clear()
        real_fromstring = ElementTree.fromstring
        with patch("src.reels.android_reel_metrics.ElementTree.fromstring", wraps=real_fromstring) as spy:
            first = parse_ui_xml(SAMPLE_REEL_XML)
            first.clear()  # Mutating caller list must not corrupt cached nodes.
            second = parse_ui_xml(SAMPLE_REEL_XML)
            third = parse_ui_xml(SAMPLE_REEL_XML)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(len(second), 7)
        self.assertEqual(len(third), 7)

    async def test_dump_ui_and_metric_extractors_share_single_xml_parse(self) -> None:
        import subprocess
        from src.reels.android_reel_metrics import (
            AdbAndroidUiDriver,
            _is_reel_ready_for_metrics,
            _reel_authors,
            extract_recollection_metrics,
        )

        android_reel_metrics._parse_xml_root.cache_clear()
        android_reel_metrics._parse_ui_xml_cached.cache_clear()
        driver = AdbAndroidUiDriver(Path("adb.exe"), device_id="emulator-5554")
        real_fromstring = ElementTree.fromstring
        with patch.object(
            driver,
            "_run",
            return_value=subprocess.CompletedProcess([], 0, stdout=SAMPLE_REEL_XML, stderr=""),
        ), patch("src.reels.android_reel_metrics.ElementTree.fromstring", wraps=real_fromstring) as spy:
            dumped = driver.dump_ui()
            self.assertTrue(_is_reel_ready_for_metrics(dumped))
            self.assertEqual(_reel_authors(dumped), ["creator"])
            metrics, _ = extract_recollection_metrics(dumped)
            self.assertEqual(metrics["like_count"], 123)
        self.assertEqual(spy.call_count, 1)

    async def test_collection_pause_caches_stat_and_scopes_route_pattern(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pause_path = Path(tmp) / ".collection-paused"
            with patch.object(collection_pause, "PAUSE_FILE", pause_path):
                collection_pause.resume("resume")
                exists_calls = 0
                real_exists = Path.exists

                def counting_exists(self_path: Path) -> bool:
                    nonlocal exists_calls
                    if self_path == pause_path:
                        exists_calls += 1
                    return real_exists(self_path)

                with patch.object(Path, "exists", counting_exists):
                    for _ in range(200):
                        self.assertFalse(collection_pause.is_paused())
                    self.assertLessEqual(exists_calls, 2)
                    collection_pause.pause()
                    self.assertTrue(collection_pause.is_paused())
                    collection_pause.resume("resume")
                    self.assertFalse(collection_pause.is_paused())

                context = SimpleNamespace(on=lambda *args: None, route=AsyncMock())
                await collection_pause.install_context(context)
                pattern = context.route.call_args.args[0]
                self.assertNotEqual(pattern, "**/*")

    async def test_apply_completed_android_jobs_writes_count_history_once_and_caches_reads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            history_path = data_dir / REEL_HISTORY_DIRECTORY / REEL_HISTORY_FILENAME
            history_path.parent.mkdir(parents=True, exist_ok=True)
            fields = ["collection_number", "collected_at", "url", "username", "title", "hashtags", "view_count", "like_count", "comment_count", "share_count", "repost_count", "saved_count"]
            write_csv_records(
                history_path,
                [{
                    "collection_number": 1,
                    "collected_at": "2026-04-01T00:00:00.000Z",
                    "url": "https://www.instagram.com/reels/CODE1/",
                    "username": "creator",
                    "title": "hello",
                    "hashtags": "#fashion",
                    "view_count": 1500,
                    "like_count": "",
                    "comment_count": 10,
                    "share_count": "",
                    "repost_count": "",
                    "saved_count": "",
                }],
                fields,
            )
            paths = _android_metric_queue_paths(data_dir)
            paths["completed"].mkdir(parents=True, exist_ok=True)
            (paths["completed"] / "job1.json").write_text(
                json.dumps({
                    "job_id": "job1",
                    "kind": "",
                    "completed_at": "2026-04-01T00:01:00.000Z",
                    "target": {"url": "https://www.instagram.com/reels/CODE1/", "collected_at": "2026-04-01T00:00:00.000Z"},
                    "metrics": {"like_count": 120, "share_count": 5, "repost_count": 2, "saved_count": 9},
                    "compact_fields": [],
                    "recollection": False,
                    "status": "collected",
                    "observed_username": "creator",
                    "observed_caption": "hello",
                }),
                encoding="utf-8",
            )

            with patch(
                "src.reels.reel_history.write_count_history_xlsx",
                wraps=android_metric_worker.write_count_history_xlsx,
            ) as history_spy, patch(
                "src.reels.android_metric_worker.write_count_history_xlsx",
                wraps=android_metric_worker.write_count_history_xlsx,
            ) as worker_spy:
                summary = android_metric_worker.apply_completed_android_metric_jobs(data_dir, export_outputs=True)

            self.assertEqual(summary["applied"], 1)
            self.assertEqual(history_spy.call_count + worker_spy.call_count, 1)

            # Verify mtime caching on _android_view_target_is_collected & fashion_beauty_collection.read_history
            with patch(
                "src.reels.android_metric_worker.read_csv_objects",
                wraps=android_metric_worker.read_csv_objects,
            ) as csv_spy:
                target = {"url": "https://www.instagram.com/reels/CODE1/", "collected_at": "2026-04-01T00:00:00.000Z"}
                self.assertTrue(android_metric_worker._android_view_target_is_collected(data_dir, target))
                self.assertTrue(android_metric_worker._android_view_target_is_collected(data_dir, target))
                self.assertEqual(csv_spy.call_count, 1)

            dataset = DatasetConfig("fashion", data_dir, ("패션",))
            with patch(
                "src.reels.fashion_beauty_collection.open_csv_snapshot",
                wraps=fashion_beauty_collection.open_csv_snapshot,
            ) as snap_spy:
                first_rows = fashion_beauty_collection.read_history(dataset)
                first_rows[0]["title"] = "mutated_locally"
                second_rows = fashion_beauty_collection.read_history(dataset)
                self.assertEqual(snap_spy.call_count, 1)
                self.assertEqual(second_rows[0]["title"], "hello")

    async def test_prune_completed_queue_and_logs_archives_recollection_markers_without_data_loss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            paths = _android_metric_queue_paths(data_dir)
            paths["recollection_completed"].mkdir(parents=True, exist_ok=True)
            paths["pending"].mkdir(parents=True, exist_ok=True)
            logs_dir = data_dir / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)

            # Pending job must NEVER be touched
            pending_file = paths["pending"] / "keep_pending.json"
            pending_file.write_text('{"job_id": "keep"}', encoding="utf-8")

            base_time = time.time() - 20 * 86400
            for idx in range(12):
                marker = paths["recollection_completed"] / f"job_{idx:02d}.json"
                marker.write_text(json.dumps({"job_id": f"job_{idx:02d}", "status": "collected"}), encoding="utf-8")
                os.utime(marker, (base_time + idx, base_time + idx))

            for idx in range(8):
                old_log = logs_dir / f"instagram_collector_2026-01-{idx + 1:02d}_000000.log"
                old_log.write_text("diagnostic line\n", encoding="utf-8")
                os.utime(old_log, (base_time + idx, base_time + idx))

            stats = android_metric_worker.prune_completed_queue_and_logs(
                data_dir,
                keep_completed_files=5,
                keep_diagnostic_logs=3,
            )
            self.assertEqual(stats["archived_recollection_completed"], 7)
            self.assertEqual(len(list(paths["recollection_completed"].glob("*.json"))), 5)
            archive_path = paths["root"] / "recollection_completed_archive.jsonl"
            self.assertTrue(archive_path.is_file())
            archived_lines = [json.loads(line) for line in archive_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual([item["job_id"] for item in archived_lines], [f"job_{idx:02d}" for idx in range(7)])
            self.assertTrue(pending_file.is_file())
            self.assertEqual(stats["pruned_diagnostic_logs"], 5)
            self.assertEqual(len(list(logs_dir.glob("instagram_*"))), 3)


if __name__ == "__main__":
    unittest.main()
