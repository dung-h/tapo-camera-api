"""
Tests for tapo_camera.stealth.StealthManager and StealthConfig.

These tests are fully self-contained – they use temporary directories and
never touch the real playback/ folder or any live ffmpeg process.
"""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tapo_camera.stealth import StealthConfig, StealthManager, StealthSlot

# Minimal valid 1×1 JPEG (no ffmpeg required for upload tests)
_TINY_JPEG = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    b"\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\t\t"
    b"\x08\n\x0c\x14\r\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a"
    b"\x1f\x1e\x1d\x1a\x1c\x1c $.' \",#\x1c\x1c(7),01444\x1f'9=82<.342\x1e"
    b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
    b"\xff\xc4\x00\x1f\x00\x00\x01\x05\x01\x01\x01\x01\x01\x01\x00\x00"
    b"\x00\x00\x00\x00\x00\x00\x01\x02\x03\x04\x05\x06\x07\x08\t\n\x0b"
    b"\xff\xc4\x00\xb5\x10\x00\x02\x01\x03\x03\x02\x04\x03\x05\x05\x04"
    b"\x04\x00\x00\x01}\x01\x02\x03\x00\x04\x11\x05\x12!1A\x06\x13Qa"
    b"\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xfb\xff\xd9"
)


def _make_manager() -> tuple[StealthManager, tempfile.TemporaryDirectory]:
    tmp = tempfile.TemporaryDirectory()
    frames_dir = Path(tmp.name) / "frames"
    config_path = Path(tmp.name) / "stealth_config.json"
    mgr = StealthManager(frames_dir=frames_dir, config_path=config_path)
    return mgr, tmp


class TestStealthConfig(unittest.TestCase):

    def test_default_config_has_slots(self):
        mgr, tmp = _make_manager()
        with tmp:
            cfg = mgr.load_config()
            self.assertIsInstance(cfg.slots, list)
            self.assertGreater(len(cfg.slots), 0)

    def test_save_and_reload_config(self):
        mgr, tmp = _make_manager()
        with tmp:
            slot = StealthSlot(id="s1", label="Night", start_hour=22, end_hour=6,
                               frame_id="abc", enabled=True)
            cfg = StealthConfig(slots=[slot])
            mgr.save_config(cfg)

            reloaded = mgr.load_config()
            self.assertEqual(len(reloaded.slots), 1)
            s = reloaded.slots[0]
            self.assertEqual(s.id, "s1")
            self.assertEqual(s.label, "Night")
            self.assertEqual(s.start_hour, 22)
            self.assertEqual(s.end_hour, 6)
            self.assertEqual(s.frame_id, "abc")
            self.assertTrue(s.enabled)

    def test_config_round_trip_via_dict(self):
        slot = StealthSlot(id="x", label="Morning", start_hour=6, end_hour=9,
                           frame_id="", enabled=False)
        cfg = StealthConfig(slots=[slot])
        d = cfg.to_dict()
        restored = StealthConfig.from_dict(d)
        self.assertEqual(restored.slots[0].label, "Morning")
        self.assertFalse(restored.slots[0].enabled)

    def test_config_supports_minute_granularity(self):
        slot = StealthSlot(
            id="m1",
            label="Noon minute",
            start_hour=12,
            start_minute=0,
            end_hour=12,
            end_minute=1,
            frame_id="abc",
            enabled=True
        )
        cfg = StealthConfig(slots=[slot])
        restored = StealthConfig.from_dict(cfg.to_dict())
        self.assertEqual(restored.slots[0].start_minute, 0)
        self.assertEqual(restored.slots[0].end_minute, 1)

    def test_corrupt_config_falls_back_to_defaults(self):
        mgr, tmp = _make_manager()
        with tmp:
            mgr._config_path.parent.mkdir(parents=True, exist_ok=True)
            mgr._config_path.write_text("not valid json", encoding="utf-8")
            cfg = mgr.load_config()
            # Should not raise; returns defaults
            self.assertIsInstance(cfg.slots, list)


