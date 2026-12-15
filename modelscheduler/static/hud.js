/* Switchgear HUD — DJI Telemetry Overview, Model Fleet & Setup UI. */
(() => {
'use strict';

const $ = (id) => document.getElementById(id);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const state = {
  view: 'switchgear',
  status: null,
  gpus: null,
  models: [],
  jobs: [],
  timeline: [],
  requests: [],
  logTab: 'events',
  queueTab: 'queued',
  statusAt: 0,
  editingId: null,
  envRows: [],
  paramRows: [],
  effortRows: [],
  aliases: [],
  listenRows: [],
  customGpuRows: [],
  loadedSettings: null,
  confirmResolve: null,
  sse: null,
};

/* ---------------- Helpers ---------------- */
const lastPayloads = new Map();
function unchanged(key, payload) {
  const s = JSON.stringify(payload);
  if (lastPayloads.get(key) === s) return true;
  lastPayloads.set(key, s);
  return false;
}
function stableSelector(el) {
  if (!el) return null;
  if (el.id) return `#${CSS.escape(el.id)}`;
  const parts = [];
  for (const attr of el.attributes) {
    if (attr.name.startsWith('data-')) parts.push(`[${attr.name}="${CSS.escape(attr.value)}"]`);
  }
  return parts.length ? parts.join('') : null;
}
function captureFocus(container) {
  const el = document.activeElement;
  if (!el || !container || !container.contains(el)) return null;
  return stableSelector(el);
}
function captureScroll(container) {
  let n = container;
  while (n && n !== document.body) {
    if (n.scrollHeight > n.clientHeight) return { node: n, top: n.scrollTop };
    n = n.parentElement;
  }
  return null;
}
function restoreFocusAndScroll(container, focusSel, scroll) {
  if (scroll) scroll.node.scrollTop = scroll.top;
  if (focusSel && container) {
    requestAnimationFrame(() => {
      const el = container.querySelector(focusSel);
      if (el) el.focus();
    });
  }
}
async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
    ...opts,
  });
  let body = null;
  try { body = await res.json(); } catch (e) { body = null; }
  if (!res.ok) {
    const msg = (body && (body.detail || (body.error && body.error.message) || body.message)) || `HTTP ${res.status}`;
    throw new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
  }
  return body;
}
function fmtSecs(s) {
  s = Math.max(0, Math.round(s || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  if (h) return `${h}h${String(m).padStart(2, '0')}m`;
  if (m) return `${m}:${String(sec).padStart(2, '0')}`;
  return `${sec}s`;
}
function fmtClock(ts) {
  if (!ts) return '—';
  return new Date(ts * 1000).toLocaleTimeString('en-US', { hour12: false });
}
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

/* ---------------- Toasts ---------------- */
function toast(msg, kind = 'info') {
  const box = $('toasts');
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.textContent = msg;
  box.appendChild(el);
  const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  setTimeout(() => {
    if (reduced) { el.remove(); return; }
    el.style.opacity = '0'; el.style.transition = 'opacity .35s'; setTimeout(() => el.remove(), 350);
  }, 3600);
}

/* ---------------- Layer Focus Management ---------------- */
const layerStack = [];
function getFocusable(root) {
  return Array.from(root.querySelectorAll('button, [href], input, select, textarea, [tabindex]'))
    .filter(el => !el.disabled && el.getAttribute('tabindex') !== '-1' && el.getClientRects().length > 0);
}
function firstControl(root) {
  const fields = Array.from(root.querySelectorAll('input:not([type=hidden]), select, textarea'))
    .filter(el => !el.disabled && el.getClientRects().length > 0);
  if (fields.length) return fields[0];
  const all = getFocusable(root);
  return all.length ? all[0] : null;
}
function openLayer(root, opener) {
  if (!root) return;
  if (!layerStack.some(l => l.root === root)) {
    layerStack.push({ root, opener: opener || document.activeElement });
  }
  const target = firstControl(root);
  if (target) target.focus();
}
function closeLayer(root) {
  const i = layerStack.findIndex(l => l.root === root);
  if (i === -1) return;
  const [l] = layerStack.splice(i, 1);
  const beneath = layerStack[layerStack.length - 1];
  if (beneath) {
    const t = firstControl(beneath.root);
    if (t) { t.focus(); return; }
  }
  if (l.opener && document.contains(l.opener)) l.opener.focus();
}
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    if (!$('confirm-modal').classList.contains('hidden')) { e.preventDefault(); closeConfirm(false); return; }
    if (!$('drawer').classList.contains('hidden')) { e.preventDefault(); closeEditor(); return; }
  }
  if (e.key === 'Tab' && layerStack.length) {
    const top = layerStack[layerStack.length - 1];
    const focusables = getFocusable(top.root);
    if (!focusables.length) { e.preventDefault(); return; }
    const first = focusables[0], last = focusables[focusables.length - 1];
    if (e.shiftKey && (document.activeElement === first || !top.root.contains(document.activeElement))) {
      last.focus(); e.preventDefault();
    } else if (!e.shiftKey && (document.activeElement === last || !top.root.contains(document.activeElement))) {
      first.focus(); e.preventDefault();
    }
  }
});

/* ---------------- View Switching ---------------- */
function setView(view) {
  if (!['switchgear', 'models', 'settings'].includes(view)) view = 'switchgear';
  state.view = view;
  $$('#view-tabs .view-tab').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.view === view);
  });
  $('view-switchgear').classList.toggle('hidden', view !== 'switchgear');
  $('view-models').classList.toggle('hidden', view !== 'models');
  $('view-settings').classList.toggle('hidden', view !== 'settings');
  if (view === 'settings') loadSettingsPage();
}
$('view-tabs').addEventListener('click', (e) => {
  const btn = e.target.closest('.view-tab');
  if (btn) setView(btn.dataset.view);
});
$$('.snav-link').forEach(link => {
  link.addEventListener('click', (e) => {
    e.preventDefault();
    $$('.snav-link').forEach(a => a.classList.toggle('active', a === link));
    const target = $(link.dataset.sec);
    if (target) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
  });
});

/* ---------------- Confirm Dialog ---------------- */
function confirmDialog(title, msg) {
  return new Promise((resolve) => {
    $('confirm-title').textContent = title;
    $('confirm-msg').textContent = msg;
    $('confirm-modal').classList.remove('hidden');
    openLayer($('confirm-modal'));
    state.confirmResolve = resolve;
  });
}
function closeConfirm(v) {
  $('confirm-modal').classList.add('hidden');
  closeLayer($('confirm-modal'));
  if (state.confirmResolve) { state.confirmResolve(v); state.confirmResolve = null; }
}
$('confirm-yes').addEventListener('click', () => closeConfirm(true));
$('confirm-no').addEventListener('click', () => closeConfirm(false));

/* ---------------- Model Footprint Formatting ---------------- */
function effVram(m) {
  return Math.max(Number((m && m.vram_gb) || 0), Number((m && m.measured_vram_gb) || 0));
}
function effRam(m) {
  return Math.max(Number((m && m.ram_gb) || 0), Number((m && m.measured_ram_gb) || 0));
}
function fmtModelVram(m) {
  const v = effVram(m);
  return v > 0 ? `${v.toFixed(1)}G VRAM` : 'VRAM auto';
}
function fmtModelRam(m) {
  const r = effRam(m);
  return r > 0 ? `${r.toFixed(1)}G RAM` : 'RAM auto';
}

/* ---------------- SSE ---------------- */
function connectSSE() {
  if (state.sse) { try { state.sse.close(); } catch (e) {} }
  const dot = $('conn-dot'), label = $('conn-label');
  dot.className = 'conn-dot reconnecting'; label.textContent = 'connecting';
  const es = new EventSource('/api/events');
  state.sse = es;
  es.addEventListener('status', (ev) => {
    try {
      state.status = JSON.parse(ev.data);
      state.statusAt = Date.now();
      dot.className = 'conn-dot live'; label.textContent = 'live';
      renderAll();
    } catch (e) {}
  });
  es.addEventListener('error', () => {
    dot.className = 'conn-dot reconnecting'; label.textContent = 'reconnecting';
  });
  es.addEventListener('open', () => {
    dot.className = 'conn-dot live'; label.textContent = 'live';
  });
  ['model_loading','model_ready','model_unloading','model_unloaded','job_queued','job_started',
   'job_done','job_failed','job_cancelled','job_promoted','hold_expired','hold_extended','pinned','unpinned',
   'evicted','config_changed','swap_wait','stepdown','restore','model_failed',
   'scale_out_blocked','model_footprint_recorded'].forEach((t) => {
    es.addEventListener(t, (ev) => {
      let data = {}; try { data = JSON.parse(ev.data); } catch (e) {}
      pushTimeline(t, data);
    });
  });
}
function pushTimeline(type, data) {
  const ts = Date.now() / 1000;
  const who = data && (data.model_id || data.id || data.key || '') ? (data.model_id || data.id || data.key) : '';
  const msg = who ? `${type} · ${who}` : type;
  state.timeline.unshift({ type, data, ts, msg });
  if (state.timeline.length > 120) state.timeline.length = 120;
  if (state.logTab === 'events') renderTimeline();
}

/* ---------------- Data Loading ---------------- */
async function refreshAll() {
  try {
    const [status, gpus, models, queue] = await Promise.all([
      api('/api/status'), api('/api/gpus'), api('/api/models'), api('/api/queue?limit=100'),
    ]);
    state.status = status; state.statusAt = Date.now();
    state.gpus = gpus; state.models = models.models || []; state.jobs = queue.jobs || [];
    renderAll();
  } catch (e) {
    toast('refresh failed: ' + e.message, 'error');
  }
}
async function refreshQueue() {
  try {
    const q = await api('/api/queue?limit=100');
    state.jobs = q.jobs || [];
    renderQueue();
  } catch (e) {}
}
async function refreshGpus() {
  try {
    state.gpus = await api('/api/gpus');
    renderBays();
  } catch (e) {}
}
async function refreshTimeline() {
  try {
    const logs = await api('/api/logs?limit=60');
    const evs = (logs.events || []).slice().reverse().map(e => {
      const who = e.data && (e.data.model_id || e.data.id || e.data.key || '');
      return { type: e.type, data: e.data, ts: e.ts, msg: who ? `${e.type} · ${who}` : e.type };
    });
    const seen = new Set(state.timeline.map(e => `${e.type}:${e.ts}`));
    for (const e of evs) {
      if (!seen.has(`${e.type}:${e.ts}`)) state.timeline.push(e);
    }
    state.timeline.sort((a, b) => b.ts - a.ts);
    if (state.timeline.length > 120) state.timeline.length = 120;
    state.requests = (logs.requests || []).slice().reverse();
    renderTimeline();
  } catch (e) {}
}

