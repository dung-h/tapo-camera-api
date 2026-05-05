# Tapo camera API

HTTP JSON API for Tapo cameras:
- privacy control
- live view URL / MJPEG proxy
- camera summary
- PTZ preset/move
- playback listing and playback file download

## Prequisites

* Python 3.9 or later
* pip

### Install dependencies

`pip install -r requirements`

For browser live view endpoint (`/live/mjpeg`) you also need `ffmpeg` installed and available in `PATH`.

## Configuring application

The application needs to be configured so that it knows what cameras it should interact with.
[Configuration template](config.json) is provided. Keep secrets in environment variables and use the config file for non-secret topology.

### Example configuration

```Javascript
{
  "user": "camera_local_user",
  "password": "local_password",
  "cloud_password": "",
  "super_secret_key": "",
  "stream_user": "stream_user",
  "stream_password": "stream_password",
  "playback_output_directory": "playback",
  "hosts": [
    {
      "host": "camera-host-or-ip",
      "name": "Foyer"
    }
  ]
}
```

Keep `config.json` for non-secret topology (hosts, names), and prefer environment variables for secrets.
If you want a clean starting point, copy the template and fill in your own local values before adding a `.env` file.

### Environment variables

You can override credentials/runtime settings with env vars (see [.env.example](.env.example)):

- `TAPO_CONFIG` (default: `config.json`)
- `TAPO_USER`, `TAPO_PASSWORD`
- `TAPO_CLOUD_PASSWORD`, `TAPO_SUPER_SECRET_KEY`
- `TAPO_STREAM_USER`, `TAPO_STREAM_PASSWORD`
- `TAPO_PLAYBACK_DIR` (default: `playback`)
- `API_SERVER` (default: `waitress`)
- `API_HOST` (default: `0.0.0.0`)
- `API_PORT` (default: `5020`)
- `API_THREADS` (default: `8`)
- `API_DEBUG` (default: `false`)

If a local `.env` file exists in project root, it is loaded automatically at startup.

## Run application

With the default configuration file

`python tapo_camera_api.py`

or with a custom configuration file

`python tapo_camera_api.py my_configuration.json`

Runtime notes:
- Default runtime is `waitress` (production-oriented WSGI server).
- If `waitress` is missing, app falls back to Bottle `wsgiref`.
- For development-only debugging, set `API_DEBUG=true`.

## Soak test (4-8h)

Use the built-in soak runner:

`python tools/soak_test.py --base-url http://127.0.0.1:5020 --duration-hours 4 --interval-seconds 5`

Recommended full pipeline (live + download + stealth preview/apply):

```powershell
python tools/soak_test.py `
  --base-url http://127.0.0.1:5020 `
  --duration-hours 8 `
  --interval-seconds 8 `
  --host TapoCam `
  --enable-download `
  --download-start-time 1741260000 `
  --download-end-time 1741260300 `
  --download-file-prefix soak_dl `
  --enable-stealth-preview `
  --enable-stealth-apply `
  --stealth-file clip.mp4 `
  --stealth-start-time 1741260000 `
  --stealth-crf 20 `
  --stealth-preset veryfast
```

Outputs:
- NDJSON iteration log: `playback/soak_reports/soak_<host>_<timestamp>.ndjson`
- Summary JSON: `playback/soak_reports/soak_<host>_<timestamp>_summary.json`
- Exit code: `0` when all checks pass, `1` if any check fails

Optional: install `psutil` to capture API/ffmpeg process metrics in summary:

`pip install psutil`

## Web UI

After starting server, open:

`http://127.0.0.1:5020/`

UI supports:
- privacy on/off
- live MJPEG preview + RTSP URL copy
- PTZ preset and angle move
- playback clip listing + download + inline playback
- camera summary and activity log

## Endpoints

### Health check

Request method: GET  
URL: http://0.0.0.0:5020/health

Returns service health, host count, ffmpeg/ffprobe availability, and playback directory status.

### Error response format

All error responses follow:

```json
{
  "status": "ERROR",
  "code": "BAD_REQUEST",
  "message": "Human readable message"
}
```

### List camera privacy statuses

Request method: GET
URL: http://0.0.0.0:5020/privacy

#### Response example

```Javascript
{
  "data": [
    {
      "host": "C200_ABCDEFG",
      "privacy_enabled": true,
      "name": "Foyer"
    }
  ]
  status": "OK"
}
```

### Enable or disable privacy statuses

Request method: POST
URL: http://0.0.0.0:5020/privacy

#### Request examples

##### Enable privacy mode

```Javascript
{
  "privacy": true
}
```

##### Disable privacy mode

```Javascript
{
  "privacy": false
}
```

