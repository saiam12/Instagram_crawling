"""Phase 6 TDD tests: monitor backend, recommendations, and analysis performance."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

COLLECTORS_ROOT = Path(__file__).resolve().parents[1]
MONITOR_BACKEND = COLLECTORS_ROOT / "monitor" / "backend"
for candidate in (str(MONITOR_BACKEND), str(COLLECTORS_ROOT)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import analysis_data
import recommendations
import server as monitor_server
import state as monitor_state


class Phase6MonitorBackendPerfTests(unittest.TestCase):
    def test_snapshot_caches_recollection_completed_json_across_csv_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data" / "collector"
            queue = root / ".collector" / "android_metric_queue" / "recollection_completed"
            queue.mkdir(parents=True, exist_ok=True)
            history = root / ".collector" / "reels_history_active.csv"
            history.write_text(
                "url,collected_at,collection_number,username,title,view_count\n"
                "https://www.instagram.com/reels/CODE1/,2026-04-01T00:00:00.000Z,1,creator,first,100\n",
                encoding="utf-8",
            )
            marker = queue / "done1.json"
            marker.write_text(
                json.dumps({
                    "target": {"url": "https://www.instagram.com/reels/CODE1/", "collected_at": "2026-04-01T00:00:00.000Z"},
                    "metrics": {"like_count": 50, "share_count": 5, "repost_count": 1, "saved_count": 3},
                    "observed_username": "creator",
                    "observed_caption": "first",
                    "status": "collected",
                }),
                encoding="utf-8",
            )
            snap = monitor_state.Snapshot(root)
            dataset = snap.describe(root, root, "reels")
            rows1, _ = snap.rows(dataset)
            self.assertEqual(rows1[0]["like_count"], 50)
            # Ensure no internal underscore cache keys leak onto row dicts returned by /api/data
            self.assertFalse(any(key.startswith("_") for key in rows1[0]))

            # Modify history CSV so Snapshot.rows() cache misses, while done1.json stays unchanged
            time.sleep(0.02)
            history.write_text(
                "url,collected_at,collection_number,username,title,view_count\n"
                "https://www.instagram.com/reels/CODE1/,2026-04-01T00:00:00.000Z,1,creator,first,100\n"
                "https://www.instagram.com/reels/CODE2/,2026-04-01T00:05:00.000Z,1,creator2,second,200\n",
                encoding="utf-8",
            )
            real_read_json = monitor_state.read_json
            marker_reads = 0

            def spy_read_json(path: Path) -> dict:
                nonlocal marker_reads
                if Path(path) == marker:
                    marker_reads += 1
                return real_read_json(path)

            with patch.object(monitor_state, "read_json", side_effect=spy_read_json):
                rows2, _ = snap.rows(dataset)
            self.assertEqual(len(rows2), 2)
            self.assertEqual(marker_reads, 0)

    def test_snapshot_logs_scans_incrementally_from_previous_offset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data" / "collector"
            log_dir = root / ".collector"
            log_dir.mkdir(parents=True, exist_ok=True)
            py_log = log_dir / "python.log"
            initial_block = (
                "2026-04-01T09:00:00.000+09:00 [PYTHON] collector_started | mode=fashion\n"
                + ("2026-04-01T09:00:01.000+09:00 [PYTHON] reel_saved | https://www.instagram.com/reels/A/\n" * 400)
            )
            py_log.write_text(initial_block, encoding="utf-8")

            snap = monitor_state.Snapshot(root)
            dataset = snap.describe(root, root, "reels")
            events1 = snap.logs(dataset)
            self.assertTrue(any(e["event"] == "collector_started" for e in events1))

            # Force past 60s check window and append a new lifecycle event
            for key in list(snap.log_history):
                entry = snap.log_history[key]
                snap.log_history[key] = (entry[0] - 120.0, *entry[1:])
            time.sleep(0.02)
            appended = "2026-04-01T09:10:00.000+09:00 [PYTHON] collection_stopped | reason=done\n"
            with py_log.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(appended)

            events2 = snap.logs(dataset)
            self.assertTrue(any(e["event"] == "collector_started" for e in events2))
            self.assertTrue(any(e["event"] == "collection_stopped" for e in events2))
            # Verify offset tracking stored in log_history (incremental scan state)
            self.assertTrue(hasattr(snap, "_log_scan_offsets") and py_log in snap._log_scan_offsets)
            self.assertEqual(snap._log_scan_offsets[py_log][0], py_log.stat().st_size)

    def test_monitor_overview_exposes_stable_revision_until_data_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            collectors_dir = Path(tmp) / "collectors"
            data_dir = collectors_dir / "data" / "collector"
            history = data_dir / ".collector" / "reels_history_active.csv"
            history.parent.mkdir(parents=True, exist_ok=True)
            history.write_text(
                "url,collected_at,collection_number,username,title,view_count\n"
                "https://www.instagram.com/reels/CODE1/,2026-04-01T00:00:00.000Z,1,creator,first,100\n",
                encoding="utf-8",
            )
            runtime_dir = collectors_dir / "runtime" / "monitor"
            with patch.object(monitor_state, "COLLECTORS", collectors_dir), patch.object(
                monitor_server, "COLLECTORS", collectors_dir
            ), patch.object(monitor_server, "RUNTIME", runtime_dir):
                mon = monitor_server.Monitor(data_dir)
                mon.sample()
                ov1 = mon.overview()
                self.assertIn("revision", ov1)
                mon.sample()
                ov2 = mon.overview()
                self.assertEqual(ov1["revision"], ov2["revision"])

                time.sleep(0.02)
                history.write_text(
                    "url,collected_at,collection_number,username,title,view_count\n"
                    "https://www.instagram.com/reels/CODE1/,2026-04-01T00:00:00.000Z,1,creator,first,100\n"
                    "https://www.instagram.com/reels/CODE2/,2026-04-01T00:02:00.000Z,1,creator,second,300\n",
                    encoding="utf-8",
                )
                mon.sample()
                ov3 = mon.overview()
                self.assertGreater(ov3["revision"], ov2["revision"])
                mon.stop.set()

    def test_recommendations_skips_xlsx_when_json_exists_strips_scenes_for_worker_and_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data" / "collector"
            root.mkdir(parents=True, exist_ok=True)
            analysis_path = root / "reel_analysis.json"
            analysis_path.write_text(
                json.dumps([
                    {
                        "reel_id": "HAVEJSON",
                        "title": "겨울 코트 룩북",
                        "hashtags": "#패션",
                        "analysis": {
                            "summary": "겨울 코트 추천",
                            "scene_details": [{"scene_number": 1, "start_second": 0, "end_second": 5, "visual_description": "coat"}],
                        },
                    },
                    {
                        "reel_id": "MISSINGMETRIC",
                        "title": "봄 자켓 코디",
                        "hashtags": "#코디",
                        "analysis": {
                            "summary": "봄 자켓",
                            "scene_details": [{"scene_number": 1, "start_second": 0, "end_second": 4, "visual_description": "jacket"}],
                        },
                    },
                ]),
                encoding="utf-8",
            )
            (root / "reels.json").write_text(
                json.dumps([
                    {"url": "https://www.instagram.com/reel/HAVEJSON/", "collected_at": "2026-04-01T00:00:00Z", "view_count": 500}
                ]),
                encoding="utf-8",
            )
            # Even if reels.xlsx also exists alongside reels.json, it must NOT be parsed!
            (root / "reels.xlsx").write_bytes(b"corrupt-xlsx-should-not-be-read-when-reels-json-exists")

            latest, _users, _sources, warnings = recommendations.collected_metrics({"HAVEJSON", "MISSINGMETRIC"}, root)
            self.assertIn("HAVEJSON", latest)
            self.assertEqual(warnings, [])

            # read_analysis mtime cache avoids re-parsing unchanged reel_analysis.json
            first = analysis_data.read_analysis(analysis_path)
            with patch.object(analysis_data.json, "loads", side_effect=AssertionError("should hit analysis cache")):
                second = analysis_data.read_analysis(analysis_path)
            self.assertEqual(len(first["rows"]), len(second["rows"]))

            # Recommendations.search strips scene_details sent to subprocess worker, but keeps scene_details in references
            svc = recommendations.Recommendations(data_root=root)
            fake_semantic = {
                "model": "gemini-embedding-2-preview",
                "cache": {"requested": 0, "cached": 2},
                "semantic": [
                    {"reel_id": "HAVEJSON", "cosine_similarity": 0.91},
                    {"reel_id": "MISSINGMETRIC", "cosine_similarity": 0.42},
                ],
            }
            with patch.object(svc, "worker", return_value=fake_semantic) as worker_mock:
                res = svc.search({
                    "dataset": svc.dataset_id,
                    "country": "all",
                    "brief": {"product": "겨울 코트", "target": "20대 여성", "purpose": "인지"},
                })
            sent_docs = worker_mock.call_args.args[0]["documents"]
            self.assertTrue(all("scene_details" not in doc for doc in sent_docs))
            self.assertTrue(any(ref.get("scene_details") for ref in res["references"]))


if __name__ == "__main__":
    unittest.main()