function renderAll() {
  renderTelemetry();
  renderTransmission();
  renderBays();
  renderQueue();
  renderRoster();
  renderConnectSnippet();
}

/* ---------------- Render: Telemetry & Step-down ---------------- */
function renderTelemetry() {
  const s = state.status; if (!s) return;
  const appName = s.app_name || 'Switchgear';
  document.title = `${appName} — GPU Model Scheduler`;
  $('app-wordmark').textContent = appName.toUpperCase();
  const badge = $('mode-badge');
  if (badge) { badge.textContent = 'LIVE'; badge.className = 'badge red'; }
  const qd = s.queue_depth || {};
  const depth = (qd.queued || 0) + (qd.waiting_model || 0);
  $('t-queue').textContent = String(depth);
  $('t-active').textContent = String(s.active_requests || 0);
  $('t-engaged').textContent = String((s.instances || []).length);
  const hm = s.host_memory;
  $('t-ram').textContent = (hm && hm.total_gb > 0)
    ? `${Number(hm.available_gb).toFixed(1)}/${Number(hm.total_gb).toFixed(0)} GB free`
    : '—';
  const ramItem = $('t-ram') ? $('t-ram').closest('.t-item') : null;
  if (ramItem) {
    ramItem.title = (hm && hm.total_gb > 0)
      ? `${Number(hm.available_gb).toFixed(1)} / ${Number(hm.total_gb).toFixed(1)} GB available · Min free RAM headroom: ${Number(hm.min_free_ram_gb != null ? hm.min_free_ram_gb : 4.0).toFixed(1)} GB`
      : 'Host system RAM';
  }
  const ramFill = $('t-ram-fill');
  if (ramFill) {
    const pct = (hm && hm.total_gb > 0) ? Math.max(0, Math.min(100, (hm.used_gb / hm.total_gb) * 100)) : 0;
    ramFill.style.width = `${pct.toFixed(1)}%`;
  }
  $('t-uptime').textContent = fmtSecs(s.uptime_s || 0);
  const ss = s.settings_summary || {};
  $('t-hold').textContent = ss.default_hold_seconds != null ? fmtSecs(ss.default_hold_seconds) : '—';
  renderStepdown();
}

function renderStepdown() {
  const banner = $('stepdown-banner');
  if (!banner) return;
  const sd = (state.status && state.status.stepdown) || null;
  if (!sd || !sd.active) { banner.classList.add('hidden'); return; }
  const defaultName = sd.default_name || sd.default_model || '?';
  const fallbackName = sd.fallback_name || sd.fallback_model || '?';
  const fGpus = (sd.fallback_gpus || []).map(g => `GPU ${g}`).join(', ');
  const rGpus = (sd.reserve_gpus || []).map(g => `GPU ${g}`).join(', ');
  $('stepdown-text').textContent =
    `STEP-DOWN ACTIVE: ${defaultName} -> ${fallbackName} on ${fGpus}${rGpus ? ', ' + rGpus + ' reserved' : ''}`;
  banner.classList.remove('hidden');
}
$('btn-restore').addEventListener('click', async () => {
  try {
    await api('/api/restore', { method: 'POST', body: '{}' });
    toast('step-down cleared', 'success');
    refreshAll();
  } catch (e) { toast(e.message, 'error'); }
});

/* ---------------- Render: Transmission Console ---------------- */
function freeMotorsFor(model) {
  const gpus = (state.gpus && state.gpus.gpus) || [];
  const insts = (state.status && state.status.instances) || [];
  const busy = new Set();
  for (const inst of insts) {
    if (inst.state === 'unloading') continue;
    for (const g of inst.gpus || []) busy.add(g);
  }
  const need = model.gpu_count === 'auto' ? 1 : Number(model.gpu_count || 1);
  const allowed = model.allowed_gpus && model.allowed_gpus.length ? new Set(model.allowed_gpus) : null;
  const free = gpus.filter(g => !busy.has(g.id) && (!allowed || allowed.has(g.id)));
  return free.length >= need;
}

function freeRamFor(model) {
  const hm = state.status && state.status.host_memory;
  if (!hm || !(hm.total_gb > 0)) return true;
  const need = Math.max(Number(model.ram_gb || 0), Number(model.measured_ram_gb || 0));
  if (need <= 0) return true;
  const floor = Number(hm.min_free_ram_gb != null ? hm.min_free_ram_gb : 4.0);
  return (Number(hm.available_gb) - need) >= floor;
}

function renderTransmission() {
  const insts = (state.status && state.status.instances) || [];
  const models = state.models.filter(m => m.enabled);
  const gpus = (state.gpus && state.gpus.gpus) || [];

  // Sync Target GPU select options cleanly without breaking selection
  const motorSel = $('target-motor-select');
  if (motorSel) {
    const prev = motorSel.value || 'auto';
    const wantOpts = ['auto', ...gpus.map(g => String(g.id))];
    const curOpts = Array.from(motorSel.options).map(o => o.value);
    if (JSON.stringify(wantOpts) !== JSON.stringify(curOpts)) {
      motorSel.innerHTML = `<option value="auto">Auto (best fit)</option>` +
        gpus.map(g => `<option value="${g.id}">GPU ${g.id} (${esc((g.vendor || '').toUpperCase())})</option>`).join('');
      if (wantOpts.includes(prev)) motorSel.value = prev;
    }
  }

  const anyLoading = insts.some(i => i.state === 'loading');
  const totalActive = insts.reduce((acc, i) => acc + (i.active || 0), 0);
  let txState = 'neutral';
  let label = 'STANDBY';
  if (anyLoading) { txState = 'shifting'; label = 'LOADING'; }
  else if (totalActive > 0) { txState = 'load'; label = 'ACTIVE'; }
  else if (insts.length > 0) { txState = 'engaged'; label = 'READY'; }

  const stage = $('gearbox-stage');
  if (stage) stage.dataset.txState = txState;
  const badge = $('tx-state-badge');
  if (badge) {
    badge.textContent = label;
    badge.className = `drivetrain-badge ${txState === 'neutral' ? '' : txState}`;
  }
  $('gb-state-text').textContent = label;
  $('gb-state-sub').textContent = insts.length
    ? `${insts.length} model${insts.length === 1 ? '' : 's'} loaded · ${totalActive} active request${totalActive === 1 ? '' : 's'}`
    : 'All GPUs standby · idle';

  // Quick "+ Replica" buttons for loaded models that can scale out onto free GPUs
  const qa = $('gb-quick-actions');
  const scaleButtons = [];
  for (const m of models) {
    const loaded = insts.filter(i => i.model_id === m.id);
    if (!loaded.length) continue;
    const maxR = (m.max_replicas === 'auto' || m.max_replicas === 0) ? 8 : Number(m.max_replicas || 1);
    if (loaded.length < maxR && freeMotorsFor(m) && freeRamFor(m)) {
      scaleButtons.push(`<button class="small primary" data-shift-replica="${esc(m.id)}">+ Replica (${esc(m.id)})</button>`);
    }
  }
  const qaHtml = scaleButtons.join('');
  if (!unchanged('gb-qa', qaHtml)) qa.innerHTML = qaHtml;

  // Quick-deploy deck (only rebuild structure when model list or has-loaded toggles)
  const gates = $('gear-gates');
  const gateStruct = models.map(m => ({
    id: m.id,
    name: m.display_name || m.id,
    g: m.gpu_count,
    r: m.max_replicas,
    v: effVram(m),
    ram: effRam(m),
    has: insts.some(i => i.model_id === m.id),
  }));
  if (!unchanged('gates', gateStruct)) {
    const focusSel = captureFocus(gates);
    const neutralBtn = `<button type="button" class="gear-gate neutral" data-gear-neutral="1">
      <div class="gate-top"><span class="gate-num">OFF</span><span class="gate-span">STANDBY</span><span class="gate-led"></span></div>
      <div class="gate-name">Unload All</div>
      <div class="gate-foot"><span>Standby all GPUs</span><span data-gate-neutral-status>${insts.length ? 'active' : 'clear'}</span></div>
    </button>`;

    const modelBtns = models.map((m, idx) => {
      const slotNum = String(idx + 1).padStart(2, '0');
      const hasLoaded = insts.some(i => i.model_id === m.id);
      return `<div class="gear-gate" role="button" tabindex="0" data-gear-model="${esc(m.id)}" data-loaded="${hasLoaded ? '1' : '0'}">
        <div class="gate-top">
          <span class="gate-num">${slotNum}</span>
          <span class="gate-span" data-gate-span="${esc(m.id)}"></span>
          <span class="gate-led"></span>
        </div>
        <div class="gate-name" title="${esc(m.display_name || m.id)}">${esc(m.display_name || m.id)}</div>
        <div class="gate-specs" data-gate-specs="${esc(m.id)}">${esc(fmtModelVram(m))} · ${esc(fmtModelRam(m))}</div>
        <div class="gate-foot">
          <span data-gate-status="${esc(m.id)}">LOAD</span>
          ${hasLoaded ? `<button type="button" class="gate-unshift" data-gear-unload="${esc(m.id)}" title="Unload ${esc(m.id)}">×</button>` : ''}
        </div>
      </div>`;
    }).join('');

    gates.innerHTML = neutralBtn + modelBtns;
    restoreFocusAndScroll(gates, focusSel, null);
  }
  patchGatesInPlace(models, insts);
}

