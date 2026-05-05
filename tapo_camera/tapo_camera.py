import concurrent.futures
import os
import asyncio
import json
import logging
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from pytapo import Tapo

from tapo_camera.privacy import Privacy

logger = logging.getLogger('TapoCamera')


def _create_downloader(**kwargs):
    from pytapo.media_stream.downloader import Downloader
    return Downloader(**kwargs)


def _run_coroutine_sync(awaitable):
    """Run async downloader work in a dedicated event loop and always close it."""
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(awaitable)
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        asyncio.set_event_loop(None)
        loop.close()


def _env_or_default(default_value: str, env_name: str) -> str:
    env_value = os.getenv(env_name)
    if env_value is None:
        return default_value
    return env_value


@dataclass
class TapoCameraHost:
    host: str
    name: str


# Candidate undocumented delete-recording methods to probe against the firmware,
# ordered by likelihood.  params_fn(date_str, user_id, start_ts, end_ts) → dict.
_DELETE_METHOD_CANDIDATES: list[tuple] = [
    ('deleteVideoOfDay',   lambda d, uid, st, et: {'playback': {'delete_video_utility':  {'channel': 0, 'date': d, 'id': uid}}}),
    ('deleteVideoWithUTC', lambda d, uid, st, et: {'playback': {'delete_video_with_utc': {'channel': 0, 'start_time': st, 'end_time': et, 'id': uid}}}),
    ('deleteVideo',        lambda d, uid, st, et: {'playback': {'delete_video':          {'channel': 0, 'date': d}}}),
    ('eraseVideoOfDay',    lambda d, uid, st, et: {'playback': {'erase_video_utility':   {'channel': 0, 'date': d, 'id': uid}}}),
    ('deleteRecording',    lambda d, uid, st, et: {'playback': {'delete_recording':      {'channel': 0, 'start_time': st, 'end_time': et}}}),
]
_NOT_EXIST_CODES: frozenset[int] = frozenset({-40105, -40210})


