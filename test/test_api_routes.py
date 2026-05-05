"""Integration tests for tapo_camera_api.py HTTP routes.

Uses Python's built-in WSGI machinery to exercise routes end-to-end without
starting a live server. Module-level singletons (tapo_camera, stealth_manager)
are replaced with MagicMock instances for each test class.
"""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Must be set before tapo_camera_api is imported – it reads sys.argv at module
# level to resolve the config file path.
sys.argv = ['tapo_camera_api.py', str(Path(__file__).parent / 'no_hosts_config.json')]

import bottle          # noqa: E402
import tapo_camera_api  # noqa: E402


# ───────────────────────────────── WSGI test helper ───────────────────────────

def _wsgi(method: str, path: str, *,
          query: str = '',
          body: bytes | None = None,
          content_type: str = 'application/json'):
    """Call the Bottle WSGI app directly; return (status_int, json_payload)."""
    environ = {
        'REQUEST_METHOD': method.upper(),
        'PATH_INFO': path,
        'QUERY_STRING': query,
        'SERVER_NAME': 'localhost',
        'SERVER_PORT': '80',
        'HTTP_HOST': 'localhost',
        'wsgi.input': io.BytesIO(body or b''),
        'wsgi.errors': io.StringIO(),
        'wsgi.url_scheme': 'http',
        'wsgi.multithread': False,
        'wsgi.multiprocess': False,
        'wsgi.run_once': False,
    }
    if body:
        environ['CONTENT_TYPE'] = content_type
        environ['CONTENT_LENGTH'] = str(len(body))

    status_holder: list[str] = []

    def start_response(status, headers, exc_info=None):
        status_holder.append(status)

    chunks = list(bottle.default_app()(environ, start_response))
    raw = b''.join(chunks)
    status_int = int(status_holder[0].split(' ', 1)[0]) if status_holder else 0
    try:
        payload = json.loads(raw.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = None
    return status_int, payload


def _get(path, **kw):
    return _wsgi('GET', path, **kw)


def _post(path, body: dict, **kw):
    return _wsgi('POST', path,
                 body=json.dumps(body).encode(),
                 content_type='application/json', **kw)


def _delete(path, **kw):
    return _wsgi('DELETE', path, **kw)


# ───────────────────────────────── Shared fixtures ────────────────────────────

def _camera_mock():
    m = MagicMock()
    m.host_count = 1
    m.get_privacy_statuses.return_value = [{'host': '192.168.1.100', 'privacy': False}]
    m.set_privacy_modes.return_value    = [{'host': '192.168.1.100', 'privacy': True}]
    m.get_rtsp_url.return_value         = 'rtsp://user:pass@192.168.1.100:554/stream1'
    m.get_recordings.return_value       = []
    m.get_recordings_utc.return_value   = []
    m.get_events.return_value           = []
    return m


def _stealth_mock():
    from tapo_camera.stealth import StealthConfig
    m = MagicMock()
    m.list_frames.return_value  = []
    m.load_config.return_value  = StealthConfig()
    m.save_config.return_value  = None
    m.delete_frame.return_value = None
    m.rename_frame.return_value = None
    return m


# ───────────────────────────────── Base class ────────────────────────────────

class _Base(unittest.TestCase):
    """Patches module globals before every test and restores them after."""

    def setUp(self):
        self.cam     = _camera_mock()
        self.stealth = _stealth_mock()
        self._p_cam    = patch.object(tapo_camera_api, 'tapo_camera',     self.cam)
        self._p_stealth = patch.object(tapo_camera_api, 'stealth_manager', self.stealth)
        self._p_cam.start()
        self._p_stealth.start()

    def tearDown(self):
        self._p_cam.stop()
        self._p_stealth.stop()


# ══════════════════════════════════════════════════════════════════════════════
# /live/url
# ══════════════════════════════════════════════════════════════════════════════

class TestLiveUrl(_Base):

    def test_valid_stream_returns_rtsp_url(self):
        code, data = _get('/live/url', query='stream=main')
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.assertIn('rtsp_url', data['data'])

    def test_default_stream_is_main(self):
        _get('/live/url')
        self.cam.get_rtsp_url.assert_called_once()
        _, kwargs = self.cam.get_rtsp_url.call_args
        self.assertEqual(kwargs.get('stream', 'main'), 'main')

    def test_invalid_stream_returns_400(self):
        self.cam.get_rtsp_url.side_effect = ValueError('Invalid stream: bad')
        code, data = _get('/live/url', query='stream=bad')
        self.assertEqual(code, 400)
        self.assertEqual(data['status'], 'ERROR')
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_camera_error_returns_error_status(self):
        self.cam.get_rtsp_url.side_effect = RuntimeError('connection failed')
        code, data = _get('/live/url', query='stream=main')
        self.assertGreaterEqual(code, 400)
        self.assertEqual(data['status'], 'ERROR')


# ══════════════════════════════════════════════════════════════════════════════
# /privacy
# ══════════════════════════════════════════════════════════════════════════════

class TestHealth(_Base):

    def test_health_returns_ok_with_expected_fields(self):
        code, data = _get('/health')
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.assertIn('service', data['data'])
        self.assertIn('healthy', data['data'])
        self.assertIn('camera_hosts', data['data'])
        self.assertIn('ffmpeg_available', data['data'])


class TestPrivacyRoutes(_Base):

    def test_get_privacy_returns_ok(self):
        code, data = _get('/privacy')
        self.assertEqual(code, 200)
        self.cam.get_privacy_statuses.assert_called_once()

    def test_post_privacy_true(self):
        code, data = _post('/privacy', {'privacy': True})
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.cam.set_privacy_modes.assert_called_once_with(True)

    def test_post_privacy_false(self):
        code, data = _post('/privacy', {'privacy': False})
        self.assertEqual(code, 200)
        self.cam.set_privacy_modes.assert_called_once_with(False)

    def test_post_privacy_missing_field_returns_400(self):
        code, data = _post('/privacy', {})
        self.assertEqual(code, 400)
        self.assertEqual(data['status'], 'ERROR')

    def test_post_privacy_wrong_type_returns_400(self):
        code, data = _post('/privacy', {'privacy': 'yes'})
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_post_privacy_null_body_returns_400(self):
        code, data = _wsgi('POST', '/privacy',
                           body=b'not-json', content_type='application/json')
        self.assertEqual(code, 400)


class TestCameraMove(_Base):

    def test_move_valid_angle_calls_camera(self):
        code, data = _post('/camera/move', {'angle': 90})
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.cam.move_motor_step.assert_called_once_with(angle=90, host=None)

    def test_move_negative_angle_returns_400(self):
        code, data = _post('/camera/move', {'angle': -1})
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_move_360_returns_400(self):
        code, data = _post('/camera/move', {'angle': 360})
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_move_non_integer_returns_400(self):
        code, data = _post('/camera/move', {'angle': 'left'})
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')


# ══════════════════════════════════════════════════════════════════════════════
# /playback/clips
# ══════════════════════════════════════════════════════════════════════════════

class TestPlaybackClips(_Base):

    def test_clips_by_date(self):
        self.cam.get_recordings.return_value = [{'start': 1000, 'end': 2000}]
        code, data = _get('/playback/clips', query='date=20260101')
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.cam.get_recordings.assert_called_once()

    def test_clips_by_time_range(self):
        code, data = _get('/playback/clips', query='start_time=0&end_time=100')
        self.assertEqual(code, 200)
        self.cam.get_recordings_utc.assert_called_once()

    def test_no_params_returns_400(self):
        code, data = _get('/playback/clips')
        self.assertEqual(code, 400)
        self.assertEqual(data['status'], 'ERROR')

    def test_only_start_time_returns_400(self):
        code, data = _get('/playback/clips', query='start_time=0')
        self.assertEqual(code, 400)

    def test_invalid_date_format_returns_400(self):
        code, data = _get('/playback/clips', query='date=2026-01-01')
        self.assertEqual(code, 400)

    def test_invalid_start_index_returns_400(self):
        code, data = _get('/playback/clips', query='date=20260101&start_index=abc')
        self.assertEqual(code, 400)
        self.assertIn('must be an integer', data.get('message', ''))

    def test_negative_start_index_returns_400(self):
        code, data = _get('/playback/clips', query='date=20260101&start_index=-1')
        self.assertEqual(code, 400)

    def test_end_index_less_than_start_returns_400(self):
        code, data = _get('/playback/clips',
                          query='date=20260101&start_index=10&end_index=5')
        self.assertEqual(code, 400)


class TestPlaybackOverrides(_Base):

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.cam.get_playback_output_directory.return_value = Path(self._tmp.name)

    def tearDown(self):
        super().tearDown()
        self._tmp.cleanup()

    def test_override_upsert_requires_existing_file(self):
        code, data = _post('/playback/overrides', {
            'start_time': 1000,
            'end_time': 2000,
            'file_name': 'missing.mp4',
        })
        self.assertEqual(code, 404)

    def test_override_upsert_and_get(self):
        (Path(self._tmp.name) / 'masked.mp4').write_bytes(b'x')
        code, data = _post('/playback/overrides', {
            'host': 'CamA',
            'start_time': 1000,
            'end_time': 2000,
            'file_name': 'masked.mp4',
        })
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')

        code, data = _get('/playback/overrides', query='host=CamA')
        self.assertEqual(code, 200)
        self.assertEqual(len(data['data']), 1)
        self.assertEqual(data['data'][0]['file_name'], 'masked.mp4')

    def test_download_uses_override_without_camera_download(self):
        override_file = Path(self._tmp.name) / 'masked.mp4'
        override_file.write_bytes(b'x')
        code, _ = _post('/playback/overrides', {
            'host': 'CamA',
            'start_time': 1000,
            'end_time': 2000,
            'file_name': 'masked.mp4',
        })
        self.assertEqual(code, 200)

        code, data = _post('/playback/download', {
            'host': 'CamA',
            'start_time': 1000,
            'end_time': 2000,
            'file_name': 'camera_file.mp4',
        })
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.assertEqual(data['data']['source'], 'override')
        self.assertEqual(data['data']['file_name'], 'masked.mp4')
        self.cam.download_recording.assert_not_called()

    def test_download_without_override_calls_camera(self):
        self.cam.download_recording.return_value = {
            'file_name': 'camera_file.mp4',
            'file_path': str(Path(self._tmp.name) / 'camera_file.mp4'),
            'status': {'currentAction': 'done'},
        }
        code, data = _post('/playback/download', {
            'host': 'CamA',
            'start_time': 1000,
            'end_time': 2000,
            'file_name': 'camera_file.mp4',
        })
        self.assertEqual(code, 200)
        self.assertEqual(data['data']['source'], 'camera')
        self.cam.download_recording.assert_called_once()

    def test_override_delete(self):
        (Path(self._tmp.name) / 'masked.mp4').write_bytes(b'x')
        _post('/playback/overrides', {
            'start_time': 1000,
            'end_time': 2000,
            'file_name': 'masked.mp4',
        })
        code, data = _wsgi(
            'DELETE',
            '/playback/overrides',
            body=json.dumps({'start_time': 1000, 'end_time': 2000}).encode(),
            content_type='application/json'
        )
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')

    def test_override_resolve_existing(self):
        (Path(self._tmp.name) / 'masked.mp4').write_bytes(b'x')
        _post('/playback/overrides', {
            'host': 'CamA',
            'start_time': 1000,
            'end_time': 2000,
            'file_name': 'masked.mp4',
        })
        code, data = _get(
            '/playback/overrides/resolve',
            query='host=CamA&start_time=1000&end_time=2000'
        )
        self.assertEqual(code, 200)
        self.assertTrue(data['data']['exists'])
        self.assertEqual(data['data']['entry']['file_name'], 'masked.mp4')

    def test_override_resolve_missing(self):
        code, data = _get(
            '/playback/overrides/resolve',
            query='host=CamA&start_time=1000&end_time=2000'
        )
        self.assertEqual(code, 200)
        self.assertFalse(data['data']['exists'])


# ══════════════════════════════════════════════════════════════════════════════
# /playback/trim
# ══════════════════════════════════════════════════════════════════════════════

class TestPlaybackTrim(_Base):

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.cam.get_playback_output_directory.return_value = Path(self._tmp.name)
        # Pretend ffmpeg is available so the 503 guard doesn't fire
        self._p_ffmpeg = patch('tapo_camera_api.shutil.which', return_value='/usr/bin/ffmpeg')
        self._p_ffmpeg.start()

    def tearDown(self):
        self._p_ffmpeg.stop()
        super().tearDown()
        self._tmp.cleanup()

    def test_missing_fields_returns_400(self):
        code, data = _post('/playback/trim', {})
        self.assertEqual(code, 400)

    def test_end_before_start_returns_400(self):
        code, data = _post('/playback/trim', {
            'file_name': 'x.mp4', 'start_offset': 60, 'end_offset': 10,
        })
        self.assertEqual(code, 400)

    def test_end_equal_start_returns_400(self):
        code, data = _post('/playback/trim', {
            'file_name': 'x.mp4', 'start_offset': 10, 'end_offset': 10,
        })
        self.assertEqual(code, 400)

    def test_file_not_found_returns_404(self):
        code, data = _post('/playback/trim', {
            'file_name': 'missing.mp4', 'start_offset': 0, 'end_offset': 10,
        })
        self.assertEqual(code, 404)

    def test_no_ffmpeg_returns_503(self):
        self._p_ffmpeg.stop()
        with patch('tapo_camera_api.shutil.which', return_value=None):
            code, data = _post('/playback/trim', {
                'file_name': 'x.mp4', 'start_offset': 0, 'end_offset': 5,
            })
        self.assertEqual(code, 503)
        self._p_ffmpeg = patch('tapo_camera_api.shutil.which', return_value='/usr/bin/ffmpeg')
        self._p_ffmpeg.start()


# ══════════════════════════════════════════════════════════════════════════════
# /playback/files  and  DELETE /playback/files/<name>
# ══════════════════════════════════════════════════════════════════════════════

class TestPlaybackFiles(_Base):

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.cam.get_playback_output_directory.return_value = Path(self._tmp.name)

    def tearDown(self):
        super().tearDown()
        self._tmp.cleanup()

    def test_empty_dir_returns_empty_list(self):
        code, data = _get('/playback/files')
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.assertEqual(data['data'], [])

    def test_mp4_file_appears_in_list(self):
        (Path(self._tmp.name) / 'clip.mp4').write_bytes(b'\x00' * 100)
        code, data = _get('/playback/files')
        self.assertEqual(code, 200)
        names = [f['name'] for f in data['data']]
        self.assertIn('clip.mp4', names)

    def test_file_entry_has_expected_keys(self):
        (Path(self._tmp.name) / 'a.mp4').write_bytes(b'\x00')
        _, data = _get('/playback/files')
        entry = data['data'][0]
        for key in ('name', 'size', 'mtime', 'file_url'):
            self.assertIn(key, entry)

    def test_delete_missing_file_returns_404(self):
        code, data = _delete('/playback/files/nope.mp4')
        self.assertEqual(code, 404)

    def test_delete_existing_file_removes_it(self):
        p = Path(self._tmp.name) / 'del.mp4'
        p.write_bytes(b'\x00')
        code, data = _delete('/playback/files/del.mp4')
        self.assertEqual(code, 200)
        self.assertFalse(p.exists())

    def test_delete_returns_deleted_name(self):
        p = Path(self._tmp.name) / 'gone.mp4'
        p.write_bytes(b'\x00')
        _, data = _delete('/playback/files/gone.mp4')
        self.assertEqual(data['data']['deleted'], 'gone.mp4')


# ══════════════════════════════════════════════════════════════════════════════
# /stealth/config
# ══════════════════════════════════════════════════════════════════════════════

class TestStealthConfig(_Base):

    def test_get_returns_slots(self):
        code, data = _get('/stealth/config')
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.assertIn('slots', data['data'])
        self.stealth.load_config.assert_called_once()

    def test_post_with_empty_slots_is_ok(self):
        code, data = _post('/stealth/config', {'slots': []})
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')

    def test_post_calls_save_config(self):
        _post('/stealth/config', {'slots': []})
        self.stealth.save_config.assert_called_once()

    def test_post_missing_slots_returns_400(self):
        code, data = _post('/stealth/config', {})
        self.assertEqual(code, 400)
        self.assertEqual(data['status'], 'ERROR')

    def test_post_response_contains_slots(self):
        _, data = _post('/stealth/config', {'slots': []})
        self.assertIn('slots', data['data'])


# ══════════════════════════════════════════════════════════════════════════════
# /cv/frames  and  /cv/frame/...
# ══════════════════════════════════════════════════════════════════════════════

class TestCvFrames(_Base):

    def test_list_empty_frames(self):
        code, data = _get('/cv/frames')
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.assertEqual(data['data'], [])

    def test_list_frames_calls_manager(self):
        _get('/cv/frames')
        self.stealth.list_frames.assert_called_once()

    def test_delete_frame_calls_manager(self):
        code, data = _delete('/cv/frame/abc123')
        self.assertEqual(code, 200)
        self.stealth.delete_frame.assert_called_once_with('abc123')

    def test_get_frame_file_not_found_returns_404(self):
        self.stealth.frame_path.return_value = None
        code, data = _get('/cv/frame/missing/file')
        self.assertEqual(code, 404)

    def test_rename_frame_ok(self):
        self.stealth.rename_frame.return_value = None
        code, data = _post('/cv/frame/abc/label', {'label': 'my face'})
        self.assertEqual(code, 200)
        self.stealth.rename_frame.assert_called_once()

    def test_rename_missing_frame_returns_404(self):
        self.stealth.rename_frame.side_effect = FileNotFoundError('not found')
        code, data = _post('/cv/frame/bad_id/label', {'label': 'x'})
        self.assertEqual(code, 404)


# ══════════════════════════════════════════════════════════════════════════════
# /stealth/apply  (validation only – no ffmpeg execution)
# ══════════════════════════════════════════════════════════════════════════════

class TestStealthApply(_Base):

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.cam.get_playback_output_directory.return_value = Path(self._tmp.name)
        (Path(self._tmp.name) / 'x.mp4').write_bytes(b'x')
        self.stealth.apply_mask.return_value = {'segments': [], 'coverage_pct': 0}
        self.stealth.apply_mask_with_segments.return_value = {'segments': []}
        self.stealth.preview_mask.return_value = {
            'clip_start_unix': 1000,
            'clip_end_unix': 1002,
            'clip_duration_s': 2.0,
            'masked_duration_s': 2.0,
            'coverage_pct': 100.0,
            'segments': [],
            'active_slots': [],
        }
        self.stealth.probe_video_info.return_value = {'duration': 2.0}
        self.stealth._probe_duration.return_value = 2.0

    def tearDown(self):
        super().tearDown()
        self._tmp.cleanup()

    def test_missing_fields_returns_400(self):
        code, data = _post('/stealth/apply', {})
        self.assertEqual(code, 400)

    def test_missing_start_time_returns_400(self):
        code, data = _post('/stealth/apply', {'file_name': 'x.mp4'})
        self.assertEqual(code, 400)

    def test_file_not_found_returns_404(self):
        code, data = _post('/stealth/apply', {
            'file_name': 'nope.mp4', 'start_time': 1000,
        })
        self.assertEqual(code, 404)

    def test_invalid_tz_offset_returns_400(self):
        code, data = _post('/stealth/apply', {
            'file_name': 'x.mp4', 'start_time': 1000, 'tz_offset': 'bad',
        })
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_invalid_crf_returns_400(self):
        code, data = _post('/stealth/apply', {
            'file_name': 'x.mp4', 'start_time': 1000, 'crf': 80,
        })
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_invalid_preset_returns_400(self):
        code, data = _post('/stealth/apply', {
            'file_name': 'x.mp4', 'start_time': 1000, 'preset': 'not-a-preset',
        })
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_output_name_with_path_returns_400(self):
        code, data = _post('/stealth/apply', {
            'file_name': 'x.mp4', 'start_time': 1000, 'output_name': '../bad.mp4',
        })
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_single_frame_id_with_path_returns_400(self):
        code, data = _post('/stealth/apply', {
            'file_name': 'x.mp4',
            'start_time': 1000,
            'single_frame_id': '../bad',
        })
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_single_frame_id_not_found_returns_404(self):
        self.stealth.frame_path.return_value = None
        code, data = _post('/stealth/apply', {
            'file_name': 'x.mp4',
            'start_time': 1000,
            'single_frame_id': 'missing',
        })
        self.assertEqual(code, 404)
        self.assertEqual(data.get('code'), 'NOT_FOUND')

    def test_single_frame_id_masks_full_clip(self):
        self.stealth.frame_path.return_value = Path(self._tmp.name) / 'frames' / 'abc.jpg'
        code, data = _post('/stealth/apply', {
            'file_name': 'x.mp4',
            'start_time': 1000,
            'single_frame_id': 'abc',
        })
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.assertEqual(data['data']['single_frame_id'], 'abc')
        self.stealth.apply_mask.assert_not_called()
        self.stealth.apply_mask_with_segments.assert_called_once()
        _, kwargs = self.stealth.apply_mask_with_segments.call_args
        self.assertEqual(kwargs['manual_segments'][0]['start_offset'], 0.0)
        self.assertEqual(kwargs['manual_segments'][0]['end_offset'], 2.0)
        self.assertEqual(kwargs['manual_segments'][0]['frame_id'], 'abc')

    def test_invalid_overwrite_flag_returns_400(self):
        code, data = _post('/stealth/apply', {
            'file_name': 'x.mp4', 'start_time': 1000, 'overwrite_input': 'maybe',
        })
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_overwrite_true_replaces_source_file(self):
        def _fake_apply_mask(**kwargs):
            kwargs['output_path'].write_bytes(b'masked-x')
            return {'segments': [], 'coverage_pct': 50}

        self.stealth.apply_mask.side_effect = _fake_apply_mask

        code, data = _post('/stealth/apply', {
            'file_name': 'x.mp4', 'start_time': 1000, 'overwrite_input': True,
        })
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.assertEqual(data['data']['file_name'], 'x.mp4')
        self.assertTrue(data['data']['overwritten'])
        self.assertEqual((Path(self._tmp.name) / 'x.mp4').read_bytes(), b'masked-x')


# ══════════════════════════════════════════════════════════════════════════════
# /stealth/apply/manual  (validation only)
# ══════════════════════════════════════════════════════════════════════════════

class TestStealthApplyManual(_Base):

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.cam.get_playback_output_directory.return_value = Path(self._tmp.name)
        (Path(self._tmp.name) / 'x.mp4').write_bytes(b'x')
        self.stealth.apply_mask_with_segments.return_value = {'segments': []}

    def tearDown(self):
        super().tearDown()
        self._tmp.cleanup()

    def test_missing_fields_returns_400(self):
        code, data = _post('/stealth/apply/manual', {})
        self.assertEqual(code, 400)

    def test_empty_segments_returns_400(self):
        code, data = _post('/stealth/apply/manual', {
            'file_name': 'x.mp4', 'start_time': 1000, 'segments': [],
        })
        self.assertEqual(code, 400)

    def test_file_not_found_returns_404(self):
        code, data = _post('/stealth/apply/manual', {
            'file_name': 'nope.mp4', 'start_time': 1000,
            'segments': [{'start': 0, 'end': 10}],
        })
        self.assertEqual(code, 404)

    def test_invalid_tz_offset_returns_400(self):
        code, data = _post('/stealth/apply/manual', {
            'file_name': 'x.mp4', 'start_time': 1000,
            'segments': [{'start_offset': 0, 'end_offset': 10, 'frame_id': 'abc'}],
            'tz_offset': 'bad',
        })
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_invalid_crf_returns_400(self):
        code, data = _post('/stealth/apply/manual', {
            'file_name': 'x.mp4', 'start_time': 1000,
            'segments': [{'start_offset': 0, 'end_offset': 10, 'frame_id': 'abc'}],
            'crf': -1,
        })
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_invalid_preset_returns_400(self):
        code, data = _post('/stealth/apply/manual', {
            'file_name': 'x.mp4', 'start_time': 1000,
            'segments': [{'start_offset': 0, 'end_offset': 10, 'frame_id': 'abc'}],
            'preset': 'invalid',
        })
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_invalid_overwrite_flag_returns_400(self):
        code, data = _post('/stealth/apply/manual', {
            'file_name': 'x.mp4', 'start_time': 1000,
            'segments': [{'start_offset': 0, 'end_offset': 10, 'frame_id': 'abc'}],
            'overwrite_input': 'x',
        })
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_overwrite_true_replaces_source_file(self):
        def _fake_apply_manual(**kwargs):
            kwargs['output_path'].write_bytes(b'masked-manual')
            return {'segments': [{'start_offset': 0, 'end_offset': 1}]}

        self.stealth.apply_mask_with_segments.side_effect = _fake_apply_manual

        code, data = _post('/stealth/apply/manual', {
            'file_name': 'x.mp4', 'start_time': 1000,
            'segments': [{'start_offset': 0, 'end_offset': 10, 'frame_id': 'abc'}],
            'overwrite_input': True,
        })
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.assertEqual(data['data']['file_name'], 'x.mp4')
        self.assertTrue(data['data']['overwritten'])
        self.assertEqual((Path(self._tmp.name) / 'x.mp4').read_bytes(), b'masked-manual')


# ══════════════════════════════════════════════════════════════════════════════
# /stealth/preview  (validation only)
# ══════════════════════════════════════════════════════════════════════════════

class TestStealthPreview(_Base):

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.cam.get_playback_output_directory.return_value = Path(self._tmp.name)
        (Path(self._tmp.name) / 'x.mp4').write_bytes(b'x')
        self.stealth.probe_video_info.return_value = {'duration': 2.0}
        self.stealth._probe_duration.return_value = 2.0
        self.stealth.preview_mask.return_value = {'segments': [], 'coverage_pct': 0}

    def tearDown(self):
        super().tearDown()
        self._tmp.cleanup()

    def test_missing_file_name_returns_400(self):
        code, data = _get('/stealth/preview', query='start_time=1000')
        self.assertEqual(code, 400)

    def test_missing_start_time_returns_400(self):
        code, data = _get('/stealth/preview', query='file_name=x.mp4')
        self.assertEqual(code, 400)

    def test_file_not_found_returns_404(self):
        code, data = _get('/stealth/preview',
                          query='file_name=missing.mp4&start_time=1000')
        self.assertEqual(code, 404)

    def test_invalid_tz_offset_returns_400(self):
        code, data = _get('/stealth/preview',
                          query='file_name=x.mp4&start_time=1000&tz_offset=bad')
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_single_frame_id_not_found_returns_404(self):
        self.stealth.frame_path.return_value = None
        code, data = _get('/stealth/preview',
                          query='file_name=x.mp4&start_time=1000&single_frame_id=missing')
        self.assertEqual(code, 404)

    def test_single_frame_id_with_path_returns_400(self):
        code, data = _get('/stealth/preview',
                          query='file_name=x.mp4&start_time=1000&single_frame_id=../bad')
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')


# ══════════════════════════════════════════════════════════════════════════════
# Error-handling utilities (_parse_int_query / _parse_date_query)
# ══════════════════════════════════════════════════════════════════════════════

class TestQueryParamValidation(_Base):

    def test_non_integer_param_returns_400(self):
        code, data = _get('/playback/clips',
                          query='date=20260101&start_index=foo')
        self.assertEqual(code, 400)
        self.assertIn('must be an integer', data.get('message', ''))

    def test_out_of_range_param_returns_400(self):
        code, data = _get('/playback/clips',
                          query='date=20260101&start_index=-5')
        self.assertEqual(code, 400)

    def test_invalid_date_format_returns_400(self):
        code, data = _get('/playback/clips', query='date=Jan-01')
        self.assertEqual(code, 400)


class TestRuntimeConfigHelpers(_Base):

    def test_parse_env_int_uses_default_for_invalid_value(self):
        with patch.dict(os.environ, {'API_PORT': 'abc'}, clear=False):
            value = tapo_camera_api._parse_env_int('API_PORT', 5020, 1, 65535)
        self.assertEqual(value, 5020)

    def test_resolve_config_uses_env_when_no_cli_argument(self):
        with patch.dict(os.environ, {'TAPO_CONFIG': 'from_env.json'}, clear=False), \
                patch.object(sys, 'argv', ['tapo_camera_api.py']):
            resolved = tapo_camera_api._resolve_configuration_file()
        self.assertEqual(resolved, 'from_env.json')

    def test_load_env_file_sets_missing_values_only(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            env_path = Path(tmp_dir) / '.env'
            env_path.write_text('TAPO_USER=from_file\nAPI_PORT=9999\n', encoding='utf-8')
            with patch.dict(os.environ, {'API_PORT': '7777'}, clear=False):
                tapo_camera_api._load_env_file(env_path)
                self.assertEqual(os.environ.get('TAPO_USER'), 'from_file')
                self.assertEqual(os.environ.get('API_PORT'), '7777')
                os.environ.pop('TAPO_USER', None)


# ══════════════════════════════════════════════════════════════════════════════
# /stealth/delete-originals
# ══════════════════════════════════════════════════════════════════════════════

class TestStealthDeleteOriginals(_Base):

    def test_dry_run_returns_probe_results(self):
        self.cam.probe_delete_recording.return_value = [
            {'method': 'deleteVideoOfDay',   'outcome': 'not_exist',    'error_code': -40105, 'dry_run': True},
            {'method': 'deleteVideoWithUTC', 'outcome': 'wrong_params', 'error_code': -71105, 'dry_run': True},
            {'method': 'deleteVideo',        'outcome': 'not_exist',    'error_code': -40105, 'dry_run': True},
            {'method': 'eraseVideoOfDay',    'outcome': 'not_exist',    'error_code': -40105, 'dry_run': True},
            {'method': 'deleteRecording',    'outcome': 'not_exist',    'error_code': -40105, 'dry_run': True},
        ]
        code, data = _post('/stealth/delete-originals', {'date': '20260310', 'dry_run': True})
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.assertIn('probes', data['data'])
        self.assertIn('possible_methods', data['data'])
        self.assertIn('deleteVideoWithUTC', data['data']['possible_methods'])
        self.assertEqual(len(data['data']['probes']), 5)

    def test_dry_run_is_default_when_omitted(self):
        self.cam.probe_delete_recording.return_value = [
            {'method': 'deleteVideoOfDay', 'outcome': 'not_exist', 'error_code': -40105, 'dry_run': True},
        ]
        code, data = _post('/stealth/delete-originals', {'date': '20260310'})
        self.assertEqual(code, 200)
        self.assertTrue(data['data']['dry_run'])

    def test_missing_date_returns_400(self):
        code, data = _post('/stealth/delete-originals', {'dry_run': True})
        self.assertEqual(code, 400)
        self.assertEqual(data['status'], 'ERROR')

    def test_invalid_date_format_returns_400(self):
        code, data = _post('/stealth/delete-originals', {'date': '2026-03-10', 'dry_run': True})
        self.assertEqual(code, 400)
        self.assertEqual(data.get('code'), 'BAD_REQUEST')

    def test_camera_error_during_probe_returns_error(self):
        self.cam.probe_delete_recording.side_effect = RuntimeError('camera offline')
        code, data = _post('/stealth/delete-originals', {'date': '20260310', 'dry_run': True})
        self.assertGreaterEqual(code, 400)
        self.assertEqual(data['status'], 'ERROR')

    def test_real_delete_no_clips_returns_empty(self):
        self.cam.get_recordings.return_value = []
        code, data = _post('/stealth/delete-originals', {'date': '20260310', 'dry_run': False})
        self.assertEqual(code, 200)
        self.assertEqual(data['data']['total'], 0)
        self.assertEqual(data['data']['deleted_count'], 0)

    def test_real_delete_records_per_clip_result(self):
        self.cam.get_recordings.return_value = [
            {'startTime': 1000, 'endTime': 2000},
            {'startTime': 2000, 'endTime': 3000},
        ]
        self.cam.probe_delete_recording.return_value = [
            {'method': 'deleteVideoOfDay', 'outcome': 'deleted', 'error_code': 0, 'dry_run': False},
        ]
        code, data = _post('/stealth/delete-originals', {'date': '20260310', 'dry_run': False})
        self.assertEqual(code, 200)
        self.assertEqual(data['data']['total'], 2)
        self.assertEqual(data['data']['deleted_count'], 2)
        self.assertTrue(data['data']['results'][0]['deleted'])
        self.assertEqual(data['data']['results'][0]['method'], 'deleteVideoOfDay')

    def test_real_delete_no_method_succeeded(self):
        self.cam.get_recordings.return_value = [{'startTime': 1000, 'endTime': 2000}]
        self.cam.probe_delete_recording.return_value = [
            {'method': 'deleteVideoOfDay', 'outcome': 'not_exist', 'error_code': -40105, 'dry_run': False},
        ]
        code, data = _post('/stealth/delete-originals', {'date': '20260310', 'dry_run': False})
        self.assertEqual(code, 200)
        self.assertEqual(data['data']['deleted_count'], 0)
        self.assertFalse(data['data']['results'][0]['deleted'])

    def test_too_many_clips_returns_400(self):
        clips = [{'startTime': 100 + i, 'endTime': 101 + i} for i in range(51)]
        self.cam.get_recordings.return_value = clips
        code, data = _post('/stealth/delete-originals', {'date': '20260310', 'dry_run': False})
        self.assertEqual(code, 400)
        self.assertIn('Too many clips', data['message'])

    def test_explicit_clips_list_skips_camera_fetch(self):
        self.cam.probe_delete_recording.return_value = [
            {'method': 'deleteVideoOfDay', 'outcome': 'not_exist', 'error_code': -40105, 'dry_run': False},
        ]
        code, data = _post('/stealth/delete-originals', {
            'date': '20260310',
            'dry_run': False,
            'clips': [{'start_time': 1000, 'end_time': 2000}],
        })
        self.assertEqual(code, 200)
        self.cam.get_recordings.assert_not_called()
        self.assertEqual(data['data']['total'], 1)

    def test_invalid_clips_payload_returns_400(self):
        code, data = _post('/stealth/delete-originals', {
            'date': '20260310',
            'dry_run': False,
            'clips': [{'bad_key': 'x'}],
        })
        self.assertEqual(code, 400)


# ══════════════════════════════════════════════════════════════════════════════
# /camera/recording-plan
# ══════════════════════════════════════════════════════════════════════════════

class TestRecordingPlan(_Base):

    def setUp(self):
        super().setUp()
        self.cam.get_record_plan.return_value = {
            'enabled': True,
            'monday': ['0000-2400:1'],
        }

    def test_get_returns_plan(self):
        code, data = _get('/camera/recording-plan')
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.assertIn('data', data)

    def test_get_passes_host_param(self):
        _get('/camera/recording-plan', query='host=192.168.1.1')
        self.cam.get_record_plan.assert_called_with(host='192.168.1.1')

    def test_post_valid_schedule(self):
        code, data = _post('/camera/recording-plan', {
            'enabled': True,
            'schedule': {'monday': ['0000-1200:1', '1300-2400:1']},
        })
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.cam.set_record_plan.assert_called_once()

    def test_post_missing_enabled_returns_400(self):
        code, data = _post('/camera/recording-plan', {'schedule': {}})
        self.assertEqual(code, 400)
        self.assertEqual(data['status'], 'ERROR')

    def test_post_invalid_day_returns_400(self):
        code, data = _post('/camera/recording-plan', {
            'enabled': True,
            'schedule': {'notaday': ['0000-2400:1']},
        })
        self.assertEqual(code, 400)

    def test_post_invalid_slot_format_returns_400(self):
        code, data = _post('/camera/recording-plan', {
            'enabled': True,
            'schedule': {'monday': ['bad_slot']},
        })
        self.assertEqual(code, 400)

    def test_post_empty_day_list_creates_gap(self):
        code, data = _post('/camera/recording-plan', {
            'enabled': True,
            'schedule': {'monday': []},
        })
        self.assertEqual(code, 200)

    def test_reset_restores_24x7(self):
        code, data = _post('/camera/recording-plan/reset', {})
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        # Should call set_record_plan with all 7 days
        call_kwargs = self.cam.set_record_plan.call_args[1]
        self.assertIn('schedule', call_kwargs)
        self.assertEqual(set(call_kwargs['schedule'].keys()),
                         {'sunday','monday','tuesday','wednesday','thursday','friday','saturday'})

    def test_gap_valid(self):
        code, data = _post('/camera/recording-plan/gap', {
            'gap_start': '1400',
            'gap_end':   '1600',
            'days':      ['monday', 'tuesday'],
        })
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        d = data['data']
        self.assertEqual(d['gap_start'], '1400')
        self.assertEqual(d['gap_end'],   '1600')
        self.assertIn('0000-1400:1', d['slots'])
        self.assertIn('1600-2400:1', d['slots'])

    def test_gap_all_days(self):
        code, _ = _post('/camera/recording-plan/gap', {
            'gap_start': '0800',
            'gap_end':   '1800',
            'days':      ['all'],
        })
        self.assertEqual(code, 200)
        call_kw = self.cam.set_record_plan.call_args[1]
        self.assertEqual(len(call_kw['schedule']), 7)

    def test_gap_invalid_start_returns_400(self):
        code, data = _post('/camera/recording-plan/gap', {
            'gap_start': '25xx', 'gap_end': '1800', 'days': ['all'],
        })
        self.assertEqual(code, 400)

    def test_gap_end_before_start_returns_400(self):
        code, data = _post('/camera/recording-plan/gap', {
            'gap_start': '1800', 'gap_end': '1200', 'days': ['all'],
        })
        self.assertEqual(code, 400)

    def test_gap_unknown_day_returns_400(self):
        code, data = _post('/camera/recording-plan/gap', {
            'gap_start': '1400', 'gap_end': '1600', 'days': ['funday'],
        })
        self.assertEqual(code, 400)


# ══════════════════════════════════════════════════════════════════════════════
# /camera/loop-recording
# ══════════════════════════════════════════════════════════════════════════════

class TestLoopRecording(_Base):

    def setUp(self):
        super().setUp()
        self.cam.get_loop_recording.return_value = {'loop': 'on'}

    def test_get_returns_loop_status(self):
        code, data = _get('/camera/loop-recording')
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.assertIn('data', data)

    def test_get_passes_host_param(self):
        _get('/camera/loop-recording', query='host=myhost')
        self.cam.get_loop_recording.assert_called_with(host='myhost')

    def test_post_enable_true(self):
        code, data = _post('/camera/loop-recording', {'enabled': True})
        self.assertEqual(code, 200)
        self.cam.set_loop_recording.assert_called_once()
        call_kw = self.cam.set_loop_recording.call_args[1]
        self.assertTrue(call_kw['enabled'])

    def test_post_enable_false(self):
        code, data = _post('/camera/loop-recording', {'enabled': False})
        self.assertEqual(code, 200)
        call_kw = self.cam.set_loop_recording.call_args[1]
        self.assertFalse(call_kw['enabled'])

    def test_post_missing_enabled_returns_400(self):
        code, data = _post('/camera/loop-recording', {})
        self.assertEqual(code, 400)
        self.assertEqual(data['status'], 'ERROR')


# ══════════════════════════════════════════════════════════════════════════════
# /camera/timezone
# ══════════════════════════════════════════════════════════════════════════════

class TestTimezone(_Base):

    def setUp(self):
        super().setUp()
        self.cam.get_timezone.return_value = {
            'timezone': 'UTC+07:00',
            'zone_id':  'Asia/Bangkok',
            'timing_mode': 'ntp',
        }

    def test_get_returns_timezone_and_presets(self):
        code, data = _get('/camera/timezone')
        self.assertEqual(code, 200)
        self.assertEqual(data['status'], 'OK')
        self.assertIn('presets', data)
        self.assertIn('utc-12', data['presets'])
        self.assertIn('data', data)

    def test_get_passes_host_param(self):
        _get('/camera/timezone', query='host=cam1')
        self.cam.get_timezone.assert_called_with(host='cam1')

    def test_post_preset_ntp(self):
        code, data = _post('/camera/timezone', {
            'preset': 'utc+7', 'timing_mode': 'ntp',
        })
        self.assertEqual(code, 200)
        call_kw = self.cam.set_timezone.call_args[1]
        self.assertEqual(call_kw['timezone'], 'UTC+07:00')
        self.assertEqual(call_kw['zone_id'],  'Asia/Bangkok')
        self.assertEqual(call_kw['timing_mode'], 'ntp')

    def test_post_ghost_date_preset(self):
        """utc-12 + manual is the primary ghost-date exploit payload."""
        code, data = _post('/camera/timezone', {
            'preset': 'utc-12', 'timing_mode': 'manual',
        })
        self.assertEqual(code, 200)
        call_kw = self.cam.set_timezone.call_args[1]
        self.assertEqual(call_kw['timezone'], 'UTC-12:00')
        self.assertEqual(call_kw['timing_mode'], 'manual')

    def test_post_custom_timezone_and_zone_id(self):
        code, data = _post('/camera/timezone', {
            'timezone': 'UTC+05:30',
            'zone_id':  'Asia/Kolkata',
            'timing_mode': 'ntp',
        })
        self.assertEqual(code, 200)
        call_kw = self.cam.set_timezone.call_args[1]
        self.assertEqual(call_kw['timezone'], 'UTC+05:30')
        self.assertEqual(call_kw['zone_id'],  'Asia/Kolkata')

    def test_post_unknown_preset_returns_400(self):
        code, data = _post('/camera/timezone', {'preset': 'notazone'})
        self.assertEqual(code, 400)
        self.assertEqual(data['status'], 'ERROR')

    def test_post_missing_timezone_and_zone_id_returns_400(self):
        code, data = _post('/camera/timezone', {'timing_mode': 'ntp'})
        self.assertEqual(code, 400)

    def test_post_timezone_without_zone_id_returns_400(self):
        code, data = _post('/camera/timezone', {
            'timezone': 'UTC+05:00', 'timing_mode': 'ntp',
        })
        self.assertEqual(code, 400)

    def test_response_contains_set_values(self):
        code, data = _post('/camera/timezone', {
            'preset': 'utc+9', 'timing_mode': 'manual',
        })
        self.assertEqual(code, 200)
        d = data['data']
        self.assertEqual(d['timezone'],    'UTC+09:00')
        self.assertEqual(d['timing_mode'], 'manual')


if __name__ == '__main__':
    unittest.main()