function patchGatesInPlace(models, insts) {
  const gates = $('gear-gates');
  if (!gates) return;
  const neuStatus = gates.querySelector('[data-gate-neutral-status]');
  if (neuStatus) neuStatus.textContent = insts.length ? 'active' : 'clear';
  for (const m of models) {
    const tile = gates.querySelector(`.gear-gate[data-gear-model="${CSS.escape(m.id)}"]`);
    if (!tile) continue;
    const loaded = insts.filter(i => i.model_id === m.id);
    const loading = loaded.some(i => i.state === 'loading');
    const active = loaded.reduce((s, i) => s + (i.active || 0), 0);
    const cls = loading ? 'shifting' : active > 0 ? 'load' : loaded.length ? 'engaged' : '';
    tile.className = cls ? `gear-gate ${cls}` : 'gear-gate';
    tile.dataset.loaded = loaded.length ? '1' : '0';
    const gpuSpan = m.gpu_count === 'auto' ? 'auto' : `${m.gpu_count}G`;
    const maxR = (m.max_replicas === 'auto' || m.max_replicas === 0) ? '∞' : m.max_replicas;
    const spanEl = tile.querySelector(`[data-gate-span="${CSS.escape(m.id)}"]`);
    if (spanEl) spanEl.textContent = `${gpuSpan} · ${loaded.length}/${String(maxR)}`;
    const specsEl = tile.querySelector(`[data-gate-specs="${CSS.escape(m.id)}"]`);
    if (specsEl) specsEl.textContent = `${fmtModelVram(m)} · ${fmtModelRam(m)}`;
    const statusEl = tile.querySelector(`[data-gate-status="${CSS.escape(m.id)}"]`);
    if (statusEl) {
      statusEl.textContent = loading ? 'LOADING' : active > 0 ? `${active} ACTIVE` : loaded.length ? `×${loaded.length} READY` : 'LOAD';
    }
  }
}

/* ---------------- Render: GPU Hardware Rack ---------------- */
function instancesOn(gid) {
  const out = [];
  for (const inst of (state.status && state.status.instances) || []) {
    if (inst.gpus && inst.gpus.includes(gid)) out.push(inst);
  }
  return out;
}
function renderBays() {
  const grid = $('bay-grid');
  const gpus = (state.gpus && state.gpus.gpus) || [];
  $('gpu-count').textContent = `${gpus.length} GPU${gpus.length === 1 ? '' : 's'} online`;
  const enabledModels = state.models.filter(m => m.enabled);
  const structKey = {
    gpus: gpus.map(g => {
      const host = g.host || null;
      return { id: g.id, vendor: g.vendor, name: host ? (host.name || g.name) : g.name };
    }),
    insts: gpus.map(g => instancesOn(g.id).map(inst => {
      const m = state.models.find(x => x.id === inst.model_id);
      return {
        key: `${inst.model_id}#${inst.replica_n}`,
        gpus: inst.gpus,
        port: m && m.port ? (m.port + inst.replica_n * (m.replica_port_step || 1)) : 0,
        env: inst.device_env || {},
      };
    })),
    models: enabledModels.map(m => ({
      id: m.id,
      name: m.display_name || m.id,
      v: effVram(m),
      ram: effRam(m),
    })),
  };
  if (!unchanged('bays', structKey)) {
    const focusSel = captureFocus(grid);
    const scroll = captureScroll(grid);
    const savedSelections = {};
    for (const g of gpus) {
      const prevSel = $(`load-sel-${g.id}`);
      if (prevSel && prevSel.value) savedSelections[g.id] = prevSel.value;
    }
    if (!gpus.length) { grid.innerHTML = '<div class="no-instances">No GPU hardware discovered</div>'; }
    else { grid.innerHTML = gpus.map(g => bayHtml(g)).join(''); }
    for (const [gid, val] of Object.entries(savedSelections)) {
      const sel = $(`load-sel-${gid}`);
      if (sel && Array.from(sel.options).some(o => o.value === val)) sel.value = val;
    }
    restoreFocusAndScroll(grid, focusSel, scroll);
  }
  patchBaysInPlace(gpus);
  renderSpans();
}
function patchBaysInPlace(gpus) {
  const grid = $('bay-grid');
  if (!grid || !gpus.length) return;
  for (const g of gpus) {
    const bay = grid.querySelector(`.bay[data-gpu="${CSS.escape(String(g.id))}"]`);
    if (!bay) continue;
    const host = g.host || null;
    const used = host ? (host.used_vram_gb || 0) : (g.used_vram_gb || 0);
    const total = host ? (host.total_vram_gb || 0) : (g.total_vram_gb || 0);
    const reserved = g.reserved_vram_gb || 0;
    const temp = host ? host.temp_c : g.temp_c;
    const power = host ? host.power_w : g.power_w;
    const util = host ? host.util_pct : g.util_pct;
    const pct = total > 0 ? Math.min(100, (used / total) * 100) : 0;
    const resPct = total > 0 ? Math.min(100, (reserved / total) * 100) : 0;
    const insts = instancesOn(g.id);
    const totalActive = insts.reduce((s, i) => s + (i.active || 0), 0);
    const motorCls = totalActive > 0 ? 'motor-load' : insts.length ? 'motor-engaged' : '';
    bay.className = motorCls ? `bay ${motorCls}` : 'bay';

    const utilEl = bay.querySelector(`[data-gpu-util="${g.id}"]`);
    if (utilEl) utilEl.textContent = util != null ? `${Math.round(util)}%` : '—';
    const tempEl = bay.querySelector(`[data-gpu-temp="${g.id}"]`);
    if (tempEl) {
      const tempCls = temp != null ? (temp >= 85 ? 'metric-crit' : temp >= 75 ? 'metric-warn' : '') : '';
      tempEl.textContent = temp != null ? `${Math.round(temp)}°C` : '—';
      tempEl.className = tempCls ? `gpu-metric-val ${tempCls}` : 'gpu-metric-val';
    }
    const pwrEl = bay.querySelector(`[data-gpu-pwr="${g.id}"]`);
    if (pwrEl) pwrEl.textContent = power != null ? `${Math.round(power)}W` : '—';

    const vramValEl = bay.querySelector(`[data-gpu-vram-val="${g.id}"]`);
    if (vramValEl) vramValEl.textContent = `${used.toFixed(1)} / ${total.toFixed(1)} GB`;
    const vramPctEl = bay.querySelector(`[data-gpu-vram-pct="${g.id}"]`);
    if (vramPctEl) vramPctEl.textContent = ` (${Math.round(pct)}%)`;
    const resvEl = bay.querySelector(`[data-gpu-resv="${g.id}"]`);
    if (resvEl) resvEl.textContent = `RESV ${reserved.toFixed(1)} GB`;
    const vramFillEl = bay.querySelector(`[data-gpu-vram-fill="${g.id}"]`);
    if (vramFillEl) vramFillEl.style.width = `${pct.toFixed(1)}%`;
    const resMarkerEl = bay.querySelector(`[data-gpu-resv-marker="${g.id}"]`);
    if (resMarkerEl) {
      resMarkerEl.style.left = `${resPct.toFixed(1)}%`;
      resMarkerEl.title = `Scheduler reserved ${reserved.toFixed(1)} GB`;
      resMarkerEl.classList.toggle('hidden', resPct <= 0);
    }

    for (const inst of insts) {
      const key = `${inst.model_id}#${inst.replica_n}`;
      const m = state.models.find(x => x.id === inst.model_id);
      const stateClass = inst.state === 'ready' ? 'ready' : inst.state === 'loading' ? 'loading' : 'unloading';
      const stateWord = inst.state === 'ready' ? 'READY' : inst.state === 'loading' ? 'LOADING' : 'STOPPING';
      const ramVal = effRam(m);
      const ramText = ramVal > 0 ? `RAM ${ramVal.toFixed(1)} GB` : 'RAM auto';
      const rows = grid.querySelectorAll(`.instance-row[data-instance="${CSS.escape(key)}"]`);
      rows.forEach((row) => {
        const stEl = row.querySelector('[data-inst-state]');
        if (stEl) {
          stEl.textContent = stateWord;
          stEl.className = `inst-state ${stateClass}`;
        }
        const slotsEl = row.querySelector('[data-inst-slots]');
        if (slotsEl) slotsEl.textContent = `${inst.active}/${inst.max_concurrency} REQ`;
        const ramEl = row.querySelector('[data-inst-ram]');
        if (ramEl) ramEl.textContent = ramText;
        const pinBtn = row.querySelector('[data-action="pin"]');
        if (pinBtn) {
          pinBtn.textContent = inst.pinned ? 'Unpin' : 'Pin';
          pinBtn.classList.toggle('is-pinned', !!inst.pinned);
        }
      });
    }
  }
  tickHolds();
}
function bayHtml(g) {
  const host = g.host || null;
  const used = host ? (host.used_vram_gb || 0) : (g.used_vram_gb || 0);
  const total = host ? (host.total_vram_gb || 0) : (g.total_vram_gb || 0);
  const reserved = g.reserved_vram_gb || 0;
  const temp = host ? host.temp_c : g.temp_c;
  const power = host ? host.power_w : g.power_w;
  const util = host ? host.util_pct : g.util_pct;
  const pct = total > 0 ? Math.min(100, (used / total) * 100) : 0;
  const resPct = total > 0 ? Math.min(100, (reserved / total) * 100) : 0;
  const hostTag = host ? '<span class="host-tag">HOST</span>' : '';
  const insts = instancesOn(g.id);
  const totalActive = insts.reduce((s, i) => s + (i.active || 0), 0);
  const motorCls = totalActive > 0 ? 'motor-load' : insts.length ? 'motor-engaged' : '';
  const vendorLabel = (g.vendor || 'generic').toUpperCase();
  const vendorClass = `vendor-${g.vendor || 'generic'}`;
  const instHtml = insts.map(inst => instanceHtml(inst)).join('') || '<div class="no-instances">Standby — ready for deployment</div>';
  const enabledModels = state.models.filter(m => m.enabled);
  const options = enabledModels.map(m =>
    `<option value="${esc(m.id)}">${esc(m.display_name || m.id)} (${esc(fmtModelVram(m))} · ${esc(fmtModelRam(m))})</option>`
  ).join('');
  const name = host ? (host.name || g.name) : g.name;
  const tempCls = temp != null ? (temp >= 85 ? 'metric-crit' : temp >= 75 ? 'metric-warn' : '') : '';
  const utilTxt = util != null ? `${Math.round(util)}%` : '—';
  const tempTxt = temp != null ? `${Math.round(temp)}°C` : '—';
  const pwrTxt = power != null ? `${Math.round(power)}W` : '—';

  return `<div class="bay ${motorCls}" data-gpu="${g.id}">
    <div class="gpu-top">
      <div class="gpu-identity">
        <span class="gpu-status-dot" aria-hidden="true"></span>
        <span class="gpu-id">GPU ${g.id}</span>
        <span class="vendor-badge ${vendorClass}">${esc(vendorLabel)}</span>
        <span class="gpu-name" title="${esc(name || '')}">${esc(name || '')}</span>
      </div>
      <div class="gpu-metrics">
        <div class="gpu-metric"><span class="gpu-metric-lbl">UTIL</span><span class="gpu-metric-val" data-gpu-util="${g.id}">${esc(utilTxt)}</span></div>
        <div class="gpu-metric"><span class="gpu-metric-lbl">TEMP</span><span class="gpu-metric-val ${tempCls}" data-gpu-temp="${g.id}">${esc(tempTxt)}</span></div>
        <div class="gpu-metric"><span class="gpu-metric-lbl">PWR</span><span class="gpu-metric-val" data-gpu-pwr="${g.id}">${esc(pwrTxt)}</span></div>
      </div>
    </div>
    <div class="gpu-vram-block">
      <div class="gpu-vram-head">
        <span class="gpu-vram-lbl">VRAM</span>
        <span class="gpu-vram-vals"><b data-gpu-vram-val="${g.id}">${used.toFixed(1)} / ${total.toFixed(1)} GB</b><span data-gpu-vram-pct="${g.id}"> (${Math.round(pct)}%)</span>${hostTag} <span class="gpu-resv-tag" data-gpu-resv="${g.id}">RESV ${reserved.toFixed(1)} GB</span></span>
      </div>
      <div class="vram-bar" title="VRAM used ${used.toFixed(1)} / ${total.toFixed(1)} GB · Reserved ${reserved.toFixed(1)} GB">
        <div class="vram-fill" data-gpu-vram-fill="${g.id}" style="width:${pct.toFixed(1)}%"></div>
        <span class="vram-resv-marker${resPct > 0 ? '' : ' hidden'}" data-gpu-resv-marker="${g.id}" style="left:${resPct.toFixed(1)}%" title="Scheduler reserved ${reserved.toFixed(1)} GB"></span>
      </div>
    </div>
    ${instHtml}
    <div class="bay-shift-row">
      <select id="load-sel-${g.id}" aria-label="Select model for GPU ${g.id}">${options}</select>
      <button class="small" id="load-btn-${g.id}" data-gpu-id="${g.id}">Load</button>
    </div>
  </div>`;
}
function instanceHtml(inst) {
  const m = state.models.find(x => x.id === inst.model_id);
  const name = m ? (m.display_name || m.id) : inst.model_id;
  const multi = inst.gpus && inst.gpus.length > 1;
  const span = multi ? `<span class="span-badge">GPU [${inst.gpus.join(', ')}]</span>` : '';
  const port = m && m.port ? (m.port + inst.replica_n * (m.replica_port_step || 1)) : 0;
  const portHtml = port ? `<span class="inst-port">:${port}</span>` : '';
  const ramVal = effRam(m);
  const ramText = ramVal > 0 ? `RAM ${ramVal.toFixed(1)} GB` : 'RAM auto';
  const envStr = Object.entries(inst.device_env || {}).map(([k, v]) => `${k}=${v}`).join('  ');
  const env = envStr ? `<div class="device-env">${esc(envStr)}</div>` : '';
  const stateClass = inst.state === 'ready' ? 'ready' : inst.state === 'loading' ? 'loading' : 'unloading';
  const stateWord = inst.state === 'ready' ? 'READY' : inst.state === 'loading' ? 'LOADING' : 'STOPPING';
  return `<div class="instance-row" data-instance="${esc(inst.model_id)}#${inst.replica_n}">
    <div class="inst-head">
      <span class="inst-model">${esc(name)}</span>
      <span class="inst-replica">#${inst.replica_n}</span>
      ${portHtml}
      ${span}
      <span class="inst-state ${stateClass}" data-inst-state>${stateWord}</span>
      <span class="inst-slots" data-inst-slots>${inst.active}/${inst.max_concurrency} REQ</span>
      <span class="inst-ram" data-inst-ram>${esc(ramText)}</span>
      <div class="inst-inline-actions">
        <button class="small inst-btn${inst.pinned ? ' is-pinned' : ''}" data-action="pin" data-model="${esc(inst.model_id)}" data-replica="${inst.replica_n}">${inst.pinned ? 'Unpin' : 'Pin'}</button>
        <button class="small inst-btn" data-action="extend" data-model="${esc(inst.model_id)}" data-replica="${inst.replica_n}">+5m</button>
        <button class="small inst-btn" data-action="unload" data-model="${esc(inst.model_id)}" data-replica="${inst.replica_n}">Unload</button>
        <button class="small danger inst-btn" data-action="evict" data-model="${esc(inst.model_id)}" data-replica="${inst.replica_n}">Evict</button>
      </div>
    </div>
    <div class="inst-hold-row">
      <div class="hold-bar"><div class="hold-fill" data-hold-fill="${esc(inst.model_id)}#${inst.replica_n}" style="width:100%"></div></div>
      <div class="hold-text" data-hold-text="${esc(inst.model_id)}#${inst.replica_n}">—</div>
    </div>
    ${env}
  </div>`;
}
function renderSpans() {
  const strip = $('spans-strip');
  const multi = ((state.status && state.status.instances) || []).filter(i => i.gpus && i.gpus.length > 1);
  if (unchanged('spans', multi.map(i => ({ key: `${i.model_id}#${i.replica_n}`, gpus: i.gpus })))) return;
  strip.innerHTML = multi.map(i => {
    const m = state.models.find(x => x.id === i.model_id);
    return `<span class="span-chip">${esc((m && m.display_name) || i.model_id)} #${i.replica_n} → GPU [${i.gpus.join(', ')}]</span>`;
  }).join('');
}

