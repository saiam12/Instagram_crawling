from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

import embedding_search as embedding
import reel_analyzer
import reel_insights
from input_sources import normalize_reel_url
from pool import local as local_pool
from pool.sheets import SheetsKeyPool
from tests.test_audience_schema import sample_analysis


class Phase3PoolAndAnalyzerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def _make_sheets_pool(self) -> SheetsKeyPool:
        env = {
            "GEMINI_API_KEYS": "{a:secret-a,b:secret-b}",
            "GEMINI_MODELS": "gemini-3.6-flash",
            "GEMINI_POOL_MODE": "sheets",
            "GEMINI_POOL_URL": "https://script.google.com/macros/s/test/exec",
            "GEMINI_POOL_TOKEN": "t" * 40,
            "GEMINI_POOL_USER": "tester",
        }
        patcher = patch.dict("os.environ", env)
        patcher.start()
        self.addCleanup(patcher.stop)
        pool = SheetsKeyPool()
        pool.pending_dir = self.root / ".pool_pending"
        pool.pending_dir.mkdir(parents=True, exist_ok=True)
        return pool

    def test_sheets_pool_quarantines_corrupt_or_rejected_pending_and_retries_lock_timeout(self) -> None:
        pool = self._make_sheets_pool()
        (pool.pending_dir / "01_corrupt.json").write_text("", encoding="utf-8")
        (pool.pending_dir / "02_rejected.json").write_text(
            json.dumps({
                "endpoint": pool.url,
                "user": pool.user,
                "payload": {"request_id": "stale:0", "status": "성공"},
            }),
            encoding="utf-8",
        )

        responses = [
            Mock(json=Mock(return_value={"ok": False, "error": "요청 ID 또는 예약 소유자를 확인하세요."}), raise_for_status=Mock()),
            Mock(json=Mock(return_value={"ok": False, "error": "Lock timeout: another process holds ScriptLock"}), raise_for_status=Mock()),
            Mock(
                json=Mock(return_value={
                    "ok": True,
                    "selected": {"key_label": "a", "model": "gemini-3.6-flash", "request_id": "req-1:0"},
                }),
                raise_for_status=Mock(),
            ),
        ]
        with patch("pool.sheets.requests.post", side_effect=responses), \
             patch("pool.sheets.time.sleep"):
            combo = pool.acquire_blocking(max_wait_sec=5)
            pool._stop_heartbeat()

        self.assertEqual(combo.key_label, "a")
        self.assertEqual(list(pool.pending_dir.glob("*.json")), [])
        quarantined = sorted(p.name for p in (pool.pending_dir / "quarantine").glob("*.json"))
        self.assertEqual(quarantined, ["01_corrupt.json", "02_rejected.json"])

    def test_local_key_pool_reloads_state_atomically_across_concurrent_instances(self) -> None:
        state_file = self.root / "state.json"
        limits_file = self.root / "limits.json"
        limits_file.write_text(json.dumps({"m1": {"rpm": 5, "rpd": 1}, "m2": {"rpm": 5, "rpd": 5}}), encoding="utf-8")
        with patch.object(local_pool, "STATE_PATH", state_file), \
             patch.object(local_pool, "LIMITS_PATH", limits_file), \
             patch.dict("os.environ", {"GEMINI_API_KEYS": "{a:key-a}", "GEMINI_MODELS": "m1,m2"}):
            pool1 = local_pool.GeminiKeyPool()
            pool2 = local_pool.GeminiKeyPool()
            first = pool1.acquire()
            second = pool2.acquire()
        self.assertEqual(first.combo_id, "a:m1")
        self.assertEqual(second.combo_id, "a:m2", "Second instance must reload shared state instead of double-booking a:m1")

    def test_embedding_vectors_releases_sqlite_lock_during_http_recovers_corrupt_db_and_marks_daily_429(self) -> None:
        cache_path = self.root / "corrupt.sqlite3"
        cache_path.write_bytes(b"corrupted non-sqlite header bytes")

        lock_free_during_http = {"ok": False}

        from contextlib import closing

        def fake_request_embeddings(texts):
            with closing(sqlite3.connect(cache_path, timeout=0.1)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("ROLLBACK")
            lock_free_during_http["ok"] = True
            return [[1.0] + [0.0] * (embedding.DIMENSIONS - 1) for _ in texts]

        with patch.object(embedding, "request_embeddings", side_effect=fake_request_embeddings):
            vecs, stats = embedding.vectors(["hello fashion"], cache_path)
        self.assertEqual(stats, {"requested": 1, "cached": 0})
        self.assertEqual(len(vecs), 1)
        self.assertTrue(lock_free_during_http["ok"], "SQLite write lock must NOT be held during remote HTTP calls")

        # Also check daily 429 classification & GEMINI_POOL_MODE=local support in request_embeddings
        fake_pool = Mock()
        fake_pool.acquire_blocking.return_value = SimpleNamespace(api_key="k", key_label="a", model=embedding.EMBEDDING_MODEL, combo_id="a:emb")
        http_resp = Mock(status_code=429, text='{"error": {"message": "GenerateRequestsPerDayPerProject exceeded"}}')
        http_err = requests.HTTPError("429 Client Error", response=http_resp)
        bad_post = Mock(side_effect=http_err)
        with patch.dict("os.environ", {"GEMINI_POOL_MODE": "local"}), \
             patch.object(embedding, "GeminiKeyPool", return_value=fake_pool, create=True), \
             patch.object(embedding.requests, "post", bad_post):
            with self.assertRaises(requests.HTTPError):
                embedding.request_embeddings(["query"])
        fake_pool.mark_quota_error.assert_called_once()

    def test_reel_analyzer_records_schema_validation_failure_as_failed_and_retries_in_process(self) -> None:
        pool = self._make_sheets_pool()
        bad_resp = SimpleNamespace(
            text='{"not_valid_schema": true}',
            usage_metadata=SimpleNamespace(prompt_token_count=10, candidates_token_count=5, total_token_count=15),
        )
        good_resp = SimpleNamespace(
            text=json.dumps({**sample_analysis(), "summary": "recovered in process"}),
            usage_metadata=SimpleNamespace(prompt_token_count=20, candidates_token_count=30, total_token_count=50),
        )
        client = Mock()
        client.models.generate_content.side_effect = [bad_resp, good_resp]

        sel1 = {"ok": True, "selected": {"key_label": "a", "model": "gemini-3.6-flash", "request_id": "r1:0"}}
        sel2 = {"ok": True, "selected": {"key_label": "b", "model": "gemini-3.6-flash", "request_id": "r2:0"}}
        with patch.object(pool, "_post", side_effect=[sel1, {"ok": True}, sel2, {"ok": True}]) as post, \
             patch.object(reel_analyzer.genai, "Client", return_value=client):
            parsed = reel_analyzer._analyze_inline(pool, b"video-bytes", "video/mp4")

        self.assertEqual(parsed["summary"], "recovered in process")
        finish_calls = [c for c in post.call_args_list if c.args and c.args[0] == "finish"]
        self.assertEqual(len(finish_calls), 2)
        self.assertEqual(finish_calls[0].kwargs["status"], "실패", "Schema validation failure must be recorded as 실패, not 성공")
        self.assertEqual(finish_calls[0].kwargs["total_tokens"], 15)
        self.assertEqual(finish_calls[1].kwargs["status"], "성공")

    def test_reel_insights_force_reanalyzes_all_batches_and_restores_environ(self) -> None:
        input_path = self.root / "reel_analysis.json"
        output_path = self.root / "reel_insights.json"
        report_path = self.root / "reel_insights.html"
        state_path = self.root / "state.json"

        records = [
            {
                "reel_id": f"R{i:02d}",
                "title": f"Reel {i}",
                "analysis": {"summary": f"s{i}", "hook": "h", "body_structure": "b", "editing": "e"},
            }
            for i in range(15)
        ]
        input_path.write_text(json.dumps(records), encoding="utf-8")

        # Mark first 14 as already matching fingerprint; 15th is new -> previously broke `if force and not pending:`!
        compact = [reel_insights.compact_record(r) for r in records]
        hook_val = reel_insights.HOOK_TYPES[0]
        existing_videos = [
            {
                "reel_id": c["reel_id"],
                "title": f"Title {c['reel_id']}",
                "hook_type": hook_val,
                "scene_patterns": ["전신 착장"],
                "movement_patterns": ["걷기"],
                "features": ["f1", "f2"],
                "source_fingerprint": reel_insights.record_fingerprint(c),
            }
            for c in compact[:14]
        ]
        output_path.write_text(json.dumps({"videos": existing_videos}), encoding="utf-8")

        batch_sizes: list[int] = []

        def fake_analyze_batch(batch_records, model=reel_insights.MODEL):
            batch_sizes.append(len(batch_records))
            return reel_insights.InsightBatch(
                videos=[
                    reel_insights.VideoInsight(
                        reel_id=r["reel_id"],
                        title=f"Title {r['reel_id']}",
                        hook_type=hook_val,
                        scene_patterns=["제품 클로즈업"],
                        movement_patterns=["손동작"],
                        features=["특징1", "특징2"],
                    )
                    for r in batch_records
                ],
                common_scene_patterns=["제품 클로즈업"],
                common_movement_patterns=["손동작"],
                common_hook_patterns=[hook_val],
                summary="전체 재분석 완료",
            )

        with patch.dict("os.environ", {"GEMINI_MODELS": "gemini-3.8-flash"}), \
             patch.object(reel_insights, "analyze_batch", side_effect=fake_analyze_batch):
            status = reel_insights.run(
                input_path=input_path,
                output_path=output_path,
                report_path=report_path,
                state_path=state_path,
                batch_size=10,
                force=True,
                model="gemini-3.6-flash",
            )
            self.assertEqual(os.environ["GEMINI_MODELS"], "gemini-3.8-flash")

        self.assertEqual(status, "succeeded")
        self.assertEqual(batch_sizes, [10, 5], "force=True must re-analyze all 15 videos across 2 batches")

    def test_input_sources_normalizes_www_post_and_profile_reel_urls_and_rejects_empty_reels_root(self) -> None:
        self.assertEqual(
            normalize_reel_url("https://www.instagram.com/p/ABC123/?igsh=tracking"),
            "https://www.instagram.com/reels/ABC123/",
        )
        self.assertEqual(
            normalize_reel_url("https://www.instagram.com/some_creator/reel/XYZ789/"),
            "https://www.instagram.com/reels/XYZ789/",
        )
        self.assertEqual(normalize_reel_url("https://www.instagram.com/reels/"), "")


if __name__ == "__main__":
    unittest.main()
