/* Main controller for MLXLocalSkydive v4.1 Dark Liquid Glass UI. */
import {
  renderAutomationPage,
  renderCapabilitiesPage,
  renderConversation,
  renderMemoryPage,
  renderRightInspector,
  renderTasksPage,
  renderUnitTimeline,
} from './views.js';

const params = new URLSearchParams(window.location.search);
if (params.get('native') === '1') {
  document.documentElement.dataset.native = '1';
}

const nativeBridge = window.webkit?.messageHandlers?.skydive || null;
const postNative = (action, extra = {}) => {
  if (!nativeBridge) return false;
  try {
    nativeBridge.postMessage({ action, ...extra });
    return true;
  } catch {
    return false;
  }
};

const state = {
  data: null,
  history: [],
  media: null,
  memory: null,
  memQuery: '',
  caps: null,
  mcpOutput: '',
  schedules: null,
  permissions: null,
  viewport: null,
  interpLang: localStorage.getItem('skydive.interpLang') || 'en',
  timeline: [],
  timelineMode: localStorage.getItem('skydive.tlMode') || 'single',
  activeNav: 'live',
  activeInsp: 'tasks',
  micMuted: false,
  ws: null,
  retryMs: 800,
};

const savedPalette = params.get('palette') || localStorage.getItem('skydive.palette');
if (savedPalette === 'cyber' || savedPalette === 'nebula') {
  setPalette(savedPalette, false);
}
const initNav = params.get('nav');
if (initNav && ['live', 'tasks', 'memory', 'capabilities', 'automation'].includes(initNav)) {
  state.activeNav = initNav;
}

const $ = (sel) => document.querySelector(sel);

const PAGE_TITLES = {
  live: 'Live Session',
  tasks: 'Background Tasks',
  memory: 'Memory',
  capabilities: 'Capabilities',
  automation: 'Automation',
};

function setPalette(pal, persist = true) {
  document.documentElement.dataset.palette = pal;
  document.querySelectorAll('[data-set-palette]').forEach((b) => {
    b.classList.toggle('is-active', b.dataset.setPalette === pal);
  });
  if (persist) localStorage.setItem('skydive.palette', pal);
}

async function fetchJSON(url, opts = {}) {
  const res = await fetch(url, opts);
  let data = null;
  try { data = await res.json(); } catch { /* ignore */ }
  if (!res.ok) {
    throw new Error(data?.detail || data?.error || `HTTP ${res.status}`);
  }
  return data;
}

function showToast(msg, kind = 'info', dismissible = false) {
  const host = $('#toast-host');
  if (!host) return;
  const el = document.createElement('div');
  const cls = kind === 'ok' ? 'is-ok' : kind === 'err' ? 'is-err' : kind === 'warn' ? 'is-warn' : '';
  el.className = `toast-item ${cls}`;
  const span = document.createElement('span');
  span.textContent = String(msg || '');
  el.appendChild(span);
  let timer = null;
  if (dismissible) {
    const btn = document.createElement('button');
    btn.className = 'toast-dismiss';
    btn.type = 'button';
    btn.textContent = '×';
    btn.addEventListener('click', () => { clearTimeout(timer); el.remove(); });
    el.appendChild(btn);
  }
  host.appendChild(el);
  timer = setTimeout(() => { el.remove(); }, kind === 'warn' ? 7000 : 2800);
}