/* ---------------- Hold Countdown Ticker ---------------- */
function tickHolds() {
  const s = state.status; if (!s) return;
  const elapsed = (Date.now() - state.statusAt) / 1000;
  for (const inst of s.instances || []) {
    const key = `${inst.model_id}#${inst.replica_n}`;
    const fills = document.querySelectorAll(`[data-hold-fill="${CSS.escape(key)}"]`);
    const texts = document.querySelectorAll(`[data-hold-text="${CSS.escape(key)}"]`);
    if (!fills.length || !texts.length) continue;
    const remaining = Math.max(0, (inst.hold_remaining_s || 0) - elapsed);
    const total = inst.hold_total_s || 1;
    const pct = Math.max(0, Math.min(100, (remaining / total) * 100));
    fills.forEach(fill => { fill.style.width = pct + '%'; });
    texts.forEach((text, idx) => {
      const fill = fills[idx];
      if (inst.pinned) {
        text.textContent = 'PINNED'; text.className = 'hold-text pinned'; if (fill) fill.className = 'hold-fill';
      } else if (inst.active > 0) {
        text.textContent = 'ACTIVE'; text.className = 'hold-text active'; if (fill) fill.className = 'hold-fill';
      } else if (remaining <= 0) {
        text.textContent = 'EVICTABLE'; text.className = 'hold-text evictable'; if (fill) fill.className = 'hold-fill evictable';
      } else {
        text.textContent = `HOLD ${fmtSecs(remaining)}`; text.className = 'hold-text'; if (fill) fill.className = 'hold-fill';
      }
    });
  }
  if (s.uptime_s != null) $('t-uptime').textContent = fmtSecs(s.uptime_s + elapsed);
}
setInterval(tickHolds, 250);

/* ---------------- Render: Queue & Timeline / Requests ---------------- */
function renderQueue() {
  const jobs = state.jobs || [];
  const tab = state.queueTab;
  if (unchanged('queue', { jobs, tab })) return;
  const filtered = jobs.filter(j => {
    if (tab === 'queued') return j.status === 'queued' || j.status === 'waiting_model';
    if (tab === 'running') return j.status === 'running';
    if (tab === 'done') return j.status === 'done';
    if (tab === 'failed') return j.status === 'failed' || j.status === 'cancelled';
    return true;
  });
  const body = $('queue-body');
  const focusSel = captureFocus(body);
  const scroll = captureScroll(body);
  if (!filtered.length) {
    body.innerHTML = '<tr><td colspan="8" style="color:var(--muted);text-align:center;padding:1rem">no jobs</td></tr>';
    restoreFocusAndScroll(body, focusSel, scroll);
    return;
  }
  body.innerHTML = filtered.map(j => {
    const gpu = (j.gpus && j.gpus.length) ? j.gpus.join(',') : '—';
    const canCancel = ['queued', 'waiting_model', 'running'].includes(j.status);
    const canPromote = ['queued', 'waiting_model'].includes(j.status);
    return `<tr>
      <td>${esc((j.id || '').slice(0, 8))}</td>
      <td>${esc(j.model_id)}</td>
      <td>${esc(gpu)}</td>
      <td>${j.priority}</td>
      <td>${fmtSecs(j.wait_s)}</td>
      <td>${fmtSecs(j.duration_s)}</td>
      <td><span class="status-pill status-${esc(j.status)}">${esc(j.status)}</span>${j.reason ? `<div style="font-size:.74rem;color:var(--muted)">${esc(j.reason)}</div>` : ''}</td>
      <td>
        ${canCancel ? `<button class="small danger" data-job-cancel="${esc(j.id)}">Cancel</button>` : ''}
        ${canPromote ? `<button class="small" data-job-promote="${esc(j.id)}">Promote</button>` : ''}
      </td>
    </tr>`;
  }).join('');
  restoreFocusAndScroll(body, focusSel, scroll);
}
$('queue-tabs').addEventListener('click', (e) => {
  const btn = e.target.closest('.tab'); if (!btn) return;
  state.queueTab = btn.dataset.tab;
  $$('#queue-tabs .tab').forEach(t => t.classList.toggle('active', t === btn));
  renderQueue();
});
$('btn-refresh-queue').addEventListener('click', refreshQueue);

