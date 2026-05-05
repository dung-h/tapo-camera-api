import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
import json
from dataclasses import asdict
from pathlib import Path
from typing import Iterator

from bottle import default_app, request, response, route, run, static_file

from tapo_camera.tapo_camera import TapoCamera
from tapo_camera.privacy import PrivacyResponse
from tapo_camera.stealth import StealthManager

logger = logging.getLogger('shelly_http_api')

# ──────────────────────────────── Batch job store ─────────────────────────────
_batch_jobs: dict[str, dict] = {}
_batch_jobs_lock = threading.Lock()
_MAX_BATCH_JOBS = 20   # keep last N completed jobs in memory
logger.setLevel(logging.INFO)
log_handler = logging.StreamHandler(sys.stdout)
log_format = logging.Formatter(fmt='%(asctime)s %(levelname)-8s %(message)s')
log_handler.setFormatter(log_format)
logger.addHandler(log_handler)

_STEALTH_ALLOWED_PRESETS = {
    'ultrafast', 'superfast', 'veryfast', 'faster', 'fast',
    'medium', 'slow', 'slower', 'veryslow'
}


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return

    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue

        key, value = line.split('=', 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
            value = value[1:-1]

        os.environ.setdefault(key, value)


def _resolve_configuration_file() -> str:
    if len(sys.argv) == 2:
        return sys.argv[1]
    config_from_env = os.getenv('TAPO_CONFIG')
    if config_from_env:
        return config_from_env
    return 'config.json'


_load_env_file(Path(__file__).resolve().parent / '.env')
tapo_camera = TapoCamera(_resolve_configuration_file())
ui_root = Path(__file__).resolve().parent / 'ui'

_playback_dir = Path('playback')
_frames_dir = _playback_dir / 'frames'
_stealth_config_path = _playback_dir / 'stealth_config.json'
stealth_manager = StealthManager(frames_dir=_frames_dir, config_path=_stealth_config_path)


def enable_cors(func):
    def wrapper(*args, **kwargs):
        response.set_header("Access-Control-Allow-Origin", "*")
        response.set_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        response.set_header("Access-Control-Allow-Headers", "Authorization, Content-Type")

        # skip the function if it is not needed
        if request.method == 'OPTIONS':
            return

        return func(*args, **kwargs)
    return wrapper


def _parse_int_query(name: str, default: int, min_value: int, max_value: int) -> int:
    raw_value = request.query.get(name)
    if raw_value is None:
        return default

    try:
        value = int(raw_value)
    except ValueError as error:
        raise ValueError(f"Query parameter '{name}' must be an integer.") from error

    if value < min_value or value > max_value:
        raise ValueError(f"Query parameter '{name}' must be between {min_value} and {max_value}.")
    return value


def _parse_optional_int_query(name: str) -> int | None:
    raw_value = request.query.get(name)
    if raw_value is None:
        return None

    try:
        return int(raw_value)
    except ValueError as error:
        raise ValueError(f"Query parameter '{name}' must be an integer.") from error


def _parse_date_query(name: str, default_value: str | None = None) -> str | None:
    date_value = request.query.get(name, default_value)
    if date_value is None:
        return None
    if len(date_value) != 8 or not date_value.isdigit():
        raise ValueError(f"Query parameter '{name}' must be in YYYYMMDD format.")
    return date_value


def _error_response_code(status_code: int) -> str:
    return {
        400: 'BAD_REQUEST',
        401: 'UNAUTHORIZED',
        403: 'FORBIDDEN',
        404: 'NOT_FOUND',
        409: 'CONFLICT',
        422: 'UNPROCESSABLE_ENTITY',
        429: 'RATE_LIMITED',
        500: 'INTERNAL_ERROR',
        502: 'UPSTREAM_ERROR',
        503: 'SERVICE_UNAVAILABLE',
    }.get(status_code, 'ERROR')


def _error_response(message: str, status_code: int = 400, code: str | None = None):
    response.status = status_code
    return {
        'status': 'ERROR',
        'code': code or _error_response_code(status_code),
        'message': message
    }


def _parse_tz_offset(raw_value: object, field_name: str = 'tz_offset') -> float:
    try:
        tz_offset = float(raw_value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Field {field_name} must be a number between -14 and 14.") from error

    if tz_offset < -14 or tz_offset > 14:
        raise ValueError(f"Field {field_name} must be a number between -14 and 14.")
    return tz_offset


def _parse_bool_field(raw_value: object, field_name: str) -> bool:
    if isinstance(raw_value, bool):
        return raw_value
    if isinstance(raw_value, (int, float)) and raw_value in {0, 1}:
        return bool(raw_value)
    if isinstance(raw_value, str):
        normalized = raw_value.strip().lower()
        if normalized in {'1', 'true', 'yes', 'on'}:
            return True
        if normalized in {'0', 'false', 'no', 'off'}:
            return False
    raise ValueError(f"Field {field_name} must be a boolean value.")


def _sanitize_local_file_name(raw_value: object, field_name: str, default_extension: str = '.mp4') -> str:
    file_name = str(raw_value).strip()
    safe_name = Path(file_name).name
    if not safe_name or safe_name in {'.', '..'}:
        raise ValueError(f'Field {field_name} contains an invalid file name.')
    if safe_name != file_name:
        raise ValueError(f'Field {field_name} must be a plain file name without path separators.')
    if default_extension and Path(safe_name).suffix == '':
        safe_name += default_extension
    return safe_name


def _playback_overrides_path(playback_directory: Path) -> Path:
    return playback_directory / 'playback_overrides.json'


def _normalize_override_host(host: object) -> str:
    value = str(host).strip() if host is not None else ''
    return value or '__default__'


def _load_playback_overrides(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return []
    if not isinstance(payload, list):
        return []
    result = []
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        try:
            host_key = str(entry.get('host_key', '__default__')).strip() or '__default__'
            start_time = int(entry.get('start_time'))
            end_time = int(entry.get('end_time'))
            file_name = _sanitize_local_file_name(entry.get('file_name', ''), field_name='file_name')
            result.append({
                'host_key': host_key,
                'start_time': start_time,
                'end_time': end_time,
                'file_name': file_name,
                'updated_at': int(entry.get('updated_at', 0) or 0),
            })
        except Exception:
            continue
    return result


def _save_playback_overrides(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding='utf-8')


def _find_playback_override(playback_directory: Path, host: object, start_time: int, end_time: int) -> dict | None:
    path = _playback_overrides_path(playback_directory)
    entries = _load_playback_overrides(path)
    host_key = _normalize_override_host(host)
    dirty = False
    found: dict | None = None

    for entry in entries:
        if (
            entry['host_key'] == host_key
            and int(entry['start_time']) == int(start_time)
            and int(entry['end_time']) == int(end_time)
        ):
            candidate = playback_directory / entry['file_name']
            if candidate.exists():
                found = entry
            else:
                dirty = True
            continue

    if dirty:
        filtered = []
        for entry in entries:
            candidate = playback_directory / entry['file_name']
            if candidate.exists():
                filtered.append(entry)
        _save_playback_overrides(path, filtered)

    return found


def _upsert_playback_override(
    playback_directory: Path,
    host: object,
    start_time: int,
    end_time: int,
    file_name: str
) -> dict:
    if int(end_time) <= int(start_time):
        raise ValueError('end_time must be greater than start_time.')
    safe_name = _sanitize_local_file_name(file_name, field_name='file_name')
    target = playback_directory / safe_name
    if not target.exists():
        raise FileNotFoundError(f'Override file not found: {safe_name}')

    path = _playback_overrides_path(playback_directory)
    entries = _load_playback_overrides(path)
    host_key = _normalize_override_host(host)
    now_ts = int(Path(target).stat().st_mtime)
    replacement = {
        'host_key': host_key,
        'start_time': int(start_time),
        'end_time': int(end_time),
        'file_name': safe_name,
        'updated_at': now_ts,
    }

    updated = False
    for idx, entry in enumerate(entries):
        if (
            entry['host_key'] == host_key
            and int(entry['start_time']) == int(start_time)
            and int(entry['end_time']) == int(end_time)
        ):
            entries[idx] = replacement
            updated = True
            break
    if not updated:
        entries.append(replacement)
    _save_playback_overrides(path, entries)
    return replacement


def _delete_playback_override(playback_directory: Path, host: object, start_time: int, end_time: int) -> bool:
    path = _playback_overrides_path(playback_directory)
    entries = _load_playback_overrides(path)
    host_key = _normalize_override_host(host)
    filtered = []
    deleted = False
    for entry in entries:
        if (
            entry['host_key'] == host_key
            and int(entry['start_time']) == int(start_time)
            and int(entry['end_time']) == int(end_time)
        ):
            deleted = True
            continue
        filtered.append(entry)
    if deleted:
        _save_playback_overrides(path, filtered)
    return deleted


def _parse_stealth_options(body: dict) -> dict:
    options: dict = {}
    if 'crf' in body:
        try:
            crf_value = int(body['crf'])
        except (TypeError, ValueError) as error:
            raise ValueError('Field crf must be an integer in range 0..51.') from error
        if crf_value < 0 or crf_value > 51:
            raise ValueError('Field crf must be an integer in range 0..51.')
        options['crf'] = crf_value

    if 'preset' in body:
        preset_value = str(body['preset']).strip().lower()
        if preset_value not in _STEALTH_ALLOWED_PRESETS:
            supported = ', '.join(sorted(_STEALTH_ALLOWED_PRESETS))
            raise ValueError(f"Field preset must be one of: {supported}.")
        options['preset'] = preset_value
    return options


def _parse_env_int(name: str, default: int, min_value: int | None = None, max_value: int | None = None) -> int:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default

    try:
        value = int(raw_value)
    except ValueError:
        logger.warning("Ignoring invalid %s=%s; using default %s.", name, raw_value, default)
        return default

    if min_value is not None and value < min_value:
        logger.warning("Ignoring out-of-range %s=%s; using default %s.", name, raw_value, default)
        return default
    if max_value is not None and value > max_value:
        logger.warning("Ignoring out-of-range %s=%s; using default %s.", name, raw_value, default)
        return default
    return value


def _parse_env_bool(name: str, default: bool = False) -> bool:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    return raw_value.strip().lower() in {'1', 'true', 'yes', 'on'}


def _map_operation_exception(error: Exception):
    message = str(error)
    lowered = message.lower()
    if 'invalid authentication data' in lowered:
        return _error_response(message, 401)
    if 'temporary suspension' in lowered:
        return _error_response(message, 429)
    if isinstance(error, PermissionError):
        return _error_response(message, 403)
    if isinstance(error, FileNotFoundError):
        return _error_response(message, 404)
    if isinstance(error, (ValueError, TypeError)):
        return _error_response(message, 400)
    return _error_response(message, 502)


def _mjpeg_frame_generator(rtsp_url: str, fps: int, quality: int) -> Iterator[bytes]:
    ffmpeg_process = subprocess.Popen(
        [
            'ffmpeg',
            '-hide_banner',
            '-loglevel',
            'error',
            '-rtsp_transport',
            'tcp',
            '-i',
            rtsp_url,
            '-an',
            '-sn',
            '-dn',
            '-vf',
            f'fps={fps}',
            '-q:v',
            str(quality),
            '-f',
            'mjpeg',
            'pipe:1'
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0
    )

    if ffmpeg_process.stdout is None:
        raise RuntimeError('ffmpeg failed to open output stream.')

    jpeg_start = b'\xff\xd8'
    jpeg_end = b'\xff\xd9'
    buffer = b''

    try:
        while True:
            chunk = ffmpeg_process.stdout.read(4096)
            if not chunk:
                break

            buffer += chunk
            while True:
                start_index = buffer.find(jpeg_start)
                if start_index == -1:
                    if len(buffer) > 1024 * 1024:
                        buffer = b''
                    break

                end_index = buffer.find(jpeg_end, start_index + len(jpeg_start))
                if end_index == -1:
                    if start_index > 0:
                        buffer = buffer[start_index:]
                    break

                frame = buffer[start_index:end_index + len(jpeg_end)]
                buffer = buffer[end_index + len(jpeg_end):]

                yield (
                    b'--frame\r\n'
                    b'Content-Type: image/jpeg\r\n'
                    + f'Content-Length: {len(frame)}\r\n\r\n'.encode('ascii')
                    + frame
                    + b'\r\n'
                )
    finally:
        if ffmpeg_process.poll() is None:
            ffmpeg_process.terminate()
            try:
                ffmpeg_process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                ffmpeg_process.kill()


@route('/')
def ui_index():
    return static_file('index.html', root=str(ui_root))


@route('/ui/<file_path:path>')
def ui_static(file_path: str):
    return static_file(file_path, root=str(ui_root))


@route('/health')
@enable_cors
def health_check():
    healthy = True
    try:
        playback_directory = Path(tapo_camera.get_playback_output_directory())
    except Exception:
        healthy = False
        playback_directory = Path('playback')

    data = {
        'service': 'tapo-camera-api',
        'healthy': healthy,
        'camera_hosts': tapo_camera.host_count,
        'ffmpeg_available': shutil.which('ffmpeg') is not None,
        'ffprobe_available': shutil.which('ffprobe') is not None,
        'playback_directory': str(playback_directory),
        'playback_directory_exists': playback_directory.exists(),
    }
    return {'status': 'OK', 'data': data}


@route('/privacy')
@enable_cors
def camera_statuses():
    privacy_statuses = tapo_camera.get_privacy_statuses()
    status = 'OK' if len(privacy_statuses) == tapo_camera.host_count else 'PARTIAL_ERROR'
    privacy_response = PrivacyResponse(privacy_statuses, status=status)

    return asdict(privacy_response)


@route('/privacy', method=['OPTIONS', 'POST'])
@enable_cors
def set_privacy_mode():
    if not request.json or 'privacy' not in request.json or not isinstance(request.json['privacy'], bool):
        return _error_response('Request body must include boolean field: privacy', 400)

    input_enable_privacy: bool = request.json['privacy']
    privacy_statuses = tapo_camera.set_privacy_modes(input_enable_privacy)
    status = 'OK' if len(privacy_statuses) == tapo_camera.host_count else 'PARTIAL_ERROR'
    privacy_response = PrivacyResponse(privacy_statuses, status=status)

    return asdict(privacy_response)


@route('/camera/summary')
@enable_cors
def camera_summary():
    host = request.query.get('host')
    try:
        data = tapo_camera.get_camera_summary(host=host)
    except Exception as error:
        return _map_operation_exception(error)

    return {'status': 'OK', 'data': data}


@route('/camera/presets')
@enable_cors
def camera_presets():
    host = request.query.get('host')
    try:
        presets = tapo_camera.get_presets(host=host)
    except Exception as error:
        return _map_operation_exception(error)

    return {'status': 'OK', 'data': presets}


@route('/camera/preset', method=['OPTIONS', 'POST'])
@enable_cors
def camera_set_preset():
    body = request.json or {}
    preset_id = body.get('preset_id')
    host = body.get('host')
    if preset_id is None:
        return _error_response('Request body must include field: preset_id', 400)

    try:
        tapo_camera.set_preset(preset_id=int(preset_id), host=host)
    except Exception as error:
        return _map_operation_exception(error)

    return {'status': 'OK', 'data': {'preset_id': int(preset_id), 'host': host}}


@route('/camera/move', method=['OPTIONS', 'POST'])
@enable_cors
def camera_move():
    body = request.json or {}
    angle = body.get('angle')
    host = body.get('host')
    if angle is None:
        return _error_response('Request body must include field: angle', 400)

    try:
        normalized_angle = int(angle)
    except (TypeError, ValueError):
        return _error_response('Field angle must be an integer in range 0..359', 400)
    if normalized_angle < 0 or normalized_angle > 359:
        return _error_response('Field angle must be an integer in range 0..359', 400)

    try:
        tapo_camera.move_motor_step(angle=normalized_angle, host=host)
    except Exception as error:
        return _map_operation_exception(error)

    return {'status': 'OK', 'data': {'angle': normalized_angle, 'host': host}}


@route('/live/url')
@enable_cors
def live_url():
    stream = request.query.get('stream', 'main')
    host = request.query.get('host')

    try:
        rtsp_url = tapo_camera.get_rtsp_url(stream=stream, host=host)
    except Exception as error:
        return _map_operation_exception(error)

    return {'status': 'OK', 'data': {'rtsp_url': rtsp_url}}


@route('/live/mjpeg')
@enable_cors
def live_mjpeg():
    if shutil.which('ffmpeg') is None:
        return _error_response('ffmpeg is required for /live/mjpeg endpoint.', 503)

    stream = request.query.get('stream', 'main')
    host = request.query.get('host')

    try:
        fps = _parse_int_query('fps', default=6, min_value=1, max_value=20)
        quality = _parse_int_query('quality', default=7, min_value=2, max_value=31)
        rtsp_url = tapo_camera.get_rtsp_url(stream=stream, host=host)
    except Exception as error:
        return _map_operation_exception(error)

    response.content_type = 'multipart/x-mixed-replace; boundary=frame'
    response.set_header('Cache-Control', 'no-store, no-cache, must-revalidate, private')
    response.set_header('Pragma', 'no-cache')

    return _mjpeg_frame_generator(rtsp_url, fps=fps, quality=quality)


@route('/playback/dates')
@enable_cors
def playback_dates():
    host = request.query.get('host')
    try:
        start_date = _parse_date_query('start_date', default_value='20000101')
        end_date = _parse_date_query('end_date', default_value=None)
        dates = tapo_camera.get_recording_dates(host=host, start_date=start_date, end_date=end_date)
    except Exception as error:
        return _map_operation_exception(error)

    return {'status': 'OK', 'data': dates}


@route('/playback/clips')
@enable_cors
def playback_clips():
    host = request.query.get('host')
    date = request.query.get('date')
    try:
        start_index = _parse_int_query('start_index', default=0, min_value=0, max_value=999_999_999)
        end_index = _parse_int_query('end_index', default=999_999_999, min_value=0, max_value=999_999_999)
        if end_index < start_index:
            return _error_response('end_index must be greater than or equal to start_index', 400)

        if date:
            if len(date) != 8 or not date.isdigit():
                return _error_response("Query parameter 'date' must be in YYYYMMDD format.", 400)
            clips = tapo_camera.get_recordings(
                date=date,
                host=host,
                start_index=start_index,
                end_index=end_index
            )
        else:
            start_time = _parse_optional_int_query('start_time')
            end_time = _parse_optional_int_query('end_time')
            if start_time is None or end_time is None:
                return _error_response(
                    "Provide either 'date=YYYYMMDD' or both 'start_time' and 'end_time'.",
                    400
                )
            clips = tapo_camera.get_recordings_utc(
                start_time=start_time,
                end_time=end_time,
                host=host,
                start_index=start_index,
                end_index=end_index
            )
    except Exception as error:
        return _map_operation_exception(error)

    return {'status': 'OK', 'data': clips}


@route('/playback/events')
@enable_cors
def playback_events():
    host = request.query.get('host')
    try:
        start_time = _parse_optional_int_query('start_time')
        end_time = _parse_optional_int_query('end_time')
        if (start_time is None) != (end_time is None):
            return _error_response("Provide both 'start_time' and 'end_time', or neither.", 400)
        events = tapo_camera.get_events(host=host, start_time=start_time, end_time=end_time)
    except Exception as error:
        return _map_operation_exception(error)

    return {'status': 'OK', 'data': events}


@route('/playback/download', method=['OPTIONS', 'POST'])
@enable_cors
def playback_download():
    body = request.json or {}
    host = body.get('host')
    start_time = body.get('start_time')
    end_time = body.get('end_time')
    file_name = body.get('file_name')
    if start_time is None or end_time is None:
        return _error_response('Request body must include fields: start_time, end_time', 400)

    try:
        playback_directory = tapo_camera.get_playback_output_directory().resolve()
        normalized_start = int(start_time)
        normalized_end = int(end_time)
        override_entry = _find_playback_override(
            playback_directory=playback_directory,
            host=host,
            start_time=normalized_start,
            end_time=normalized_end,
        )
        if override_entry:
            override_file = playback_directory / override_entry['file_name']
            return {
                'status': 'OK',
                'data': {
                    'file_name': override_entry['file_name'],
                    'file_path': str(override_file.resolve()),
                    'file_url': f"/playback/file/{override_entry['file_name']}",
                    'download_status': {'currentAction': 'override_hit'},
                    'source': 'override',
                }
            }

        download_result = tapo_camera.download_recording(
            start_time=normalized_start,
            end_time=normalized_end,
            host=host,
            file_name=file_name
        )
    except Exception as error:
        return _map_operation_exception(error)

    file_name_result = download_result['file_name']
    return {
        'status': 'OK',
        'data': {
            'file_name': file_name_result,
            'file_path': download_result['file_path'],
            'file_url': f'/playback/file/{file_name_result}',
            'download_status': download_result['status'],
            'source': 'camera',
        }
    }


@route('/playback/overrides')
@enable_cors
def playback_overrides_get():
    host = request.query.get('host')
    try:
        playback_directory = tapo_camera.get_playback_output_directory().resolve()
    except Exception as error:
        return _map_operation_exception(error)

    entries = _load_playback_overrides(_playback_overrides_path(playback_directory))
    if host is not None:
        host_key = _normalize_override_host(host)
        entries = [e for e in entries if e['host_key'] == host_key]
    return {'status': 'OK', 'data': entries}


@route('/playback/overrides/resolve')
@enable_cors
def playback_overrides_resolve():
    host = request.query.get('host')
    start_time = request.query.get('start_time')
    end_time = request.query.get('end_time')
    if start_time is None or end_time is None:
        return _error_response('Query params required: start_time, end_time', 400)

    try:
        playback_directory = tapo_camera.get_playback_output_directory().resolve()
        entry = _find_playback_override(
            playback_directory=playback_directory,
            host=host,
            start_time=int(start_time),
            end_time=int(end_time),
        )
    except Exception as error:
        return _map_operation_exception(error)

    if not entry:
        return {'status': 'OK', 'data': {'exists': False}}
    return {
        'status': 'OK',
        'data': {
            'exists': True,
            'entry': entry,
            'file_url': f"/playback/file/{entry['file_name']}",
        }
    }


@route('/playback/overrides', method=['OPTIONS', 'POST'])
@enable_cors
def playback_overrides_upsert():
    body = request.json or {}
    host = body.get('host')
    start_time = body.get('start_time')
    end_time = body.get('end_time')
    file_name = body.get('file_name')
    if start_time is None or end_time is None or not file_name:
        return _error_response('Request body must include: start_time, end_time, file_name', 400)

    try:
        playback_directory = tapo_camera.get_playback_output_directory().resolve()
        entry = _upsert_playback_override(
            playback_directory=playback_directory,
            host=host,
            start_time=int(start_time),
            end_time=int(end_time),
            file_name=str(file_name),
        )
    except FileNotFoundError as error:
        return _error_response(str(error), 404)
    except Exception as error:
        return _map_operation_exception(error)

    return {'status': 'OK', 'data': entry}


@route('/playback/overrides', method=['OPTIONS', 'DELETE'])
@enable_cors
def playback_overrides_delete():
    body = request.json or {}
    host = body.get('host')
    start_time = body.get('start_time')
    end_time = body.get('end_time')
    if start_time is None or end_time is None:
        return _error_response('Request body must include: start_time, end_time', 400)

    try:
        playback_directory = tapo_camera.get_playback_output_directory().resolve()
        deleted = _delete_playback_override(
            playback_directory=playback_directory,
            host=host,
            start_time=int(start_time),
            end_time=int(end_time),
        )
    except Exception as error:
        return _map_operation_exception(error)

    if not deleted:
        return _error_response('Override entry not found.', 404)
    return {'status': 'OK'}


@route('/playback/file/<file_name:path>')
@enable_cors
def playback_file(file_name: str):
    safe_name = Path(file_name).name
    if safe_name != file_name:
        return _error_response('Invalid file name.', 400)

    playback_directory = tapo_camera.get_playback_output_directory().resolve()
    target_file = playback_directory / safe_name
    if not target_file.exists():
        return _error_response('Playback file not found.', 404)

    as_download = request.query.get('download', 'false').lower() == 'true'
    return static_file(
        safe_name,
        root=str(playback_directory),
        mimetype='video/mp4',
        download=as_download
    )


@route('/playback/trim', method=['OPTIONS', 'POST'])
@enable_cors
def playback_trim():
    """Fast local trim: ffmpeg stream-copy between two time offsets within an already-downloaded file."""
    if shutil.which('ffmpeg') is None:
        return _error_response('ffmpeg is required for /playback/trim.', 503)

    body = request.json or {}
    file_name = body.get('file_name')
    start_offset = body.get('start_offset')   # seconds from beginning of file
    end_offset   = body.get('end_offset')     # seconds from beginning of file

    if not file_name or start_offset is None or end_offset is None:
        return _error_response('Required: file_name, start_offset, end_offset', 400)

    try:
        s = float(start_offset)
        e = float(end_offset)
    except (TypeError, ValueError):
        return _error_response('start_offset and end_offset must be numbers.', 400)

    if e <= s:
        return _error_response('end_offset must be greater than start_offset.', 400)

    playback_directory = tapo_camera.get_playback_output_directory().resolve()
    safe_name = Path(file_name).name
    input_path = playback_directory / safe_name
    if not input_path.exists():
        return _error_response(f'File not found: {safe_name}', 404)

    out_name = f'trim_{int(s)}_{int(e)}_{safe_name}'
    output_path = playback_directory / out_name

    import subprocess as _sp
    result = _sp.run(
        [
            'ffmpeg', '-hide_banner', '-loglevel', 'error',
            '-ss', str(s), '-to', str(e),
            '-i', str(input_path),
            '-c', 'copy',
            '-y', str(output_path),
        ],
        capture_output=True, timeout=120
    )
    if result.returncode != 0:
        err = result.stderr.decode(errors='replace')
        return _error_response(f'ffmpeg trim failed: {err[:500]}', 502)

    return {
        'status': 'OK',
        'data': {
            'file_name': out_name,
            'file_url': f'/playback/file/{out_name}',
        }
    }


# ─────────────────────────────────────────── CV / frame capture ──────────────

@route('/cv/frames')
@enable_cors
def cv_list_frames():
    return {'status': 'OK', 'data': stealth_manager.list_frames()}


@route('/cv/frame/capture', method=['OPTIONS', 'POST'])
@enable_cors
def cv_capture_frame():
    body = request.json or {}
    host = body.get('host')
    stream = body.get('stream', 'main')
    label = str(body.get('label', ''))[:80]

    try:
        rtsp_url = tapo_camera.get_rtsp_url(stream=stream, host=host)
        frame_info = stealth_manager.capture_frame(rtsp_url=rtsp_url, label=label)
    except Exception as error:
        return _map_operation_exception(error)

    return {'status': 'OK', 'data': frame_info}


@route('/cv/frame/<frame_id>/file')
@enable_cors
def cv_frame_file(frame_id: str):
    fp = stealth_manager.frame_path(frame_id)
    if fp is None:
        return _error_response('Frame not found.', 404)
    return static_file(fp.name, root=str(fp.parent), mimetype='image/jpeg')


@route('/cv/frame/<frame_id>', method=['OPTIONS', 'DELETE'])
@enable_cors
def cv_delete_frame(frame_id: str):
    try:
        stealth_manager.delete_frame(frame_id)
    except Exception as error:
        return _map_operation_exception(error)
    return {'status': 'OK'}


# ────────────────────────────────────────────── Stealth config ────────────────

@route('/stealth/config')
@enable_cors
def stealth_config_get():
    cfg = stealth_manager.load_config()
    return {'status': 'OK', 'data': cfg.to_dict()}


@route('/stealth/config', method=['OPTIONS', 'POST'])
@enable_cors
def stealth_config_set():
    from tapo_camera.stealth import StealthConfig
    body = request.json
    if not body or 'slots' not in body:
        return _error_response('Request body must include field: slots', 400)
    try:
        cfg = StealthConfig.from_dict(body)
        stealth_manager.save_config(cfg)
    except Exception as error:
        return _map_operation_exception(error)
    return {'status': 'OK', 'data': cfg.to_dict()}


# ─────────────────────────────────────────────────── Stealth apply ────────────

@route('/stealth/apply', method=['OPTIONS', 'POST'])
@enable_cors
def stealth_apply():
    body = request.json or {}
    file_name = body.get('file_name')
    start_time = body.get('start_time')

    if not file_name or start_time is None:
        return _error_response('Request body must include: file_name, start_time', 400)

    try:
        tz_offset = _parse_tz_offset(body.get('tz_offset', 7.0))
        playback_directory = tapo_camera.get_playback_output_directory().resolve()
        safe_name = _sanitize_local_file_name(file_name, field_name='file_name')
        input_path = playback_directory / safe_name
        if not input_path.exists():
            return _error_response(f'Source file not found: {safe_name}', 404)

        overwrite_input = _parse_bool_field(body.get('overwrite_input', False), field_name='overwrite_input')
        if overwrite_input:
            out_name = safe_name
            temp_name = f'.stealth_tmp_{uuid.uuid4().hex}_{safe_name}'
            output_path = playback_directory / temp_name
        else:
            output_name = body.get('output_name') or ('stealth_' + safe_name)
            out_name = _sanitize_local_file_name(output_name, field_name='output_name')
            output_path = playback_directory / out_name

        options = _parse_stealth_options(body)
        single_frame_id_raw = body.get('single_frame_id')
        single_frame_id = str(single_frame_id_raw).strip() if single_frame_id_raw is not None else ''
        if single_frame_id:
            safe_frame_id = Path(single_frame_id).name
            if safe_frame_id != single_frame_id:
                return _error_response('Field single_frame_id must be a plain frame id.', 400)
            if stealth_manager.frame_path(safe_frame_id) is None:
                return _error_response(f'Frame not found: {safe_frame_id}', 404)

            vid = stealth_manager.probe_video_info(input_path)
            duration = vid['duration'] if vid['duration'] > 0 else stealth_manager._probe_duration(input_path)
            if duration <= 0:
                return _error_response('Could not determine source clip duration.', 400)

            from tapo_camera.stealth import StealthSlot
            preview = stealth_manager.preview_mask(
                clip_start_unix=int(start_time),
                clip_duration_secs=duration,
                tz_offset_hours=tz_offset,
                slots_override=[
                    StealthSlot(
                        id='single_frame_full_clip',
                        label='Single frame full clip',
                        start_hour=0,
                        end_hour=24,
                        enabled=True,
                        frame_id=safe_frame_id,
                    )
                ],
            )
            stealth_manager.apply_mask_with_segments(
                input_path=input_path,
                output_path=output_path,
                clip_start_unix=int(start_time),
                manual_segments=[
                    {'start_offset': 0.0, 'end_offset': float(duration), 'frame_id': safe_frame_id}
                ],
                tz_offset_hours=tz_offset,
                options=options or None,
            )
        else:
            preview = stealth_manager.apply_mask(
                input_path=input_path,
                output_path=output_path,
                clip_start_unix=int(start_time),
                tz_offset_hours=tz_offset,
                options=options or None,
            )
        if overwrite_input:
            if not output_path.exists():
                raise RuntimeError('Stealth process did not produce an output file.')
            output_path.replace(input_path)
    except Exception as error:
        return _map_operation_exception(error)

    return {
        'status': 'OK',
        'data': {
            'file_name': out_name,
            'file_url': f'/playback/file/{out_name}',
            'preview': preview,
            'overwritten': overwrite_input,
            'single_frame_id': single_frame_id or None,
        }
    }


# ──────────────────────────────────────── Stealth manual apply ───────────────

@route('/stealth/apply/manual', method=['OPTIONS', 'POST'])
@enable_cors
def stealth_apply_manual():
    """Apply masking using explicit segment list, bypassing time-slot config."""
    body = request.json or {}
    file_name = body.get('file_name')
    start_time = body.get('start_time')
    segments = body.get('segments')

    if not file_name or start_time is None:
        return _error_response('Request body must include: file_name, start_time', 400)
    if not isinstance(segments, list) or len(segments) == 0:
        return _error_response('Request body must include a non-empty: segments array', 400)

    try:
        tz_offset = _parse_tz_offset(body.get('tz_offset', 7.0))
        playback_directory = tapo_camera.get_playback_output_directory().resolve()
        safe_name = _sanitize_local_file_name(file_name, field_name='file_name')
        input_path = playback_directory / safe_name
        if not input_path.exists():
            return _error_response(f'Source file not found: {safe_name}', 404)

        overwrite_input = _parse_bool_field(body.get('overwrite_input', False), field_name='overwrite_input')
        if overwrite_input:
            out_name = safe_name
            temp_name = f'.stealth_tmp_manual_{uuid.uuid4().hex}_{safe_name}'
            output_path = playback_directory / temp_name
        else:
            output_name = body.get('output_name') or ('stealth_manual_' + safe_name)
            out_name = _sanitize_local_file_name(output_name, field_name='output_name')
            output_path = playback_directory / out_name

        options = _parse_stealth_options(body)

        result = stealth_manager.apply_mask_with_segments(
            input_path=input_path,
            output_path=output_path,
            clip_start_unix=int(start_time),
            manual_segments=segments,
            tz_offset_hours=tz_offset,
            options=options or None,
        )
        if overwrite_input:
            if not output_path.exists():
                raise RuntimeError('Stealth process did not produce an output file.')
            output_path.replace(input_path)
    except (FileNotFoundError, ValueError) as error:
        return _error_response(str(error), 400)
    except Exception as error:
        return _map_operation_exception(error)

    return {
        'status': 'OK',
        'data': {
            'file_name': out_name,
            'file_url': f'/playback/file/{out_name}',
            'result': result,
            'overwritten': overwrite_input,
        }
    }


# ──────────────────────────────────────────── Stealth preview ────────────────

@route('/stealth/preview', method=['OPTIONS', 'GET'])
@enable_cors
def stealth_preview():
    """
    Dry-run: returns which segments would be masked without running ffmpeg.
    Query params: file_name (required), start_time (unix ts, required), tz_offset (default 7)
    """
    file_name  = request.query.get('file_name')
    start_time = request.query.get('start_time')

    if not file_name or not start_time:
        return _error_response('Query params required: file_name, start_time', 400)

    try:
        tz_offset = _parse_tz_offset(request.query.get('tz_offset', 7.0), field_name='tz_offset')
        playback_directory = tapo_camera.get_playback_output_directory().resolve()
        safe_name = Path(file_name).name
        input_path = playback_directory / safe_name
        if not input_path.exists():
            return _error_response(f'Source file not found: {safe_name}', 404)

        vid = stealth_manager.probe_video_info(input_path)
        duration = vid['duration'] if vid['duration'] > 0 else stealth_manager._probe_duration(input_path)
        single_frame_id = str(request.query.get('single_frame_id', '')).strip()
        if single_frame_id:
            safe_frame_id = Path(single_frame_id).name
            if safe_frame_id != single_frame_id:
                return _error_response('Query parameter single_frame_id must be a plain frame id.', 400)
            if stealth_manager.frame_path(safe_frame_id) is None:
                return _error_response(f'Frame not found: {safe_frame_id}', 404)
            from tapo_camera.stealth import StealthSlot
            preview = stealth_manager.preview_mask(
                clip_start_unix=int(start_time),
                clip_duration_secs=duration,
                tz_offset_hours=tz_offset,
                slots_override=[
                    StealthSlot(
                        id='single_frame_full_clip',
                        label='Single frame full clip',
                        start_hour=0,
                        end_hour=24,
                        enabled=True,
                        frame_id=safe_frame_id,
                    )
                ],
            )
        else:
            preview = stealth_manager.preview_mask(
                clip_start_unix=int(start_time),
                clip_duration_secs=duration,
                tz_offset_hours=tz_offset,
            )
        preview['video_info'] = vid
    except Exception as error:
        return _map_operation_exception(error)

    return {'status': 'OK', 'data': preview}


# ──────────────────────────────────────────── Stealth probe ──────────────────

@route('/stealth/probe', method=['OPTIONS', 'GET'])
@enable_cors
def stealth_probe():
    """Return video resolution / duration / codec for a local playback file."""
    file_name = request.query.get('file_name')
    if not file_name:
        return _error_response('Query param required: file_name', 400)

    playback_directory = tapo_camera.get_playback_output_directory().resolve()
    safe_name = Path(file_name).name
    input_path = playback_directory / safe_name
    if not input_path.exists():
        return _error_response(f'File not found: {safe_name}', 404)

    try:
        info = stealth_manager.probe_video_info(input_path)
    except Exception as error:
        return _map_operation_exception(error)

    return {'status': 'OK', 'data': {**info, 'file_name': safe_name}}


# ─────────────────────────────────────── Stealth batch SD-card override ─────

def _gc_batch_jobs() -> None:
    """Evict oldest finished jobs when the store grows too large."""
    with _batch_jobs_lock:
        done = sorted(
            [j for j in _batch_jobs.values() if j['state'] in ('done', 'error', 'cancelled')],
            key=lambda j: j['created_at'],
        )
        while len(_batch_jobs) > _MAX_BATCH_JOBS and done:
            del _batch_jobs[done.pop(0)['id']]


def _run_batch_job(
    job_id: str,
    clips: list[dict],
    host: str | None,
    tz_offset: float,
    options: dict,
    skip_no_segments: bool,
) -> None:
    """Background thread: download + stealth-mask each clip, register overrides."""
    job = _batch_jobs[job_id]
    try:
        playback_directory = tapo_camera.get_playback_output_directory().resolve()
        playback_directory.mkdir(parents=True, exist_ok=True)

        for clip in clips:
            if job['cancel'].is_set():
                break

            start_ts = int(clip.get('startTime') or clip.get('start_time', 0))
            end_ts   = int(clip.get('endTime')   or clip.get('end_time',   0))

            try:
                # ── 1. Fast pre-check: any active slot overlaps this clip? ──
                if skip_no_segments:
                    duration_est = max(float(end_ts - start_ts), 1.0)
                    quick = stealth_manager.preview_mask(
                        clip_start_unix=start_ts,
                        clip_duration_secs=duration_est,
                        tz_offset_hours=tz_offset,
                    )
                    if not quick['segments']:
                        with _batch_jobs_lock:
                            job['skipped'] += 1
                            job['done']    += 1
                            job['results'].append({
                                'start_time': start_ts, 'end_time': end_ts,
                                'status': 'skipped',
                                'reason': 'No active stealth slot overlaps this clip.',
                            })
                        continue

                # ── 2. Download clip (reuse existing override if available) ──
                existing = _find_playback_override(
                    playback_directory=playback_directory,
                    host=host, start_time=start_ts, end_time=end_ts,
                )
                if existing and (playback_directory / existing['file_name']).exists():
                    local_name = existing['file_name']
                    source = 'existing_override'
                else:
                    dl = tapo_camera.download_recording(
                        start_time=start_ts, end_time=end_ts,
                        host=host,
                        file_name=f'batch_{start_ts}_{end_ts}.mp4',
                    )
                    local_name = dl['file_name']
                    source = 'downloaded'

                input_path = playback_directory / local_name
                out_name   = f'stealth_{start_ts}_{end_ts}.mp4'
                out_path   = playback_directory / out_name

                # ── 3. Apply stealth mask ──
                preview = stealth_manager.apply_mask(
                    input_path=input_path,
                    output_path=out_path,
                    clip_start_unix=start_ts,
                    tz_offset_hours=tz_offset,
                    options=options or None,
                )

                if not preview.get('segments'):
                    out_path.unlink(missing_ok=True)
                    with _batch_jobs_lock:
                        job['skipped'] += 1
                        job['done']    += 1
                        job['results'].append({
                            'start_time': start_ts, 'end_time': end_ts,
                            'status': 'skipped',
                            'reason': 'No segments fell inside this clip after real duration check.',
                        })
                    continue

                # ── 4. Register override so future downloads serve masked file ──
                _upsert_playback_override(
                    playback_directory=playback_directory,
                    host=host, start_time=start_ts, end_time=end_ts,
                    file_name=out_name,
                )
                with _batch_jobs_lock:
                    job['done'] += 1
                    job['results'].append({
                        'start_time': start_ts,
                        'end_time':   end_ts,
                        'status':     'ok',
                        'file_name':  out_name,
                        'file_url':   f'/playback/file/{out_name}',
                        'source':     source,
                        'masked_s':   preview.get('masked_duration_s', 0),
                        'segments':   len(preview.get('segments', [])),
                    })

            except Exception as clip_err:
                logger.exception('Batch job %s: error on clip %s-%s', job_id[:8], start_ts, end_ts)
                with _batch_jobs_lock:
                    job['errors'] += 1
                    job['done']   += 1
                    job['results'].append({
                        'start_time': start_ts, 'end_time': end_ts,
                        'status': 'error',
                        'error': str(clip_err)[:300],
                    })

        with _batch_jobs_lock:
            job['state'] = 'cancelled' if job['cancel'].is_set() else 'done'

    except Exception as fatal:
        logger.exception('Batch job %s: fatal error', job_id[:8])
        with _batch_jobs_lock:
            job['state']     = 'error'
            job['error_msg'] = str(fatal)[:500]


@route('/stealth/batch', method=['OPTIONS', 'POST'])
@enable_cors
def stealth_batch_start():
    """
    Start a background job that downloads and stealth-masks every clip on the
    camera SD card for a given date, then registers each result as a playback
    override.  Future downloads of those clips will automatically serve the
    masked version.
    """
    if shutil.which('ffmpeg') is None:
        return _error_response('ffmpeg is required for batch stealth masking.', 503)

    body = request.json or {}
    host            = body.get('host')
    skip_no_segs    = bool(body.get('skip_no_segments', True))
    date_param      = body.get('date')
    raw_start       = body.get('start_time')
    raw_end         = body.get('end_time')

    if not date_param and (raw_start is None or raw_end is None):
        return _error_response("Provide either 'date' (YYYYMMDD) or both 'start_time'/'end_time'.", 400)

    try:
        tz_offset = _parse_tz_offset(body.get('tz_offset', 7.0))
        options   = _parse_stealth_options(body)
    except ValueError as err:
        return _error_response(str(err), 400)

    try:
        if date_param:
            if len(str(date_param)) != 8 or not str(date_param).isdigit():
                return _error_response("'date' must be in YYYYMMDD format.", 400)
            clips = tapo_camera.get_recordings(date=str(date_param), host=host)
        else:
            clips = tapo_camera.get_recordings_utc(
                start_time=int(raw_start), end_time=int(raw_end), host=host
            )
    except Exception as err:
        return _map_operation_exception(err)

    if not clips:
        return {'status': 'OK', 'data': {
            'job_id': None, 'total': 0,
            'message': 'No clips found for the specified period.',
        }}

    job_id = uuid.uuid4().hex
    job: dict = {
        'id':         job_id,
        'state':      'running',
        'created_at': time.time(),
        'total':      len(clips),
        'done':       0,
        'skipped':    0,
        'errors':     0,
        'results':    [],
        'error_msg':  None,
        'cancel':     threading.Event(),
    }
    with _batch_jobs_lock:
        _batch_jobs[job_id] = job
    _gc_batch_jobs()

    threading.Thread(
        target=_run_batch_job,
        args=(job_id, clips, host, tz_offset, options, skip_no_segs),
        daemon=True,
        name=f'stealth-batch-{job_id[:8]}',
    ).start()

    return {'status': 'OK', 'data': {
        'job_id': job_id,
        'total':  len(clips),
        'state':  'running',
    }}


@route('/stealth/batch/<job_id>', method=['OPTIONS', 'GET'])
@enable_cors
def stealth_batch_status(job_id: str):
    """Poll the status of a batch stealth-masking job."""
    safe_id = str(job_id)[:64]
    with _batch_jobs_lock:
        job = _batch_jobs.get(safe_id)
    if job is None:
        return _error_response('Batch job not found.', 404)

    return {'status': 'OK', 'data': {
        'id':           job['id'],
        'state':        job['state'],
        'total':        job['total'],
        'done':         job['done'],
        'skipped':      job['skipped'],
        'errors':       job['errors'],
        'progress_pct': round(job['done'] / job['total'] * 100, 1) if job['total'] else 100,
        'results':      job['results'][-100:],
        'error_msg':    job['error_msg'],
    }}


@route('/stealth/batch/<job_id>/cancel', method=['OPTIONS', 'POST'])
@enable_cors
def stealth_batch_cancel(job_id: str):
    """Signal a running batch job to stop after the current clip finishes."""
    safe_id = str(job_id)[:64]
    with _batch_jobs_lock:
        job = _batch_jobs.get(safe_id)
    if job is None:
        return _error_response('Batch job not found.', 404)
    if job['state'] != 'running':
        return _error_response(f"Job is already '{job['state']}'.", 400)
    job['cancel'].set()
    return {'status': 'OK', 'data': {'message': 'Cancellation requested.'}}


# ────────────────────────────────────── Probe & delete originals on SD card ──

@route('/stealth/delete-originals', method=['OPTIONS', 'POST'])
@enable_cors
def stealth_delete_originals():
    """
    Probe or execute undocumented SD-card video-delete APIs.

    Body fields:
      date      str   YYYYMMDD – which day's clips to target (required)
      host      str   camera host (optional)
      dry_run   bool  default true – probes with year-2000 timestamps, safe
      clips     list  optional [{start_time, end_time}] used only when dry_run=false
    """
    body       = request.json or {}
    host       = body.get('host')
    dry_run    = bool(body.get('dry_run', True))
    date_param = body.get('date')

    if not date_param:
        return _error_response("Field 'date' (YYYYMMDD) is required.", 400)
    if len(str(date_param)) != 8 or not str(date_param).isdigit():
        return _error_response("Field 'date' must be in YYYYMMDD format.", 400)

    date_str = str(date_param)

    # ── Dry-run: probe once with impossible timestamps, no data is touched ──
    if dry_run:
        try:
            probes = tapo_camera.probe_delete_recording(
                start_time=946684800, end_time=946684801,
                date='20000101', host=host, dry_run=True,
            )
        except Exception as err:
            return _map_operation_exception(err)

        possible = [p['method'] for p in probes if p['outcome'] in ('possible', 'wrong_params')]
        return {'status': 'OK', 'data': {
            'dry_run': True,
            'date': date_str,
            'probes': probes,
            'possible_methods': possible,
            'summary': (
                f"{len(possible)} method(s) may be supported: {', '.join(possible)}"
                if possible
                else 'No delete methods detected in this firmware.'
            ),
        }}

    # ── Real delete: fetch clip list then probe-delete each clip ──
    raw_clips = body.get('clips')
    if raw_clips is not None:
        try:
            clips = [
                {'startTime': int(c['start_time']), 'endTime': int(c['end_time'])}
                for c in raw_clips
            ]
        except (KeyError, TypeError, ValueError) as err:
            return _error_response(f'Invalid clips payload: {err}', 400)
    else:
        try:
            clips = tapo_camera.get_recordings(date=date_str, host=host)
        except Exception as err:
            return _map_operation_exception(err)

    if not clips:
        return {'status': 'OK', 'data': {
            'dry_run': False, 'date': date_str, 'total': 0,
            'deleted_count': 0, 'results': [],
            'message': 'No clips found for the specified date.',
        }}

    _MAX_DELETE_CLIPS = 50
    if len(clips) > _MAX_DELETE_CLIPS:
        return _error_response(
            f'Too many clips ({len(clips)}). Maximum per request is {_MAX_DELETE_CLIPS}. '
            'Provide an explicit clips list to narrow the range.', 400)

    results = []
    deleted_count = 0
    for clip in clips:
        start_ts = int(clip.get('startTime') or clip.get('start_time', 0))
        end_ts   = int(clip.get('endTime')   or clip.get('end_time',   0))
        try:
            probes = tapo_camera.probe_delete_recording(
                start_time=start_ts, end_time=end_ts,
                date=date_str, host=host, dry_run=False,
            )
            hit = next((p for p in probes if p['outcome'] == 'deleted'), None)
            if hit:
                deleted_count += 1
            results.append({
                'start_time': start_ts,
                'end_time':   end_ts,
                'deleted':    hit is not None,
                'method':     hit['method'] if hit else None,
                'probes':     probes,
            })
        except Exception as clip_err:
            logger.exception('delete-originals: error on clip %s-%s', start_ts, end_ts)
            results.append({
                'start_time': start_ts,
                'end_time':   end_ts,
                'deleted':    False,
                'method':     None,
                'error':      str(clip_err)[:300],
            })

    return {'status': 'OK', 'data': {
        'dry_run':       False,
        'date':          date_str,
        'total':         len(clips),
        'deleted_count': deleted_count,
        'results':       results,
    }}


# ──────────────────────────────────────────── CV frame extras ────────────────

@route('/cv/frame/<frame_id>/label', method=['OPTIONS', 'POST'])
@enable_cors
def cv_rename_frame(frame_id: str):
    """Update the human-readable label of a stored frame."""
    body = request.json or {}
    label = str(body.get('label', ''))[:120]
    try:
        stealth_manager.rename_frame(frame_id, label)
    except FileNotFoundError:
        return _error_response('Frame not found.', 404)
    except Exception as error:
        return _map_operation_exception(error)
    return {'status': 'OK'}


@route('/cv/frame/upload', method=['OPTIONS', 'POST'])
@enable_cors
def cv_upload_frame():
    """Upload a JPEG file as a baseline frame."""
    label = str(request.forms.get('label', ''))[:80]
    upload = request.files.get('file')
    if upload is None:
        return _error_response('Multipart field "file" is required.', 400)
    jpeg_bytes = upload.file.read()
    try:
        frame_info = stealth_manager.upload_frame(jpeg_bytes, label)
    except ValueError as error:
        return _error_response(str(error), 400)
    except Exception as error:
        return _map_operation_exception(error)
    return {'status': 'OK', 'data': frame_info}


# ──────────────────────────────────────── Playback file manager ──────────────

@route('/playback/files', method=['OPTIONS', 'GET'])
@enable_cors
def playback_list_files():
    """List all local mp4/mov files in the playback output directory."""
    try:
        playback_directory = tapo_camera.get_playback_output_directory().resolve()
    except Exception as error:
        return _map_operation_exception(error)

    files = []
    for ext in ('*.mp4', '*.mov', '*.mkv', '*.avi'):
        for p in sorted(playback_directory.glob(ext)):
            stat = p.stat()
            files.append({
                'name': p.name,
                'size': stat.st_size,
                'mtime': int(stat.st_mtime),
                'file_url': f'/playback/file/{p.name}',
            })
    files.sort(key=lambda x: x['mtime'], reverse=True)
    return {'status': 'OK', 'data': files}


@route('/playback/files/<file_name>', method=['OPTIONS', 'DELETE'])
@enable_cors
def playback_delete_file(file_name: str):
    """Delete a local file from the playback output directory."""
    try:
        playback_directory = tapo_camera.get_playback_output_directory().resolve()
    except Exception as error:
        return _map_operation_exception(error)

    safe_name = Path(file_name).name
    target = playback_directory / safe_name
    if not target.exists():
        return _error_response(f'File not found: {safe_name}', 404)
    if not target.is_relative_to(playback_directory):
        return _error_response('Path traversal denied.', 400)
    try:
        target.unlink()
    except Exception as error:
        return _map_operation_exception(error)
    return {'status': 'OK', 'data': {'deleted': safe_name}}


@route('/playback/files/<file_name>', method=['OPTIONS', 'DELETE'])
@enable_cors
def playback_delete_file(file_name: str):
    """Delete a local file from the playback output directory."""
    try:
        playback_directory = tapo_camera.get_playback_output_directory().resolve()
    except Exception as error:
        return _map_operation_exception(error)

    safe_name = Path(file_name).name
    target = playback_directory / safe_name
    if not target.exists():
        return _error_response(f'File not found: {safe_name}', 404)
    if not target.is_relative_to(playback_directory):
        return _error_response('Path traversal denied.', 400)
    try:
        target.unlink()
    except Exception as error:
        return _map_operation_exception(error)
    return {'status': 'OK', 'data': {'deleted': safe_name}}


# ─────────────────────────────────────────── Camera recording control ────────

_DAYS_OF_WEEK = ('sunday', 'monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday')
_SLOT_RE = __import__('re').compile(
    r'^(?:0\d|1\d|2[0-3])\d{2}-(?:0\d|1\d|2[0-3])\d{2}:[12]$|^2400-2400:[12]$'
)
# Allow "0000-2400:1" as a special full-day pattern
_FULL_DAY_RE = __import__('re').compile(r'^\d{4}-\d{4}:[12]$')


def _validate_slot(s: str) -> bool:
    return bool(_FULL_DAY_RE.match(str(s)))


@route('/camera/recording-plan')
@enable_cors
def recording_plan_get():
    """Return the current recording schedule."""
    host = request.query.get('host')
    try:
        data = tapo_camera.get_record_plan(host=host)
    except Exception as error:
        return _map_operation_exception(error)
    return {'status': 'OK', 'data': data}


@route('/camera/recording-plan', method=['OPTIONS', 'POST'])
@enable_cors
def recording_plan_set():
    """
    Set recording schedule.

    Body:
      enabled  bool              – turn recording on/off globally
      schedule dict (optional)  – per-day slot arrays, e.g.
                                   {"monday":["0000-2400:1"],"wednesday":[]}
    Omitting a day keeps it unchanged.
    Empty list [] = no recording that day (gap/silence).
    """
    body = request.json or {}
    if 'enabled' not in body:
        return _error_response('Request body must include field: enabled', 400)

    try:
        enabled = _parse_bool_field(body['enabled'], field_name='enabled')
        schedule_raw = body.get('schedule', {})
        if not isinstance(schedule_raw, dict):
            return _error_response('Field schedule must be a JSON object.', 400)

        # Validate slot strings
        for day, slots in schedule_raw.items():
            if day not in _DAYS_OF_WEEK:
                return _error_response(f"Unknown day: '{day}'. Use: {', '.join(_DAYS_OF_WEEK)}", 400)
            if not isinstance(slots, list):
                return _error_response(f"Day '{day}' must be a list of slot strings.", 400)
            for slot in slots:
                if not _validate_slot(str(slot)):
                    return _error_response(
                        f"Invalid slot '{slot}' for day '{day}'. "
                        f"Format: HHMM-HHMM:1 (continuous) or HHMM-HHMM:2 (motion-only).",
                        400,
                    )

        host = body.get('host')
        tapo_camera.set_record_plan(enabled=enabled, schedule=schedule_raw, host=host)
        updated = tapo_camera.get_record_plan(host=host)
    except Exception as error:
        return _map_operation_exception(error)

    return {'status': 'OK', 'data': updated}


@route('/camera/recording-plan/reset', method=['OPTIONS', 'POST'])
@enable_cors
def recording_plan_reset():
    """Restore 24/7 continuous recording on all 7 days."""
    body = request.json or {}
    host = body.get('host')
    full_day = ['0000-2400:1']
    schedule = {day: full_day for day in _DAYS_OF_WEEK}
    try:
        tapo_camera.set_record_plan(enabled=True, schedule=schedule, host=host)
        updated = tapo_camera.get_record_plan(host=host)
    except Exception as error:
        return _map_operation_exception(error)
    return {'status': 'OK', 'data': updated}


@route('/camera/recording-plan/gap', method=['OPTIONS', 'POST'])
@enable_cors
def recording_plan_gap():
    """
    Create a time-window gap in an otherwise 24/7 recording plan.

    Body:
      gap_start  str   "HHMM"  – start of silent window (e.g. "1400")
      gap_end    str   "HHMM"  – end of silent window (e.g. "1600")
      days       list  – day names, or ["all"] to apply every day
      host       str (optional)
    """
    body = request.json or {}
    gap_start = str(body.get('gap_start', '')).strip()
    gap_end   = str(body.get('gap_end',   '')).strip()
    days_raw  = body.get('days', ['all'])
    host      = body.get('host')

    if len(gap_start) != 4 or not gap_start.isdigit():
        return _error_response("Field gap_start must be a 4-digit string, e.g. '1400'.", 400)
    if len(gap_end) != 4 or not gap_end.isdigit():
        return _error_response("Field gap_end must be a 4-digit string, e.g. '1600'.", 400)
    if int(gap_end) <= int(gap_start):
        return _error_response('gap_end must be later than gap_start.', 400)
    if not isinstance(days_raw, list) or len(days_raw) == 0:
        return _error_response("Field days must be a non-empty list or [\"all\"].", 400)

    if 'all' in days_raw:
        target_days = list(_DAYS_OF_WEEK)
    else:
        for d in days_raw:
            if d not in _DAYS_OF_WEEK:
                return _error_response(f"Unknown day: '{d}'.", 400)
        target_days = days_raw

    # Build slot lists: split 0000-2400 around the gap
    slots_before = [f'0000-{gap_start}:1'] if gap_start != '0000' else []
    slots_after  = [f'{gap_end}-2400:1']   if gap_end   != '2400' else []
    day_slots = slots_before + slots_after  # empty gap_start+0000 & gap_end+2400 = full gap

    schedule = {day: day_slots for day in target_days}
    try:
        tapo_camera.set_record_plan(enabled=True, schedule=schedule, host=host)
        updated = tapo_camera.get_record_plan(host=host)
    except Exception as error:
        return _map_operation_exception(error)

    return {
        'status': 'OK',
        'data': {
            'gap_start': gap_start,
            'gap_end':   gap_end,
            'days':      target_days,
            'slots':     day_slots,
            'plan':      updated,
        }
    }


# ─────────────────────────────────────────── Loop recording control ──────────

@route('/camera/loop-recording')
@enable_cors
def loop_recording_get():
    """Return current loop/circular recording status."""
    host = request.query.get('host')
    try:
        data = tapo_camera.get_loop_recording(host=host)
    except Exception as error:
        return _map_operation_exception(error)
    return {'status': 'OK', 'data': data}


@route('/camera/loop-recording', method=['OPTIONS', 'POST'])
@enable_cors
def loop_recording_set():
    """
    Enable or disable circular recording.

    enabled=true  → oldest footage is overwritten when SD is full (default)
    enabled=false → recording STOPS when SD is full; existing footage preserved
    """
    body = request.json or {}
    if 'enabled' not in body:
        return _error_response('Request body must include field: enabled', 400)
    host = body.get('host')
    try:
        enabled = _parse_bool_field(body['enabled'], field_name='enabled')
        tapo_camera.set_loop_recording(enabled=enabled, host=host)
        updated = tapo_camera.get_loop_recording(host=host)
    except Exception as error:
        return _map_operation_exception(error)
    return {'status': 'OK', 'data': {'enabled': enabled, 'loop_config': updated}}


# ─────────────────────────────────────────── Timezone / clock control ────────

# Known timezone presets usable for timestamp manipulation
_TZ_PRESETS = {
    'utc-12': ('UTC-12:00', 'Etc/GMT+12'),
    'utc-11': ('UTC-11:00', 'Etc/GMT+11'),
    'utc-10': ('UTC-10:00', 'Pacific/Honolulu'),
    'utc-8':  ('UTC-08:00', 'America/Los_Angeles'),
    'utc-5':  ('UTC-05:00', 'America/New_York'),
    'utc+0':  ('UTC+00:00', 'UTC'),
    'utc+1':  ('UTC+01:00', 'Europe/London'),
    'utc+7':  ('UTC+07:00', 'Asia/Bangkok'),
    'utc+8':  ('UTC+08:00', 'Asia/Shanghai'),
    'utc+9':  ('UTC+09:00', 'Asia/Tokyo'),
    'utc+12': ('UTC+12:00', 'Pacific/Auckland'),
    'utc+14': ('UTC+14:00', 'Pacific/Kiritimati'),
}


@route('/camera/timezone')
@enable_cors
def timezone_get():
    """Return current timezone + local clock reading."""
    host = request.query.get('host')
    try:
        data = tapo_camera.get_timezone(host=host)
    except Exception as error:
        return _map_operation_exception(error)
    return {'status': 'OK', 'data': data, 'presets': list(_TZ_PRESETS.keys())}


@route('/camera/timezone', method=['OPTIONS', 'POST'])
@enable_cors
def timezone_set():
    """
    Set camera timezone and NTP mode.

    Body:
      timezone     str  – e.g. "UTC+07:00"
      zone_id      str  – e.g. "Asia/Bangkok"
      timing_mode  str  – "ntp" (default) or "manual" (disables NTP)
      preset       str  – shorthand: "utc-12", "utc+7", "utc+14", etc.
      host         str (optional)

    EXPLOIT USE CASE:
      POST {"preset": "utc-12", "timing_mode": "manual"}
      → Shifts camera's local time 19 hours behind UTC+7
      → New recordings will be indexed under yesterday's date
      → Restore with POST {"preset": "utc+7", "timing_mode": "ntp"}
    """
    body = request.json or {}
    host = body.get('host')
    timing_mode = str(body.get('timing_mode', 'ntp')).strip().lower()

    preset_key = str(body.get('preset', '')).strip().lower()
    if preset_key:
        if preset_key not in _TZ_PRESETS:
            return _error_response(
                f"Unknown preset '{preset_key}'. Available: {', '.join(_TZ_PRESETS.keys())}", 400
            )
        timezone, zone_id = _TZ_PRESETS[preset_key]
    else:
        timezone = str(body.get('timezone', '')).strip()
        zone_id  = str(body.get('zone_id',  '')).strip()
        if not timezone or not zone_id:
            return _error_response(
                "Provide either 'preset' or both 'timezone' and 'zone_id'.", 400
            )

    try:
        tapo_camera.set_timezone(
            timezone=timezone,
            zone_id=zone_id,
            timing_mode=timing_mode,
            host=host,
        )
        updated = tapo_camera.get_timezone(host=host)
    except ValueError as error:
        return _error_response(str(error), 400)
    except Exception as error:
        return _map_operation_exception(error)

    return {
        'status': 'OK',
        'data': {
            'timezone': timezone,
            'zone_id': zone_id,
            'timing_mode': timing_mode,
            'current': updated,
        }
    }


def _run_server():
    host = os.getenv('API_HOST', '0.0.0.0')
    port = _parse_env_int('API_PORT', 5020, min_value=1, max_value=65535)
    threads = _parse_env_int('API_THREADS', 8, min_value=1, max_value=512)
    debug = _parse_env_bool('API_DEBUG', default=False)
    server_name = os.getenv('API_SERVER', 'waitress').strip().lower()
    app = default_app()

    if server_name == 'waitress':
        try:
            from waitress import serve
        except ImportError:
            logger.warning("waitress is not installed, falling back to bottle's wsgiref server.")
            run(app=app, host=host, port=port, debug=debug, reloader=False, server='wsgiref')
            return

        logger.info("Starting waitress on %s:%s (threads=%s)", host, port, threads)
        serve(app, host=host, port=port, threads=threads)
        return

    logger.info("Starting bottle server='%s' on %s:%s", server_name, host, port)
    run(app=app, host=host, port=port, debug=debug, reloader=False, server=server_name)


if __name__ == '__main__':
    try:
        _run_server()
    finally:
        logger.info("Exiting...")
