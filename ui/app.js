'use strict';

// ─────────────────────────────────────── State ────────────────────────────────
const state = {
  clips: [],
  selectedClip: null,
  selectedClipOverridden: false,
  downloadedFileName: null,
  downloadedFileUrl: null,
  liveStarted: false,
  cvModel: null,
  cvRunning: false,
  cvConfThreshold: 0.45,
  cvDetectTimer: null,
  cvObjectCounts: {},
  trimStart: 0,
  trimEnd: 0,
  stealthFrames: [],
  stealthConfig: { slots: [] },
};

// ─────────────────────────────────────── DOM helpers ─────────────────────────
const $  = (id) => document.getElementById(id);
const qs = (sel, root = document) => root.querySelector(sel);

function buildUrl(path, query = {}) {
  const url = new URL(path, window.location.origin);
  Object.entries(query).forEach(([k, v]) => {
    if (v !== null && v !== undefined && v !== '') url.searchParams.set(k, String(v));
  });
  return url.toString();
}

function hostVal() { const v = $('hostInput').value.trim(); return v || null; }
function withHost(p = {}) { const h = hostVal(); return h ? { ...p, host: h } : p; }

function nowTime() { return new Date().toLocaleTimeString(); }

function log(msg, level = 'info') {
  const box = $('logBox');
  const el = document.createElement('div');
  el.className = `log-entry ${level === 'error' ? 'err' : level === 'success' ? 'ok' : ''}`;
  el.textContent = `[${nowTime()}] ${msg}`;
  box.prepend(el);
  while (box.children.length > 60) box.lastChild.remove();
  if (level === 'error' || level === 'success') toast(msg, level);
}

function sidebarStatus(msg) { $('sidebarStatus').textContent = msg; }

function toast(msg, level = 'info', duration = 3200) {
  const container = $('toastContainer');
  if (!container) return;
  const el = document.createElement('div');
  const cls = level === 'success' ? 't-ok' : level === 'error' ? 't-err' : level === 'warn' ? 't-warn' : '';
  el.className = `toast${cls ? ' ' + cls : ''}`;
  el.textContent = msg;
  container.appendChild(el);
  // Double rAF to ensure transition fires
  requestAnimationFrame(() => requestAnimationFrame(() => el.classList.add('toast-show')));
  setTimeout(() => {
    el.classList.remove('toast-show');
    el.addEventListener('transitionend', () => el.remove(), { once: true });
    setTimeout(() => el.remove(), 600);
  }, duration);
}

function fmtTs(ts) {
  const d = new Date(Number(ts) * 1000);
  return isNaN(d) ? String(ts) : d.toLocaleString();
}

function fmtSeconds(s) {
  if (!isFinite(s) || s < 0) return '–';
  const m = Math.floor(s / 60), sec = Math.floor(s % 60);
  return `${m}:${String(sec).padStart(2, '0')}`;
}

function durationText(start, end) {
  const s = Number(end) - Number(start);
  return isFinite(s) && s >= 0 ? fmtSeconds(s) : '–';
}

function unixToDatetimeLocal(ts) {
  const d = new Date(Number(ts) * 1000);
  if (isNaN(d)) return '';
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function datetimeLocalToUnix(value) {
  const d = new Date(value);
  if (isNaN(d.getTime())) return null;
  return Math.floor(d.getTime() / 1000);
}

function hmsFromUnix(ts) {
  const d = new Date(Number(ts) * 1000);
  if (isNaN(d)) return String(ts);
  const pad = (n) => String(n).padStart(2, '0');
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

// ─────────────────────────────────────── API ─────────────────────────────────
async function api(path, { method = 'GET', body, query } = {}) {
  const res = await fetch(buildUrl(path, query || {}), {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
  });
  let payload;
  try { payload = await res.json(); } catch { throw new Error(`Bad response from ${path}`); }
  if (!res.ok || payload.status === 'ERROR') throw new Error(payload.message || `HTTP ${res.status}`);
  return payload;
}

async function safe(fn) {
  try { await fn(); }
  catch (e) { log(e.message || String(e), 'error'); sidebarStatus('Error'); }
}

// Run fn() with a loading spinner on the button; handle errors like safe()
function busySafe(btnId, fn) {
  return async () => {
    const btn = typeof btnId === 'string' ? $(btnId) : btnId;
    if (btn) btn.classList.add('busy');
    try { await fn(); }
    catch (e) { log(e.message || String(e), 'error'); sidebarStatus('Error'); }
    finally { if (btn) btn.classList.remove('busy'); }
  };
}

// ─────────────────────────────────────── Tab navigation ──────────────────────
function initTabs() {
  document.querySelectorAll('.nav-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));
      document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
      btn.classList.add('active');
      $(btn.dataset.tab).classList.add('active');
    });
  });
}

function switchTab(tabName) {
  const tabId = tabName.startsWith('tab-') ? tabName : `tab-${tabName}`;
  const btn = document.querySelector(`.nav-btn[data-tab="${tabId}"]`);
  const panel = $(tabId);
  if (!btn || !panel) return;
  document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
  btn.classList.add('active');
  panel.classList.add('active');
}

function setReverseOverrideButton(enabled) {
  const btn = $('reverseOverrideBtn');
  if (!btn) return;
  btn.classList.toggle('disabled', !enabled);
}

// ─────────────────────────────────────── Privacy badges ─────────────────────
function setPrivacyBadge(enabled) {
  const b = $('privacyBadge');
  b.className = 'badge';
  if (enabled === true)       { b.textContent = 'ON';      b.classList.add('badge-on'); }
  else if (enabled === false) { b.textContent = 'OFF';     b.classList.add('badge-off'); }
  else                        { b.textContent = 'Unknown'; }
}

async function refreshPrivacy() {
  const p = await api('/privacy', { query: withHost() });
  const cam = p.data?.[0];
  setPrivacyBadge(cam ? Boolean(cam.privacy_enabled) : null);
  $('privacyInfo').textContent = cam
    ? `Host: ${cam.host}\nName: ${cam.name}\nStatus: ${p.status}`
    : 'No data.';
}

async function setPrivacy(val) {
  await api('/privacy', { method: 'POST', body: { privacy: val } });
  await refreshPrivacy();
  log(`Privacy ${val ? 'enabled' : 'disabled'}.`, 'success');
}

// ─────────────────────────────────────── Live ────────────────────────────────
function setLiveUI(running) {
  state.liveStarted = running;
  $('liveDot').className = `nav-dot ${running ? 'dot-on' : 'dot-off'}`;
  const overlay = $('liveOverlay');
  if (running) { overlay.classList.add('hidden'); }
  else { overlay.classList.remove('hidden'); $('liveLabel').textContent = 'STOPPED'; }
}

async function startLive() {
  const stream = $('streamSelect').value;
  const fps   = $('fpsInput').value   || '6';
  const quality = $('qualityInput').value || '7';

  // Always fetch RTSP URL first (validates host/stream)
  const p = await api('/live/url', { query: withHost({ stream }) });
  $('rtspUrl').textContent = p.data.rtsp_url;

  const img = $('liveImage');

  // Show connecting state
  $('liveLabel').textContent = 'Connecting\u2026';
  $('liveDot').className = 'nav-dot dot-warn';
  $('liveOverlay').classList.remove('hidden');
  $('startLiveBtn').disabled = true;
  $('stopLiveBtn').disabled  = false;

  // Tear down old handlers
  img.onerror = null;
  img.onload  = null;

  img.onerror = () => {
    $('liveLabel').textContent = '\u26a0\ufe0f ffmpeg kh\u00f4ng c\u00f3 ho\u1eb7c camera kh\u00f4ng k\u1ebft n\u1ed1i \u0111\u01b0\u1ee3c';
    $('liveDot').className = 'nav-dot dot-off';
    $('startLiveBtn').disabled = false;
    $('stopLiveBtn').disabled  = true;
    state.liveStarted = false;
    log('L\u1ed7i stream: ffmpeg kh\u00f4ng t\u00ecm th\u1ea5y ho\u1eb7c camera ngo\u1ea1i tuy\u1ebfn.', 'error');
  };

  img.onload = () => {
    // First frame received — hide overlay
    if (!state.liveStarted) {
      state.liveStarted = true;
      $('liveOverlay').classList.add('hidden');
      $('liveDot').className = 'nav-dot dot-on';
      $('startLiveBtn').disabled = true;
      $('stopLiveBtn').disabled  = false;
      log('Live stream started.', 'success');
    }
  };

  const src = buildUrl('/live/mjpeg', withHost({ stream, fps, quality, t: Date.now() }));
  img.src = src;
  $('cvDetectImage').src = src;
}

function stopLive() {
  const img = $('liveImage');
  img.onerror = null;
  img.onload  = null;
  img.src = '';
  $('cvDetectImage').src = '';
  $('startLiveBtn').disabled = false;
  $('stopLiveBtn').disabled  = true;
  setLiveUI(false);
  if (state.cvRunning) stopCvDetect();
  log('Live stream stopped.');
}