function renderTimeline() {
  const el = $('timeline');
  const tab = state.logTab;
  const payload = tab === 'events' ? { tab, data: state.timeline } : { tab, data: state.requests };
  if (unchanged('timeline', payload)) return;
  const focusSel = captureFocus(el);
  const scroll = captureScroll(el);
  if (tab === 'events') {
    if (!state.timeline.length) {
      el.innerHTML = '<div style="color:var(--muted);padding:.5rem">no events yet</div>';
    } else {
      el.innerHTML = state.timeline.slice(0, 60).map(e => {
        const ts = e.ts ? fmtClock(e.ts) : '—';
        return `<div class="ev"><span class="ev-ts">${esc(ts)}</span><span class="ev-tag ${esc(e.type)}">${esc(e.type)}</span><span class="ev-msg">${esc(e.msg || '')}</span></div>`;
      }).join('');
    }
  } else {
    if (!state.requests.length) {
      el.innerHTML = '<div style="color:var(--muted);padding:.5rem">no request metrics yet</div>';
    } else {
      el.innerHTML = state.requests.slice(0, 60).map(r => {
        const ts = r.ts ? fmtClock(r.ts) : '—';
        const stCls = (r.status && r.status < 400) ? 'job_done' : 'job_failed';
        const ttft = r.ttft_s != null ? `ttft ${r.ttft_s}s` : '';
        const tok = r.tokens != null ? `${r.tokens} tok` : '';
        const detail = [r.path, r.run_s != null ? `${r.run_s}s` : '', ttft, tok, r.error || ''].filter(Boolean).join(' · ');
        return `<div class="ev"><span class="ev-ts">${esc(ts)}</span><span class="ev-tag ${stCls}">${esc(r.status ?? '—')} ${esc(r.model || '')}</span><span class="ev-msg">${esc(detail)}</span></div>`;
      }).join('');
    }
  }
  restoreFocusAndScroll(el, focusSel, scroll);
}
$('log-mode-tabs').addEventListener('click', (e) => {
  const btn = e.target.closest('.mini-seg-btn'); if (!btn) return;
  state.logTab = btn.dataset.logTab;
  $$('#log-mode-tabs .mini-seg-btn').forEach(b => b.classList.toggle('active', b === btn));
  renderTimeline();
});
$('btn-clear-timeline').addEventListener('click', () => {
  if (state.logTab === 'events') state.timeline = [];
  else state.requests = [];
  renderTimeline();
});

/* ---------------- Render: Model Garage ---------------- */
function renderRoster() {
  const body = $('roster-body');
  const models = state.models || [];
  const insts = (state.status && state.status.instances) || [];
  if (unchanged('roster', {
    models,
    loadedCounts: models.map(m => [m.id, insts.filter(i => i.model_id === m.id).length]),
  })) return;
  const focusSel = captureFocus(body);
  const scroll = captureScroll(body);
  if (!models.length) {
    body.innerHTML = '<tr><td colspan="8" style="color:var(--muted);text-align:center;padding:1rem">no models configured — click a preset above to add one</td></tr>';
    restoreFocusAndScroll(body, focusSel, scroll);
    return;
  }
  body.innerHTML = models.map(m => {
    const loaded = insts.filter(i => i.model_id === m.id);
    const stateTxt = !m.enabled ? '<span class="status-pill status-cancelled">disabled</span>'
      : loaded.length ? `<span class="status-pill status-running">ready ×${loaded.length}</span>`
      : '<span class="status-pill" style="color:var(--muted);border-color:var(--border-strong)">standby</span>';
    const gpuTxt = m.gpu_count === 'auto' ? 'auto' : `${m.gpu_count} GPU`;
    const allowed = (m.allowed_gpus || []).length ? ` [${m.allowed_gpus.join(',')}]` : '';
    const replicas = m.max_replicas === 'auto' ? 'auto' : m.max_replicas;
    const scaleInfo = m.scale_out_threshold != null ? ` (scale>${m.scale_out_threshold})` : '';
    const hold = m.hold_seconds != null ? fmtSecs(m.hold_seconds) : 'tier';
    const caps = (m.capabilities || []).map(c => `<span class="cap-pill">${esc(c)}</span>`).join('');
    const effVram = Math.max(Number(m.vram_gb || 0), Number(m.measured_vram_gb || 0));
    const effRam = Math.max(Number(m.ram_gb || 0), Number(m.measured_ram_gb || 0));
    const ramTag = (m.measured_ram_gb != null)
      ? `${effRam} GB (measured)`
      : (effRam > 0 ? `${effRam} GB` : 'auto');
    return `<tr>
      <td><b style="color:var(--text)">${esc(m.display_name || m.id)}</b>${caps}<div style="font-size:.74rem;color:var(--muted)">${esc(m.id)}${m.aliases && m.aliases.length ? ' · ' + esc(m.aliases.join(', ')) : ''}</div></td>
      <td>${stateTxt}</td>
      <td>${esc(gpuTxt)}${esc(allowed)}</td>
      <td>${esc(String(replicas))}${esc(scaleInfo)}</td>
      <td>${effVram} GB<div style="font-size:.72rem;color:var(--muted)">RAM ${esc(ramTag)}</div></td>
      <td>${esc(hold)}</td>
      <td>${esc(m.priority_tier)}</td>
      <td class="roster-actions">
        <button class="small" data-shift="${esc(m.id)}">Load</button>
        <button class="small" data-edit="${esc(m.id)}">Edit</button>
        <button class="small" data-dup="${esc(m.id)}">Dup</button>
        <button class="small" data-toggle="${esc(m.id)}">${m.enabled ? 'Disable' : 'Enable'}</button>
        <button class="small danger" data-del="${esc(m.id)}">Archive</button>
      </td>
    </tr>`;
  }).join('');
  restoreFocusAndScroll(body, focusSel, scroll);
}

/* ---------------- Actions ---------------- */
async function onLoad(modelId, explicitGpus = null) {
  if (!modelId) return;
  try {
    const payload = explicitGpus ? { gpus: explicitGpus } : {};
    await api(`/api/models/${encodeURIComponent(modelId)}/load`, { method: 'POST', body: JSON.stringify(payload) });
    toast(`loading ${modelId}`, 'success');
    setTimeout(refreshAll, 350);
  } catch (e) { toast(e.message, 'error'); }
}
async function onInstanceAction(action, modelId, replica) {
  const enc = encodeURIComponent(modelId);
  const hasRep = replica !== undefined && replica !== null && replica !== '';
  const repNum = hasRep ? Number(replica) : null;
  const repPayload = hasRep ? { replica_n: repNum } : {};
  try {
    if (action === 'unload') {
      await api(`/api/models/${enc}/unload`, { method: 'POST', body: JSON.stringify(repPayload) });
      toast(`unloading ${modelId}`, 'success');
    } else if (action === 'pin') {
      const insts = (state.status && state.status.instances) || [];
      const inst = insts.find(i => i.model_id === modelId && (!hasRep || i.replica_n === repNum));
      const pinned = inst ? !inst.pinned : true;
      const updated = await api(`/api/models/${enc}/pin`, {
        method: 'POST',
        body: JSON.stringify({ pinned, ...repPayload }),
      });
      if (inst && updated) {
        inst.pinned = !!updated.pinned;
        if (updated.hold_remaining_s != null) inst.hold_remaining_s = updated.hold_remaining_s;
      }
      patchBaysInPlace((state.gpus && state.gpus.gpus) || []);
      toast(`${pinned ? 'pinned' : 'unpinned'} ${modelId}`, 'success');
    } else if (action === 'extend') {
      await api(`/api/models/${enc}/extend-hold`, {
        method: 'POST',
        body: JSON.stringify({ seconds: 300, ...repPayload }),
      });
      toast(`+5m hold on ${modelId}`, 'success');
    } else if (action === 'evict') {
      const ok = await confirmDialog('Force evict', `Force-evict ${modelId}? Running jobs will be requeued.`);
      if (!ok) return;
      await api(`/api/models/${enc}/force-evict`, { method: 'POST', body: JSON.stringify(repPayload) });
      toast(`evicted ${modelId}`, 'success');
    }
    setTimeout(refreshAll, 300);
  } catch (e) { toast(e.message, 'error'); }
}
async function onJobCancel(id) {
  try { await api(`/api/jobs/${encodeURIComponent(id)}`, { method: 'DELETE' }); toast(`cancelled ${id.slice(0, 8)}`, 'success'); refreshQueue(); }
  catch (e) { toast(e.message, 'error'); }
}
async function onJobPromote(id) {
  try { await api(`/api/jobs/${encodeURIComponent(id)}/promote`, { method: 'POST', body: '{}' }); toast(`promoted ${id.slice(0, 8)}`, 'success'); refreshQueue(); }
  catch (e) { toast(e.message, 'error'); }
}
async function onDuplicate(id) {
  try { const m = await api(`/api/models/${encodeURIComponent(id)}/duplicate`, { method: 'POST', body: '{}' }); toast(`duplicated → ${m.id}`, 'success'); refreshAll(); }
  catch (e) { toast(e.message, 'error'); }
}
async function onToggleEnabled(id) {
  const m = state.models.find(x => x.id === id); if (!m) return;
  try { await api(`/api/models/${encodeURIComponent(id)}/enable`, { method: 'POST', body: JSON.stringify({ enabled: !m.enabled }) }); toast(`${id} ${m.enabled ? 'disabled' : 'enabled'}`, 'success'); refreshAll(); }
  catch (e) { toast(e.message, 'error'); }
}
async function onDelete(id) {
  const ok = await confirmDialog('Archive model', `Archive ${id}? It will be copied to _trash and removed.`);
  if (!ok) return;
  try { await api(`/api/models/${encodeURIComponent(id)}`, { method: 'DELETE' }); toast(`archived ${id}`, 'success'); refreshAll(); }
  catch (e) { toast(e.message, 'error'); }
}