#### Response example

```Javascript
{
  "data": [
    {
      "host": "C200_ABCDEFG",
      "privacy_enabled": true,
      "name": "Foyer"
    }
  ]
  status": "OK"
}
```

`stream_user` and `stream_password` are optional. If omitted, RTSP endpoints reuse `user/password`.
`playback_output_directory` is optional. Default is `playback`.
`cloud_password` may be required for playback download on some camera/firmware combinations.

### Camera summary

Request method: GET  
URL: http://0.0.0.0:5020/camera/summary?host=Foyer

Returns basic info, SD card status, record plan, timezone/time, firmware status and presets.

### Camera presets

List presets:

Request method: GET  
URL: http://0.0.0.0:5020/camera/presets?host=Foyer

Go to preset:

Request method: POST  
URL: http://0.0.0.0:5020/camera/preset  
Body:

```Javascript
{
  "host": "Foyer",
  "preset_id": 1
}
```

### PTZ step move

Request method: POST  
URL: http://0.0.0.0:5020/camera/move  
Body:

```Javascript
{
  "host": "Foyer",
  "angle": 90
}
```

`angle` must be in range `0..359`.

### Get RTSP URL for live view

Request method: GET  
URL: http://0.0.0.0:5020/live/url?stream=main

Supported query parameters:
- `stream`: `main`, `sub`, `stream1`, `stream2` (default: `main`)
- `host`: camera host or camera name from config (optional, defaults to first host)

#### Response example

```Javascript
{
  "status": "OK",
  "data": {
    "rtsp_url": "rtsp://user:password@192.168.1.4:554/stream1"
  }
}
```

### Browser MJPEG live proxy

Request method: GET  
URL: http://0.0.0.0:5020/live/mjpeg?stream=main&fps=6&quality=7

Supported query parameters:
- `stream`: `main`, `sub`, `stream1`, `stream2` (default: `main`)
- `host`: camera host or camera name from config (optional, defaults to first host)
- `fps`: output frame rate `1..20` (default: `6`)
- `quality`: JPEG quality `2..31` where lower is better quality (default: `7`)

### Playback dates

Request method: GET  
URL: http://0.0.0.0:5020/playback/dates?host=Foyer&start_date=20260301&end_date=20260306

### Playback clips

By day:

Request method: GET  
URL: http://0.0.0.0:5020/playback/clips?host=Foyer&date=20260306

By UTC range:

Request method: GET  
URL: http://0.0.0.0:5020/playback/clips?host=Foyer&start_time=1741260000&end_time=1741263600

### Playback events

Request method: GET  
URL: http://0.0.0.0:5020/playback/events?host=Foyer

or custom range:

URL: http://0.0.0.0:5020/playback/events?host=Foyer&start_time=1741260000&end_time=1741263600

### Download playback video

Request method: POST  
URL: http://0.0.0.0:5020/playback/download  
Body:

```Javascript
{
  "host": "Foyer",
  "start_time": 1741260000,
  "end_time": 1741260300,
  "file_name": "foyer_clip.mp4"
}
```

Response includes:
- `file_name`
- `file_path`
- `file_url` (open this URL to view/download mp4)
- `source`: `camera` or `override` (if a local override mapping exists for that clip window)

### Playback override mapping

Use this to map a camera clip window (`host + start_time + end_time`) to a local processed file.
After mapping, `/playback/download` for the same window will return the mapped local file.

- `GET /playback/overrides?host=...`
- `GET /playback/overrides/resolve?host=...&start_time=...&end_time=...`
- `POST /playback/overrides` with body:
  - `host` (optional; default host if omitted)
  - `start_time` (unix)
  - `end_time` (unix)
  - `file_name` (must exist in playback dir)
- `DELETE /playback/overrides` with body:
  - `host` (optional)
  - `start_time` (unix)
  - `end_time` (unix)

### Stealth options validation

For `/stealth/apply` and `/stealth/apply/manual`:
- `crf` must be integer `0..51`
- `preset` must be one of `ultrafast, superfast, veryfast, faster, fast, medium, slow, slower, veryslow`
- `file_name` and `output_name` must be plain file names (no path separators)
- `overwrite_input` is optional boolean (`true`/`false`, default `false`)
- when `overwrite_input=true`, output is written back to the original `file_name` in `playback`
- `/stealth/apply` also supports optional `single_frame_id` to mask the full clip with one image


### Playback file endpoint

Request method: GET  
URL: http://0.0.0.0:5020/playback/file/foyer_clip.mp4

To force browser download:

URL: http://0.0.0.0:5020/playback/file/foyer_clip.mp4?download=true

#   t a p o - c a m e r a - a p i  
 