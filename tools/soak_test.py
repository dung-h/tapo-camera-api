#!/usr/bin/env python3
"""Long-run soak test for tapo-camera-api.

This runner repeatedly calls API endpoints and writes:
- line-by-line NDJSON run logs
- final JSON summary (error rate, latency, process trends)

Example:
    python tools/soak_test.py --duration-hours 4 --host TapoCam --enable-download \
      --download-start-time 1741260000 --download-end-time 1741260300 \
      --stealth-file clip.mp4 --stealth-start-time 1741260000
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:
    import psutil  # type: ignore
except Exception:
    psutil = None


DEFAULT_BASE_URL = "http://127.0.0.1:5020"


@dataclass
class CheckResult:
    name: str
    ok: bool
    status_code: int | None
    elapsed_ms: float
    error: str | None = None
    details: dict[str, Any] | None = None


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Soak test runner for tapo-camera-api.")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="API base URL.")
    parser.add_argument("--duration-hours", type=float, default=4.0, help="Total run duration in hours.")
    parser.add_argument("--interval-seconds", type=float, default=5.0, help="Delay between test iterations.")
    parser.add_argument("--timeout-seconds", type=float, default=20.0, help="HTTP timeout per request.")
    parser.add_argument("--host", default=None, help="Optional camera host/name query or body field.")
    parser.add_argument("--stream", default="main", help="Stream key for live checks.")
    parser.add_argument("--fps", type=int, default=6, help="MJPEG fps for live stream probe.")
    parser.add_argument("--quality", type=int, default=7, help="MJPEG quality for live stream probe.")
    parser.add_argument("--mjpeg-read-bytes", type=int, default=65536, help="Bytes to read from /live/mjpeg per check.")
    parser.add_argument("--mjpeg-sample-seconds", type=float, default=2.0, help="Max time to sample /live/mjpeg.")
    parser.add_argument("--enable-download", action="store_true", help="Enable /playback/download checks.")
    parser.add_argument("--download-start-time", type=int, default=None, help="Unix start_time for download.")
    parser.add_argument("--download-end-time", type=int, default=None, help="Unix end_time for download.")
    parser.add_argument("--download-file-prefix", default="soak_dl", help="Prefix for downloaded clip file names.")
    parser.add_argument("--enable-stealth-preview", action="store_true", help="Enable /stealth/preview checks.")
    parser.add_argument("--stealth-file", default=None, help="Existing local playback file name for stealth preview/apply.")
    parser.add_argument("--stealth-start-time", type=int, default=None, help="Unix clip start_time for stealth operations.")
    parser.add_argument("--enable-stealth-apply", action="store_true", help="Enable /stealth/apply checks.")
    parser.add_argument("--stealth-crf", type=int, default=20, help="CRF used for /stealth/apply.")
    parser.add_argument("--stealth-preset", default="veryfast", help="Preset used for /stealth/apply.")
    parser.add_argument("--output-dir", default="playback/soak_reports", help="Directory for NDJSON and summary output.")
    parser.add_argument("--fail-fast", action="store_true", help="Stop immediately when any check fails.")
    return parser.parse_args()


def with_host(params: dict[str, Any], host: str | None) -> dict[str, Any]:
    if host:
        merged = dict(params)
        merged["host"] = host
        return merged
    return params


def encode_query(params: dict[str, Any]) -> str:
    compact = {k: v for k, v in params.items() if v is not None and v != ""}
    return urllib.parse.urlencode(compact)


def request_json(
    method: str,
    url: str,
    *,
    timeout_seconds: float,
    body: dict[str, Any] | None = None,
) -> CheckResult:
    start = time.perf_counter()
    request_body = None
    headers = {}
    if body is not None:
        request_body = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request_obj = urllib.request.Request(url=url, method=method.upper(), data=request_body, headers=headers)
    try:
        with urllib.request.urlopen(request_obj, timeout=timeout_seconds) as response:
            raw_payload = response.read()
            elapsed_ms = (time.perf_counter() - start) * 1000
            payload = json.loads(raw_payload.decode("utf-8")) if raw_payload else {}
            is_ok = response.status < 400 and payload.get("status") != "ERROR"
            return CheckResult(
                name=method.upper() + " " + url,
                ok=is_ok,
                status_code=response.status,
                elapsed_ms=elapsed_ms,
                error=None if is_ok else payload.get("message", "request returned ERROR"),
                details=payload if isinstance(payload, dict) else None,
            )
    except urllib.error.HTTPError as error:
        elapsed_ms = (time.perf_counter() - start) * 1000
        message = f"HTTP {error.code}"
        try:
            raw_error = error.read().decode("utf-8")
            payload = json.loads(raw_error) if raw_error else {}
            if isinstance(payload, dict):
                message = payload.get("message", message)
        except Exception:
            pass
        return CheckResult(
            name=method.upper() + " " + url,
            ok=False,
            status_code=error.code,
            elapsed_ms=elapsed_ms,
            error=message,
        )
    except Exception as error:
        elapsed_ms = (time.perf_counter() - start) * 1000
        return CheckResult(
            name=method.upper() + " " + url,
            ok=False,
            status_code=None,
            elapsed_ms=elapsed_ms,
            error=str(error),
        )


def check_mjpeg_stream(url: str, timeout_seconds: float, max_bytes: int, sample_seconds: float) -> CheckResult:
    start = time.perf_counter()
    request_obj = urllib.request.Request(url=url, method="GET")
    bytes_read = 0
    seen_boundary = False
    try:
        with urllib.request.urlopen(request_obj, timeout=timeout_seconds) as response:
            end_time = time.perf_counter() + sample_seconds
            while bytes_read < max_bytes and time.perf_counter() < end_time:
                chunk = response.read(min(4096, max_bytes - bytes_read))
                if not chunk:
                    break
                bytes_read += len(chunk)
                if b"--frame" in chunk:
                    seen_boundary = True
            elapsed_ms = (time.perf_counter() - start) * 1000
            ok = response.status < 400 and bytes_read > 0
            return CheckResult(
                name="GET " + url,
                ok=ok,
                status_code=response.status,
                elapsed_ms=elapsed_ms,
                error=None if ok else "no bytes read from stream",
                details={"bytes_read": bytes_read, "seen_boundary": seen_boundary},
            )
    except urllib.error.HTTPError as error:
        elapsed_ms = (time.perf_counter() - start) * 1000
        return CheckResult(
            name="GET " + url,
            ok=False,
            status_code=error.code,
            elapsed_ms=elapsed_ms,
            error=f"HTTP {error.code}",
            details={"bytes_read": bytes_read, "seen_boundary": seen_boundary},
        )
    except Exception as error:
        elapsed_ms = (time.perf_counter() - start) * 1000
        return CheckResult(
            name="GET " + url,
            ok=False,
            status_code=None,
            elapsed_ms=elapsed_ms,
            error=str(error),
            details={"bytes_read": bytes_read, "seen_boundary": seen_boundary},
        )


def sanitize_name(name: str) -> str:
    text = "".join(ch for ch in name if ch.isalnum() or ch in {"_", "-", "."})
    return text or "default"


def discover_api_process_pid(base_url: str) -> int | None:
    if psutil is None:
        return None
    parsed = urllib.parse.urlparse(base_url)
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    try:
        for conn in psutil.net_connections(kind="inet"):
            if conn.laddr and conn.laddr.port == port and conn.status == psutil.CONN_LISTEN:
                return conn.pid
    except Exception:
        return None
    return None


def capture_process_metrics(api_pid: int | None) -> dict[str, Any]:
    if psutil is None:
        return {"psutil_available": False}

    data: dict[str, Any] = {"psutil_available": True}
    try:
        ffmpeg_processes = [p for p in psutil.process_iter(attrs=["name"]) if p.info.get("name") == "ffmpeg.exe"]
        data["ffmpeg_process_count"] = len(ffmpeg_processes)
    except Exception:
        data["ffmpeg_process_count"] = None

    if api_pid is None:
        data["api_pid"] = None
        return data

    try:
        process = psutil.Process(api_pid)
        mem = process.memory_info()
        data["api_pid"] = api_pid
        data["api_rss_mb"] = round(mem.rss / (1024 * 1024), 2)
        data["api_vms_mb"] = round(mem.vms / (1024 * 1024), 2)
        data["api_thread_count"] = process.num_threads()
        data["api_cpu_percent"] = process.cpu_percent(interval=0.0)
    except Exception:
        data["api_pid"] = api_pid
    return data


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    ordered = sorted(values)
    index = (len(ordered) - 1) * q
    low = int(index)
    high = min(low + 1, len(ordered) - 1)
    weight = index - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def build_urls(base_url: str, args: argparse.Namespace) -> dict[str, str]:
    base = base_url.rstrip("/")
    query_live_url = encode_query(with_host({"stream": args.stream}, args.host))
    query_mjpeg = encode_query(
        with_host({"stream": args.stream, "fps": args.fps, "quality": args.quality, "t": int(time.time())}, args.host)
    )
    query_files = ""
    return {
        "health": f"{base}/health",
        "live_url": f"{base}/live/url?{query_live_url}",
        "live_mjpeg": f"{base}/live/mjpeg?{query_mjpeg}",
        "playback_files": f"{base}/playback/files{query_files}",
    }


def main() -> int:
    args = parse_args()
    started_at = time.time()
    stop_at = started_at + max(1.0, args.duration_hours * 3600.0)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    url_suffix = sanitize_name(urllib.parse.urlparse(args.base_url).netloc or "localhost")
    ndjson_path = output_dir / f"soak_{url_suffix}_{stamp}.ndjson"
    summary_path = output_dir / f"soak_{url_suffix}_{stamp}_summary.json"

    api_pid = discover_api_process_pid(args.base_url)
    print(f"[{now_iso()}] Soak started. base={args.base_url} duration_hours={args.duration_hours}")
    if api_pid is not None:
        print(f"[{now_iso()}] Discovered API pid={api_pid}")
    elif psutil is None:
        print(f"[{now_iso()}] psutil not installed; process metrics disabled.")
    else:
        print(f"[{now_iso()}] Could not discover API pid from base URL port.")

    all_results: list[CheckResult] = []
    iteration = 0
    error_count = 0
    metric_samples: list[dict[str, Any]] = []

    with ndjson_path.open("w", encoding="utf-8") as stream:
        while time.time() < stop_at:
            iteration += 1
            iteration_started = time.time()
            urls = build_urls(args.base_url, args)

            checks: list[CheckResult] = []
            checks.append(request_json("GET", urls["health"], timeout_seconds=args.timeout_seconds))
            checks.append(request_json("GET", urls["live_url"], timeout_seconds=args.timeout_seconds))
            checks.append(
                check_mjpeg_stream(
                    urls["live_mjpeg"],
                    timeout_seconds=args.timeout_seconds,
                    max_bytes=max(1024, args.mjpeg_read_bytes),
                    sample_seconds=max(0.2, args.mjpeg_sample_seconds),
                )
            )
            checks.append(request_json("GET", urls["playback_files"], timeout_seconds=args.timeout_seconds))

            if args.enable_download:
                if args.download_start_time is None or args.download_end_time is None:
                    checks.append(
                        CheckResult(
                            name="POST /playback/download",
                            ok=False,
                            status_code=None,
                            elapsed_ms=0.0,
                            error="enable-download requires --download-start-time and --download-end-time",
                        )
                    )
                else:
                    file_name = f"{args.download_file_prefix}_{iteration:06d}.mp4"
                    body = with_host(
                        {
                            "start_time": args.download_start_time,
                            "end_time": args.download_end_time,
                            "file_name": file_name,
                        },
                        args.host,
                    )
                    checks.append(
                        request_json(
                            "POST",
                            f"{args.base_url.rstrip('/')}/playback/download",
                            timeout_seconds=args.timeout_seconds,
                            body=body,
                        )
                    )

            if args.enable_stealth_preview:
                if not args.stealth_file or args.stealth_start_time is None:
                    checks.append(
                        CheckResult(
                            name="GET /stealth/preview",
                            ok=False,
                            status_code=None,
                            elapsed_ms=0.0,
                            error="enable-stealth-preview requires --stealth-file and --stealth-start-time",
                        )
                    )
                else:
                    query = encode_query(
                        {
                            "file_name": args.stealth_file,
                            "start_time": args.stealth_start_time,
                            "tz_offset": 7,
                        }
                    )
                    checks.append(
                        request_json(
                            "GET",
                            f"{args.base_url.rstrip('/')}/stealth/preview?{query}",
                            timeout_seconds=args.timeout_seconds,
                        )
                    )

            if args.enable_stealth_apply:
                if not args.stealth_file or args.stealth_start_time is None:
                    checks.append(
                        CheckResult(
                            name="POST /stealth/apply",
                            ok=False,
                            status_code=None,
                            elapsed_ms=0.0,
                            error="enable-stealth-apply requires --stealth-file and --stealth-start-time",
                        )
                    )
                else:
                    out_name = f"soak_stealth_{iteration:06d}_{sanitize_name(args.stealth_file)}"
                    body = {
                        "file_name": args.stealth_file,
                        "start_time": args.stealth_start_time,
                        "output_name": out_name,
                        "tz_offset": 7,
                        "crf": args.stealth_crf,
                        "preset": args.stealth_preset,
                    }
                    checks.append(
                        request_json(
                            "POST",
                            f"{args.base_url.rstrip('/')}/stealth/apply",
                            timeout_seconds=max(args.timeout_seconds, 120.0),
                            body=body,
                        )
                    )

            for check in checks:
                all_results.append(check)
                if not check.ok:
                    error_count += 1
                    print(f"[{now_iso()}] FAIL iter={iteration} check={check.name} err={check.error}")
                    if args.fail_fast:
                        stop_at = time.time()

            metrics = capture_process_metrics(api_pid)
            metric_samples.append(metrics)

            row = {
                "timestamp": now_iso(),
                "iteration": iteration,
                "checks": [
                    {
                        "name": c.name,
                        "ok": c.ok,
                        "status_code": c.status_code,
                        "elapsed_ms": round(c.elapsed_ms, 2),
                        "error": c.error,
                        "details": c.details,
                    }
                    for c in checks
                ],
                "metrics": metrics,
            }
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            stream.flush()

            iteration_elapsed = time.time() - iteration_started
            sleep_for = args.interval_seconds - iteration_elapsed
            if sleep_for > 0:
                time.sleep(sleep_for)

    elapsed_seconds = time.time() - started_at
    latencies = [result.elapsed_ms for result in all_results if result.elapsed_ms > 0]
    ok_count = sum(1 for result in all_results if result.ok)
    total_count = len(all_results)
    failure_count = total_count - ok_count

    api_rss_values = [m["api_rss_mb"] for m in metric_samples if isinstance(m.get("api_rss_mb"), (int, float))]
    ffmpeg_counts = [m["ffmpeg_process_count"] for m in metric_samples if isinstance(m.get("ffmpeg_process_count"), int)]
    summary = {
        "started_at": datetime.fromtimestamp(started_at, tz=UTC).isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
        "elapsed_seconds": round(elapsed_seconds, 2),
        "base_url": args.base_url,
        "iterations": iteration,
        "checks_total": total_count,
        "checks_ok": ok_count,
        "checks_failed": failure_count,
        "error_rate_percent": round((failure_count / total_count * 100.0), 2) if total_count else 0.0,
        "latency_ms": {
            "min": round(min(latencies), 2) if latencies else 0.0,
            "max": round(max(latencies), 2) if latencies else 0.0,
            "avg": round(statistics.mean(latencies), 2) if latencies else 0.0,
            "p95": round(percentile(latencies, 0.95), 2) if latencies else 0.0,
        },
        "process_trend": {
            "api_pid": api_pid,
            "api_rss_mb_min": round(min(api_rss_values), 2) if api_rss_values else None,
            "api_rss_mb_max": round(max(api_rss_values), 2) if api_rss_values else None,
            "ffmpeg_process_count_min": min(ffmpeg_counts) if ffmpeg_counts else None,
            "ffmpeg_process_count_max": max(ffmpeg_counts) if ffmpeg_counts else None,
        },
        "outputs": {
            "ndjson": str(ndjson_path.resolve()),
            "summary_json": str(summary_path.resolve()),
        },
        "errors_seen": error_count,
    }

    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[{now_iso()}] Soak completed. checks={total_count} failed={failure_count}")
    print(f"[{now_iso()}] NDJSON:  {ndjson_path}")
    print(f"[{now_iso()}] Summary: {summary_path}")

    # Non-zero exit on any failure to integrate with CI/scheduler alerts.
    return 0 if failure_count == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