/* ---------------- Model Editor Drawer & Presets ---------------- */
const ENGINE_PRESETS = {
  llama_cpp: {
    id: 'llama-3-8b',
    display_name: 'Llama 3 8B (llama.cpp)',
    backend_type: 'llama_cpp',
    port: 8081,
    health_url: 'http://127.0.0.1:${PORT}/health',
    command: 'llama-server -m /models/llama-3-8b.gguf --host 127.0.0.1 --port ${PORT}',
    gpu_count: 1,
    vram_gb: 8.0,
    max_replicas: 1,
    max_concurrency: 4,
    priority_tier: 'interactive',
  },
  vllm: {
    id: 'qwen-32b',
    display_name: 'Qwen 32B (vLLM)',
    backend_type: 'vllm',
    port: 8082,
    health_url: 'http://127.0.0.1:${PORT}/health',
    command: 'vllm serve Qwen/Qwen2.5-32B-Instruct --host 127.0.0.1 --port ${PORT}',
    gpu_count: 1,
    vram_gb: 22.0,
    max_replicas: 'auto',
    scale_out_threshold: 2,
    max_concurrency: 16,
    priority_tier: 'interactive',
  },
  radiance: {
    id: 'radiance-model',
    display_name: 'Radiance Model',
    backend_type: 'radiance',
    port: 8090,
    health_url: 'http://127.0.0.1:${PORT}/health',
    command: 'radiance --config /models/config.yaml --port ${PORT}',
    gpu_count: 1,
    vram_gb: 24.0,
    max_replicas: 1,
    max_concurrency: 16,
    priority_tier: 'interactive',
  },
  comfyui: {
    id: 'comfyui',
    display_name: 'ComfyUI',
    backend_type: 'comfyui',
    port: 8188,
    health_url: 'http://127.0.0.1:${PORT}/system_stats',
    command: 'python main.py --listen 127.0.0.1 --port ${PORT}',
    gpu_count: 1,
    vram_gb: 20.0,
    max_replicas: 1,
    max_concurrency: 1,
    priority_tier: 'image',
  },
  custom: {
    id: 'custom-model',
    display_name: 'Custom Backend',
    backend_type: 'custom',
    port: 8085,
    health_url: 'http://127.0.0.1:${PORT}/health',
    command: '',
    gpu_count: 1,
    vram_gb: 8.0,
    max_replicas: 1,
    max_concurrency: 4,
    priority_tier: 'interactive',
  },
};

function openEditor(id, presetKey = null) {
  state.editingId = id || null;
  const m = id ? state.models.find(x => x.id === id) : (presetKey ? ENGINE_PRESETS[presetKey] : null);
  $('drawer-title').textContent = id ? `EDIT ${m.id}` : (presetKey ? `NEW MODEL (${presetKey.toUpperCase()})` : 'ADD MODEL');
  $('f-id').value = m ? m.id : '';
  $('f-id').disabled = !!id;
  $('f-display').value = m ? (m.display_name || '') : '';
  state.aliases = m ? [...(m.aliases || [])] : [];
  $('f-maxlen').value = m && m.max_model_len ? m.max_model_len : '';
  $('f-swap-name').value = m && m.swap_name ? m.swap_name : '';
  $('f-backend').value = m ? m.backend_type : 'custom';
  $('f-tier').value = m ? m.priority_tier : 'interactive';
  $('f-gpu-count').value = m ? String(m.gpu_count) : '1';
  $('f-replicas').value = m ? String(m.max_replicas) : '1';
  $('f-scale-thresh').value = m && m.scale_out_threshold != null ? m.scale_out_threshold : '';
  $('f-autoload-rep').value = m && m.autoload_replicas ? m.autoload_replicas : 1;
  $('f-rep-step').value = m && m.replica_port_step ? m.replica_port_step : 1;
  $('f-vram').value = m ? m.vram_gb : '';
  $('f-ram').value = (m && m.ram_gb) ? m.ram_gb : '';
  $('f-maxconc').value = m ? m.max_concurrency : 1;
  $('f-colocate').value = m && m.allow_colocation ? 'true' : 'false';
  $('f-vendor').value = m ? (m.required_vendor || 'any') : 'any';
  $('f-mixed').value = m && m.allow_mixed_vendor ? 'true' : 'false';
  $('f-dev-mode').value = m ? (m.device_env_mode || 'env') : 'env';
  $('f-timeout').value = m ? (m.startup_timeout_s || 600) : 600;
  $('f-port').value = m ? (m.port || '') : '';
  $('f-health').value = m ? (m.health_url || '') : '';
  $('f-upstream').value = m ? (m.upstream_model_name || '') : '';
  $('f-command').value = m ? (m.command || '') : '';
  $('f-stop').value = m ? (m.stop_command || '') : '';
  $('f-workdir').value = m ? (m.working_dir || '') : '';
  $('f-dev-env').value = m ? (m.device_env_vars || []).join(', ') : '';
  $('f-notes').value = m ? (m.notes || '') : '';
  $('f-enabled').checked = m && m.enabled !== undefined ? !!m.enabled : true;
  $('f-cap-vision').checked = !!(m && m.capabilities && m.capabilities.includes('vision'));
  $('f-autoload').checked = !!(m && m.autoload_default);
  const hold = m ? m.hold_seconds : null;
  $('f-hold-min').value = hold != null ? Math.floor(hold / 60) : '';
  $('f-hold-sec').value = hold != null ? hold % 60 : '';
  state.envRows = m && m.env ? Object.entries(m.env).map(([k, v]) => ({ k, v })) : [];
  state.paramRows = m && m.default_params ? Object.entries(m.default_params).map(([k, v]) => ({ k, v: String(v) })) : [];
  state.effortRows = m && m.reasoning_effort_map ? Object.entries(m.reasoning_effort_map).map(([k, v]) => ({ k, v })) : [];
  renderAllowedGpus(m ? (m.allowed_gpus || []) : []);
  renderAliasChips();
  renderKvRows('param-rows', state.paramRows, 'param', 'temperature', '0.7');
  renderKvRows('effort-rows', state.effortRows, 'effort', 'max', 'high');
  renderKvRows('env-rows', state.envRows, 'env', 'KEY', 'value');
  $('form-error').textContent = '';
  $('drawer').classList.remove('hidden');
  $('drawer-overlay').classList.remove('hidden');
  openLayer($('drawer'));
}
function closeEditor() {
  $('drawer').classList.add('hidden');
  $('drawer-overlay').classList.add('hidden');
  closeLayer($('drawer'));
  state.editingId = null;
}
$('drawer-close').addEventListener('click', closeEditor);
$('drawer-overlay').addEventListener('click', closeEditor);
$('btn-cancel-model').addEventListener('click', closeEditor);
$('btn-add-model').addEventListener('click', () => openEditor(null));
$('btn-models-add').addEventListener('click', () => openEditor(null));
$('preset-buttons').addEventListener('click', (e) => {
  const btn = e.target.closest('[data-preset]');
  if (btn) openEditor(null, btn.dataset.preset);
});

function renderAllowedGpus(selected) {
  const gpus = (state.gpus && state.gpus.gpus) || [];
  $('f-allowed').innerHTML = gpus.map(g =>
    `<label><input type="checkbox" value="${g.id}" ${selected.includes(g.id) ? 'checked' : ''}> GPU ${g.id}</label>`).join('') || '<span style="color:var(--muted)">no GPUs discovered</span>';
}
function renderAliasChips() {
  const wrap = $('f-aliases');
  let chips = $('alias-chips');
  if (!chips) {
    chips = document.createElement('div');
    chips.id = 'alias-chips';
    chips.style.cssText = 'display:flex;flex-wrap:wrap;gap:.3rem;margin-bottom:.35rem';
    wrap.parentNode.insertBefore(chips, wrap);
  }
  chips.innerHTML = state.aliases.map((a, i) => `<span class="chip removable" role="button" tabindex="0" data-alias-i="${i}" title="click to remove" aria-label="remove alias ${esc(a)}">${esc(a)} ✕</span>`).join('');
  chips.querySelectorAll('[data-alias-i]').forEach(c => {
    const remove = () => { state.aliases.splice(Number(c.dataset.aliasI), 1); renderAliasChips(); };
    c.addEventListener('click', remove);
    c.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); remove(); } });
  });
  wrap.placeholder = 'add alias + Enter';
}
$('f-aliases').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    e.preventDefault();
    const v = e.target.value.trim();
    if (v && !state.aliases.includes(v)) { state.aliases.push(v); renderAliasChips(); }
    e.target.value = '';
  }
});

function renderKvRows(containerId, rows, prefix, kPh, vPh) {
  const wrap = $(containerId);
  wrap.innerHTML = rows.map((r, i) => `
    <div class="env-row">
      <input type="text" data-${prefix}-k="${i}" value="${esc(r.k)}" placeholder="${esc(kPh)}">
      <input type="text" data-${prefix}-v="${i}" value="${esc(r.v)}" placeholder="${esc(vPh)}">
      <button type="button" class="small danger" data-${prefix}-del="${i}">✕</button>
    </div>`).join('');
  wrap.querySelectorAll(`[data-${prefix}-k]`).forEach(inp => inp.addEventListener('input', () => {
    rows[Number(inp.getAttribute(`data-${prefix}-k`))].k = inp.value;
  }));
  wrap.querySelectorAll(`[data-${prefix}-v]`).forEach(inp => inp.addEventListener('input', () => {
    rows[Number(inp.getAttribute(`data-${prefix}-v`))].v = inp.value;
  }));
  wrap.querySelectorAll(`[data-${prefix}-del]`).forEach(b => b.addEventListener('click', () => {
    rows.splice(Number(b.getAttribute(`data-${prefix}-del`)), 1);
    renderKvRows(containerId, rows, prefix, kPh, vPh);
  }));
}
$('btn-add-param').addEventListener('click', () => {
  state.paramRows.push({ k: '', v: '' });
  renderKvRows('param-rows', state.paramRows, 'param', 'temperature', '0.7');
});
$('btn-add-effort').addEventListener('click', () => {
  state.effortRows.push({ k: '', v: '' });
  renderKvRows('effort-rows', state.effortRows, 'effort', 'max', 'high');
});
$('btn-add-env').addEventListener('click', () => {
  state.envRows.push({ k: '', v: '' });
  renderKvRows('env-rows', state.envRows, 'env', 'KEY', 'value');
});

