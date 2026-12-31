"""Phase 6 TDD tests: 3D mannequin mesh caching and guide output retention."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import guide_videos
import mannequin


class Phase6GuidePerfTests(unittest.TestCase):
    def test_mannequin_caches_unit_ellipsoid_and_torso_mesh_templates(self) -> None:
        self.assertTrue(hasattr(mannequin, "_unit_ellipsoid_template"))
        self.assertTrue(hasattr(mannequin, "_torso_mesh_template"))
        mannequin._unit_ellipsoid_template.cache_clear()
        mannequin._torso_mesh_template.cache_clear()

        pen = MagicMock()
        pose = {"gesture": "walk", "left": (-0.14, 0.52), "right": (0.14, 0.52), "head_turn": 0.1}
        mannequin.draw_mannequin(pen, (200, 300), (120, 120), 0.2, -0.1, pose, 0.25, mirror=True)
        mannequin.draw_mannequin(pen, (200, 300), (120, 120), 0.3, -0.1, pose, 0.50, mirror=True)

        self.assertGreater(mannequin._unit_ellipsoid_template.cache_info().hits, 10)
        self.assertGreaterEqual(mannequin._torso_mesh_template.cache_info().hits, 1)
        self.assertTrue(pen.polygon.called)

    def test_prune_old_guide_files_preserves_recent_and_young_sets(self) -> None:
        self.assertTrue(hasattr(guide_videos, "prune_old_guide_files"))
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            now = time.time()
            # 4 guide sets older than 20 days + 1 young guide set (10 minutes old)
            stems = [f"{idx:032x}" for idx in range(1, 6)]
            for idx, stem in enumerate(stems[:4]):
                age = now - (25 - idx) * 86400
                for suffix in (".mp4", ".video.json", ".video-response.json"):
                    f = out_dir / f"{stem}{suffix}"
                    f.write_bytes(b"x" * 64)
                    os.utime(f, (age, age))
            young_stem = stems[4]
            for suffix in (".mp4", ".video.json"):
                f = out_dir / f"{young_stem}{suffix}"
                f.write_bytes(b"x" * 64)
                os.utime(f, (now - 600, now - 600))

            pruned = guide_videos.prune_old_guide_files(out_dir, keep_recent_sets=2, min_age_seconds=14 * 86400)
            # Total 5 stems: keep newest 2 (young_stem + stems[3]); prune stems[0], stems[1], stems[2] (3 * 3 = 9 files)
            self.assertEqual(pruned, 9)
            self.assertTrue((out_dir / f"{young_stem}.mp4").is_file())
            self.assertTrue((out_dir / f"{stems[3]}.mp4").is_file())
            self.assertFalse((out_dir / f"{stems[0]}.mp4").exists())
            self.assertFalse((out_dir / f"{stems[1]}.video.json").exists())


if __name__ == "__main__":
    unittest.main()
