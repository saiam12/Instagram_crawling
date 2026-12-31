from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

MONITOR_BACKEND = Path(__file__).resolve().parents[1] / "monitor" / "backend"
if str(MONITOR_BACKEND) not in sys.path:
    sys.path.insert(0, str(MONITOR_BACKEND))

import cohort_comparison
import recommendations as monitor_rec
import runner as monitor_runner
import server as monitor_server
import state as monitor_state
from src.reels.android_metric_queue import _android_metric_queue_paths
from src.reels.reel_store import write_csv_records


class Phase4MonitorSpofTests(unittest.TestCase):
    def test_recycled_system_pid_access_denied_does_not_deadlock_collector_busy_or_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime_dir = Path(tmp) / "runtime_monitor"
            runs_dir = runtime_dir / "runs"
            runs_dir.mkdir(parents=True)
            job_id = "a" * 32
            (runs_dir / f"{job_id}.json").write_text(
                json.dumps({
                    "id": job_id,
                    "kind": "collector",
                    "state": "running",
                    "pid": 4444,
                    "started_at": "2026-11-01T00:00:00Z",
                    "created_at": "2026-11-01T00:00:00Z",
                }),
                encoding="utf-8",
            )
            monitor = object.__new__(monitor_server.Monitor)
            monitor.lock = threading.RLock()
            monitor.updated_at = ""
            monitor.last_error = ""
            monitor.snapshot = SimpleNamespace(root=monitor_server.COLLECTORS / "data" / "collector")

            # Simulate Windows OpenProcess(0x1000) returning ERROR_ACCESS_DENIED -> alive=None, image=""
            recycled_info = {"pid": 4444, "alive": None, "created_at": "", "image": ""}
            with patch.object(monitor_state, "process_info", return_value=recycled_info), \
                 patch.object(monitor_server, "process_info", return_value=recycled_info), \
                 patch.object(monitor_server, "RUNTIME", runtime_dir):
                owner = monitor_state.owner_info({"pid": 4444, "started_at": "2026-11-01T00:00:00Z"})
                self.assertIs(owner["alive"], False, "Access-denied recycled PID must resolve to alive=False")

                monitor.details = {
                    "data/collector": {
                        "id": "data/collector",
                        "source": "collector",
                        "web": {"process": owner},
                    }
                }
                jobs = monitor.jobs()
                self.assertEqual(jobs[0]["state"], "exit_unknown")
                overview = monitor.overview(source="collector")
                self.assertFalse(overview["collector_busy"])

    def test_monitor_sample_performs_disk_io_outside_monitor_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime_dir = Path(tmp) / "runtime_monitor"
            runtime_dir.mkdir(parents=True)
            monitor = object.__new__(monitor_server.Monitor)
            monitor.lock = threading.RLock()
            monitor.sample_lock = threading.Lock()
            monitor.details = {}
            monitor.previous = {}
            monitor.events = monitor_server.deque(maxlen=100)
            monitor.updated_at = ""
            monitor.last_error = ""

            lock_free_during_detail = {"ok": False}

            def slow_detail(dataset):
                # Another thread (e.g., HTTP /api/overview) must be able to acquire monitor.lock while detail() runs!
                check_done = threading.Event()

                def reader():
                    if monitor.lock.acquire(blocking=False):
                        lock_free_during_detail["ok"] = True
                        monitor.lock.release()
                    check_done.set()

                t = threading.Thread(target=reader)
                t.start()
                check_done.wait(1.0)
                t.join(1.0)
                return {
                    "id": dataset["id"],
                    "label": "패션",
                    "source": "collector",
                    "web": {"label": "수집기 종료", "tone": "danger", "process": {"pid": 0, "alive": False}},
                    "android": {"label": "웹 전용 모드", "tone": "info", "process": {"pid": 0, "alive": False}},
                }

            monitor.snapshot = SimpleNamespace(
                root=monitor_server.COLLECTORS / "data" / "collector",
                datasets=lambda jobs: [{"id": "fashion", "path": Path(tmp)}],
                detail=slow_detail,
            )
            with patch.object(monitor_server, "RUNTIME", runtime_dir), \
                 patch.object(monitor, "ensure_android_diagnostics"):
                monitor.sample()

            self.assertTrue(lock_free_during_detail["ok"], "Monitor.sample() must not hold Monitor.lock during disk reads")

    def test_handler_blocks_cross_site_sec_fetch_has_analysis_token_and_handles_malformed_json_keys(self) -> None:
        analysis_html = (monitor_server.BASE / "web" / "analysis.html").read_text(encoding="utf-8")
        self.assertIn('name="monitor-token"', analysis_html)
        self.assertIn("__MONITOR_TOKEN__", analysis_html)

        handler = object.__new__(monitor_server.Handler)
        handler.server = SimpleNamespace(server_port=8765, monitor=SimpleNamespace())
        handler.path = "/api/analysis"
        handler.headers = {"Host": "127.0.0.1:8765", "Sec-Fetch-Site": "cross-site"}
        with patch.object(handler, "send") as send:
            handler.do_GET()
        self.assertEqual(send.call_args.args[1], 403)

        # Malformed cohort manifest / video.json must raise clean ValueError instead of KeyError
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "manifest.json").write_text("{}", encoding="utf-8")
            (root / "01_views_100x_followers.json").write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                cohort_comparison.comparison_snapshot(root)

            guides = root / "output" / "guides"
            guides.mkdir(parents=True)
            vid_name = "b" * 32 + ".mp4"
            (guides / vid_name).write_bytes(b"mp4")
            (guides / ("b" * 32 + ".video.json")).write_text("{}", encoding="utf-8")
            rec = monitor_rec.Recommendations()
            with patch.object(monitor_rec, "ANALYZER", root):
                with self.assertRaises(ValueError):
                    rec.video_plan(vid_name)

    def test_runner_stops_during_android_boot_when_stop_file_arrives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "monitor"
            runs = Path(tmp) / "runtime" / "monitor" / "runs"
            runs.mkdir(parents=True)
            job_id = "c" * 32
            job_path = runs / f"{job_id}.json"
            job_path.write_text(
                json.dumps({
                    "id": job_id,
                    "kind": "collector",
                    "mode": "hybrid",
                    "command": "fashion",
                    "data_root": str(Path(tmp) / "data"),
                    "args": ["fashion"],
                    "state": "queued",
                }),
                encoding="utf-8",
            )
            # Write .stop immediately so watch_stop catches it while start-android.ps1 is booting
            job_path.with_suffix(".stop").write_text('{"requested_at": "now"}', encoding="utf-8")

            terminated = {"called": False}

            class FakeBootProcess:
                pid = 99999
                returncode = None

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def poll(self):
                    return self.returncode

                def wait(self, timeout=None):
                    if self.returncode is None:
                        time.sleep(0.6)
                    return self.returncode if self.returncode is not None else 0

                def terminate(self):
                    terminated["called"] = True
                    self.returncode = 1

                def kill(self):
                    terminated["called"] = True
                    self.returncode = 1

            with patch.object(monitor_runner, "BASE", base), \
                 patch.object(monitor_runner.subprocess, "Popen", return_value=FakeBootProcess()), \
                 patch.object(sys, "argv", ["runner.py", job_id]):
                code = monitor_runner.main()

            saved = json.loads(job_path.read_text(encoding="utf-8"))
            self.assertTrue(terminated["called"], "Boot process must be terminated when .stop arrives during starting")
            self.assertEqual(saved["state"], "stopped")
            self.assertNotEqual(code, 0)

    def test_recommendations_respects_data_root_caps_retrieval_timeout_and_persists_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "custom_data"
            data_dir.mkdir()
            custom_analysis = data_dir / "reel_analysis.json"
            custom_analysis.write_text(
                json.dumps([{"reel_id": "CUST01", "title": "겨울 코트", "analysis": {"summary": "따뜻한 울 코트"}}]),
                encoding="utf-8",
            )
            jobs_dir = root / "persisted_jobs"
            rec1 = monitor_rec.Recommendations(data_root=data_dir, jobs_dir=jobs_dir)

            # Check retrieval timeout is <= 150s (not 3600s)
            captured_timeout = {}

            def fake_subproc_run(cmd, **kwargs):
                captured_timeout["timeout"] = kwargs.get("timeout")
                return SimpleNamespace(returncode=1, stdout='{"error": "offline"}')

            fake_exe = root / "python.exe"
            fake_exe.write_text("", encoding="utf-8")
            with patch.object(rec1, "_analyzer_executable", return_value=fake_exe, create=True), \
                 patch.object(monitor_rec.subprocess, "run", side_effect=fake_subproc_run):
                search_res = rec1.search({
                    "dataset": rec1.dataset()["id"],
                    "brief": {"product": "코트", "target": "여성", "purpose": "구매"},
                })
            self.assertEqual(search_res["references"][0]["reel_id"], "CUST01")
            self.assertLessEqual(captured_timeout.get("timeout", 3600), 150)

            # Persist completed job on disk and recover across new Recommendations instance
            req_id = "req_persisted_1234567890"
            with patch.object(rec1, "worker", return_value={"plan": {"summary": "saved plan"}}):
                rec1.start({"search_id": search_res["id"], "request_id": req_id})
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if rec1.job(req_id)["state"] == "completed":
                        break
                    time.sleep(0.02)

            rec2 = monitor_rec.Recommendations(data_root=data_dir, jobs_dir=jobs_dir)
            recovered = rec2.job(req_id)
            self.assertEqual(recovered["state"], "completed")
            self.assertEqual(recovered["result"]["plan"]["summary"], "saved plan")

    def test_set_korean_returns_promptly_when_collector_history_lock_is_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            collectors_root = Path(tmp)
            ds_path = collectors_root / "data" / "collector"
            history = ds_path / ".collector" / "reels_history_active.csv"
            write_csv_records(
                history,
                [{"url": "https://www.instagram.com/reels/FAST01/", "collected_at": "2026-11-01T00:00:00Z", "korean": "-"}],
                ["url", "collected_at", "korean"],
            )
            # Hold history_lock with real live parent PID
            from datetime import datetime, timezone
            lock_path = _android_metric_queue_paths(ds_path)["history_lock"]
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path.write_text(
                json.dumps({"pid": os.getppid(), "started_at": datetime.now(timezone.utc).isoformat(), "token": "live"}),
                encoding="utf-8",
            )

            orig_lock_init = monitor_server.save_korean_override.__globals__  # keep clean; patch wait_seconds cap
            from src.reels.process_lock import AtomicProcessLock
            orig_init = AtomicProcessLock.__init__

            def capped_init(self_lock, path, *, wait_seconds=0.0, stale_after_seconds=None):
                orig_init(self_lock, path, wait_seconds=min(wait_seconds, 1.2), stale_after_seconds=stale_after_seconds)

            runtime_dir = collectors_root / "runtime" / "monitor"
            runtime_dir.mkdir(parents=True)
            with patch.object(monitor_server, "COLLECTORS", collectors_root), \
                 patch.object(monitor_state, "COLLECTORS", collectors_root), \
                 patch.object(monitor_server, "RUNTIME", runtime_dir), \
                 patch.object(AtomicProcessLock, "__init__", capped_init):
                monitor = monitor_server.Monitor(ds_path)
                monitor.sample()
                t0 = time.monotonic()
                res = monitor.set_korean({
                    "dataset": "data/collector",
                    "url": "https://www.instagram.com/reels/FAST01/",
                    "korean": True,
                })
                elapsed = time.monotonic() - t0
                monitor.stop.set()
                export_thread = getattr(monitor, "_korean_export_thread", None)
                if export_thread is not None:
                    export_thread.join(timeout=2.0)

            self.assertLess(elapsed, 0.8, f"set_korean blocked for {elapsed:.2f}s while history_lock was held!")
            self.assertIs(res["korean"], True)
            overrides = json.loads((ds_path / ".collector" / "korean_overrides.json").read_text(encoding="utf-8"))
            self.assertIs(overrides["records"]["FAST01"]["korean"], True)


if __name__ == "__main__":
    unittest.main()