function parseScalar(raw) {
  const s = String(raw).trim();
  if (s === 'true') return true;
  if (s === 'false') return false;
  if (s !== '' && !isNaN(Number(s))) return Number(s);
  return s;
}

$('model-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const err = $('form-error'); err.textContent = '';
  const id = $('f-id').value.trim().toLowerCase();
  if (!id) { err.textContent = 'id is required'; return; }
  if (!/^[a-z0-9][a-z0-9._-]*$/.test(id)) { err.textContent = 'id must be a slug (lowercase, [a-z0-9._-])'; return; }
  const vram = parseFloat($('f-vram').value || '0');
  if (isNaN(vram) || vram < 0) { err.textContent = 'vram must be >= 0'; return; }
  const ram = parseFloat($('f-ram').value || '0');
  if (isNaN(ram) || ram < 0) { err.textContent = 'system ram must be >= 0'; return; }
  const port = $('f-port').value ? parseInt($('f-port').value, 10) : 0;
  if (port && (port < 1 || port > 65535)) { err.textContent = 'port out of range'; return; }
  const min = $('f-hold-min').value ? parseInt($('f-hold-min').value, 10) : 0;
  const sec = $('f-hold-sec').value ? parseInt($('f-hold-sec').value, 10) : 0;
  if (sec > 59) { err.textContent = 'hold seconds must be 0-59'; return; }
  const hold = ($('f-hold-min').value || $('f-hold-sec').value) ? min * 60 + sec : null;
  const replicasRaw = $('f-replicas').value.trim();
  let maxReplicas = 1;
  if (replicasRaw.toLowerCase() === 'auto') maxReplicas = 'auto';
  else { const n = parseInt(replicasRaw, 10); if (isNaN(n) || n < 0) { err.textContent = 'max replicas must be an integer >= 0 or "auto"'; return; } maxReplicas = n; }
  const gpuCountRaw = $('f-gpu-count').value;
  const gpuCount = gpuCountRaw === 'auto' ? 'auto' : parseInt(gpuCountRaw, 10);
  const maxLen = $('f-maxlen').value ? parseInt($('f-maxlen').value, 10) : null;
  const scaleThresh = $('f-scale-thresh').value ? parseInt($('f-scale-thresh').value, 10) : null;
  const autoloadRep = Math.max(1, parseInt($('f-autoload-rep').value || '1', 10));
  const repStep = Math.max(1, parseInt($('f-rep-step').value || '1', 10));
  const env = {};
  for (const r of state.envRows) { if (r.k.trim()) env[r.k.trim()] = r.v; }
  const defaultParams = {};
  for (const r of state.paramRows) { if (r.k.trim()) defaultParams[r.k.trim()] = parseScalar(r.v); }
  const effortMap = {};
  for (const r of state.effortRows) { if (r.k.trim() && r.v.trim()) effortMap[r.k.trim().toLowerCase()] = r.v.trim(); }
  const allowed = $$('#f-allowed input:checked').map(c => parseInt(c.value, 10));
  const devEnv = $('f-dev-env').value.split(',').map(s => s.trim()).filter(Boolean);
  const capabilities = $('f-cap-vision').checked ? ['vision'] : [];

  const body = {
    id,
    display_name: $('f-display').value.trim() || id,
    aliases: state.aliases.slice(),
    enabled: $('f-enabled').checked,
    backend_type: $('f-backend').value,
    command: $('f-command').value,
    stop_command: $('f-stop').value || null,
    working_dir: $('f-workdir').value,
    env,
    port,
    health_url: $('f-health').value,
    upstream_model_name: $('f-upstream').value || null,
    swap_name: $('f-swap-name').value.trim() || null,
    gpu_count: gpuCount,
    allowed_gpus: allowed,
    vram_gb: vram,
    ram_gb: ram,
    max_replicas: maxReplicas,
    scale_out_threshold: scaleThresh,
    autoload_replicas: autoloadRep,
    replica_port_step: repStep,
    allow_colocation: $('f-colocate').value === 'true',
    max_concurrency: parseInt($('f-maxconc').value || '1', 10),
    priority_tier: $('f-tier').value,
    hold_seconds: hold,
    startup_timeout_s: parseInt($('f-timeout').value || '600', 10),
    autoload_default: $('f-autoload').checked,
    notes: $('f-notes').value,
    required_vendor: $('f-vendor').value,
    allow_mixed_vendor: $('f-mixed').value === 'true',
    device_env_mode: $('f-dev-mode').value,
    device_env_vars: devEnv,
    max_model_len: maxLen,
    capabilities,
    default_params: defaultParams,
    reasoning_effort_map: effortMap,
  };
  try {
    if (state.editingId) {
      await api(`/api/models/${encodeURIComponent(state.editingId)}`, { method: 'PUT', body: JSON.stringify(body) });
      toast(`saved ${id}`, 'success');
    } else {
      await api('/api/models', { method: 'POST', body: JSON.stringify(body) });
      toast(`created ${id}`, 'success');
    }
    closeEditor(); refreshAll();
  } catch (e2) { err.textContent = e2.message; }
});

/* ---------------- Settings Page ---------------- */
function renderListenRows() {
  const wrap = $('s-listen-rows');
  wrap.innerHTML = state.listenRows.map((val, i) => `
    <div class="listen-row">
      <input type="text" data-listen-i="${i}" value="${esc(val)}" placeholder="127.0.0.1:8899">
      <button type="button" class="small danger" data-listen-del="${i}">✕</button>
    </div>`).join('');
  wrap.querySelectorAll('[data-listen-i]').forEach(inp => inp.addEventListener('input', () => {
    state.listenRows[Number(inp.dataset.listenI)] = inp.value;
  }));
  wrap.querySelectorAll('[data-listen-del]').forEach(b => b.addEventListener('click', () => {
    state.listenRows.splice(Number(b.dataset.listenDel), 1);
    renderListenRows();
  }));
}
$('btn-add-listen').addEventListener('click', () => {
  state.listenRows.push('127.0.0.1:8000');
  renderListenRows();
});

function renderSettingsGpuRows() {
  const wrap = $('s-gpu-rows');
  wrap.innerHTML = state.customGpuRows.map((r, i) => `
    <div class="gpu-row">
      <select data-s-vendor="${i}">
        <option value="amd" ${r.vendor === 'amd' ? 'selected' : ''}>amd</option>
        <option value="nvidia" ${r.vendor === 'nvidia' ? 'selected' : ''}>nvidia</option>
        <option value="intel" ${r.vendor === 'intel' ? 'selected' : ''}>intel</option>
        <option value="vulkan" ${r.vendor === 'vulkan' ? 'selected' : ''}>vulkan</option>
        <option value="apple" ${r.vendor === 'apple' ? 'selected' : ''}>apple</option>
        <option value="generic" ${r.vendor === 'generic' ? 'selected' : ''}>generic</option>
      </select>
      <input type="text" data-s-name="${i}" value="${esc(r.name)}" placeholder="GPU name">
      <input type="number" data-s-vram="${i}" value="${r.vram_gb}" min="0.5" step="0.5" placeholder="VRAM GB">
      <button type="button" class="small danger" data-s-gpu-del="${i}">✕</button>
    </div>`).join('');
  wrap.querySelectorAll('[data-s-vendor]').forEach(el => el.addEventListener('change', () => { state.customGpuRows[Number(el.dataset.sVendor)].vendor = el.value; }));
  wrap.querySelectorAll('[data-s-name]').forEach(el => el.addEventListener('input', () => { state.customGpuRows[Number(el.dataset.sName)].name = el.value; }));
  wrap.querySelectorAll('[data-s-vram]').forEach(el => el.addEventListener('input', () => { state.customGpuRows[Number(el.dataset.sVram)].vram_gb = parseFloat(el.value || '0'); }));
  wrap.querySelectorAll('[data-s-gpu-del]').forEach(b => b.addEventListener('click', () => {
    state.customGpuRows.splice(Number(b.dataset.sGpuDel), 1);
    renderSettingsGpuRows();
  }));
}
$('btn-add-custom-gpu').addEventListener('click', () => {
  state.customGpuRows.push({ vendor: 'amd', name: 'Custom GPU', vram_gb: 24 });
  renderSettingsGpuRows();
});

function populateModelSelect(selId, selectedVal) {
  const sel = $(selId);
  if (!sel) return;
  const opts = state.models.map(m => `<option value="${esc(m.id)}">${esc(m.display_name || m.id)} (${esc(m.id)})</option>`).join('');
  sel.innerHTML = `<option value="">(none)</option>` + opts;
  sel.value = selectedVal || '';
}

function renderIgnoreGpus(ignored) {
  const host = (state.gpus && state.gpus.host_gpus) || (state.gpus && state.gpus.gpus) || [];
  const wrap = $('s-ignore-gpus');
  const set = new Set((ignored || []).map(Number));
  if (!host.length) {
    wrap.innerHTML = '<span class="muted-meta">No host GPUs detected</span>';
    return;
  }
  wrap.innerHTML = host.map(g =>
    `<label><input type="checkbox" value="${g.id}" ${set.has(g.id) ? 'checked' : ''}> GPU ${g.id}: ${esc(g.name || g.vendor)} (${g.total_vram_gb} GB)</label>`
  ).join('');
}

function renderConnectSnippet() {
  const el = $('connect-snippet');
  if (!el) return;
  const origin = window.location.origin;
  const first = state.models.find(m => m.enabled);
  const modelId = first ? (first.swap_name || first.id) : 'active';
  el.textContent = `Base URL: ${origin}/v1\n\ncurl ${origin}/v1/chat/completions \\\n  -H "Content-Type: application/json" \\\n  -d '{"model":"${modelId}","messages":[{"role":"user","content":"Hello"}]}'`;
}