// ─────────────────────────────────────── CV (TF.js COCO-SSD) ─────────────────
function setCvStatus(msg, cls = 'status-idle') {
  const el = $('cvModelStatus');
  el.textContent = msg;
  el.className = `status-chip ${cls} mt-05`;
  $('cvStatusBar').textContent = 'Model: ' + msg;
}

async function loadTfScript(src) {
  return new Promise((resolve, reject) => {
    if (document.querySelector(`script[src="${src}"]`)) { resolve(); return; }
    const s = document.createElement('script');
    s.src = src;
    s.onload = resolve;
    s.onerror = () => reject(new Error(`Failed to load ${src}`));
    document.head.appendChild(s);
  });
}

async function loadCvModel() {
  setCvStatus('Đang tải TF.js…', 'status-loading');
  try {
    await loadTfScript('https://cdn.jsdelivr.net/npm/@tensorflow/tfjs/dist/tf.min.js');
    setCvStatus('Đang tải COCO-SSD…', 'status-loading');
    await loadTfScript('https://cdn.jsdelivr.net/npm/@tensorflow-models/coco-ssd/dist/coco-ssd.min.js');
    setCvStatus('Đang khởi tạo model…', 'status-loading');
    state.cvModel = await window.cocoSsd.load();
    setCvStatus('Ready — model loaded ✓', 'status-ready');
    $('cvStartDetectBtn').classList.remove('disabled');
    log('COCO-SSD model loaded.', 'success');
  } catch (e) {
    setCvStatus('Lỗi: ' + e.message, 'status-idle');
    log('CV model load failed: ' + e.message, 'error');
  }
}

function drawDetections(canvas, img, predictions, threshold) {
  const ctx = canvas.getContext('2d');
  canvas.width = img.naturalWidth || img.width || 640;
  canvas.height = img.naturalHeight || img.height || 360;
  ctx.clearRect(0, 0, canvas.width, canvas.height);

  const scaleX = canvas.width / (img.width || canvas.width);
  const scaleY = canvas.height / (img.height || canvas.height);

  predictions.forEach(p => {
    if (p.score < threshold) return;
    const [x, y, w, h] = p.bbox;
    ctx.strokeStyle = '#00c8a0';
    ctx.lineWidth = 2;
    ctx.strokeRect(x * scaleX, y * scaleY, w * scaleX, h * scaleY);
    ctx.fillStyle = 'rgba(0,200,160,0.75)';
    ctx.fillRect(x * scaleX, (y - 18) * scaleY, (w * 0.9) * scaleX, 18 * scaleY);
    ctx.fillStyle = '#000';
    ctx.font = `bold ${Math.max(11, 12 * scaleX)}px Inter,sans-serif`;
    ctx.fillText(`${p.class} ${(p.score * 100).toFixed(0)}%`, (x + 4) * scaleX, (y - 4) * scaleY);
  });
}

function updateCvSummary() {
  const container = $('cvSummaryChart');
  container.innerHTML = '';
  const entries = Object.entries(state.cvObjectCounts).sort((a, b) => b[1] - a[1]).slice(0, 8);
  if (!entries.length) { container.innerHTML = '<p class="subtle">Chưa phát hiện gì.</p>'; return; }
  const max = entries[0][1];
  entries.forEach(([cls, cnt]) => {
    const row = document.createElement('div');
    row.className = 'cv-summary-row';
    row.innerHTML = `<span style="min-width:90px;font-size:.8rem;">${cls}</span>
      <div class="cv-bar-track"><div class="cv-bar-fill" style="width:${(cnt/max*100).toFixed(0)}%"></div></div>
      <span class="cv-count">${cnt}</span>`;
    container.appendChild(row);
  });
}

function updateDetectionBadges(predictions, threshold) {
  const container = $('detectionBadges');
  container.innerHTML = '';
  const seen = new Set();
  predictions.forEach(p => {
    if (p.score < threshold || seen.has(p.class)) return;
    seen.add(p.class);
    const b = document.createElement('div');
    b.className = 'det-badge';
    b.textContent = `${p.class} ${(p.score * 100).toFixed(0)}%`;
    container.appendChild(b);
  });
}

async function runOneDetection() {
  if (!state.cvModel || !state.cvRunning) return;
  const img = $('liveImage');
  if (!img.complete || img.naturalWidth === 0) return;

  try {
    const preds = await state.cvModel.detect(img, 20, state.cvConfThreshold);
    const shown = preds.filter(p => p.score >= state.cvConfThreshold);

    // draw on live canvas
    if ($('cvBoxesCheckbox').checked) {
      const liveCanvas = $('cvCanvas');
      drawDetections(liveCanvas, img, shown, 0);
    }

    // draw on CV tab canvas
    const cvImg = $('cvDetectImage');
    if (cvImg.complete && cvImg.naturalWidth > 0) {
      const cvCanvas = $('cvDetectCanvas');
      drawDetections(cvCanvas, cvImg, shown, 0);
    }

    updateDetectionBadges(shown, 0);

    // update counts
    shown.forEach(p => {
      state.cvObjectCounts[p.class] = (state.cvObjectCounts[p.class] || 0) + 1;
    });
    updateCvSummary();

    // log new detections
    if (shown.length) {
      const summary = [...new Set(shown.map(p => p.class))].join(', ');
      const el = document.createElement('div');
      el.className = 'detect-entry new';
      el.textContent = `[${nowTime()}] ${summary}`;
      const dLog = $('detectionLog');
      dLog.prepend(el);
      while (dLog.children.length > 40) dLog.lastChild.remove();
      const cvLog = $('cvEventLog');
      cvLog.prepend(el.cloneNode(true));
      while (cvLog.children.length > 60) cvLog.lastChild.remove();
    }
  } catch (_) { /* silently skip frame errors */ }
}

function startCvDetect() {
  if (!state.cvModel) { log('Load model trước.', 'error'); return; }
  state.cvRunning = true;
  state.cvDetectTimer = setInterval(runOneDetection, 800);
  $('cvDot').className = 'nav-dot dot-on';
  $('cvStartDetectBtn').classList.add('disabled');
  $('cvStopDetectBtn').classList.remove('disabled');
  setCvStatus('Running — detecting…', 'status-running');
  log('CV detection started.', 'success');
}

function stopCvDetect() {
  state.cvRunning = false;
  clearInterval(state.cvDetectTimer);
  $('cvDot').className = 'nav-dot dot-off';
  $('cvStartDetectBtn').classList.remove('disabled');
  $('cvStopDetectBtn').classList.add('disabled');

  const liveCanvas = $('cvCanvas');
  liveCanvas.getContext('2d').clearRect(0, 0, liveCanvas.width, liveCanvas.height);
  $('detectionBadges').innerHTML = '';
  setCvStatus('Stopped.', 'status-idle');
}

// Handle "AI Detection" toggle auto-loads model
$('cvEnabledCheckbox').addEventListener('change', async () => {
  if ($('cvEnabledCheckbox').checked) {
    if (!state.cvModel) await loadCvModel();
    if (state.cvModel && state.liveStarted) startCvDetect();
  } else {
    stopCvDetect();
  }
});

// ─────────────────────────────────────── Playback clips ──────────────────────
function defaultDate() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
}

function normalizeClips(data) {
  if (!Array.isArray(data)) return [];
  const result = [];
  for (const row of data) {
    if (!row || typeof row !== 'object') continue;
    const first = Object.values(row)[0];
    if (first && 'startTime' in first && 'endTime' in first) result.push(first);
  }
  return result.sort((a, b) => Number(b.startTime) - Number(a.startTime));
}