async function postJSON(url, body = {}) {
  return fetchJSON(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

function updateVU(level = 0) {
  const bars = $('#vu-meter')?.querySelectorAll('i');
  if (!bars) return;
  const clamped = Math.max(0, Math.min(1, Number(level) || 0));
  const shapes = [0.45, 0.72, 0.96, 1.0, 0.9, 0.68, 0.42];
  bars.forEach((b, i) => {
    const h = state.micMuted ? 5 : Math.max(5, Math.round(5 + 21 * clamped * shapes[i]));
    b.style.height = `${h}px`;
    b.style.opacity = state.micMuted ? '0.28' : String(0.45 + 0.55 * clamped);
  });
}

function renderChrome() {
  const d = state.data;
  if (!d) return;

  const halted = Boolean(d.kill_switch?.tripped || d.state === 'halted');
  const paused = Boolean(d.takeover?.paused);
  const interp = Boolean(d.interpreter?.enabled);
  const dot = $('#engine-dot');
  const sub = $('#engine-sub');
  const lat = $('#engine-latency');
  const killBtn = $('#btn-kill');

  dot.classList.toggle('is-err', halted);
  dot.classList.toggle('is-warn', !halted && (paused || !d.omni?.ready));
  sub.textContent = halted ? 'Kill-switch tripped' : paused ? 'Automation paused' : d.omni?.ready ? 'Resident Metal ready' : d.omni?.loading ? 'Loading Q4_K_M…' : 'Offline';
  lat.textContent = d.decision_ms > 0 ? `${Math.round(d.decision_ms)} ms` : '— ms';
  killBtn.textContent = halted ? 'Reset' : 'Kill';
  killBtn.classList.toggle('is-halted', halted);

  const pillState = $('#pill-state');
  const sLabel = halted ? 'HALTED' : paused ? 'PAUSED' : d.idle_sleeping ? 'STANDBY' : d.duplex_mode === 'SPEAK' ? 'SPEAKING' : d.state === 'executing' ? 'EXECUTING' : 'LISTENING';
  pillState.textContent = sLabel;
  pillState.className = `meta-pill ${halted ? 'pill-coral' : paused ? 'pill-gold' : 'pill-emerald'}`;

  const ecoBtn = $('#btn-eco');
  if (ecoBtn) {
    const eco = d.eco || {};
    const on = Boolean(eco.enabled);
    const fps = eco.effective_vision_fps ?? 1.0;
    ecoBtn.classList.toggle('is-eco', on);
    ecoBtn.textContent = on ? `${eco.throttled ? '0.2 FPS (Eco)' : '1.0 FPS · Eco'}` : `${fps === 0.2 ? '0.2 FPS' : '1.0 FPS'}`;
    ecoBtn.title = on
      ? `Eco mode ON (${eco.idle_after_s ?? 30}s idle → 0.2 FPS; skipped ${eco.frames_skipped ?? 0})`
      : 'Click to enable Eco mode (drop idle vision to 0.2 FPS)';
  }
  const perms = state.permissions;
  if (perms) {
    for (const kind of ['microphone', 'screen_recording', 'accessibility']) {
      const chip = document.querySelector(`[data-open-perm="${kind}"]`);
      if (!chip) continue;
      const ok = perms[kind]?.granted === true;
      chip.classList.toggle('is-ok', ok);
      chip.classList.toggle('is-missing', !ok);
      chip.title = ok ? `${kind.replace('_', ' ')}: granted` : `${kind.replace('_', ' ')}: click to open System Settings`;
    }
  }
  $('#pill-vault').textContent = `${d.kill_switch?.vault_count ?? 19} Vaults`;
  const pillInterp = $('#pill-interp');
  pillInterp.hidden = !interp;
  if (interp) pillInterp.textContent = `Interpret → ${(d.interpreter?.target_language || 'en').toUpperCase()}`;

  const interpBtn = $('#btn-interpret');
  interpBtn.classList.toggle('is-active', interp);
  const langSel = $('#interp-lang');
  if (langSel && langSel.value !== (interp ? (d.interpreter?.target_language || state.interpLang) : state.interpLang)) {
    langSel.value = interp ? (d.interpreter?.target_language || state.interpLang) : state.interpLang;
  }
  $('#btn-stop').textContent = paused ? 'Resume' : 'Stop';

  // Badges
  const busN = (d.agent_bus?.active ?? 0) + (d.agent_bus?.queued ?? 0);
  const bt = $('#nav-badge-tasks');
  bt.hidden = busN === 0;
  bt.textContent = String(busN);
  $('#insp-badge-tasks').textContent = String(busN);

  const memN = d.memory?.memories ?? 0;
  const bm = $('#nav-badge-memory');
  bm.hidden = memN === 0;
  bm.textContent = String(memN);

  const autoN = d.scheduler?.enabled_count ?? 0;
  const ba = $('#nav-badge-auto');
  ba.hidden = autoN === 0;
  ba.textContent = String(autoN);

  $('#insp-badge-cw').textContent = String(d.media_context?.total_segments ?? 0);

  // Global banner
  const banner = $('#global-banner');
  const pc = d.pending_confirmation;
  if (halted) {
    banner.hidden = false;
    banner.className = 'global-banner is-danger';
    banner.innerHTML = `<span>Emergency Kill-Switch active: ${d.kill_switch?.reason || 'Halted'}</span><button class="btn-sm btn-primary" data-banner-reset="1" type="button">Reset Safety</button>`;
  } else if (paused) {
    banner.hidden = false;
    banner.className = 'global-banner';
    banner.innerHTML = `<span>Paused by physical input takeover.</span><button class="btn-sm btn-primary" data-banner-resume="1" type="button">Resume</button>`;
  } else if (pc && state.activeNav !== 'live') {
    banner.hidden = false;
    banner.className = 'global-banner';
    banner.innerHTML = `<span>Tier 3 Approval required: ${pc.summary}</span><button class="btn-sm btn-approve" data-confirm-id="${pc.confirm_id}" data-approve="1" type="button">Approve</button>`;
  } else {
    banner.hidden = true;
  }

  // Input placeholder reflects pending question
  const pq = d.agent_bus?.pending_question;
  $('#command-input').placeholder = pq?.text
    ? `Answer: ${pq.text}`
    : 'Ask, delegate, or run a reflex…';

  // Timeline mode button label
  const tlBtn = $('#btn-timeline-mode');
  tlBtn.textContent = state.timelineMode === 'tracks' ? 'Single' : '3-Track';
  tlBtn.classList.toggle('is-active', state.timelineMode === 'tracks');
}

function renderActiveView() {
  renderChrome();
  if (state.activeNav === 'live') {
    renderUnitTimeline($('#unit-timeline'), state.timeline, state.timelineMode, $('#tl-stats'), state.data);
    const scroller = $('#stream-scroll');
    const nearBottom = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 120;
    renderConversation($('#stream-content'), state.history, state.data);
    if (nearBottom) scroller.scrollTop = scroller.scrollHeight;
    renderRightInspector($('#inspector-body'), state.data, state.media, state.activeInsp, state.viewport);
  } else if (state.activeNav === 'tasks') {
    renderTasksPage($('#page-tasks'), state.data, state.viewport);
  } else if (state.activeNav === 'memory') {
    renderMemoryPage($('#page-memory'), state.memory, state.memQuery);
  } else if (state.activeNav === 'capabilities') {
    renderCapabilitiesPage($('#page-capabilities'), state.caps, state.mcpOutput);
  } else if (state.activeNav === 'automation') {
    renderAutomationPage($('#page-automation'), state.schedules);
  }
}

function switchNav(nav) {
  state.activeNav = nav;
  $('#page-title').textContent = PAGE_TITLES[nav] || 'Live Session';
  document.querySelectorAll('.nav-item').forEach((b) => b.classList.toggle('is-active', b.dataset.nav === nav));
  document.querySelectorAll('.view').forEach((v) => v.classList.toggle('is-active', v.id === `view-${nav}`));
  if (nav === 'memory') refreshMemory(state.memQuery);
  if (nav === 'capabilities') refreshCaps();
  if (nav === 'automation') refreshSchedules();
  renderActiveView();
}

async function refreshState() {
  try {
    const d = await fetchJSON('/api/state');
    state.data = d;
    if (Array.isArray(d.unit_timeline)) state.timeline = d.unit_timeline;
    renderActiveView();
  } catch {
    $('#engine-sub').textContent = 'Bridge disconnected';
  }
}

async function refreshHistory() {
  try {
    const h = await fetchJSON('/api/history?limit=80');
    state.history = h.items || [];
    if (state.activeNav === 'live') renderActiveView();
  } catch { /* ignore */ }
}

async function refreshMedia() {
  try {
    state.media = await fetchJSON('/api/media/transcript?last_minutes=15');
    if (state.activeNav === 'live' && state.activeInsp === 'cowatch') renderActiveView();
  } catch { /* ignore */ }
}

async function refreshMemory(q = '') {
  state.memQuery = q;
  try {
    state.memory = await fetchJSON(`/api/memory?q=${encodeURIComponent(q)}&limit=30`);
    if (state.activeNav === 'memory') renderActiveView();
  } catch { /* ignore */ }
}

async function refreshCaps() {
  try {
    state.caps = await fetchJSON('/api/capabilities');
    if (state.activeNav === 'capabilities') renderActiveView();
  } catch { /* ignore */ }
}

async function refreshSchedules() {
  try {
    state.schedules = await fetchJSON('/api/schedules');
    if (state.activeNav === 'automation') renderActiveView();
  } catch { /* ignore */ }
}

async function refreshPermissions() {
  try {
    state.permissions = await fetchJSON('/api/permissions');
    renderChrome();
  } catch { /* ignore */ }
}

async function refreshViewport() {
  try {
    const vp = await fetchJSON('/api/bus/viewport');
    state.viewport = vp?.image_b64 ? vp : null;
    if (state.activeNav === 'live' || state.activeNav === 'tasks') renderActiveView();
  } catch { /* ignore */ }
}

function connectWS() {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(`${proto}//${window.location.host}/ws/duplex`);
  state.ws = ws;
  ws.onopen = () => { state.retryMs = 800; };
  ws.onmessage = (ev) => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    const t = msg.type;
    if (t === 'unit_beat') {
      state.timeline.push(msg);
      if (state.timeline.length > 60) state.timeline.shift();
      if (state.activeNav === 'live') {
        renderUnitTimeline($('#unit-timeline'), state.timeline, state.timelineMode, $('#tl-stats'), state.data);
      }
    } else if (t === 'audio_delta' && msg.text && state.data) {
      state.data.duplex_mode = 'SPEAK';
      state.data.last_ai_text = ((state.data.last_ai_text || '') + msg.text).slice(-240);
      if (state.activeNav === 'live') renderActiveView();
    } else if (t === 'bus_viewport') {
      state.viewport = msg;
      if (state.activeNav === 'live' || state.activeNav === 'tasks') renderActiveView();
    } else if (t === 'warning') {
      showToast(msg.message || 'Warning', 'warn', true);
      refreshState();
    } else if (['duplex_state', 'tool_event', 'bus_event', 'bus_done', 'bus_task', 'bus_question', 'bus_question_cleared', 'confirm_required', 'confirm_cleared', 'interpreter_mode', 'schedule_fired', 'schedule_updated'].includes(t)) {
      refreshState();
      if (['tool_event', 'duplex_state', 'interpreter_mode', 'bus_task'].includes(t)) refreshHistory();
      if (['schedule_fired', 'schedule_updated'].includes(t) && state.activeNav === 'automation') refreshSchedules();
    }
  };
  ws.onclose = () => {
    setTimeout(connectWS, state.retryMs);
    state.retryMs = Math.min(8000, state.retryMs * 1.5);
  };
}

// Native Swift <-> WKWebView push channel
window.__skydiveNative = {
  setAudio({ level, muted }) {
    if (typeof muted === 'boolean') {
      state.micMuted = muted;
      const mb = $('#btn-mic');
      mb.classList.toggle('is-muted', muted);
      mb.classList.toggle('is-live', !muted);
    }
    updateVU(level);
  },
  setNav(nav) {
    if (PAGE_TITLES[nav]) switchNav(nav);
  },
};

// Event bindings
document.addEventListener('click', async (ev) => {
  try {
  const navBtn = ev.target.closest('[data-nav]');
  if (navBtn) return switchNav(navBtn.dataset.nav);

  const jumpBtn = ev.target.closest('[data-nav-jump]');
  if (jumpBtn) return switchNav(jumpBtn.dataset.navJump);

  const palBtn = ev.target.closest('[data-set-palette]');
  if (palBtn) return setPalette(palBtn.dataset.setPalette);

  const inspBtn = ev.target.closest('[data-insp]');
  if (inspBtn) {
    state.activeInsp = inspBtn.dataset.insp;
    document.querySelectorAll('.insp-tab').forEach((b) => b.classList.toggle('is-active', b.dataset.insp === state.activeInsp));
    if (state.activeInsp === 'cowatch') await refreshMedia();
    return renderActiveView();
  }

  const quick = ev.target.closest('[data-quick]');
  if (quick) {
    const r = await postJSON('/api/task', { goal: quick.dataset.quick });
    showToast(r.final_reply || r.detail || 'Task sent', 'ok');
    refreshHistory();
    return refreshState();
  }

  const confBtn = ev.target.closest('[data-confirm-id]');
  if (confBtn) {
    await postJSON('/api/confirm', { confirm_id: confBtn.dataset.confirmId, approve: confBtn.dataset.approve === '1' });
    showToast(confBtn.dataset.approve === '1' ? 'Approved' : 'Denied', 'info');
    return refreshState();
  }

  const ansBtn = ev.target.closest('[data-answer]');
  if (ansBtn) {
    await postJSON('/api/bus/answer', { answer: ansBtn.dataset.answer, question_id: ansBtn.dataset.qid || '' });
    showToast(`Replied: ${ansBtn.dataset.answer}`, 'ok');
    return refreshState();
  }

  const permBtn = ev.target.closest('[data-open-perm]');
  if (permBtn && permBtn.classList.contains('is-missing')) {
    await postJSON('/api/permissions/open', { kind: permBtn.dataset.openPerm });
    showToast(`Opened System Settings for ${permBtn.dataset.openPerm.replace('_', ' ')}`, 'info');
    return;
  }

  const takeoverBtn = ev.target.closest('[data-bus-takeover]');
  if (takeoverBtn) {
    await postJSON('/api/bus/delegate', { action: 'cancel', task_id: takeoverBtn.dataset.tid || '' });
    await postJSON('/api/pause', { reason: 'User took over from mini-viewport' });
    showToast('Took over control — background task paused', 'info');
    return refreshState();
  }

  const busBtn = ev.target.closest('[data-bus-act]');
  if (busBtn) {
    const r = await postJSON('/api/bus/delegate', { action: busBtn.dataset.busAct, task_id: busBtn.dataset.tid || '' });
    showToast(r.detail || `Bus: ${busBtn.dataset.busAct}`, 'ok');
    return refreshState();
  }

  const memDel = ev.target.closest('[data-mem-del]');
  if (memDel) {
    await fetchJSON(`/api/memory/${memDel.dataset.memDel}`, { method: 'DELETE' });
    showToast('Memory deleted', 'info');
    return refreshMemory(state.memQuery);
  }

  const schDel = ev.target.closest('[data-sch-del]');
  if (schDel) {
    await fetchJSON(`/api/schedules/${schDel.dataset.schDel}`, { method: 'DELETE' });
    showToast('Schedule deleted', 'info');
    return refreshSchedules();
  }

  const mcpTools = ev.target.closest('[data-mcp-tools]');
  if (mcpTools) {
    const name = mcpTools.dataset.mcpTools;
    state.mcpOutput = `Listing tools for ${name}…`;
    renderActiveView();
    const res = await fetchJSON(`/api/mcp/tools?server=${encodeURIComponent(name)}`);
    state.mcpOutput = JSON.stringify(res.servers?.[name] || res, null, 2);
    return renderActiveView();
  }

  const mcpDel = ev.target.closest('[data-mcp-del]');
  if (mcpDel) {
    await fetchJSON(`/api/mcp/servers/${encodeURIComponent(mcpDel.dataset.mcpDel)}`, { method: 'DELETE' });
    showToast(`Removed MCP server: ${mcpDel.dataset.mcpDel}`, 'info');
    return refreshCaps();
  }

  if (ev.target.closest('#btn-mcp-reload')) {
    await postJSON('/api/mcp/reload');
    showToast('MCP config reloaded', 'ok');
    return refreshCaps();
  }

  if (ev.target.closest('[data-act="media-reset"]')) {
    await postJSON('/api/media/reset');
    showToast('Co-Watch buffer cleared', 'info');
    return refreshMedia();
  }
  if (ev.target.closest('[data-act="media-refresh"]')) return refreshMedia();
  if (ev.target.closest('[data-banner-reset]')) { await postJSON('/api/reset'); showToast('Safety reset', 'ok'); return refreshState(); }
  if (ev.target.closest('[data-banner-resume]')) { await postJSON('/api/resume'); showToast('Automation resumed', 'ok'); return refreshState(); }
  } catch (err) {
    showToast(err.message || 'Request failed', 'err');
  }
});

document.addEventListener('change', async (ev) => {
  try {
    if (ev.target.id === 'toggle-lean') {
      await postJSON('/api/capabilities/lean', { enabled: ev.target.checked });
      showToast(ev.target.checked ? 'Foreground lean mode ON (6 tools)' : 'Full mode ON (26 tools)', 'ok');
      await refreshCaps();
      await refreshState();
    } else if (ev.target.id === 'interp-lang') {
      state.interpLang = ev.target.value || 'en';
      localStorage.setItem('skydive.interpLang', state.interpLang);
      showToast(`Interpreter target: ${state.interpLang.toUpperCase()}`, 'info');
    }
  } catch (err) {
    showToast(err.message || 'Update failed', 'err');
  }
});

document.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  try {
  if (f.id === 'command-form') {
    const inp = $('#command-input');
    const txt = inp.value.trim();
    if (!txt) return;
    inp.value = '';
    const r = await postJSON('/api/task', { goal: txt });
    if (r.status === 'answered_question') showToast('Answered agent question', 'ok');
    else if (r.final_reply) showToast(r.final_reply, 'ok');
    refreshHistory();
    refreshState();
  } else if (f.dataset.answerForm) {
    const ans = f.answer.value.trim();
    if (!ans) return;
    await postJSON('/api/bus/answer', { answer: ans, question_id: f.dataset.answerForm });
    showToast('Answer sent', 'ok');
    refreshState();
  } else if (f.dataset.followupForm) {
    const goal = f.goal.value.trim();
    if (!goal) return;
    const r = await postJSON('/api/bus/delegate', { action: 'follow_up', task_id: f.dataset.followupForm, goal });
    f.reset();
    showToast(r.detail || 'Follow-up sent', 'ok');
    refreshState();
  } else if (f.id === 'form-bus-new') {
    const r = await postJSON('/api/bus/delegate', { action: 'new', goal: f.goal.value.trim(), mode: f.mode.value });
    f.reset();
    showToast(r.detail || 'Task queued', 'ok');
    refreshState();
  } else if (f.id === 'form-mem-search') {
    refreshMemory(f.q.value.trim());
  } else if (f.id === 'form-mem-profile') {
    await postJSON('/api/memory', { key: f.key.value.trim(), value: f.value.value.trim() });
    f.reset();
    showToast('Profile saved', 'ok');
    refreshMemory(state.memQuery);
  } else if (f.id === 'form-mem-add') {
    await postJSON('/api/memory', { content: f.content.value.trim(), category: f.category.value.trim() || 'fact', tags: f.tags.value.trim() });
    f.reset();
    showToast('Memory saved', 'ok');
    refreshMemory(state.memQuery);
  } else if (f.id === 'form-sch-add') {
    await postJSON('/api/schedules', {
      kind: f.kind.value,
      text: f.text.value.trim(),
      delay_s: Number(f.delay_s.value || 0),
      interval_s: Number(f.interval_s.value || 0),
    });
    f.reset();
    showToast('Schedule created', 'ok');
    refreshSchedules();
  } else if (f.id === 'form-mcp-add') {
    const argsRaw = f.args.value.trim();
    const args = argsRaw ? argsRaw.split(/\s+/) : [];
    await postJSON('/api/mcp/servers', { name: f.name.value.trim(), command: f.command.value.trim(), args });
    f.reset();
    showToast('MCP server saved', 'ok');
    refreshCaps();
  } else if (f.id === 'form-mcp-call') {
    let parsedArgs = {};
    const raw = f.args.value.trim();
    if (raw) parsedArgs = JSON.parse(raw);
    const res = await postJSON('/api/mcp/call', { server: f.server.value.trim(), tool: f.tool.value.trim(), args: parsedArgs });
    state.mcpOutput = JSON.stringify(res, null, 2);
    showToast(res.ok ? 'MCP call succeeded' : (res.error || 'MCP call failed'), res.ok ? 'ok' : 'err');
    renderActiveView();
  }
  } catch (err) {
    showToast(err.message || 'Action failed', 'err');
  }
});