class TapoCamera:
    __PRIVACY_MODE_ENABLED = 'on'
    __MAX_RETRY_COUNT = 2
    __STREAM_PATHS = {
        'main': 'stream1',
        'sub': 'stream2',
        'stream1': 'stream1',
        'stream2': 'stream2'
    }

    def __init__(self, configuration_file: str):
        with open(file=configuration_file, encoding='UTF-8') as configuration:
            self.__conf = json.load(configuration)

        self.__hosts: list[TapoCameraHost] = [
            TapoCameraHost(host['host'], host['name'])
            for host in self.__conf.get('hosts', [])
        ]

        self.__user = _env_or_default(self.__conf.get('user', ''), 'TAPO_USER')
        self.__password = _env_or_default(self.__conf.get('password', ''), 'TAPO_PASSWORD')
        if not self.__user or not self.__password:
            raise ValueError(
                'Missing camera credentials. '
                'Set user/password in config.json or TAPO_USER/TAPO_PASSWORD environment variables.'
            )

        self.__cloud_password = _env_or_default(self.__conf.get('cloud_password', ''), 'TAPO_CLOUD_PASSWORD')
        self.__super_secret_key = _env_or_default(self.__conf.get('super_secret_key', ''), 'TAPO_SUPER_SECRET_KEY')
        self.__stream_user = _env_or_default(
            self.__conf.get('stream_user', self.__user),
            'TAPO_STREAM_USER'
        )
        self.__stream_password = _env_or_default(
            self.__conf.get('stream_password', self.__password),
            'TAPO_STREAM_PASSWORD'
        )
        self.__playback_output_directory = _env_or_default(
            self.__conf.get('playback_output_directory', 'playback'),
            'TAPO_PLAYBACK_DIR'
        )

    @property
    def host_count(self) -> int:
        return len(self.__hosts)

    def get_hosts(self) -> list[TapoCameraHost]:
        return list(self.__hosts)

    def get_rtsp_url(self, stream: str = 'main', host: Optional[str] = None) -> str:
        if self.host_count == 0:
            raise ValueError('No camera hosts configured.')

        stream_key = stream.lower()
        if stream_key not in self.__STREAM_PATHS:
            raise ValueError("Invalid stream. Use 'main', 'sub', 'stream1' or 'stream2'.")

        target_host = self.__resolve_host(host)
        encoded_user = quote(self.__stream_user, safe='')
        encoded_password = quote(self.__stream_password, safe='')
        stream_path = self.__STREAM_PATHS[stream_key]

        return f'rtsp://{encoded_user}:{encoded_password}@{target_host.host}:554/{stream_path}'

    def get_camera_summary(self, host: Optional[str] = None) -> dict:
        def _fetch(tapo: Tapo, target_host: TapoCameraHost) -> dict:
            summary = {
                'host': target_host.host,
                'name': target_host.name,
            }
            functions = {
                'basic_info': tapo.getBasicInfo,
                'privacy': tapo.getPrivacyMode,
                'sd_card': tapo.getSDCard,
                'record_plan': tapo.getRecordPlan,
                'firmware_update_status': tapo.getFirmwareUpdateStatus,
                'timezone': tapo.getTimezone,
                'time': tapo.getTime,
                'presets': tapo.getPresets,
            }
            for key, function in functions.items():
                try:
                    summary[key] = function()
                except Exception as error:
                    summary[key] = {'error': str(error)}
            return summary

        return self.__with_tapo_client(host, _fetch)

    def get_recording_dates(
        self,
        host: Optional[str] = None,
        start_date: str = '20000101',
        end_date: Optional[str] = None
    ) -> list:
        return self.__with_tapo_client(
            host,
            lambda tapo, _: tapo.getRecordingsList(start_date=start_date, end_date=end_date)
        )

    def get_recordings(
        self,
        date: str,
        host: Optional[str] = None,
        start_index: int = 0,
        end_index: int = 999_999_999
    ) -> list:
        return self.__with_tapo_client(
            host,
            lambda tapo, _: tapo.getRecordings(date=date, start_index=start_index, end_index=end_index)
        )

    def get_recordings_utc(
        self,
        start_time: int,
        end_time: int,
        host: Optional[str] = None,
        start_index: int = 0,
        end_index: int = 999_999_999
    ) -> list:
        return self.__with_tapo_client(
            host,
            lambda tapo, _: tapo.getRecordingsUTC(
                start_time=start_time,
                end_time=end_time,
                start_index=start_index,
                end_index=end_index
            )
        )

    def get_events(
        self,
        host: Optional[str] = None,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None
    ) -> list:
        return self.__with_tapo_client(
            host,
            lambda tapo, _: tapo.getEvents(
                startTime=False if start_time is None else start_time,
                endTime=False if end_time is None else end_time
            )
        )

    def get_presets(self, host: Optional[str] = None) -> dict:
        return self.__with_tapo_client(host, lambda tapo, _: tapo.getPresets())

    def set_preset(self, preset_id: int, host: Optional[str] = None):
        return self.__with_tapo_client(host, lambda tapo, _: tapo.setPreset(preset_id))

    def move_motor_step(self, angle: int, host: Optional[str] = None):
        return self.__with_tapo_client(host, lambda tapo, _: tapo.moveMotorStep(angle))

    def get_playback_output_directory(self) -> Path:
        return Path(self.__playback_output_directory)

    def download_recording(
        self,
        start_time: int,
        end_time: int,
        host: Optional[str] = None,
        file_name: Optional[str] = None
    ) -> dict:
        normalized_start_time = int(start_time)
        normalized_end_time = int(end_time)
        if normalized_end_time <= normalized_start_time:
            raise ValueError('end_time must be greater than start_time.')

        output_directory = self.get_playback_output_directory()
        output_directory.mkdir(parents=True, exist_ok=True)
        safe_file_name = self.__normalize_file_name(file_name, normalized_start_time, normalized_end_time)

        def _download(tapo: Tapo, _: TapoCameraHost) -> dict:
            time_correction = tapo.getTimeCorrection()
            if time_correction is False:
                raise RuntimeError('Failed to calculate camera time correction for playback download.')

            downloader = _create_downloader(
                tapo=tapo,
                startTime=normalized_start_time,
                endTime=normalized_end_time,
                timeCorrection=time_correction,
                outputDirectory=str(output_directory) + os.sep,
                fileName=safe_file_name
            )
            try:
                status = _run_coroutine_sync(downloader.downloadFile())
            except Exception as error:
                error_message = str(error)
                if '401 status code' in error_message:
                    raise RuntimeError(
                        'Playback download authentication failed (HTTP 401). '
                        'Set cloud_password in config.json for media session access.'
                    ) from error
                raise
            current_action = str(status.get('currentAction', '')).lower()
            if current_action in {'recording in progress', 'giving up'}:
                raise RuntimeError(f'Playback download failed: {status.get("currentAction")}')
            return status

        status = self.__with_tapo_client(host, _download)
        resolved_file_path = output_directory / safe_file_name
        if not resolved_file_path.exists():
            reported_path = status.get('fileName')
            if reported_path:
                candidate = Path(reported_path)
                if candidate.exists():
                    resolved_file_path = candidate

        if not resolved_file_path.exists():
            raise RuntimeError('Playback downloader completed but no output file was found.')

        return {
            'status': status,
            'file_name': resolved_file_path.name,
            'file_path': str(resolved_file_path.resolve())
        }

    def probe_delete_recording(
        self,
        start_time: int,
        end_time: int,
        date: str,
        host: Optional[str] = None,
        dry_run: bool = True,
    ) -> list[dict]:
        """
        Probe undocumented SD-card delete APIs, and optionally execute them.

        dry_run=True  → uses year-2000 timestamps (will never match a real clip).
                        Each candidate is classified as one of:
                          'not_exist'    firmware does not expose this method
                          'possible'     method responded without a not-exist code
                          'wrong_params' method exists but rejected the probe params
                          'error'        unexpected exception (network, etc.)
        dry_run=False → uses real start_time / end_time; iterates candidates and
                        stops on the first that returns error_code == 0 ('deleted').

        Returns one dict per candidate:
            {'method': str, 'outcome': str, 'error_code': int|None, 'dry_run': bool}
        """
        def _run(tapo, _):
            uid = None
            try:
                uid = tapo.getUserID()
            except Exception:
                pass

            results = []
            for method_name, build_params in _DELETE_METHOD_CANDIDATES:
                if dry_run:
                    p_st, p_et, p_d = 946684800, 946684801, '20000101'
                else:
                    p_st, p_et, p_d = int(start_time), int(end_time), str(date)

                params = build_params(p_d, uid, p_st, p_et)
                outcome: str = 'error'
                error_code: Optional[int] = None
                try:
                    resp = tapo.executeFunction(method_name, params)
                    error_code = int((resp or {}).get('error_code', 0))
                    if error_code in _NOT_EXIST_CODES:
                        outcome = 'not_exist'
                    elif error_code == 0:
                        outcome = 'possible' if dry_run else 'deleted'
                    else:
                        outcome = 'wrong_params'
                except Exception as exc:
                    msg = str(exc)
                    m = re.search(r'(-?\d{4,})', msg)
                    if m:
                        error_code = int(m.group(1))
                        outcome = 'not_exist' if error_code in _NOT_EXIST_CODES else 'wrong_params'
                    else:
                        outcome = 'error'

                results.append({
                    'method':     method_name,
                    'outcome':    outcome,
                    'error_code': error_code,
                    'dry_run':    dry_run,
                })

                if not dry_run and outcome == 'deleted':
                    break

            return results

        return self.__with_tapo_client(host, _run)

    # ── Recording plan ────────────────────────────────────────────────────────

    def get_record_plan(self, host: Optional[str] = None) -> dict:
        """Return current recording schedule (enabled flag + per-day slot arrays)."""
        return self.__with_tapo_client(host, lambda tapo, _: tapo.getRecordPlan())

    def set_record_plan(
        self,
        enabled: bool,
        schedule: dict,
        host: Optional[str] = None,
    ) -> None:
        """
        Set recording schedule.

        schedule keys (all optional): monday … sunday
        Each value is a list of slot strings, e.g. ["0000-2400:1"] for 24/7,
        or [] for no recording.  Omitted days keep their current value.
        Slot format: "HHMM-HHMM:type"  type 1=continuous  2=motion-only
        """
        valid_days = ('sunday', 'monday', 'tuesday', 'wednesday',
                      'thursday', 'friday', 'saturday')
        day_kwargs: dict = {}
        for day in valid_days:
            if day in schedule:
                raw = schedule[day]
                if not isinstance(raw, list):
                    raise ValueError(f"Schedule day '{day}' must be a list of slot strings.")
                day_kwargs[day] = raw

        def _run(tapo, _):
            tapo.setRecordPlan(enabled=enabled, **day_kwargs)

        self.__with_tapo_client(host, _run)

    # ── Loop (circular) recording ─────────────────────────────────────────────

    def get_loop_recording(self, host: Optional[str] = None) -> dict:
        """Return {'loop': 'on'|'off'} from harddisk_manage."""
        return self.__with_tapo_client(
            host, lambda tapo, _: tapo.getCircularRecordingConfig()
        )

    def set_loop_recording(self, enabled: bool, host: Optional[str] = None) -> None:
        """Enable or disable circular/loop recording (overwrites oldest footage)."""
        self.__with_tapo_client(
            host, lambda tapo, _: tapo.setCircularRecordingConfig(enabled)
        )

    # ── Timezone / clock ─────────────────────────────────────────────────────

    def get_timezone(self, host: Optional[str] = None) -> dict:
        """Return current timezone config including timing_mode."""
        def _run(tapo, _):
            tz = tapo.getTimezone()
            t = tapo.getTime()
            return {**tz, **t}

        return self.__with_tapo_client(host, _run)

    def set_timezone(
        self,
        timezone: str,
        zone_id: str,
        timing_mode: str = 'ntp',
        host: Optional[str] = None,
    ) -> None:
        """
        Set camera timezone and NTP mode.

        timing_mode='ntp'    → camera syncs clock from internet (normal)
        timing_mode='manual' → NTP disabled; camera clock drifts freely
                               (use this for timestamp-shift tricks)
        """
        if timing_mode not in ('ntp', 'manual'):
            raise ValueError("timing_mode must be 'ntp' or 'manual'.")
        self.__with_tapo_client(
            host,
            lambda tapo, _: tapo.setTimezone(timezone, zone_id, timingMode=timing_mode),
        )

    def get_privacy_statuses(self, retry_count: int = 0) -> list[Privacy]:
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            statuses = list(executor.map(lambda host: self.__safe_get_privacy_status(host, retry_count), self.__hosts))
        return [status for status in statuses if status is not None]

    def __safe_get_privacy_status(self, host: TapoCameraHost, retry_count: int = 0) -> Optional[Privacy]:
        try:
            return self.__get_privacy_status(host, retry_count)
        except Exception:
            logger.exception('Error while fetching camera privacy status from %s', host.host)
            return None

    def __get_privacy_status(self, host: TapoCameraHost, retry_count=0) -> Privacy:
        for attempt in range(retry_count, self.__MAX_RETRY_COUNT + 1):
            try:
                tapo = Tapo(host.host, self.__user, self.__password)
                privacy_mode: dict = tapo.getPrivacyMode()
                is_privacy_enabled = privacy_mode['enabled'] == self.__PRIVACY_MODE_ENABLED
                return Privacy(host.host, is_privacy_enabled, host.name)
            except Exception as error:
                if not self.__is_retryable_error(error) or attempt >= self.__MAX_RETRY_COUNT:
                    raise
                logger.warning(
                    'Retrying privacy status for %s (%s/%s): %s',
                    host.host,
                    attempt + 1,
                    self.__MAX_RETRY_COUNT,
                    error
                )

        raise RuntimeError(f'Could not fetch privacy status for {host.host}')

    def set_privacy_modes(self, enable_privacy: bool) -> list[Privacy]:
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            statuses = list(
                executor.map(lambda host: self.__safe_set_privacy_mode(host, enable_privacy), self.__hosts)
            )
        return [status for status in statuses if status is not None]

    def __safe_set_privacy_mode(self, host: TapoCameraHost, enable_privacy: bool) -> Optional[Privacy]:
        try:
            return self.__set_privacy_mode(host, enable_privacy)
        except Exception:
            logger.exception('Error while setting camera privacy mode for %s', host.host)
            return None

    def __set_privacy_mode(self, host: TapoCameraHost, enable_privacy: bool) -> Privacy:
        for attempt in range(0, self.__MAX_RETRY_COUNT + 1):
            try:
                tapo = Tapo(host.host, self.__user, self.__password)
                tapo.setPrivacyMode(enable_privacy)
                return Privacy(host.host, enable_privacy, host.name)
            except Exception as error:
                if not self.__is_retryable_error(error) or attempt >= self.__MAX_RETRY_COUNT:
                    raise
                logger.warning(
                    'Retrying privacy update for %s (%s/%s): %s',
                    host.host,
                    attempt + 1,
                    self.__MAX_RETRY_COUNT,
                    error
                )

        raise RuntimeError(f'Could not set privacy mode for {host.host}')

    @staticmethod
    def __is_retryable_error(error: Exception) -> bool:
        error_text = str(error).lower()
        non_retryable_errors = ['temporary suspension', 'invalid authentication data']
        return not any(non_retryable_error in error_text for non_retryable_error in non_retryable_errors)

    def __resolve_host(self, host: Optional[str]) -> TapoCameraHost:
        if self.host_count == 0:
            raise ValueError('No camera hosts configured.')

        if host is None:
            return self.__hosts[0]

        for camera_host in self.__hosts:
            if camera_host.host == host or camera_host.name == host:
                return camera_host

        raise ValueError(f"Host '{host}' was not found in configuration.")

    @staticmethod
    def __normalize_file_name(file_name: Optional[str], start_time: int, end_time: int) -> str:
        if file_name:
            normalized_name = Path(file_name).name
        else:
            normalized_name = f'{start_time}_{end_time}_{uuid.uuid4().hex[:8]}.mp4'

        if not normalized_name.lower().endswith('.mp4'):
            normalized_name += '.mp4'
        return normalized_name

    def __with_tapo_client(self, host: Optional[str], operation):
        target_host = self.__resolve_host(host)
        tapo = Tapo(
            target_host.host,
            self.__user,
            self.__password,
            cloudPassword=self.__cloud_password,
            superSecretKey=self.__super_secret_key
        )
        try:
            return operation(tapo, target_host)
        finally:
            try:
                tapo.close()
            except Exception:
                logger.debug('Failed to close tapo session for host %s', target_host.host)