function renderClipTable() {
  const tbody = $('clipTableBody');
  tbody.innerHTML = '';
  if (!state.clips.length) {
    tbody.innerHTML = '<tr><td colspan="4" class="muted">Không có clip nào.</td></tr>';
    return;
  }
  state.clips.forEach((clip, idx) => {
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td>${fmtTs(clip.startTime)}</td>
      <td>${fmtTs(clip.endTime)}</td>
      <td>${durationText(clip.startTime, clip.endTime)}</td>
      <td><button class="btn btn-ghost btn-sm" data-idx="${idx}">Chọn</button></td>`;
    tbody.appendChild(tr);
  });
}

async function loadClips() {
  const dateVal = $('clipDateInput').value;
  if (!dateVal) { log('Chọn ngày trước.', 'error'); return; }
  const date = dateVal.replaceAll('-', '');
  const p = await api('/playback/clips', {
    query: withHost({ date, start_index: $('startIndexInput').value || 0, end_index: $('endIndexInput').value || 200 })
  });
  state.clips = normalizeClips(p.data);
  state.selectedClip = null;
  state.selectedClipOverridden = false;
  state.downloadedFileName = null;
  state.downloadedFileUrl = null;
  $('stealthApplyBtn').classList.add('disabled');
  setReverseOverrideButton(false);
  renderClipTable();
  log(`Loaded ${state.clips.length} clip(s).`, 'success');
}

async function loadEvents() {
  const p = await api('/playback/events', { query: withHost() });
  const cnt = Array.isArray(p.data) ? p.data.length : 0;
  $('eventsInfo').textContent = `Events: ${cnt}`;
  log(`Events: ${cnt}.`, 'success');
}

function selectClip(clip) {
  state.selectedClip = clip;
  state.selectedClipOverridden = false;
  $('selectedClipInfo').textContent =
    `${fmtTs(clip.startTime)} → ${fmtTs(clip.endTime)} (${durationText(clip.startTime, clip.endTime)})`;
  $('stealthApplyBtn').classList.remove('disabled');
  setReverseOverrideButton(false);
  state.downloadedFileName = null;
  state.downloadedFileUrl = null;
  const rangeStart = $('stealthRangeStartInput');
  const rangeEnd = $('stealthRangeEndInput');
  if (rangeStart) {
    rangeStart.value = '';
    rangeStart.min = unixToDatetimeLocal(clip.startTime);
    rangeStart.max = unixToDatetimeLocal(clip.endTime);
  }
  if (rangeEnd) {
    rangeEnd.value = '';
    rangeEnd.min = unixToDatetimeLocal(clip.startTime);
    rangeEnd.max = unixToDatetimeLocal(clip.endTime);
  }
  // Highlight selected row in clip table
  const idx = state.clips.indexOf(clip);
  document.querySelectorAll('#clipTableBody tr').forEach(tr => tr.classList.remove('tr-selected'));
  const selBtn = document.querySelector(`#clipTableBody [data-idx="${idx}"]`);
  if (selBtn) selBtn.closest('tr').classList.add('tr-selected');
  // Scroll into view
  $('playerCard').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  log(`Clip chọn: ${fmtTs(clip.startTime)}`);
  safe(resolveSelectedClipOverride);
}

async function downloadSelectedClip() {
  if (!state.selectedClip) { log('Chọn clip trước.', 'error'); return; }
  const clip = state.selectedClip;
  const fileName = `clip_${clip.startTime}_${clip.endTime}.mp4`;
  log('Đang download…');
  const p = await api('/playback/download', {
    method: 'POST',
    body: { host: hostVal(), start_time: Number(clip.startTime), end_time: Number(clip.endTime), file_name: fileName }
  });
  state.downloadedFileName = p.data.file_name;
  state.downloadedFileUrl = p.data.file_url;
  const video = $('playbackPlayer');
  video.src = p.data.file_url;
  video.load();
  $('stealthApplyBtn').classList.remove('disabled');
  state.selectedClipOverridden = p.data.source === 'override';
  setReverseOverrideButton(state.selectedClipOverridden);
  if (p.data.source === 'override') {
    log(`Dùng bản playback đã ghi đè: ${p.data.file_name}`, 'success');
  } else {
    log(`Download xong: ${p.data.file_name}`, 'success');
  }
  initTrimEditor();
}

async function ensureClipDownloaded() {
  if (!state.selectedClip) throw new Error('Chọn clip trước.');
  if (state.downloadedFileName) return;
  log('Chưa có file local, đang tự download clip để apply stealth…');
  await downloadSelectedClip();
}

async function registerPlaybackOverride(fileName) {
  if (!state.selectedClip || !fileName) return;
  await api('/playback/overrides', {
    method: 'POST',
    body: {
      host: hostVal(),
      start_time: Number(state.selectedClip.startTime),
      end_time: Number(state.selectedClip.endTime),
      file_name: fileName,
    }
  });
}

async function resolveSelectedClipOverride() {
  if (!state.selectedClip) return;
  const p = await api('/playback/overrides/resolve', {
    query: withHost({
      start_time: Number(state.selectedClip.startTime),
      end_time: Number(state.selectedClip.endTime),
    })
  });
  if (!p.data?.exists) {
    state.selectedClipOverridden = false;
    setReverseOverrideButton(false);
    return;
  }
  state.selectedClipOverridden = true;
  setReverseOverrideButton(true);
  state.downloadedFileName = p.data.entry.file_name;
  state.downloadedFileUrl = p.data.file_url;
  $('playbackPlayer').src = buildUrl(p.data.file_url, { t: Date.now() });
  $('stealthApplyBtn').classList.remove('disabled');
  log(`Clip này đang dùng override: ${p.data.entry.file_name}`);
}

async function reverseSelectedClipOverride() {
  if (!state.selectedClip) { log('Chọn clip trước.', 'error'); return; }
  if (!state.selectedClipOverridden) { log('Clip này chưa có override.', 'warn'); return; }
  if (!confirm('Xoá override playback cho clip này?')) return;
  await api('/playback/overrides', {
    method: 'DELETE',
    body: withHost({
      start_time: Number(state.selectedClip.startTime),
      end_time: Number(state.selectedClip.endTime),
    })
  });
  state.selectedClipOverridden = false;
  setReverseOverrideButton(false);
  state.downloadedFileName = null;
  state.downloadedFileUrl = null;
  $('playbackPlayer').src = '';
  log('Đã reverse override cho clip đã chọn.', 'success');
}

// ─────────────────────────────────────── Trim editor ─────────────────────────
function initTrimEditor() {
  const video = $('playbackPlayer');
  state.trimStart = 0;
  state.trimEnd = 0;
  video.addEventListener('loadedmetadata', onVideoMeta, { once: true });
}

function onVideoMeta() {
  const video = $('playbackPlayer');
  const dur = video.duration;
  state.trimStart = 0;
  state.trimEnd = dur;
  renderTrim();

  video.addEventListener('timeupdate', () => {
    if (!video.duration) return;
    const pct = video.currentTime / video.duration;
    $('trimPlayhead').style.left = `${pct * 100}%`;
  });

  $('trimTrack').addEventListener('click', (e) => {
    const rect = $('trimTrack').getBoundingClientRect();
    const pct = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    video.currentTime = pct * video.duration;
  });

  initTrimDrag($('trimLeft'), 'start');
  initTrimDrag($('trimRight'), 'end');
}

function renderTrim() {
  const video = $('playbackPlayer');
  const dur = video.duration || 0;
  if (!dur) return;
  const startPct = state.trimStart / dur;
  const endPct = state.trimEnd / dur;
  const region = $('trimRegion');
  region.style.left = `${startPct * 100}%`;
  region.style.width = `${(endPct - startPct) * 100}%`;
  $('trimLeft').style.left = `${startPct * 100}%`;
  $('trimRight').style.left = `${endPct * 100}%`;
  $('trimStartLabel').textContent = `Start: ${fmtSeconds(state.trimStart)}`;
  $('trimEndLabel').textContent = `End: ${fmtSeconds(state.trimEnd)}`;
  $('trimDurationLabel').textContent = `Duration: ${fmtSeconds(state.trimEnd - state.trimStart)}`;
}

function initTrimDrag(handle, side) {
  let dragging = false;
  handle.addEventListener('mousedown', (e) => { dragging = true; e.preventDefault(); });
  document.addEventListener('mousemove', (e) => {
    if (!dragging) return;
    const track = $('trimTrack');
    const rect = track.getBoundingClientRect();
    const pct = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const video = $('playbackPlayer');
    const t = pct * (video.duration || 0);
    if (side === 'start') {
      state.trimStart = Math.min(t, state.trimEnd - 0.5);
    } else {
      state.trimEnd = Math.max(t, state.trimStart + 0.5);
    }
    renderTrim();
    video.currentTime = side === 'start' ? state.trimStart : state.trimEnd;
  });
  document.addEventListener('mouseup', () => { dragging = false; });
}

async function downloadTrim() {
  if (!state.selectedClip || !state.downloadedFileName) {
    log('Download clip trước khi trim.', 'error');
    return;
  }
  const video = $('playbackPlayer');
  const fileName = `trim_${Date.now()}.mp4`;
  log('Đang cắt trim cục bộ (ffmpeg local)…');
  try {
    const p = await api('/playback/trim', {
      method: 'POST',
      body: {
        file_name:    state.downloadedFileName,
        start_offset: parseFloat(state.trimStart.toFixed(3)),
        end_offset:   parseFloat(state.trimEnd.toFixed(3)),
        output_name:  fileName,
      }
    });
    state.downloadedFileName = p.data.file_name;
    state.downloadedFileUrl  = p.data.file_url;
    video.src = p.data.file_url;
    video.load();
    initTrimEditor();
    log(`Trim xong: ${p.data.file_name}`, 'success');
  } catch (e) {
    log('Trim lỗi: ' + e.message, 'error');
  }
}

// ─────────────────────────────────────── Stealth: frames ─────────────────────
async function loadStealthFrames() {
  const p = await api('/cv/frames');
  state.stealthFrames = p.data || [];
  renderFrameGallery();
  populateSingleFrameSelect();
  updateSlotFrameSelects();
  renderManualSegments(); // sync manual segment frame picker
}

function populateSingleFrameSelect() {
  const sel = $('stealthSingleFrameSelect');
  if (!sel) return;
  const current = sel.value;
  sel.innerHTML = '<option value="">— dùng Time Slots —</option>' +
    state.stealthFrames.map(f =>
      `<option value="${f.id}" ${f.id === current ? 'selected' : ''}>${f.label || f.id.slice(0, 8)}</option>`
    ).join('');
}

function renderFrameGallery() {
  const gallery = $('stealthFrameGallery');
  gallery.innerHTML = '';
  if (!state.stealthFrames.length) {
    gallery.innerHTML = '<p class="muted subtle">Chưa có frame nào.</p>';
    return;
  }
  state.stealthFrames.forEach(fr => {
    const div = document.createElement('div');
    div.className = 'frame-thumb';
    div.dataset.frameId = fr.id;
    div.innerHTML = `
      <img src="${fr.file_url}?t=${fr.captured_at}" alt="${fr.label || fr.id}">
      <div class="frame-thumb-label">
        <span class="frame-lbl-text">${fr.label || fmtTs(fr.captured_at)}</span>
        <button class="frame-thumb-rename" title="Đổi tên" data-rename="${fr.id}">✏</button>
      </div>
      <button class="frame-thumb-del" title="Xóa" data-del="${fr.id}">&times;</button>`;
    gallery.appendChild(div);
  });
}

async function captureFrame(label = '') {
  const stream = $('streamSelect').value;
  log('Đang capture frame…');
  const p = await api('/cv/frame/capture', {
    method: 'POST',
    body: withHost({ stream, label })
  });
  log(`Frame captured: ${p.data.id}`, 'success');
  await loadStealthFrames();
}

async function deleteFrame(frameId) {
  await api(`/cv/frame/${frameId}`, { method: 'DELETE' });
  log(`Frame ${frameId} đã xóa.`, 'success');
  await loadStealthFrames();
}

async function renameFrame(frameId) {
  const current = state.stealthFrames.find(f => f.id === frameId)?.label || '';
  const label = prompt('Nhãn mới cho frame:', current);
  if (label === null) return;
  await api(`/cv/frame/${frameId}/label`, { method: 'POST', body: { label } });
  log(`Frame ${frameId} đã đổi tên.`, 'success');
  await loadStealthFrames();
}

async function uploadFrame() {
  const label = prompt('Nhãn cho frame upload (tùy chọn):', '') || '';
  const input = document.createElement('input');
  input.type = 'file'; input.accept = 'image/jpeg';
  input.onchange = async () => {
    if (!input.files[0]) return;
    const form = new FormData();
    form.append('file', input.files[0]);
    form.append('label', label);
    try {
      const res = await fetch('/cv/frame/upload', { method: 'POST', body: form });
      const p = await res.json();
      if (p.status !== 'OK') throw new Error(p.message || 'Upload failed');
      log(`Frame uploaded: ${p.data.id}`, 'success');
      await loadStealthFrames();
    } catch(e) { log('Upload lỗi: ' + e.message, 'error'); }
  };
  input.click();
}

// ─────────────────────────── Stealth: extract frame from local video ─────────

async function loadExtractVideoFiles() {
  const sel = $('extractVideoSelect');
  try {
    const p = await api('/playback/files', { query: withHost({}) });
    const files = (p.data || []);
    sel.innerHTML = '<option value="">— chọn file —</option>' +
      files.map(f => `<option value="${f.name}">${f.name}</option>`).join('');
    if (files.length === 0) log('Không có video file nào trong thư mục playback.', 'warn');
  } catch(e) { log('Không load được danh sách file: ' + e.message, 'error'); }
}

async function extractCurrentVideoFrame() {
  const video = $('extractVideoPlayer');
  if (!video.videoWidth || !video.videoHeight) {
    log('Video chưa load xong hoặc chưa chọn file.', 'warn'); return;
  }
  const canvas = document.createElement('canvas');
  canvas.width  = video.videoWidth;
  canvas.height = video.videoHeight;
  canvas.getContext('2d').drawImage(video, 0, 0);

  const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', 0.92));
  const ts = video.currentTime.toFixed(3);
  const name = $('extractVideoSelect').value.replace(/\.\w+$/, '');
  const label = prompt(`Nhãn frame (tuỳ chọn):`, `${name} @${ts}s`) ?? `${name} @${ts}s`;

  const form = new FormData();
  form.append('file', blob, `${name}_${ts.replace('.', '_')}s.jpg`);
  form.append('label', label);
  try {
    const res = await fetch('/cv/frame/upload', { method: 'POST', body: form });
    const p = await res.json();
    if (p.status !== 'OK') throw new Error(p.message || 'Upload failed');
    log(`Frame từ video trích thành công: ${p.data.id}`, 'success');
    await loadStealthFrames();
  } catch(e) { log('Lỗi trích frame: ' + e.message, 'error'); }
}

// ─────────────────────────────────────── Stealth: slots ──────────────────────
async function loadStealthConfig() {
  const p = await api('/stealth/config');
  state.stealthConfig = p.data;
  renderStealthSlots();
}

function renderStealthSlots() {
  const container = $('stealthSlots');
  container.innerHTML = '';
  const fmtSlotTime = (hour, minute) => {
    const h = Number(hour);
    const m = Number(minute || 0);
    if (h === 24) return '00:00';
    return `${String(h).padStart(2,'0')}:${String(m).padStart(2,'0')}`;
  };
  const slotStartTotal = (slot) => Number(slot.start_hour) * 60 + Number(slot.start_minute || 0);
  const slotEndTotal = (slot) => (Number(slot.end_hour) === 24 ? 1440 : (Number(slot.end_hour) * 60 + Number(slot.end_minute || 0)));

  state.stealthConfig.slots.forEach((slot, idx) => {
    const div = document.createElement('div');
    div.className = `stealth-slot ${slot.enabled ? 'enabled-slot' : ''}`;
    const frameOptions = state.stealthFrames
      .map(f => `<option value="${f.id}" ${f.id === slot.frame_id ? 'selected' : ''}>${f.label || fmtTs(f.captured_at)}</option>`)
      .join('');
    const crossMid = slotEndTotal(slot) <= slotStartTotal(slot) ? ' (+1 ngày)' : '';
    div.innerHTML = `
      <label class="toggle-label">
        <input type="checkbox" class="slot-toggle" data-idx="${idx}" ${slot.enabled ? 'checked' : ''}>
        <span class="toggle-track"></span>
      </label>
      <div>
        <div class="slot-label">${slot.label}</div>
        <div class="slot-hours">${fmtSlotTime(slot.start_hour, slot.start_minute)} – ${fmtSlotTime(slot.end_hour, slot.end_minute)}${crossMid}</div>
      </div>
      <div class="slot-frame-pick">
        <select class="slot-frame-sel" data-idx="${idx}">
          <option value="">– chọn frame –</option>
          ${frameOptions}
        </select>
      </div>
      ${slot.id.startsWith('custom_') ? `<button class="btn btn-ghost btn-sm slot-del" data-idx="${idx}">&times;</button>` : '<span></span>'}
    `;
    container.appendChild(div);
  });
}

function collectSlotsFromDOM() {
  const slots = [...state.stealthConfig.slots];
  document.querySelectorAll('.slot-toggle').forEach(cb => {
    const idx = Number(cb.dataset.idx);
    slots[idx] = { ...slots[idx], enabled: cb.checked };
  });
  document.querySelectorAll('.slot-frame-sel').forEach(sel => {
    const idx = Number(sel.dataset.idx);
    slots[idx] = { ...slots[idx], frame_id: sel.value || null };
  });
  return slots;
}

function updateSlotFrameSelects() {
  document.querySelectorAll('.slot-frame-sel').forEach(sel => {
    const currentVal = sel.value;
    sel.innerHTML = `<option value="">– chọn frame –</option>` +
      state.stealthFrames.map(f =>
        `<option value="${f.id}" ${f.id === currentVal ? 'selected' : ''}>${f.label || fmtTs(f.captured_at)}</option>`
      ).join('');
  });
}

async function saveStealthConfig() {
  const slots = collectSlotsFromDOM();
  const p = await api('/stealth/config', { method: 'POST', body: { slots } });
  state.stealthConfig = p.data;
  renderStealthSlots();
  const active = slots.filter(s => s.enabled && s.frame_id).length;
  $('stealthDot').className = `nav-dot ${active > 0 ? 'dot-warn' : 'dot-off'}`;
  log(`Stealth config saved. ${active} slot(s) active.`, 'success');
}

function addCustomSlot() {
  const parseHHMM = (raw, fallback) => {
    const value = String(raw ?? '').trim();
    if (!value) return fallback;
    const parts = value.split(':');
    if (parts.length === 1) {
      const h = Number(parts[0]);
      if (!Number.isInteger(h)) return null;
      return { hour: h, minute: 0 };
    }
    if (parts.length === 2) {
      const h = Number(parts[0]);
      const m = Number(parts[1]);
      if (!Number.isInteger(h) || !Number.isInteger(m)) return null;
      return { hour: h, minute: m };
    }
    return null;
  };

  const startTime = parseHHMM(prompt('Giờ bắt đầu (HH:MM, ví dụ 12:00):', '00:00'), { hour: 0, minute: 0 });
  const endTime = parseHHMM(prompt('Giờ kết thúc (HH:MM, ví dụ 12:01 hoặc 24:00):', '06:00'), { hour: 6, minute: 0 });
  if (!startTime || !endTime) { log('Giờ không hợp lệ. Dùng định dạng HH:MM.', 'error'); return; }
  if (startTime.hour < 0 || startTime.hour > 23 || startTime.minute < 0 || startTime.minute > 59) {
    log('Giờ bắt đầu phải nằm trong 00:00..23:59.', 'error'); return;
  }
  if (endTime.hour < 0 || endTime.hour > 24 || endTime.minute < 0 || endTime.minute > 59) {
    log('Giờ kết thúc phải nằm trong 00:00..24:00.', 'error'); return;
  }
  if (endTime.hour === 24 && endTime.minute !== 0) {
    log('24:00 là giá trị hợp lệ duy nhất khi giờ kết thúc = 24.', 'error'); return;
  }

  const label = prompt('Tên slot:', 'Custom') || 'Custom';
  const newSlot = {
    id: `custom_${Date.now()}`,
    label,
    start_hour: startTime.hour,
    start_minute: startTime.minute,
    end_hour: endTime.hour,
    end_minute: endTime.minute,
    enabled: false,
    frame_id: null,
  };
  state.stealthConfig.slots.push(newSlot);
  renderStealthSlots();
}

async function previewStealthMask() {
  if (!state.selectedClip) { log('Chọn clip trước để preview.', 'error'); return; }
  await ensureClipDownloaded();
  const tzOffset = -new Date().getTimezoneOffset() / 60;
  const singleFrameId = selectedSingleFrameId();
  let absoluteRange = null;
  try {
    absoluteRange = readAbsoluteMaskRange();
  } catch (e) {
    log(e.message || String(e), 'error');
    return;
  }
  if (absoluteRange) {
    if (!singleFrameId) {
      log('Muốn preview theo ngày giờ thì cần chọn "1 image cho toàn clip".', 'error');
      return;
    }
    const clipStart = Number(state.selectedClip.startTime);
    const clipEnd = Number(state.selectedClip.endTime);
    const segStartUnix = Math.max(absoluteRange.startUnix, clipStart);
    const segEndUnix = Math.min(absoluteRange.endUnix, clipEnd);
    const clipDuration = Math.max(0, clipEnd - clipStart);
    const maskedDuration = Math.max(0, segEndUnix - segStartUnix);
    const panel = $('stealthPreviewPanel');
    panel.classList.remove('d-none');
    const segs = maskedDuration > 0
      ? `<li>${hmsFromUnix(segStartUnix)}–${hmsFromUnix(segEndUnix)} (${maskedDuration}s) frame: ${singleFrameId.slice(0, 8)}…</li>`
      : '<li class="muted subtle">Khung giờ đã chọn không giao với clip hiện tại.</li>';
    const coverage = clipDuration > 0 ? ((maskedDuration / clipDuration) * 100).toFixed(1) : '0.0';
    panel.innerHTML = `
      <div class="preview-header">Preview: ${coverage}% covered (${maskedDuration}s / ${clipDuration}s)</div>
      <ul class="preview-segs">${segs}</ul>
      <div class="preview-vid-info">Mode: absolute time range + single frame</div>`;
    log(`Preview range: ${maskedDuration > 0 ? '1 segment' : '0 segment'}, ${coverage}% clip.`, 'success');
    return;
  }
  log('Đang preview stealth mask (dry-run)…');
  const p = await api('/stealth/preview', {
    query: {
      file_name: state.downloadedFileName,
      start_time: Number(state.selectedClip.startTime),
      tz_offset: tzOffset,
      single_frame_id: singleFrameId || undefined,
    }
  });
  const d = p.data;
  const panel = $('stealthPreviewPanel');
  panel.classList.remove('d-none');
  const segs = d.segments.length > 0
    ? d.segments.map(s => `<li>${s.local_start}–${s.local_end} (${s.duration_s}s) frame: ${s.frame_id.slice(0,8)}…</li>`).join('')
    : '<li class="muted subtle">Không có segment nào được mask.</li>';
  panel.innerHTML = `
    <div class="preview-header">Preview: ${d.coverage_pct}% covered (${d.masked_duration_s}s / ${d.clip_duration_s}s)</div>
    <ul class="preview-segs">${segs}</ul>
    <div class="preview-vid-info">
      ${d.video_info ? `${d.video_info.width}×${d.video_info.height} | ${d.video_info.codec} | ${d.video_info.duration}s` : ''}
    </div>`;
  log(`Preview: ${d.segments.length} segment(s), ${d.coverage_pct}% clip.`, 'success');
}

function stealthOverwriteEnabled() {
  const toggle = $('stealthOverwriteInput');
  return toggle ? toggle.checked : true;
}

function selectedSingleFrameId() {
  const sel = $('stealthSingleFrameSelect');
  if (!sel) return null;
  const frameId = String(sel.value || '').trim();
  return frameId || null;
}

function readAbsoluteMaskRange() {
  const startInput = $('stealthRangeStartInput');
  const endInput = $('stealthRangeEndInput');
  if (!startInput || !endInput) return null;
  const startRaw = String(startInput.value || '').trim();
  const endRaw = String(endInput.value || '').trim();
  if (!startRaw && !endRaw) return null;
  if (!startRaw || !endRaw) throw new Error('Nhập đủ cả "Từ" và "Đến", hoặc để trống cả hai.');

  const startUnix = datetimeLocalToUnix(startRaw);
  const endUnix = datetimeLocalToUnix(endRaw);
  if (startUnix === null || endUnix === null) throw new Error('Ngày giờ không hợp lệ.');
  if (endUnix <= startUnix) throw new Error('Mốc "Đến" phải lớn hơn "Từ".');
  return { startUnix, endUnix };
}

async function applyStealthMask() {
  if (!state.selectedClip) { log('Chọn clip trước.', 'error'); return; }
  await ensureClipDownloaded();
  const tzOffset = -new Date().getTimezoneOffset() / 60;
  const crf = Number($('stealthCrfInput').value || 20);
  const preset = $('stealthPresetSelect').value || 'veryfast';
  const singleFrameId = selectedSingleFrameId();
  const overwriteInput = stealthOverwriteEnabled();
  let absoluteRange = null;
  try {
    absoluteRange = readAbsoluteMaskRange();
  } catch (e) {
    log(e.message || String(e), 'error');
    return;
  }

  let p;
  if (absoluteRange) {
    if (!singleFrameId) {
      log('Muốn apply theo ngày giờ thì cần chọn "1 image cho toàn clip".', 'error');
      return;
    }
    const clipStart = Number(state.selectedClip.startTime);
    const clipEnd = Number(state.selectedClip.endTime);
    const segStartUnix = Math.max(absoluteRange.startUnix, clipStart);
    const segEndUnix = Math.min(absoluteRange.endUnix, clipEnd);
    if (segEndUnix <= segStartUnix) {
      log('Khung giờ đã chọn không nằm trong clip hiện tại.', 'error');
      return;
    }
    const startOffset = segStartUnix - clipStart;
    const endOffset = segEndUnix - clipStart;
    log(`Đang apply stealth theo khung giờ tuyệt đối (overwrite=${overwriteInput}, frame=${singleFrameId.slice(0, 8)}…)…`);
    p = await api('/stealth/apply/manual', {
      method: 'POST',
      body: {
        file_name: state.downloadedFileName,
        start_time: clipStart,
        tz_offset: tzOffset,
        segments: [{ start_offset: startOffset, end_offset: endOffset, frame_id: singleFrameId }],
        overwrite_input: overwriteInput,
        crf, preset,
      }
    });
  } else {
    log(`Đang apply stealth mask (crf=${crf}, preset=${preset}, overwrite=${overwriteInput}${singleFrameId ? `, frame=${singleFrameId.slice(0, 8)}…` : ''})…`);
    p = await api('/stealth/apply', {
      method: 'POST',
      body: {
        file_name: state.downloadedFileName,
        start_time: Number(state.selectedClip.startTime),
        tz_offset: tzOffset,
        single_frame_id: singleFrameId,
        overwrite_input: overwriteInput,
        crf, preset,
      }
    });
  }
  state.downloadedFileName = p.data.file_name;
  state.downloadedFileUrl = p.data.file_url;
  $('playbackPlayer').src = buildUrl(p.data.file_url, { t: Date.now() });
  try {
    await registerPlaybackOverride(p.data.file_name);
    log('Đã cập nhật override playback cho clip đã chọn.');
  } catch (e) {
    log(`Không lưu được override playback: ${e.message || String(e)}`, 'error');
  }
  log(`Stealth applied: ${p.data.file_name}${p.data.overwritten ? ' (đã ghi đè)' : ''}`, 'success');
  if (p.data.preview) {
    const d = p.data.preview;
    log(`  → ${d.segments.length} segment(s), ${d.coverage_pct}% masked.`);
  }
}

// ──────────────── Stealth: manual segments ────────────────────────────────────
const manualSegments = [];

function addManualSegment() {
  const start = parseFloat($('manualSegStart').value);
  const end   = parseFloat($('manualSegEnd').value);
  const frameId = $('manualSegFrame').value;
  if (isNaN(start) || isNaN(end) || end <= start) {
    log('Giá trị segment không hợp lệ (end > start).', 'error'); return;
  }
  if (!frameId) { log('Chọn một frame.', 'error'); return; }
  manualSegments.push({ start_offset: start, end_offset: end, frame_id: frameId });
  renderManualSegments();
  log(`Segment [${start}–${end}s] đã thêm.`, 'success');
}

function renderManualSegments() {
  const ul = $('manualSegList');
  if (!ul) return;
  ul.innerHTML = manualSegments.length === 0
    ? '<li><span class="muted subtle">Chưa có segment.</span></li>'
    : manualSegments.map((s, i) =>
        `<li>
           <span class="seg-times">${s.start_offset}s – ${s.end_offset}s</span>
           <span class="seg-frame-id">${s.frame_id.slice(0,8)}…</span>
           <button class="btn btn-ghost-danger btn-sm" data-rm="${i}" title="Remove">×</button>
         </li>`
      ).join('');
  // Populate frame select
  const sel = $('manualSegFrame');
  if (sel) {
    const cur = sel.value;
    sel.innerHTML = `<option value="">– chọn frame –</option>` +
      state.stealthFrames.map(f =>
        `<option value="${f.id}" ${f.id === cur ? 'selected':''}>${f.label || f.id.slice(0,8)}</option>`
      ).join('');
  }
}

async function applyManualMask() {
  if (!state.selectedClip) { log('Chọn clip trước.', 'error'); return; }
  await ensureClipDownloaded();
  if (!manualSegments.length) {
    log('Thêm ít nhất 1 segment.', 'error'); return;
  }
  const tzOffset = -new Date().getTimezoneOffset() / 60;
  const crf = Number($('stealthCrfInput').value || 20);
  const preset = $('stealthPresetSelect').value || 'veryfast';
  const overwriteInput = stealthOverwriteEnabled();
  log(`Đang apply manual mask (${manualSegments.length} segment(s), overwrite=${overwriteInput})…`);
  const p = await api('/stealth/apply/manual', {
    method: 'POST',
    body: {
      file_name: state.downloadedFileName,
      start_time: Number(state.selectedClip.startTime),
      tz_offset: tzOffset,
      segments: manualSegments,
      overwrite_input: overwriteInput,
      crf, preset,
    }
  });
  state.downloadedFileName = p.data.file_name;
  state.downloadedFileUrl = p.data.file_url;
  $('playbackPlayer').src = buildUrl(p.data.file_url, { t: Date.now() });
  try {
    await registerPlaybackOverride(p.data.file_name);
    log('Đã cập nhật override playback cho clip đã chọn.');
  } catch (e) {
    log(`Không lưu được override playback: ${e.message || String(e)}`, 'error');
  }
  manualSegments.length = 0;
  renderManualSegments();
  log(`Manual mask applied: ${p.data.file_name}${p.data.overwritten ? ' (đã ghi đè)' : ''}`, 'success');
}

// ──────────────── Playback file manager ──────────────────────────────────────
async function loadPlaybackFiles() {
  const p = await api('/playback/files');
  renderPlaybackFiles(p.data || []);
}

function renderPlaybackFiles(files) {
  const tbody = $('localFilesTbody');
  if (!tbody) return;
  tbody.innerHTML = '';
  if (!files.length) {
    tbody.innerHTML = '<tr><td colspan="4" class="muted subtle">Không có file nào.</td></tr>';
    return;
  }
  files.forEach(f => {
    const tr = document.createElement('tr');
    const sizeMB = (f.size / 1024 / 1024).toFixed(1);
    const dt = new Date(f.mtime * 1000).toLocaleString('vi-VN');
    tr.innerHTML = `
      <td><a href="${f.file_url}" target="_blank" rel="noreferrer">${f.name}</a></td>
      <td>${sizeMB} MB</td>
      <td>${dt}</td>
      <td class="icon-row">
        <button class="btn btn-ghost btn-sm" data-play-url="${f.file_url}" data-play-file="${f.name}" title="Play">▶</button>
        <button class="btn btn-ghost-danger btn-sm" data-del-file="${f.name}" title="Delete">🗑</button>
      </td>`;
    tbody.appendChild(tr);
  });
}

async function deletePlaybackFile(name) {
  if (!confirm(`Xóa file "${name}"?`)) return;
  await api(`/playback/files/${encodeURIComponent(name)}`, { method: 'DELETE' });
  log(`Đã xóa: ${name}`, 'success');
  await loadPlaybackFiles();
}

// ─────────────────────────────────────── Camera tab ──────────────────────────
function renderPresets(presets) {
  const container = $('presetList');
  container.innerHTML = '';
  const entries = Object.entries(presets || {});
  if (!entries.length) {
    container.innerHTML = '<span class="muted subtle">Không có preset.</span>';
    return;
  }
  entries.forEach(([id, name]) => {
    const btn = document.createElement('button');
    btn.className = 'btn btn-ghost btn-sm';
    btn.textContent = `#${id} ${name}`;
    btn.addEventListener('click', () => safe(async () => {
      await api('/camera/preset', { method: 'POST', body: { preset_id: Number(id), host: hostVal() } });
      log(`Preset ${id} set.`, 'success');
    }));
    container.appendChild(btn);
  });
}

async function loadPresets() {
  const p = await api('/camera/presets', { query: withHost() });
  renderPresets(p.data);
}

async function moveCamera(angle) {
  await api('/camera/move', { method: 'POST', body: { angle: Number(angle), host: hostVal() } });
  log(`PTZ move: ${angle}°`, 'success');
}

async function refreshSummary() {
  const p = await api('/camera/summary', { query: withHost() });
  $('summaryBox').textContent = JSON.stringify(p.data, null, 2);
}

async function refreshRtsp() {
  const stream = $('streamSelect').value;
  const p = await api('/live/url', { query: withHost({ stream }) });
  $('rtspUrl').textContent = p.data.rtsp_url;
}

// ─────────────────────────────────────── refreshAll ──────────────────────────
async function refreshAll() {
  sidebarStatus('Refreshing…');
  await Promise.allSettled([
    refreshPrivacy().catch(e => log('Privacy: ' + e.message, 'error')),
    refreshSummary().catch(e => log('Summary: ' + e.message, 'error')),
    refreshRtsp().catch(e => log('RTSP: ' + e.message, 'error')),
    loadPresets().catch(e => log('Presets: ' + e.message, 'error')),
    loadStealthConfig().catch(e => log('Stealth config: ' + e.message, 'error')),
    loadStealthFrames().catch(e => log('Frames: ' + e.message, 'error')),
  ]);
  sidebarStatus('Ready');
  log('Refresh done.', 'success');
}

// ──────────────────────────── Batch SD-Card stealth override ─────────────────
const batchState = { jobId: null, pollTimer: null, renderedCount: 0 };

async function startBatchMask() {
  const dateVal = $('batchDateInput')?.value;
  if (!dateVal) { log('Chọn ngày trước khi chạy batch.', 'error'); return; }
  const date = dateVal.replaceAll('-', '');
  const skipNoSeg = $('batchSkipNoSegInput')?.checked ?? true;

  const body = {
    date,
    host:              hostVal(),
    skip_no_segments:  skipNoSeg,
    crf:               parseInt($('stealthCrfInput')?.value || '20'),
    preset:            $('stealthPresetSelect')?.value || 'veryfast',
    tz_offset:         -new Date().getTimezoneOffset() / 60,
  };

  const p = await api('/stealth/batch', { method: 'POST', body });
  if (!p.data.job_id) {
    log(p.data.message || 'Không có clip nào trong ngày đã chọn.', 'warn');
    return;
  }

  batchState.jobId        = p.data.job_id;
  batchState.renderedCount = 0;

  $('cancelBatchBtn').classList.remove('d-none');
  $('cancelBatchBtn').disabled = false;
  $('batchProgress').classList.remove('d-none');
  $('batchResultLog').classList.remove('d-none');
  $('batchResultLog').innerHTML = '';
  _updateBatchUI(0, p.data.total, []);

  log(`Batch job bắt đầu — ${p.data.total} clip(s). ID: ${p.data.job_id.slice(0, 8)}`);
  batchState.pollTimer = setInterval(() => _pollBatchJob(p.data.job_id), 3500);
}

async function _pollBatchJob(jobId) {
  try {
    const p = await api(`/stealth/batch/${jobId}`);
    const d = p.data;
    _updateBatchUI(d.done, d.total, d.results);

    if (d.state !== 'running') {
      clearInterval(batchState.pollTimer);
      batchState.pollTimer = null;
      $('cancelBatchBtn').classList.add('d-none');
      const ok  = d.done - d.errors - d.skipped;
      const msg = `Batch ${d.state}: ✔ ${ok} OK  ⏭ ${d.skipped} skip  ✘ ${d.errors} lỗi`;
      log(msg, d.state === 'done' ? 'success' : 'warn');
      if (d.error_msg) log('Lỗi hệ thống: ' + d.error_msg, 'error');
    }
  } catch (e) {
    clearInterval(batchState.pollTimer);
    batchState.pollTimer = null;
    $('cancelBatchBtn').classList.add('d-none');
    log('Lỗi khi poll batch: ' + (e.message || e), 'error');
  }
}

function _updateBatchUI(done, total, results) {
  const pct = total > 0 ? Math.round(done / total * 100) : 0;
  $('batchProgressBar').style.width = `${pct}%`;
  $('batchProgressText').textContent = `${done} / ${total}  (${pct}%)`;

  const logEl = $('batchResultLog');
  for (let i = batchState.renderedCount; i < results.length; i++) {
    const r   = results[i];
    const row = document.createElement('div');
    row.className = 'batch-log-row';
    const icon = r.status === 'ok' ? '✔' : r.status === 'skipped' ? '⏭' : '✘';
    const cls  = r.status === 'ok' ? 'ok' : r.status === 'skipped' ? 'muted' : 'err';
    const detail = r.status === 'ok'
      ? `${r.file_name}  (${r.masked_s}s masked)`
      : (r.reason || r.error || '');
    row.innerHTML =
      `<span class="log-entry ${cls}">${icon} ${fmtTs(r.start_time)} — ${detail}</span>`;
    logEl.appendChild(row);
    batchState.renderedCount += 1;
  }
  if (results.length > batchState.renderedCount - 1) {
    logEl.scrollTop = logEl.scrollHeight;
  }
}

async function cancelBatchJob() {
  if (!batchState.jobId) return;
  $('cancelBatchBtn').disabled = true;
  try {
    await api(`/stealth/batch/${batchState.jobId}/cancel`, { method: 'POST' });
    log('Đã gửi lệnh dừng batch. Clip hiện tại sẽ hoàn thành trước khi dừng.', 'warn');
  } catch (e) {
    log('Không thể cancel batch: ' + (e.message || e), 'error');
    $('cancelBatchBtn').disabled = false;
  }
}

async function probeDeleteOriginals() {
  const dateVal = $('deleteDateInput')?.value;
  if (!dateVal) { log('Chọn ngày trước khi probe/xóa.', 'error'); return; }
  const date   = dateVal.replaceAll('-', '');
  const dryRun = $('deleteDryRunInput')?.checked ?? true;

  const p  = await api('/stealth/delete-originals', {
    method: 'POST',
    body: { date, host: hostVal(), dry_run: dryRun },
  });
  const d  = p.data;
  const el = $('probeDeleteResult');
  el.classList.remove('d-none');

  if (dryRun) {
    const rows = (d.probes || []).map(r => {
      const cls  = r.outcome === 'not_exist' ? 'muted' : r.outcome === 'error' ? 'err' : 'ok';
      const icon = r.outcome === 'not_exist' ? '\u2717' : r.outcome === 'error' ? '\u26A0' : '\u2714';
      return `<div class="batch-log-row"><span class="log-entry ${cls}">${icon} ` +
        `<code>${r.method}</code> \u2014 ${r.outcome}` +
        (r.error_code != null ? ` (${r.error_code})` : '') + `</span></div>`;
    }).join('');
    el.innerHTML =
      `<p class="subtle mb-025">${d.summary || ''}</p>` +
      `<div class="batch-log mt-025">${rows}</div>`;
    log(d.summary || 'Probe hoàn tất.', d.possible_methods?.length ? 'success' : 'warn');
  } else {
    const rows = (d.results || []).map(r => {
      const cls  = r.deleted ? 'ok' : (r.error ? 'err' : 'muted');
      const icon = r.deleted ? '\u2714' : '\u2717';
      const info = r.deleted ? `xóa qua ${r.method}` : (r.error || 'không có method nào thành công');
      return `<div class="batch-log-row"><span class="log-entry ${cls}">${icon} ` +
        `${fmtTs(r.start_time)} \u2014 ${info}</span></div>`;
    }).join('');
    el.innerHTML =
      `<p class="subtle mb-025"><strong>${d.deleted_count} / ${d.total}</strong> clip(s) đã xóa trên SD.</p>` +
      `<div class="batch-log mt-025">${rows}</div>`;
    log(`Xóa bản gốc: ${d.deleted_count}/${d.total} thành công.`,
        d.deleted_count > 0 ? 'success' : 'warn');
  }
}

// ─────────────────────────────────────── Recording Control ───────────────────

// Loop recording
async function refreshLoopRecording() {
  const d = await api('/camera/loop-recording', { query: withHost() });
  const on = d.loop === 'on';
  const badge = $('loopBadge');
  badge.className = 'badge ' + (on ? 'badge-on' : 'badge-off');
  badge.textContent = on ? 'ON' : 'OFF';
}

async function setLoopRecording(enabled) {
  await api('/camera/loop-recording', { method: 'POST', body: withHost({ enabled }) });
  log(`Loop recording: ${enabled ? 'ON' : 'OFF'}`, 'success');
  await refreshLoopRecording();
}

// Recording gap / plan
async function applyRecordingGap() {
  const gap_start = $('gapStartInput').value.trim();
  const gap_end   = $('gapEndInput').value.trim();
  if (!/^\d{4}$/.test(gap_start) || !/^\d{4}$/.test(gap_end))
    throw new Error('Nhập HHMM hợp lệ (vd: 1400)');
  const days = Array.from(document.querySelectorAll('.gap-day:checked')).map(cb => cb.value);
  if (!days.length) throw new Error('Chọn ít nhất 1 ngày.');
  const body = withHost({ gap_start, gap_end, days });
  const d = await api('/camera/recording-plan/gap', { method: 'POST', body });
  const el = $('recordPlanResult');
  el.textContent = JSON.stringify(d.applied_schedule ?? d, null, 2);
  el.classList.remove('d-none');
  log('Recording gap applied.', 'success');
}

async function resetRecordingPlan() {
  const d = await api('/camera/recording-plan/reset', { method: 'POST', body: withHost({}) });
  const el = $('recordPlanResult');
  el.textContent = JSON.stringify(d.applied_schedule ?? d, null, 2);
  el.classList.remove('d-none');
  log('Recording plan reset to 24/7.', 'success');
}

// Timezone shift
async function refreshTimezone() {
  const d = await api('/camera/timezone', { query: withHost() });
  const badge = $('tzCurrentBadge');
  const tz = d.timezone ?? d.data?.timezone ?? '?';
  const mode = d.timing_mode ?? d.data?.timing_mode ?? '?';
  badge.textContent = `${tz} / ${mode}`;
  const el = $('tzResult');
  el.textContent = JSON.stringify(d, null, 2);
  el.classList.remove('d-none');
}

async function applyTimezoneShift() {
  const preset      = $('tzPresetSelect').value;
  const timing_mode = $('tzTimingMode').value;
  if (!preset) throw new Error('Chọn preset múi giờ.');
  await api('/camera/timezone', { method: 'POST', body: withHost({ preset, timing_mode }) });
  log(`Timezone → ${preset} / ${timing_mode}`, 'success');
  await refreshTimezone();
}

async function restoreTimezone() {
  await api('/camera/timezone', { method: 'POST',
    body: withHost({ preset: 'utc+7', timing_mode: 'ntp' }) });
  log('Timezone restored to UTC+7 / NTP.', 'success');
  await refreshTimezone();
}

// ─────────────────────────────────────── Event bindings ──────────────────────
function bindEvents() {
  // Sidebar
  $('refreshAllBtn').addEventListener('click', busySafe('refreshAllBtn', refreshAll));

  // Live
  $('startLiveBtn').addEventListener('click', busySafe('startLiveBtn', async () => { await refreshRtsp(); startLive(); }));
  $('stopLiveBtn').addEventListener('click', stopLive);
  $('copyRtspBtn').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText($('rtspUrl').textContent);
      const btn = $('copyRtspBtn');
      const orig = btn.textContent;
      btn.textContent = '\u2713 Copied';
      log('RTSP URL đã copy.', 'success');
      setTimeout(() => { btn.textContent = orig; }, 2000);
    } catch { log('Copy failed.', 'error'); }
  });
  $('captureFrameBtn').addEventListener('click', async () => {
    const label = prompt('Nhãn cho frame (tùy chọn):', '') ?? null;
    if (label === null) return;
    await busySafe('captureFrameBtn', () => captureFrame(label))();
  });

  // CV
  $('cvLoadModelBtn').addEventListener('click', busySafe('cvLoadModelBtn', loadCvModel));
  $('cvStartDetectBtn').addEventListener('click', startCvDetect);
  $('cvStopDetectBtn').addEventListener('click', stopCvDetect);
  $('cvConfThreshold').addEventListener('input', () => {
    state.cvConfThreshold = parseFloat($('cvConfThreshold').value);
    $('cvConfValue').textContent = state.cvConfThreshold.toFixed(2);
  });

  // Playback
  if ($('todayBtn')) $('todayBtn').addEventListener('click', () => { $('clipDateInput').value = defaultDate(); });
  $('loadClipsBtn').addEventListener('click',    busySafe('loadClipsBtn',    loadClips));
  $('loadEventsBtn').addEventListener('click',   busySafe('loadEventsBtn',   loadEvents));
  $('downloadClipBtn').addEventListener('click', busySafe('downloadClipBtn', downloadSelectedClip));
  $('downloadTrimBtn').addEventListener('click', busySafe('downloadTrimBtn', downloadTrim));
  $('stealthApplyBtn').addEventListener('click', busySafe('stealthApplyBtn', applyStealthMask));
  if ($('reverseOverrideBtn')) {
    $('reverseOverrideBtn').addEventListener('click', busySafe('reverseOverrideBtn', reverseSelectedClipOverride));
  }

  $('clipTableBody').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-idx]');
    if (!btn) return;
    const clip = state.clips[Number(btn.dataset.idx)];
    if (clip) selectClip(clip);
  });

  // Stealth
  if ($('stealthCrfInput')) {
    $('stealthCrfInput').addEventListener('input', () => {
      $('stealthCrfVal').textContent = $('stealthCrfInput').value;
    });
  }
  $('captureStealthFrameBtn').addEventListener('click', async () => {
    const label = prompt('Nhãn frame (tùy chọn):', '') ?? null;
    if (label === null) return;
    await busySafe('captureStealthFrameBtn', () => captureFrame(label))();
  });
  if ($('uploadFrameBtn')) $('uploadFrameBtn').addEventListener('click', busySafe('uploadFrameBtn', uploadFrame));

  // Extract-from-video panel
  if ($('refreshExtractFilesBtn')) {
    $('refreshExtractFilesBtn').addEventListener('click', busySafe('refreshExtractFilesBtn', loadExtractVideoFiles));
  }
  if ($('extractVideoSelect')) {
    $('extractVideoSelect').addEventListener('change', () => {
      const sel = $('extractVideoSelect');
      const player = $('extractVideoPlayer');
      const btn = $('extractFrameBtn');
      if (!sel.value) {
        player.classList.add('d-none');
        player.src = '';
        btn.disabled = true;
        return;
      }
      player.src = buildUrl('/playback/file/' + encodeURIComponent(sel.value));
      player.classList.remove('d-none');
      btn.disabled = false;
    });
  }
  if ($('extractVideoPlayer')) {
    $('extractVideoPlayer').addEventListener('timeupdate', () => {
      const t = $('extractVideoPlayer').currentTime;
      const m = Math.floor(t / 60).toString().padStart(2, '0');
      const s = (t % 60).toFixed(3).padStart(6, '0');
      $('extractTimeDisplay').textContent = `${m}:${s}`;
    });
  }
  if ($('extractFrameBtn')) {
    $('extractFrameBtn').addEventListener('click', busySafe('extractFrameBtn', extractCurrentVideoFrame));
  }
  // Auto-load video files when the extract panel is opened
  if ($('extractVideoDetails')) {
    $('extractVideoDetails').addEventListener('toggle', () => {
      if ($('extractVideoDetails').open && $('extractVideoSelect').options.length <= 1) {
        safe(loadExtractVideoFiles);
      }
    });
  }
  $('stealthFrameGallery').addEventListener('click', async (e) => {
    const delBtn = e.target.closest('[data-del]');
    if (delBtn) await safe(() => deleteFrame(delBtn.dataset.del));
    const renBtn = e.target.closest('[data-rename]');
    if (renBtn) await safe(() => renameFrame(renBtn.dataset.rename));
  });
  $('saveStealthBtn').addEventListener('click', busySafe('saveStealthBtn', saveStealthConfig));
  $('addSlotBtn').addEventListener('click', addCustomSlot);
  if ($('stealthPreviewBtn')) $('stealthPreviewBtn').addEventListener('click',  busySafe('stealthPreviewBtn',  previewStealthMask));
  if ($('addManualSegBtn'))   $('addManualSegBtn').addEventListener('click',    addManualSegment);
  if ($('applyManualMaskBtn')) $('applyManualMaskBtn').addEventListener('click', busySafe('applyManualMaskBtn', applyManualMask));
  if ($('manualSegList')) $('manualSegList').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-rm]');
    if (btn) { manualSegments.splice(Number(btn.dataset.rm), 1); renderManualSegments(); }
  });
  $('stealthSlots').addEventListener('change', (e) => {
    if (e.target.classList.contains('slot-toggle')) {
      const idx = Number(e.target.dataset.idx);
      e.target.closest('.stealth-slot').classList.toggle('enabled-slot', e.target.checked);
    }
  });
  $('stealthSlots').addEventListener('click', (e) => {
    const btn = e.target.closest('.slot-del');
    if (btn) {
      const idx = Number(btn.dataset.idx);
      state.stealthConfig.slots.splice(idx, 1);
      renderStealthSlots();
    }
  });

  // Local files (playback tab)
  if ($('loadLocalFilesBtn')) $('loadLocalFilesBtn').addEventListener('click', busySafe('loadLocalFilesBtn', loadPlaybackFiles));

  // Batch SD-card override
  if ($('startBatchBtn'))  $('startBatchBtn').addEventListener('click',  busySafe('startBatchBtn', startBatchMask));
  if ($('cancelBatchBtn')) $('cancelBatchBtn').addEventListener('click',  cancelBatchJob);
  if ($('probeDeleteBtn')) $('probeDeleteBtn').addEventListener('click',  busySafe('probeDeleteBtn', probeDeleteOriginals));
  const localFilesTbl = $('localFilesTable');
  if (localFilesTbl) localFilesTbl.addEventListener('click', async (e) => {
    const playBtn = e.target.closest('[data-play-url]');
    if (playBtn) {
      $('playbackPlayer').src = playBtn.dataset.playUrl;
      state.downloadedFileName = playBtn.dataset.playFile || null;
      state.downloadedFileUrl = playBtn.dataset.playUrl || null;
      $('stealthApplyBtn').classList.remove('disabled');
      switchTab('playback');
      log(`Đã chọn file local: ${state.downloadedFileName || '(unknown)'}`);
    }
    const delBtn = e.target.closest('[data-del-file]');
    if (delBtn) await safe(() => deletePlaybackFile(delBtn.dataset.delFile));
  });

  // Camera
  $('privacyRefreshBtn').addEventListener('click', busySafe('privacyRefreshBtn', refreshPrivacy));
  $('privacyOnBtn').addEventListener('click',     busySafe('privacyOnBtn',     () => setPrivacy(true)));
  $('privacyOffBtn').addEventListener('click',     busySafe('privacyOffBtn',     () => setPrivacy(false)));
  $('loadPresetsBtn').addEventListener('click',    busySafe('loadPresetsBtn',    loadPresets));
  $('refreshSummaryBtn').addEventListener('click', busySafe('refreshSummaryBtn', refreshSummary));

  // Recording Control
  $('loopOnBtn').addEventListener('click',      busySafe('loopOnBtn',      () => setLoopRecording(true)));
  $('loopOffBtn').addEventListener('click',     busySafe('loopOffBtn',     () => setLoopRecording(false)));
  $('loopRefreshBtn').addEventListener('click', busySafe('loopRefreshBtn', refreshLoopRecording));
  $('applyGapBtn').addEventListener('click',    busySafe('applyGapBtn',    applyRecordingGap));
  $('resetPlanBtn').addEventListener('click',   busySafe('resetPlanBtn',   resetRecordingPlan));
  $('applyTzBtn').addEventListener('click',     busySafe('applyTzBtn',     applyTimezoneShift));
  $('restoreTzBtn').addEventListener('click',   busySafe('restoreTzBtn',   restoreTimezone));
  $('refreshTzBtn').addEventListener('click',   busySafe('refreshTzBtn',   refreshTimezone));
  // "All days" convenience checkbox
  $('gapAllDays').addEventListener('change', (e) => {
    document.querySelectorAll('.gap-day').forEach(cb => { cb.checked = e.target.checked; });
  });

  document.querySelectorAll('.ptz-btn').forEach(btn => {
    btn.addEventListener('click', busySafe(btn, () => moveCamera(btn.dataset.angle)));
  });
  $('moveManualBtn').addEventListener('click', busySafe('moveManualBtn', () => {
    const a = Number($('manualAngleInput').value);
    if (!Number.isInteger(a) || a < 0 || a > 359) throw new Error('Góc phải 0–359.');
    return moveCamera(a);
  }));
}

// ─────────────────────────────────────── Init ────────────────────────────────
function init() {
  $('clipDateInput').value = defaultDate();
  initTabs();
  bindEvents();
  setPrivacyBadge(null);
  $('summaryBox').textContent = '{}';
  safe(refreshAll);
}

init();


