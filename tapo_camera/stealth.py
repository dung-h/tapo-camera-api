"""
Stealth masking module — replaces video segments with a static baseline frame
while preserving a correctly-ticking timestamp overlay, making recordings appear
as an empty scene during configured time windows.

Time slots:
  morning   06:00 – 12:00
  afternoon 12:00 – 18:00
  evening   18:00 – 22:00
  night     22:00 – 06:00  (crosses midnight)

Plus arbitrary custom slots.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import uuid
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

logger = logging.getLogger("StealthMask")

_DEFAULT_SLOTS: list[dict] = [
    {"id": "morning",   "label": "Sáng",     "start_hour": 6,  "end_hour": 12, "enabled": False, "frame_id": None},
    {"id": "afternoon", "label": "Chiều",    "start_hour": 12, "end_hour": 18, "enabled": False, "frame_id": None},
    {"id": "evening",   "label": "Tối",      "start_hour": 18, "end_hour": 22, "enabled": False, "frame_id": None},
    {"id": "night",     "label": "Khuya",    "start_hour": 22, "end_hour":  6, "enabled": False, "frame_id": None},
]


@dataclass
class StealthSlot:
    id: str
    label: str
    start_hour: int    # 0-23
    end_hour: int      # 0-24
    enabled: bool
    frame_id: Optional[str]
    start_minute: int = 0
    end_minute: int = 0

    def __post_init__(self):
        if not 0 <= int(self.start_hour) <= 23:
            raise ValueError("start_hour must be in range 0..23")
        if not 0 <= int(self.end_hour) <= 24:
            raise ValueError("end_hour must be in range 0..24")
        if not 0 <= int(self.start_minute) <= 59:
            raise ValueError("start_minute must be in range 0..59")
        if not 0 <= int(self.end_minute) <= 59:
            raise ValueError("end_minute must be in range 0..59")
        if int(self.end_hour) == 24 and int(self.end_minute) != 0:
            raise ValueError("end_minute must be 0 when end_hour is 24.")

        self.start_hour = int(self.start_hour)
        self.end_hour = int(self.end_hour)
        self.start_minute = int(self.start_minute)
        self.end_minute = int(self.end_minute)

    def start_total_minutes(self) -> int:
        return self.start_hour * 60 + self.start_minute

    def end_total_minutes(self) -> int:
        if self.end_hour == 24:
            return 24 * 60
        return self.end_hour * 60 + self.end_minute

    def display_range(self) -> str:
        end_hour = 0 if self.end_hour == 24 else self.end_hour
        end_minute = 0 if self.end_hour == 24 else self.end_minute
        cross_day = " (+1d)" if self.end_total_minutes() <= self.start_total_minutes() else ""
        return (
            f"{self.start_hour:02d}:{self.start_minute:02d}-"
            f"{end_hour:02d}:{end_minute:02d}{cross_day}"
        )


@dataclass
class StealthConfig:
    slots: list[StealthSlot] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"slots": [asdict(s) for s in self.slots]}

    @staticmethod
    def from_dict(data: dict) -> "StealthConfig":
        slots = []
        for slot_data in data.get("slots", []):
            normalized = dict(slot_data)
            normalized.setdefault("start_minute", 0)
            normalized.setdefault("end_minute", 0)
            slots.append(StealthSlot(**normalized))
        return StealthConfig(slots=slots)


class StealthManager:
    def __init__(self, frames_dir: Path, config_path: Path):
        self._frames_dir = frames_dir
        self._config_path = config_path
        self._frames_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ config

    def load_config(self) -> StealthConfig:
        if not self._config_path.exists():
            cfg = StealthConfig(slots=[StealthSlot(**s) for s in _DEFAULT_SLOTS])
            self.save_config(cfg)
            return cfg
        try:
            with open(self._config_path, encoding="utf-8") as f:
                return StealthConfig.from_dict(json.load(f))
        except Exception:
            logger.exception("Failed to load stealth config — using defaults")
            return StealthConfig(slots=[StealthSlot(**s) for s in _DEFAULT_SLOTS])

    def save_config(self, cfg: StealthConfig) -> None:
        self._config_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._config_path, "w", encoding="utf-8") as f:
            json.dump(cfg.to_dict(), f, indent=2)

    # ------------------------------------------------------------------ frames

    def list_frames(self) -> list[dict]:
        frames = []
        meta_path = self._frames_dir / "meta.json"
        meta: dict = {}
        if meta_path.exists():
            try:
                with open(meta_path, encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                pass

        for jpg in sorted(self._frames_dir.glob("*.jpg")):
            frame_id = jpg.stem
            frames.append({
                "id": frame_id,
                "label": meta.get(frame_id, {}).get("label", ""),
                "captured_at": meta.get(frame_id, {}).get("captured_at", 0),
                "file_url": f"/cv/frame/{frame_id}/file",
            })
        return frames

    def rename_frame(self, frame_id: str, label: str) -> None:
        """Update the human-readable label of a stored frame."""
        safe_id = Path(frame_id).name
        if not (self._frames_dir / f"{safe_id}.jpg").exists():
            raise FileNotFoundError(f"Frame {safe_id} not found.")
        meta_path = self._frames_dir / "meta.json"
        meta: dict = {}
        if meta_path.exists():
            try:
                with open(meta_path, encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                pass
        entry = meta.get(safe_id, {})
        entry["label"] = label[:120]
        meta[safe_id] = entry
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)

    def upload_frame(self, jpeg_bytes: bytes, label: str = "") -> dict:
        """Store an uploaded JPEG as a baseline frame."""
        if len(jpeg_bytes) < 4 or jpeg_bytes[:2] != b"\xff\xd8":
            raise ValueError("Uploaded file does not appear to be a valid JPEG.")
        frame_id = uuid.uuid4().hex
        out_path = self._frames_dir / f"{frame_id}.jpg"
        out_path.write_bytes(jpeg_bytes)
        captured_at = int(datetime.now(timezone.utc).timestamp())
        self._update_meta(frame_id, {"label": label[:120], "captured_at": captured_at,
                                      "source": "upload"})
        return {"id": frame_id, "label": label, "captured_at": captured_at,
                "file_url": f"/cv/frame/{frame_id}/file"}

    def capture_frame(self, rtsp_url: str, label: str = "") -> dict:
        """Use ffmpeg to grab one JPEG frame from an RTSP stream."""
        if shutil.which("ffmpeg") is None:
            raise RuntimeError("ffmpeg is not installed or not in PATH.")

        frame_id = uuid.uuid4().hex
        out_path = self._frames_dir / f"{frame_id}.jpg"

        result = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-rtsp_transport", "tcp",
                "-i", rtsp_url,
                "-vframes", "1",
                "-q:v", "3",
                str(out_path),
            ],
            timeout=20,
            capture_output=True
        )
        if result.returncode != 0 or not out_path.exists():
            err = result.stderr.decode(errors="replace")
            raise RuntimeError(f"ffmpeg frame capture failed: {err}")

        captured_at = int(datetime.now(timezone.utc).timestamp())
        self._update_meta(frame_id, {"label": label, "captured_at": captured_at})

        return {"id": frame_id, "label": label, "captured_at": captured_at,
                "file_url": f"/cv/frame/{frame_id}/file"}

    def delete_frame(self, frame_id: str) -> None:
        safe_id = Path(frame_id).name
        path = self._frames_dir / f"{safe_id}.jpg"
        if path.exists():
            path.unlink()
        self._remove_meta(safe_id)

    def frame_path(self, frame_id: str) -> Optional[Path]:
        safe_id = Path(frame_id).name
        p = self._frames_dir / f"{safe_id}.jpg"
        return p if p.exists() else None

    def _update_meta(self, frame_id: str, info: dict) -> None:
        meta_path = self._frames_dir / "meta.json"
        meta: dict = {}
        if meta_path.exists():
            try:
                with open(meta_path, encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                pass
        meta[frame_id] = info
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)

    def _remove_meta(self, frame_id: str) -> None:
        meta_path = self._frames_dir / "meta.json"
        if not meta_path.exists():
            return
        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
            meta.pop(frame_id, None)
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2)
        except Exception:
            pass

    # -------------------------------------------------------------- preview

    def preview_mask(
        self,
        clip_start_unix: int,
        clip_duration_secs: float,
        tz_offset_hours: float = 7.0,
        slots_override: Optional[list["StealthSlot"]] = None,
    ) -> dict:
        """
        Dry-run: return a description of which segments would be masked
        without touching any file.
        """
        cfg = self.load_config()
        slots = slots_override if slots_override is not None else cfg.slots
        raw_segs = self._compute_masked_segments(
            clip_start_unix, clip_duration_secs, slots, tz_offset_hours
        )
        merged = self._merge_segments(raw_segs)

        tz = timezone(timedelta(hours=tz_offset_hours))
        clip_end_unix = clip_start_unix + int(clip_duration_secs)
        covered = sum(e - s for s, e, _ in merged)
        result_segs = []
        for s_off, e_off, fp in merged:
            result_segs.append({
                "start_offset": round(s_off, 2),
                "end_offset":   round(e_off, 2),
                "duration_s":   round(e_off - s_off, 2),
                "local_start":  datetime.fromtimestamp(clip_start_unix + s_off, tz).strftime("%H:%M:%S"),
                "local_end":    datetime.fromtimestamp(clip_start_unix + e_off, tz).strftime("%H:%M:%S"),
                "frame_id":     fp.stem,
            })
        return {
            "clip_start_unix":   clip_start_unix,
            "clip_end_unix":     clip_end_unix,
            "clip_duration_s":   clip_duration_secs,
            "masked_duration_s": round(covered, 2),
            "coverage_pct":      round(covered / clip_duration_secs * 100, 1) if clip_duration_secs else 0,
            "segments": result_segs,
            "active_slots": [
                {"id": s.id, "label": s.label,
                 "hours": s.display_range(),
                 "frame_id": s.frame_id}
                for s in slots if s.enabled and s.frame_id
            ],
        }

    # -------------------------------------------------------------- apply mask

    def apply_mask(
        self,
        input_path: Path,
        output_path: Path,
        clip_start_unix: int,
        tz_offset_hours: float = 7.0,
        options: Optional[dict] = None,
    ) -> dict:
        """
        Apply stealth masking using configured time slots.
        Returns a dict describing what was done.
        """
        cfg = self.load_config()
        vid = self.probe_video_info(input_path)
        segments = self._merge_segments(
            self._compute_masked_segments(
                clip_start_unix=clip_start_unix,
                clip_duration_secs=vid["duration"] if vid["duration"] > 0 else self._probe_duration(input_path),
                slots=cfg.slots,
                tz_offset_hours=tz_offset_hours,
            )
        )
        preview = self.preview_mask(
            clip_start_unix, vid["duration"] if vid["duration"] > 0 else self._probe_duration(input_path),
            tz_offset_hours
        )
        self._run_ffmpeg_mask(input_path, output_path, segments, clip_start_unix, vid, options)
        return preview

    def apply_mask_with_segments(
        self,
        input_path: Path,
        output_path: Path,
        clip_start_unix: int,
        manual_segments: list[dict],
        tz_offset_hours: float = 7.0,
        options: Optional[dict] = None,
    ) -> dict:
        """
        Apply stealth masking using an explicit list of segments.
        Each segment: {start_offset: float, end_offset: float, frame_id: str}
        This BYPASSES the configured time slots entirely.
        """
        vid = self.probe_video_info(input_path)
        duration = vid["duration"] if vid["duration"] > 0 else self._probe_duration(input_path)

        segments: list[tuple[float, float, Path]] = []
        for seg in manual_segments:
            fp = self.frame_path(str(seg["frame_id"]))
            if fp is None:
                raise FileNotFoundError(f"Frame '{seg['frame_id']}' not found.")
            s = float(seg["start_offset"])
            e = float(seg["end_offset"])
            if e <= s:
                raise ValueError(f"Segment end ({e}) must be > start ({s}).")
            segments.append((s, e, fp))

        segments = self._merge_segments(sorted(segments, key=lambda x: x[0]))
        self._run_ffmpeg_mask(input_path, output_path, segments, clip_start_unix, vid, options)

        tz = timezone(timedelta(hours=tz_offset_hours))
        return {
            "clip_start_unix": clip_start_unix,
            "clip_duration_s": duration,
            "masked_duration_s": round(sum(e - s for s, e, _ in segments), 2),
            "segments": [
                {
                    "start_offset": round(s, 2),
                    "end_offset": round(e, 2),
                    "local_start": datetime.fromtimestamp(clip_start_unix + s, tz).strftime("%H:%M:%S"),
                    "local_end":   datetime.fromtimestamp(clip_start_unix + e, tz).strftime("%H:%M:%S"),
                    "frame_id": fp.stem,
                }
                for s, e, fp in segments
            ],
        }

    def _run_ffmpeg_mask(
        self,
        input_path: Path,
        output_path: Path,
        segments: list[tuple[float, float, Path]],
        clip_start_unix: int,
        vid_info: dict,
        options: Optional[dict] = None,
    ) -> None:
        """Core ffmpeg execution for stealth masking."""
        if shutil.which("ffmpeg") is None:
            raise RuntimeError("ffmpeg is not installed or not in PATH.")

        if not segments:
            shutil.copy2(input_path, output_path)
            return

        opts = options or {}
        crf     = str(opts.get("crf",    20))
        preset  = str(opts.get("preset", "veryfast"))
        ts_font = str(opts.get("ts_fontsize", 22))
        ts_x    = str(opts.get("ts_x",  12))
        ts_y    = str(opts.get("ts_y",  12))

        w = vid_info.get("width",  0)
        h = vid_info.get("height", 0)
        # Fallback: if probe failed, use -1:-1 (let ffmpeg keep frame size)
        scale_expr = f"{w}:{h}" if w > 0 and h > 0 else "-1:-1"

        extra_inputs: list[str] = []
        filter_parts: list[str] = []
        last_video = "[0:v]"

        for idx, (seg_start, seg_end, frame_path) in enumerate(segments):
            ts_label = f"[ts{idx}]"
            ov_label = f"[ov{idx}]"
            inp_idx  = idx + 1      # input 0 is the video

            # BUG-FIX: scale to main video resolution, not frame's own size
            scale_filter = f"scale={scale_expr}"

            # Timestamp overlay: pts-based localtime advances in sync with video
            drawtext = (
                "drawtext="
                f"text='%{{pts\\:localtime\\:{clip_start_unix}}}'"
                f":fontsize={ts_font}:fontcolor=white"
                f":x={ts_x}:y={ts_y}"
                ":box=1:boxcolor=black@0.6:boxborderw=5"
                f":enable='between(t,{seg_start:.3f},{seg_end:.3f})'"
            )

            extra_inputs += ["-loop", "1", "-i", str(frame_path)]
            # Scale frame to video size, then add timestamp
            filter_parts.append(
                f"[{inp_idx}:v]{scale_filter},{drawtext}[framed{idx}]"
            )
            # Overlay the prepared frame over the video in this time window
            filter_parts.append(
                f"{last_video}[framed{idx}]overlay=0:0"
                ":shortest=1"
                f":enable='between(t,{seg_start:.3f},{seg_end:.3f})'{ov_label}"
            )
            last_video = ov_label

        filter_chain = ";".join(filter_parts)
        output_label = last_video

        cmd = (
            ["ffmpeg", "-hide_banner", "-loglevel", "error",
             "-i", str(input_path)]
            + extra_inputs
            + [
                "-filter_complex", filter_chain,
                "-map", output_label,
                "-map", "0:a?",
                "-c:v", "libx264",
                "-preset", preset,
                "-crf", crf,
                "-c:a", "copy",
                "-movflags", "+faststart",
                "-y", str(output_path),
            ]
        )
        logger.info("Running stealth ffmpeg: %d segment(s), output=%s", len(segments), output_path.name)
        result = subprocess.run(cmd, timeout=600, capture_output=True)
        if result.returncode != 0:
            err = result.stderr.decode(errors="replace")
            raise RuntimeError(f"Stealth ffmpeg failed: {err[:3000]}")

    # ----------------------------------------------------------------- helpers

    def probe_video_info(self, path: Path) -> dict:
        """
        Return {width, height, duration, codec} for a local video file using ffprobe.
        Falls back to zeros if ffprobe is unavailable.
        """
        if shutil.which("ffprobe") is None:
            return {"width": 0, "height": 0, "duration": 0.0, "codec": ""}
        result = subprocess.run(
            [
                "ffprobe", "-v", "quiet",
                "-print_format", "json",
                "-show_streams",
                "-show_entries", "stream=codec_name,width,height:format=duration",
                str(path),
            ],
            capture_output=True, text=True, timeout=15,
        )
        try:
            info = json.loads(result.stdout)
            video_stream = next(
                (s for s in info.get("streams", []) if s.get("width")), {}
            )
            duration = float(info.get("format", {}).get("duration", 0) or 0)
            return {
                "width":    int(video_stream.get("width",  0)),
                "height":   int(video_stream.get("height", 0)),
                "duration": duration,
                "codec":    video_stream.get("codec_name", ""),
            }
        except Exception:
            return {"width": 0, "height": 0, "duration": 0.0, "codec": ""}

    @staticmethod
    def _merge_segments(
        segments: list[tuple[float, float, Path]]
    ) -> list[tuple[float, float, Path]]:
        """
        Merge overlapping or adjacent segments (BUG-2 fix).
        When two segments overlap, the earlier segment's frame takes precedence.
        """
        if not segments:
            return []
        merged: list[tuple[float, float, Path]] = []
        cur_s, cur_e, cur_fp = segments[0]
        for s, e, fp in segments[1:]:
            if s <= cur_e:              # overlap or contiguous
                cur_e = max(cur_e, e)   # extend end; keep first segment's frame
            else:
                merged.append((cur_s, cur_e, cur_fp))
                cur_s, cur_e, cur_fp = s, e, fp
        merged.append((cur_s, cur_e, cur_fp))
        return merged

    @staticmethod
    def _slot_covers_unix(slot: StealthSlot, unix_time: int, tz_offset_hours: float) -> bool:
        """Return True if *unix_time* falls inside this slot's daily window."""
        local_dt = datetime.fromtimestamp(unix_time, tz=timezone(timedelta(hours=tz_offset_hours)))
        minute_of_day = local_dt.hour * 60 + local_dt.minute
        start_total = slot.start_total_minutes()
        end_total = slot.end_total_minutes()

        if start_total < end_total:  # normal window e.g. 06:30 → 12:15
            return start_total <= minute_of_day < end_total
        # crosses midnight e.g. 22:00 → 06:00
        return minute_of_day >= start_total or minute_of_day < end_total

    def _compute_masked_segments(
        self,
        clip_start_unix: int,
        clip_duration_secs: float,
        slots: list[StealthSlot],
        tz_offset_hours: float,
    ) -> list[tuple[float, float, Path]]:
        """
        Return list of (start_offset_s, end_offset_s, frame_path) tuples
        representing the parts of this clip that should be masked.
        """
        if clip_duration_secs <= 0:
            return []

        tz = timezone(timedelta(hours=tz_offset_hours))
        clip_end_unix = clip_start_unix + int(clip_duration_secs)
        results: list[tuple[float, float, Path]] = []

        for slot in slots:
            if not slot.enabled or not slot.frame_id:
                continue
            fp = self.frame_path(slot.frame_id)
            if fp is None:
                logger.warning("Stealth slot '%s' references missing frame %s", slot.id, slot.frame_id)
                continue

            # Iterate over every day that overlaps with the clip
            clip_start_local = datetime.fromtimestamp(clip_start_unix, tz=tz).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            day = clip_start_local
            for _ in range(3):   # check at most 3 days (handles midnight-crossing clips)
                start_total = slot.start_total_minutes()
                end_total = slot.end_total_minutes()
                win_start = day + timedelta(minutes=start_total)
                if end_total > start_total:
                    win_end = day + timedelta(minutes=end_total)
                else:
                    # e.g. 22:15 → 06:45 next day
                    win_end = (day + timedelta(days=1)) + timedelta(minutes=end_total)

                ws_unix = int(win_start.timestamp())
                we_unix = int(win_end.timestamp())

                # Intersect [ws, we] with [clip_start, clip_end]
                seg_start_unix = max(ws_unix, clip_start_unix)
                seg_end_unix = min(we_unix, clip_end_unix)

                if seg_end_unix > seg_start_unix:
                    s_off = float(seg_start_unix - clip_start_unix)
                    e_off = float(seg_end_unix - clip_start_unix)
                    results.append((s_off, e_off, fp))

                day += timedelta(days=1)
                if day.timestamp() > clip_end_unix:
                    break

        # Merge overlapping ranges (same frame or different)
        results.sort(key=lambda x: x[0])
        return results

    @staticmethod
    def _probe_duration(path: Path) -> float:
        """Return video duration in seconds using ffprobe."""
        if shutil.which("ffprobe") is None:
            return 0.0
        result = subprocess.run(
            [
                "ffprobe", "-v", "quiet",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True, text=True, timeout=15,
        )
        try:
            return float(result.stdout.strip())
        except ValueError:
            return 0.0