async function loadSettingsPage() {
  try {
    const s = await api('/api/settings');
    state.loadedSettings = s;
    $('s-app-name').value = s.app_name || 'Switchgear';
    $('s-api-only-ports').value = (s.api_only_ports || []).join(', ');
    $('s-sync-timeout').value = s.sync_wait_timeout_s ?? 900;
    $('s-keepalive').value = s.sse_keepalive_s ?? 10;
    $('s-max-queue').value = s.max_queue ?? 1000;
    $('s-log-ring').value = s.log_ring ?? 2000;
    state.listenRows = [...(s.listen || ['127.0.0.1:8899'])];
    renderListenRows();

    $('s-min-vram').value = s.min_vram_gb ?? 4.0;
    $('s-colocate').value = s.allow_colocation_default ? 'true' : 'false';
    $('s-custom-dev-env').value = s.custom_device_env_var || '';
    renderIgnoreGpus(s.ignore_gpus || []);
    state.customGpuRows = (s.custom_gpus || []).map(g => ({ ...g }));
    renderSettingsGpuRows();

    $('s-default-hold').value = s.default_hold_seconds ?? 900;
    $('s-replica-step').value = s.replica_port_step ?? 1;
    const th = s.tier_hold_seconds || {};
    $('s-hold-interactive').value = th.interactive ?? 900;
    $('s-hold-batch').value = th.batch ?? 300;
    $('s-hold-image').value = th.image ?? 300;
    $('s-hold-embedding').value = th.embedding ?? 600;
    populateModelSelect('s-idle-fallback', s.idle_fallback_model || '');
    populateModelSelect('s-stepdown-fallback', s.stepdown_fallback_model || '');
    $('s-liveness').value = s.liveness_check_interval_s ?? 60;
    $('s-idle-reset').value = s.idle_reset_interval_s ?? 1200;
    $('s-min-free-ram').value = s.min_free_ram_gb ?? 4.0;

    $('s-active-alias').checked = s.enable_active_alias !== false;
    $('s-strip-images').checked = s.strip_history_images_for_text_models !== false;
    $('s-req-log-path').value = s.request_log_path || '';

    $('settings-error').textContent = '';
    renderConnectSnippet();
  } catch (e) {
    toast('failed loading settings: ' + e.message, 'error');
  }
}

$('s-reload').addEventListener('click', loadSettingsPage);
$('s-save').addEventListener('click', async () => {
  const err = $('settings-error'); err.textContent = '';
  const apiPortsRaw = $('s-api-only-ports').value.split(',').map(s => s.trim()).filter(Boolean);
  const apiOnlyPorts = [];
  for (const p of apiPortsRaw) {
    const n = parseInt(p, 10);
    if (isNaN(n) || n < 1 || n > 65535) { err.textContent = `invalid API-only port: ${p}`; return; }
    apiOnlyPorts.push(n);
  }
  const listen = state.listenRows.map(s => s.trim()).filter(Boolean);
  const ignoreGpus = $$('#s-ignore-gpus input:checked').map(c => parseInt(c.value, 10));
  const customGpus = state.customGpuRows
    .filter(g => g.name && g.name.trim())
    .map(g => ({ vendor: g.vendor, name: g.name.trim(), vram_gb: Number(g.vram_gb || 0) }));

  const body = {
    app_name: $('s-app-name').value.trim() || 'Switchgear',
    api_only_ports: apiOnlyPorts,
    listen: listen.length ? listen : ['127.0.0.1:8899'],
    sync_wait_timeout_s: parseInt($('s-sync-timeout').value || '900', 10),
    sse_keepalive_s: parseInt($('s-keepalive').value || '10', 10),
    max_queue: parseInt($('s-max-queue').value || '1000', 10),
    log_ring: parseInt($('s-log-ring').value || '2000', 10),
    min_vram_gb: parseFloat($('s-min-vram').value || '4.0'),
    allow_colocation_default: $('s-colocate').value === 'true',
    custom_device_env_var: $('s-custom-dev-env').value.trim() || null,
    ignore_gpus: ignoreGpus,
    custom_gpus: customGpus,
    default_hold_seconds: parseInt($('s-default-hold').value || '900', 10),
    replica_port_step: parseInt($('s-replica-step').value || '1', 10),
    tier_hold_seconds: {
      interactive: parseInt($('s-hold-interactive').value || '900', 10),
      batch: parseInt($('s-hold-batch').value || '300', 10),
      image: parseInt($('s-hold-image').value || '300', 10),
      embedding: parseInt($('s-hold-embedding').value || '600', 10),
    },
    idle_fallback_model: $('s-idle-fallback').value || null,
    stepdown_fallback_model: $('s-stepdown-fallback').value || null,
    liveness_check_interval_s: parseFloat($('s-liveness').value || '60'),
    idle_reset_interval_s: parseFloat($('s-idle-reset').value || '1200'),
    min_free_ram_gb: (() => {
      const raw = $('s-min-free-ram').value;
      const v = parseFloat(raw === '' ? '4' : raw);
      return isNaN(v) || v < 0 ? 4.0 : v;
    })(),
    enable_active_alias: $('s-active-alias').checked,
    strip_history_images_for_text_models: $('s-strip-images').checked,
    request_log_path: $('s-req-log-path').value.trim() || null,
  };
  try {
    const cur = state.loadedSettings || await api('/api/settings');
    for (const k of Object.keys(cur)) { if (!(k in body)) body[k] = cur[k]; }
    await api('/api/settings', { method: 'PUT', body: JSON.stringify(body) });
    toast('settings saved', 'success');
    await refreshAll();
    await loadSettingsPage();
  } catch (e) { err.textContent = e.message; }
});

$('s-export').addEventListener('click', async () => {
  try {
    const bundle = await api('/api/config/export');
    const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'switchgear-config.json';
    a.click();
    URL.revokeObjectURL(a.href);
    toast('config exported', 'success');
  } catch (e) { toast(e.message, 'error'); }
});
$('s-import-btn').addEventListener('click', () => $('s-import-file').click());
$('s-import-file').addEventListener('change', async (e) => {
  const file = e.target.files && e.target.files[0];
  e.target.value = '';
  if (!file) return;
  try {
    const bundle = JSON.parse(await file.text());
    await api('/api/config/import', { method: 'POST', body: JSON.stringify(bundle) });
    toast('config imported', 'success');
    await refreshAll();
    await loadSettingsPage();
  } catch (err) { toast('import failed: ' + err.message, 'error'); }
});
$('s-backup').addEventListener('click', async () => {
  try {
    const r = await api('/api/config/backup', { method: 'POST', body: '{}' });
    toast(`backup written: ${r.path}`, 'success');
  } catch (e) { toast(e.message, 'error'); }
});
$('btn-copy-curl').addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText($('connect-snippet').textContent);
    toast('copied snippet', 'success');
  } catch (e) { toast('copy failed', 'error'); }
});

/* ---------------- Event Delegation ---------------- */
$('gear-gates').addEventListener('click', async (e) => {
  const unshift = e.target.closest('[data-gear-unload]');
  if (unshift) {
    e.stopPropagation();
    onInstanceAction('unload', unshift.dataset.gearUnload, null);
    return;
  }
  const neutral = e.target.closest('[data-gear-neutral]');
  if (neutral) {
    const insts = (state.status && state.status.instances) || [];
    if (!insts.length) { toast('all GPUs already in standby', 'info'); return; }
    const ok = await confirmDialog('Unload All Models', 'Unload all currently loaded models?');
    if (!ok) return;
    try {
      await api('/api/models/unload', { method: 'POST', body: '{}' });
      toast('all models unloaded', 'success');
      setTimeout(refreshAll, 350);
    } catch (err) { toast(err.message, 'error'); }
    return;
  }
  const gate = e.target.closest('[data-gear-model]');
  if (gate) {
    const mid = gate.dataset.gearModel;
    const motorVal = $('target-motor-select').value;
    const gpus = motorVal !== 'auto' ? [parseInt(motorVal, 10)] : null;
    onLoad(mid, gpus);
  }
});
$('gear-gates').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' || e.key === ' ') {
    const gate = e.target.closest('[data-gear-model]');
    if (gate && e.target === gate) { e.preventDefault(); gate.click(); }
  }
});
$('gb-quick-actions').addEventListener('click', (e) => {
  const rep = e.target.closest('[data-shift-replica]');
  if (rep) onLoad(rep.dataset.shiftReplica, null);
});
$('bay-grid').addEventListener('click', (e) => {
  const instBtn = e.target.closest('.inst-btn');
  if (instBtn) { onInstanceAction(instBtn.dataset.action, instBtn.dataset.model, instBtn.dataset.replica); return; }
  const loadBtn = e.target.closest('[id^="load-btn-"]');
  if (loadBtn) {
    const sel = loadBtn.parentElement.querySelector('select');
    const gid = loadBtn.dataset.gpuId != null ? parseInt(loadBtn.dataset.gpuId, 10) : null;
    const m = state.models.find(x => x.id === (sel ? sel.value : ''));
    const explicit = (m && Number(m.gpu_count || 1) === 1 && gid != null && !isNaN(gid)) ? [gid] : null;
    onLoad(sel ? sel.value : '', explicit);
  }
});
$('queue-body').addEventListener('click', (e) => {
  const cancel = e.target.closest('[data-job-cancel]');
  if (cancel) { onJobCancel(cancel.dataset.jobCancel); return; }
  const promote = e.target.closest('[data-job-promote]');
  if (promote) onJobPromote(promote.dataset.jobPromote);
});
$('roster-body').addEventListener('click', (e) => {
  const shift = e.target.closest('[data-shift]');
  if (shift) { onLoad(shift.dataset.shift); return; }
  const edit = e.target.closest('[data-edit]');
  if (edit) { openEditor(edit.dataset.edit); return; }
  const dup = e.target.closest('[data-dup]');
  if (dup) { onDuplicate(dup.dataset.dup); return; }
  const toggle = e.target.closest('[data-toggle]');
  if (toggle) { onToggleEnabled(toggle.dataset.toggle); return; }
  const del = e.target.closest('[data-del]');
  if (del) onDelete(del.dataset.del);
});

/* ---------------- Boot ---------------- */
refreshAll();
refreshTimeline();
setInterval(refreshTimeline, 5000);
setInterval(refreshQueue, 3000);
setInterval(refreshGpus, 3000);
connectSSE();
})();