$('#btn-orb-mode').addEventListener('click', () => {
  if (!postNative('minimizeToOrb')) {
    alert('Float Orb mode is available inside MLXLocalSkydive.app.');
  }
});
$('#btn-mic').addEventListener('click', () => {
  if (!postNative('toggleMic')) {
    state.micMuted = !state.micMuted;
    updateVU(0);
  }
});
$('#btn-interpret').addEventListener('click', async () => {
  const cur = Boolean(state.data?.interpreter?.enabled);
  const lang = $('#interp-lang')?.value || state.interpLang || 'en';
  try {
    if (!postNative('toggleInterpret', { current: cur, lang })) {
      await postJSON('/api/interpreter', { enabled: !cur, target_language: lang });
    }
    showToast(!cur ? `Live Interpret ON (→ ${lang.toUpperCase()})` : 'Live Interpret OFF', 'ok');
    refreshState();
  } catch (err) {
    showToast(err.message || 'Interpreter toggle failed', 'err');
  }
});
$('#btn-interrupt').addEventListener('click', async () => {
  if (!postNative('stopOrResume', { paused: false })) {
    await postJSON('/api/cancel', { reason: 'Workspace Interrupt' });
  }
  refreshState();
});
$('#btn-stop').addEventListener('click', async () => {
  const paused = Boolean(state.data?.takeover?.paused);
  if (!postNative('stopOrResume', { paused })) {
    await postJSON(paused ? '/api/resume' : '/api/cancel', { reason: 'Workspace Stop' });
  }
  refreshState();
});
$('#btn-kill').addEventListener('click', async () => {
  const halted = Boolean(state.data?.kill_switch?.tripped);
  if (!postNative('killOrReset', { halted })) {
    await postJSON(halted ? '/api/reset' : '/api/kill', { reason: 'Workspace Kill button' });
  }
  refreshState();
});
$('#btn-eco')?.addEventListener('click', async () => {
  try {
    const cur = Boolean(state.data?.eco?.enabled);
    const r = await postJSON('/api/eco', { enabled: !cur });
    showToast(r.enabled ? 'Eco mode ON (0.2 FPS when idle)' : 'Eco mode OFF (1.0 FPS)', 'ok');
    refreshState();
  } catch (err) {
    showToast(err.message || 'Eco toggle failed', 'err');
  }
});
$('#btn-export-md')?.addEventListener('click', async () => {
  try {
    const res = await fetch('/api/interpreter/transcript?format=markdown');
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const md = await res.text();
    const blob = new Blob([md], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'skydive_transcript.md';
    a.click();
    URL.revokeObjectURL(url);
    showToast('Exported skydive_transcript.md', 'ok');
  } catch (err) {
    showToast(err.message || 'Export failed', 'err');
  }
});
$('#btn-reset-session').addEventListener('click', async () => {
  await postJSON('/api/duplex/reset');
  refreshState();
});
$('#btn-toggle-inspector').addEventListener('click', () => {
  $('#inspector').classList.toggle('is-collapsed');
});
$('#btn-timeline-mode').addEventListener('click', () => {
  state.timelineMode = state.timelineMode === 'tracks' ? 'single' : 'tracks';
  localStorage.setItem('skydive.tlMode', state.timelineMode);
  renderActiveView();
});

// Boot
switchNav(state.activeNav);
Promise.all([refreshState(), refreshHistory(), refreshMedia(), refreshMemory(), refreshCaps(), refreshSchedules(), refreshPermissions(), refreshViewport()]);
connectWS();
setInterval(() => { refreshState(); }, 2200);
setInterval(() => { refreshPermissions(); }, 10000);
setInterval(() => { if (state.activeNav === 'live') refreshHistory(); }, 4500);
setInterval(() => { if (state.activeNav === 'live' && state.activeInsp === 'cowatch') refreshMedia(); }, 3500);
