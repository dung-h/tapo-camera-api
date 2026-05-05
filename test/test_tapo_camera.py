import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from tapo_camera.tapo_camera import TapoCamera


class TapoCameraTestCase(unittest.TestCase):
    def _create_temp_config(
        self,
        hosts,
        user='demo-user',
        password='demo-password',
        stream_user=None,
        stream_password=None,
        playback_output_directory=None
    ):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)

        config_payload = {
            'user': user,
            'password': password,
            'hosts': hosts
        }
        if stream_user is not None:
            config_payload['stream_user'] = stream_user
        if stream_password is not None:
            config_payload['stream_password'] = stream_password
        if playback_output_directory is not None:
            config_payload['playback_output_directory'] = playback_output_directory

        config_path = Path(temp_dir.name) / 'config.json'
        config_path.write_text(
            json.dumps(config_payload),
            encoding='utf-8'
        )
        return str(config_path)

    def test_privacy_statuses_are_returned(self):
        tapo_camera = TapoCamera('test/no_hosts_config.json')
        statuses = tapo_camera.get_privacy_statuses()
        self.assertListEqual(statuses, [])

    def test_privacy_statuses_are_not_set(self):
        tapo_camera = TapoCamera('test/no_hosts_config.json')
        statuses = tapo_camera.set_privacy_modes(True)
        self.assertListEqual(statuses, [])

    def test_invalid_authentication_is_not_retried(self):
        config_path = self._create_temp_config([
            {'host': '192.168.1.4', 'name': 'Living room'}
        ])
        tapo_camera = TapoCamera(config_path)

        with patch('tapo_camera.tapo_camera.Tapo', side_effect=Exception('Invalid authentication data')) as tapo_ctor:
            statuses = tapo_camera.get_privacy_statuses()

        self.assertEqual(statuses, [])
        self.assertEqual(tapo_ctor.call_count, 1)

    def test_retryable_errors_are_retried(self):
        config_path = self._create_temp_config([
            {'host': '192.168.1.4', 'name': 'Living room'}
        ])
        tapo_camera = TapoCamera(config_path)

        successful_client = MagicMock()
        successful_client.getPrivacyMode.return_value = {'enabled': 'on'}

        with patch('tapo_camera.tapo_camera.Tapo', side_effect=[Exception('Timeout while connecting'), successful_client]) as tapo_ctor:
            statuses = tapo_camera.get_privacy_statuses()

        self.assertEqual(tapo_ctor.call_count, 2)
        self.assertEqual(len(statuses), 1)
        self.assertTrue(statuses[0].privacy_enabled)

    def test_failed_hosts_are_excluded_from_result(self):
        config_path = self._create_temp_config([
            {'host': '192.168.1.4', 'name': 'Living room'},
            {'host': '192.168.1.5', 'name': 'Front door'}
        ])
        tapo_camera = TapoCamera(config_path)

        successful_client = MagicMock()
        successful_client.getPrivacyMode.return_value = {'enabled': 'off'}

        def tapo_side_effect(host, *_):
            if host == '192.168.1.5':
                raise Exception('Invalid authentication data')
            return successful_client

        with patch('tapo_camera.tapo_camera.Tapo', side_effect=tapo_side_effect):
            statuses = tapo_camera.get_privacy_statuses()

        self.assertEqual(len(statuses), 1)
        self.assertEqual(statuses[0].host, '192.168.1.4')

    def test_rtsp_url_is_generated_with_encoded_credentials(self):
        config_path = self._create_temp_config(
            hosts=[{'host': '192.168.1.4', 'name': 'Living room'}],
            user='demo+user',
            password='demo@password'
        )
        tapo_camera = TapoCamera(config_path)

        self.assertEqual(
            tapo_camera.get_rtsp_url(stream='main'),
            'rtsp://demo%2Buser:demo%40password@192.168.1.4:554/stream1'
        )
        self.assertEqual(
            tapo_camera.get_rtsp_url(stream='sub'),
            'rtsp://demo%2Buser:demo%40password@192.168.1.4:554/stream2'
        )

    def test_rtsp_url_uses_specific_host_when_provided(self):
        config_path = self._create_temp_config(
            hosts=[
                {'host': '192.168.1.4', 'name': 'Living room'},
                {'host': '192.168.1.5', 'name': 'Front door'}
            ]
        )
        tapo_camera = TapoCamera(config_path)

        self.assertIn('@192.168.1.5:554/', tapo_camera.get_rtsp_url(host='192.168.1.5'))
        self.assertIn('@192.168.1.5:554/', tapo_camera.get_rtsp_url(host='Front door'))

    def test_rtsp_url_rejects_invalid_stream(self):
        config_path = self._create_temp_config(
            hosts=[{'host': '192.168.1.4', 'name': 'Living room'}]
        )
        tapo_camera = TapoCamera(config_path)

        with self.assertRaises(ValueError):
            tapo_camera.get_rtsp_url(stream='bad-stream')

    def test_rtsp_url_uses_stream_credentials_when_configured(self):
        config_path = self._create_temp_config(
            hosts=[{'host': '192.168.1.4', 'name': 'Living room'}],
            user='api-user',
            password='api-password',
            stream_user='camera',
            stream_password='stream-password'
        )
        tapo_camera = TapoCamera(config_path)

        self.assertEqual(
            tapo_camera.get_rtsp_url(stream='main'),
            'rtsp://camera:stream-password@192.168.1.4:554/stream1'
        )

    def test_recording_dates_are_fetched_from_tapo(self):
        config_path = self._create_temp_config(
            hosts=[{'host': '192.168.1.4', 'name': 'Living room'}]
        )
        tapo_camera = TapoCamera(config_path)

        tapo_client = MagicMock()
        tapo_client.getRecordingsList.return_value = [{'date': '20260306'}]
        with patch('tapo_camera.tapo_camera.Tapo', return_value=tapo_client):
            result = tapo_camera.get_recording_dates(start_date='20260301', end_date='20260306')

        self.assertEqual(result, [{'date': '20260306'}])
        tapo_client.getRecordingsList.assert_called_once_with(start_date='20260301', end_date='20260306')
        tapo_client.close.assert_called_once()

    def test_download_recording_rejects_invalid_range(self):
        config_path = self._create_temp_config(
            hosts=[{'host': '192.168.1.4', 'name': 'Living room'}]
        )
        tapo_camera = TapoCamera(config_path)

        with self.assertRaises(ValueError):
            tapo_camera.download_recording(start_time=100, end_time=100)

    def test_download_recording_returns_generated_file_metadata(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        config_path = self._create_temp_config(
            hosts=[{'host': '192.168.1.4', 'name': 'Living room'}],
            playback_output_directory=temp_dir.name
        )
        tapo_camera = TapoCamera(config_path)

        output_file = Path(temp_dir.name) / 'clip.mp4'
        tapo_client = MagicMock()
        tapo_client.getTimeCorrection.return_value = 0

        with patch('tapo_camera.tapo_camera.Tapo', return_value=tapo_client), \
                patch('tapo_camera.tapo_camera._create_downloader'), \
                patch('tapo_camera.tapo_camera._run_coroutine_sync') as run_coroutine_sync_mock:
            def run_side_effect(_):
                output_file.write_bytes(b'video')
                return {'currentAction': 'Converting', 'fileName': str(output_file)}

            run_coroutine_sync_mock.side_effect = run_side_effect
            result = tapo_camera.download_recording(start_time=10, end_time=20, file_name='clip.mp4')

        self.assertEqual(result['file_name'], 'clip.mp4')
        self.assertTrue(Path(result['file_path']).exists())

    def test_env_credentials_override_config(self):
        config_path = self._create_temp_config(
            hosts=[{'host': '192.168.1.4', 'name': 'Living room'}],
            user='config-user',
            password='config-password'
        )
        with patch.dict(os.environ, {'TAPO_USER': 'env+user', 'TAPO_PASSWORD': 'env@password'}, clear=False):
            tapo_camera = TapoCamera(config_path)

        self.assertEqual(
            tapo_camera.get_rtsp_url(stream='main'),
            'rtsp://env%2Buser:env%40password@192.168.1.4:554/stream1'
        )

    def test_env_stream_credentials_override_config(self):
        config_path = self._create_temp_config(
            hosts=[{'host': '192.168.1.4', 'name': 'Living room'}],
            user='api-user',
            password='api-password',
            stream_user='cfg-stream',
            stream_password='cfg-password'
        )
        with patch.dict(
            os.environ,
            {'TAPO_STREAM_USER': 'env-stream', 'TAPO_STREAM_PASSWORD': 'env-stream-password'},
            clear=False
        ):
            tapo_camera = TapoCamera(config_path)

        self.assertEqual(
            tapo_camera.get_rtsp_url(stream='main'),
            'rtsp://env-stream:env-stream-password@192.168.1.4:554/stream1'
        )

    def test_playback_directory_can_be_overridden_by_env(self):
        config_path = self._create_temp_config(
            hosts=[{'host': '192.168.1.4', 'name': 'Living room'}],
            playback_output_directory='playback-from-config'
        )
        with patch.dict(os.environ, {'TAPO_PLAYBACK_DIR': 'playback-from-env'}, clear=False):
            tapo_camera = TapoCamera(config_path)

        self.assertEqual(str(tapo_camera.get_playback_output_directory()), 'playback-from-env')

    def test_missing_credentials_raise_value_error(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        config_path = Path(temp_dir.name) / 'config.json'
        config_path.write_text(
            json.dumps({'hosts': [{'host': '192.168.1.4', 'name': 'Living room'}]}),
            encoding='utf-8'
        )

        with self.assertRaises(ValueError):
            TapoCamera(str(config_path))