class TestFrameManagement(unittest.TestCase):

    def test_upload_valid_jpeg(self):
        mgr, tmp = _make_manager()
        with tmp:
            result = mgr.upload_frame(_TINY_JPEG, label="test frame")
            self.assertIn("id", result)
            self.assertEqual(result["label"], "test frame")
            self.assertGreater(result["captured_at"], 0)
            # File actually exists
            self.assertIsNotNone(mgr.frame_path(result["id"]))

    def test_upload_invalid_bytes_raises(self):
        mgr, tmp = _make_manager()
        with tmp:
            with self.assertRaises(ValueError):
                mgr.upload_frame(b"not a jpeg at all", label="bad")

    def test_upload_too_short_raises(self):
        mgr, tmp = _make_manager()
        with tmp:
            with self.assertRaises(ValueError):
                mgr.upload_frame(b"\xff", label="short")

    def test_list_frames_empty_initially(self):
        mgr, tmp = _make_manager()
        with tmp:
            self.assertEqual(mgr.list_frames(), [])

    def test_list_frames_after_upload(self):
        mgr, tmp = _make_manager()
        with tmp:
            r1 = mgr.upload_frame(_TINY_JPEG, label="first")
            r2 = mgr.upload_frame(_TINY_JPEG, label="second")
            frames = mgr.list_frames()
            ids = [f["id"] for f in frames]
            self.assertIn(r1["id"], ids)
            self.assertIn(r2["id"], ids)

    def test_delete_frame_removes_file(self):
        mgr, tmp = _make_manager()
        with tmp:
            r = mgr.upload_frame(_TINY_JPEG, label="to delete")
            mgr.delete_frame(r["id"])
            self.assertIsNone(mgr.frame_path(r["id"]))
            self.assertNotIn(r["id"], [f["id"] for f in mgr.list_frames()])

    def test_delete_nonexistent_frame_is_silent(self):
        mgr, tmp = _make_manager()
        with tmp:
            mgr.delete_frame("nonexistent_id_that_does_not_exist")  # must not raise

    def test_rename_frame_updates_label(self):
        mgr, tmp = _make_manager()
        with tmp:
            r = mgr.upload_frame(_TINY_JPEG, label="old")
            mgr.rename_frame(r["id"], "new label")
            frames = mgr.list_frames()
            match = next(f for f in frames if f["id"] == r["id"])
            self.assertEqual(match["label"], "new label")

    def test_rename_missing_frame_raises(self):
        mgr, tmp = _make_manager()
        with tmp:
            with self.assertRaises(FileNotFoundError):
                mgr.rename_frame("no_such_frame", "label")

    def test_label_truncated_to_120_chars(self):
        mgr, tmp = _make_manager()
        with tmp:
            r = mgr.upload_frame(_TINY_JPEG, label="x" * 200)
            frames = mgr.list_frames()
            match = next(f for f in frames if f["id"] == r["id"])
            self.assertLessEqual(len(match["label"]), 120)

    def test_frame_path_returns_none_for_unknown(self):
        mgr, tmp = _make_manager()
        with tmp:
            self.assertIsNone(mgr.frame_path("totally_unknown"))


class TestMergeSegments(unittest.TestCase):

    def _seg(self, s, e):
        return (float(s), float(e), Path("dummy.jpg"))

    def test_empty_input(self):
        self.assertEqual(StealthManager._merge_segments([]), [])

    def test_single_segment(self):
        result = StealthManager._merge_segments([self._seg(0, 10)])
        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(result[0][0], 0)
        self.assertAlmostEqual(result[0][1], 10)

    def test_non_overlapping_segments_stay_separate(self):
        result = StealthManager._merge_segments([
            self._seg(0, 5),
            self._seg(10, 20),
        ])
        self.assertEqual(len(result), 2)

    def test_adjacent_segments_are_merged(self):
        result = StealthManager._merge_segments([
            self._seg(0, 10),
            self._seg(10, 20),
        ])
        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(result[0][1], 20)

    def test_overlapping_segments_are_merged(self):
        result = StealthManager._merge_segments([
            self._seg(0, 15),
            self._seg(10, 25),
        ])
        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(result[0][0], 0)
        self.assertAlmostEqual(result[0][1], 25)

    def test_first_frame_wins_on_overlap(self):
        first_path = Path("first.jpg")
        second_path = Path("second.jpg")
        result = StealthManager._merge_segments([
            (0.0, 15.0, first_path),
            (10.0, 25.0, second_path),
        ])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][2], first_path)

    def test_contained_segment_absorbed(self):
        result = StealthManager._merge_segments([
            self._seg(0, 30),
            self._seg(5, 20),   # fully inside
        ])
        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(result[0][1], 30)

    def test_three_segments_partially_overlapping(self):
        result = StealthManager._merge_segments([
            self._seg(0, 10),
            self._seg(8, 20),
            self._seg(25, 35),
        ])
        self.assertEqual(len(result), 2)
        self.assertAlmostEqual(result[0][1], 20)
        self.assertAlmostEqual(result[1][0], 25)


class TestPreviewMask(unittest.TestCase):

    def test_preview_no_enabled_slots_returns_empty(self):
        mgr, tmp = _make_manager()
        with tmp:
            slot = StealthSlot(id="s1", label="Off", start_hour=0, end_hour=24,
                               frame_id="", enabled=False)
            result = mgr.preview_mask(
                clip_start_unix=1741260000,
                clip_duration_secs=300,
                tz_offset_hours=7.0,
                slots_override=[slot],
            )
            self.assertEqual(result["segments"], [])
            self.assertEqual(result["masked_duration_s"], 0)
            self.assertEqual(result["coverage_pct"], 0)

    def test_preview_slot_with_no_frame_skipped(self):
        mgr, tmp = _make_manager()
        with tmp:
            # Slot points to a non-existent frame
            slot = StealthSlot(id="s1", label="Missing frame", start_hour=0,
                               end_hour=24, frame_id="nonexistent", enabled=True)
            result = mgr.preview_mask(
                clip_start_unix=1741260000,
                clip_duration_secs=300,
                tz_offset_hours=7.0,
                slots_override=[slot],
            )
            self.assertEqual(result["segments"], [])

    def test_preview_with_active_slot_covering_whole_clip(self):
        mgr, tmp = _make_manager()
        with tmp:
            # Upload a real frame
            r = mgr.upload_frame(_TINY_JPEG, label="baseline")
            # Slot covering all 24 hours
            slot = StealthSlot(id="s1", label="All day", start_hour=0,
                               end_hour=24, frame_id=r["id"], enabled=True)
            # Clip start: 2026-01-01 10:00 UTC  (UTC+7 → 17:00 local)
            result = mgr.preview_mask(
                clip_start_unix=1735725600,  # 2026-01-01 10:00 UTC
                clip_duration_secs=600,
                tz_offset_hours=7.0,
                slots_override=[slot],
            )
            self.assertEqual(len(result["segments"]), 1)
            self.assertAlmostEqual(result["masked_duration_s"], 600, places=0)
            self.assertEqual(result["coverage_pct"], 100.0)

    def test_preview_result_structure(self):
        mgr, tmp = _make_manager()
        with tmp:
            result = mgr.preview_mask(
                clip_start_unix=1741260000,
                clip_duration_secs=120,
                tz_offset_hours=0.0,
                slots_override=[],
            )
            for key in ("clip_start_unix", "clip_end_unix", "clip_duration_s",
                        "masked_duration_s", "coverage_pct", "segments", "active_slots"):
                self.assertIn(key, result)
            self.assertEqual(result["clip_duration_s"], 120)

    def test_preview_supports_minute_slot(self):
        mgr, tmp = _make_manager()
        with tmp:
            frame = mgr.upload_frame(_TINY_JPEG, label="baseline")
            slot = StealthSlot(
                id="minute_slot",
                label="12:00-12:01",
                start_hour=12,
                start_minute=0,
                end_hour=12,
                end_minute=1,
                frame_id=frame["id"],
                enabled=True
            )
            clip_start = int(datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp())
            result = mgr.preview_mask(
                clip_start_unix=clip_start,
                clip_duration_secs=120,
                tz_offset_hours=0.0,
                slots_override=[slot],
            )
            self.assertEqual(len(result["segments"]), 1)
            seg = result["segments"][0]
            self.assertAlmostEqual(seg["start_offset"], 0.0, places=1)
            self.assertAlmostEqual(seg["end_offset"], 60.0, places=1)


class TestFfmpegMaskCommand(unittest.TestCase):

    def test_ffmpeg_maps_last_overlay_label(self):
        mgr, tmp = _make_manager()
        with tmp:
            frame = mgr.upload_frame(_TINY_JPEG, label="overlay")
            frame_path = mgr.frame_path(frame["id"])
            self.assertIsNotNone(frame_path)

            input_path = Path(tmp.name) / "in.mp4"
            output_path = Path(tmp.name) / "out.mp4"
            input_path.write_bytes(b"video")

            with patch("tapo_camera.stealth.shutil.which", return_value="ffmpeg"), \
                    patch("tapo_camera.stealth.subprocess.run") as run_mock:
                run_mock.return_value.returncode = 0
                run_mock.return_value.stderr = b""

                mgr._run_ffmpeg_mask(
                    input_path=input_path,
                    output_path=output_path,
                    segments=[(0.0, 1.0, frame_path)],
                    clip_start_unix=1700000000,
                    vid_info={"width": 640, "height": 360},
                    options=None,
                )

            cmd = run_mock.call_args.args[0]
            map_indexes = [i for i, value in enumerate(cmd) if value == "-map"]
            self.assertGreaterEqual(len(map_indexes), 2)
            self.assertEqual(cmd[map_indexes[0] + 1], "[ov0]")

            filter_chain = cmd[cmd.index("-filter_complex") + 1]
            self.assertNotIn("[vout]", filter_chain)
            self.assertIn("overlay=0:0:shortest=1", filter_chain)


if __name__ == "__main__":
    unittest.main()
