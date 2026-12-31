/* Modular view renderers for MLXLocalSkydive v4.1 Dark Liquid Glass UI. */

const esc = (v) => String(v ?? '')
  .replace(/&/g, '&amp;')
  .replace(/</g, '&lt;')
  .replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;');

const fmtTime = (ts) => {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString([], { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' });
};

const fmtDur = (ms) => {
  if (!ms || ms <= 0) return '—';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
};

const WINDOWS = 60;

export function renderUnitTimeline(el, units = [], mode = 'single', statsEl = null, state = null) {
  const tail = units.slice(-WINDOWS);
  const pad = Math.max(0, WINDOWS - tail.length);
  const slots = [...Array(pad).fill(null), ...tail];

  if (statsEl && state) {
    const dec = state.decision_ms ? `${Math.round(state.decision_ms)}ms` : '— ms';
    const unitN = state.session?.units_sent ?? 0;
    const qskip = state.session?.quiet_frames_skipped ?? 0;
    statsEl.textContent = [dec, `#${unitN}`, qskip ? `skip ${qskip}` : ''].filter(Boolean).join(' · ');
  }

  if (mode === 'tracks') {
    const tracks = [
      { key: 'audio', label: 'Audio', match: (u) => u.lane === 'listen' || u.lane === 'speak' || u.lane === 'interpret', cls: 'is-on-audio' },
      { key: 'tool', label: 'Tools', match: (u) => u.lane === 'tool' || Boolean(u.tool_name), cls: 'is-on-tool' },
      { key: 'speak', label: 'AI Out', match: (u) => u.lane === 'speak' || u.lane === 'interpret', cls: (u) => (u.lane === 'interpret' ? 'is-on-interp' : 'is-on-speak') },
    ];
    el.innerHTML = tracks.map((tr) => `
      <div class="tl-track-row">
        <span class="tl-track-lbl">${tr.label}</span>
        <div class="tl-track-cells">
          ${slots.map((u) => {
            if (!u) return '<span class="tl-tcell"></span>';
            const on = tr.match(u);
            const cls = typeof tr.cls === 'function' ? tr.cls(u) : tr.cls;
            const tip = `#${u.unit_index} · ${u.lane}${u.decision_ms ? ` · ${u.decision_ms}ms` : ''}${u.interrupted ? ' · barge-in' : ''}`;
            return `<span class="tl-tcell ${on ? cls : ''}" title="${esc(tip)}"></span>`;
          }).join('')}
        </div>
      </div>
    `).join('');
    return;
  }

  el.innerHTML = `<div class="tl-single-row">${slots.map((u) => {
    if (!u) return '<div class="tl-cell-wrap"><div class="tl-cap-empty"></div><div class="tl-cell"></div></div>';
    const tip = `#${u.unit_index} · ${u.lane} · ${fmtTime(u.ts)}${u.decision_ms ? ` · ${u.decision_ms}ms` : ''}${u.interrupted ? ' · Interrupted' : ''}`;
    return `<div class="tl-cell-wrap" title="${esc(tip)}">
      <div class="${u.interrupted ? 'tl-cap-tick' : 'tl-cap-empty'}"></div>
      <div class="tl-cell is-filled lane-${esc(u.lane)}"></div>
    </div>`;
  }).join('')}</div>`;
}

export function renderConversation(el, history = [], state = null) {
  const rows = [];
  let pendingInterpSrc = null;

  for (const item of history) {
    const kind = item.kind;
    if (kind === 'user_voice' || kind === 'user_text') {
      const srcLabel = kind === 'user_text' ? 'Typed' : 'Mic';
      rows.push(`
        <div class="msg-row is-user">
          <div class="bubble bubble-user">${esc(item.text)}</div>
          <div class="msg-meta">${fmtTime(item.ts)} · ${srcLabel}</div>
        </div>
      `);
    } else if (kind === 'bus_task') {
      rows.push(`
        <div class="tool-row" title="${esc(item.summary || '')}">
          <span class="tool-dot ${item.status === 'completed' ? '' : 'is-err'}"></span>
          <span class="tool-name">task:${esc(item.status)}</span>
          <span class="tool-detail">${esc(item.goal || '')} — ${esc(item.summary || '')}</span>
          <span class="tool-ms">${fmtDur(item.ms)}</span>
        </div>
      `);
    } else if (kind === 'interp_source') {
      pendingInterpSrc = item.text || '';
    } else if (kind === 'ai_reply') {
      if (pendingInterpSrc) {
        rows.push(`
          <div class="msg-row is-ai">
            <div class="bubble-interp">
              <div class="interp-src">${esc(pendingInterpSrc)}</div>
              <div class="interp-en">${esc(item.text)}</div>
            </div>
            <div class="msg-meta">${fmtTime(item.ts)} · Simultaneous Interpret</div>
          </div>
        `);
        pendingInterpSrc = null;
      } else {
        rows.push(`
          <div class="msg-row is-ai">
            <div class="bubble bubble-ai">${esc(item.text)}</div>
            <div class="msg-meta">${fmtTime(item.ts)} · MiniCPM-o 5.5</div>
          </div>
        `);
      }
    } else if (kind === 'tool_call') {
      rows.push(`
        <div class="tool-row" title="${esc(item.detail || '')}">
          <span class="tool-dot ${item.ok ? '' : 'is-err'}"></span>
          <span class="tool-name">${esc(item.name)}</span>
          <span class="tool-detail">${esc(item.detail || '')}</span>
          <span class="tool-ms">${fmtDur(item.ms)}</span>
        </div>
      `);
    } else if (kind === 'interpreter_mode') {
      rows.push(`
        <div class="tool-row">
          <span class="tool-dot"></span>
          <span class="tool-name">interpreter</span>
          <span class="tool-detail">${item.enabled ? `Switched to live simultaneous translation → ${String(item.target_language || 'en').toUpperCase()}` : 'Exited live interpreter mode'}</span>
        </div>
      `);
    }
  }

  // Streaming live AI reply bubble
  if (state?.last_ai_text && state.duplex_mode === 'SPEAK') {
    rows.push(`
      <div class="msg-row is-ai">
        <div class="bubble bubble-ai">${esc(state.last_ai_text)}<span class="typing-caret"></span></div>
        <div class="msg-meta">Speaking live…</div>
      </div>
    `);
  }

  if (!rows.length) {
    el.innerHTML = `
      <div class="empty-stage">
        <div class="empty-orb"></div>
        <h2>Ready for Full-Duplex Voice & Screen</h2>
        <p>Speak naturally in English or Chinese. MiniCPM-o 5.5 listens continuously, watches your screen at 1.0 FPS, and delegates multi-step tasks to the background bus.</p>
        <div class="chip-row">
          <button class="quick-chip" data-quick="Open Calculator" type="button">Open Calculator</button>
          <button class="quick-chip" data-quick="Open Google Chrome" type="button">Open Chrome</button>
          <button class="quick-chip" data-nav-jump="capabilities" type="button">Inspect 25 Tools</button>
          <button class="quick-chip" data-nav-jump="memory" type="button">Search Memory</button>
        </div>
      </div>
    `;
    return;
  }

  el.innerHTML = rows.join('');
}

function renderViewportCard(vp, activeTask = null) {
  if (!vp || !vp.image_b64) return '';
  const tid = vp.task_id || activeTask?.task_id || '';
  const paused = activeTask?.status === 'paused';
  const trail = (vp.step_log || []).slice(-5).map((s) => `
    <div class="step-trail-row">
      <span class="tool-dot ${s.ok ? '' : 'is-err'}"></span>
      <span class="mono-text">#${esc(s.step)}</span>
      <span>${esc(s.action || s.app || '')}</span>
    </div>
  `).join('');
  return `
    <div class="card viewport-card">
      <div class="card-head">
        <span class="card-title">Live Mini-Viewport</span>
        <span class="meta-pill pill-emerald">Background · Zero Focus Steal</span>
      </div>
      <div class="viewport-frame">
        <img class="viewport-img" src="data:image/jpeg;base64,${esc(vp.image_b64)}" alt="Background agent viewport" />
        <div class="viewport-overlay">
          <span class="viewport-badge">${esc(vp.app || 'Background')}</span>
          <span class="viewport-badge">Step #${esc(vp.step ?? 0)}</span>
        </div>
      </div>
      ${vp.action ? `<div class="card-sub">${esc(vp.action)}</div>` : ''}
      ${trail ? `<div class="step-trail">${trail}</div>` : ''}
      ${tid ? `
        <div class="btn-row">
          <button class="btn-sm" data-bus-act="${paused ? 'resume' : 'pause'}" data-tid="${esc(tid)}" type="button">${paused ? 'Resume' : 'Pause'}</button>
          <button class="btn-sm btn-danger" data-bus-takeover="1" data-tid="${esc(tid)}" type="button">Take Over</button>
        </div>
      ` : ''}
    </div>
  `;
}

export function renderRightInspector(el, state, media, activeTab = 'tasks', viewport = null) {
  if (activeTab === 'cowatch') {
    const mc = state?.media_context || {};
    const segs = media?.segments || [];
    const transcript = media?.transcript || '';
    el.innerHTML = `
      <div class="card">
        <div class="card-head">
          <span class="card-title">ScreenCaptureKit Co-Watch</span>
          <span class="meta-pill ${mc.capture_running ? 'pill-emerald' : 'pill-coral'}">${mc.capture_running ? 'Active' : 'Stopped'}</span>
        </div>
        <div class="tel-grid">
          <div class="tel-cell"><div class="tel-k">Source</div><div class="tel-v">${esc((mc.media_source || 'none').slice(0, 14))}</div></div>
          <div class="tel-cell"><div class="tel-k">Segments</div><div class="tel-v">${mc.total_segments ?? 0}</div></div>
          <div class="tel-cell"><div class="tel-k">Sys RMS</div><div class="tel-v">${Number(mc.live_sys_rms || 0).toFixed(4)}</div></div>
          <div class="tel-cell"><div class="tel-k">Frames</div><div class="tel-v">${mc.frames_streamed ?? 0}</div></div>
        </div>
        <div class="btn-row">
          <button class="btn-sm" data-act="media-reset" type="button">Clear Buffer</button>
          <button class="btn-sm" data-act="media-refresh" type="button">Refresh</button>
        </div>
      </div>
      <div class="section-label">Rolling Media Transcript</div>
      <div class="transcript-box">${esc(transcript || segs.map((s) => `[${s.ts_label || ''}] ${s.text}`).join('\n') || 'Play any video or audio to stream passive context here. Never treated as user commands.')}</div>
      <div class="section-label">Telemetry</div>
      <div class="tel-grid">
        <div class="tel-cell"><div class="tel-k">Decision</div><div class="tel-v">${state?.decision_ms ? `${Math.round(state.decision_ms)}ms` : '—'}</div></div>
        <div class="tel-cell"><div class="tel-k">Commit</div><div class="tel-v">${state?.commit_ms ? `${Math.round(state.commit_ms)}ms` : '—'}</div></div>
        <div class="tel-cell"><div class="tel-k">Quiet Skip</div><div class="tel-v">${state?.session?.quiet_frames_skipped ?? 0}</div></div>
        <div class="tel-cell"><div class="tel-k">Inj Guard</div><div class="tel-v">${state?.injection_guard?.blocked_attempts ?? 0}</div></div>
      </div>
    `;
    return;
  }

  const parts = [];
  const pc = state?.pending_confirmation;
  if (pc) {
    parts.push(`
      <div class="card card-amber">
        <div class="card-head">
          <span class="card-title">Tier 3 Approval Required</span>
          <span class="meta-pill pill-gold">Safety</span>
        </div>
        <div class="card-sub">${esc(pc.summary)}</div>
        <div class="btn-row">
          <button class="btn-sm btn-approve" data-confirm-id="${esc(pc.confirm_id)}" data-approve="1" type="button">Approve</button>
          <button class="btn-sm btn-danger" data-confirm-id="${esc(pc.confirm_id)}" data-approve="0" type="button">Deny</button>
        </div>
      </div>
    `);
  }

  const pq = state?.agent_bus?.pending_question;
  if (pq) {
    const opts = (pq.options || []).map((o) => `<button class="btn-sm" data-answer="${esc(o)}" data-qid="${esc(pq.question_id)}" type="button">${esc(o)}</button>`).join('');
    parts.push(`
      <div class="card card-accent">
        <div class="card-head">
          <span class="card-title">Agent Question</span>
          <span class="meta-pill">${esc(pq.task_id)}</span>
        </div>
        <div class="card-sub">${esc(pq.text)}</div>
        ${opts ? `<div class="btn-row">${opts}</div>` : ''}
        <form class="inline-form" data-answer-form="${esc(pq.question_id)}">
          <input class="field-input field-grow" name="answer" placeholder="Type or speak your answer…" />
          <button class="btn-sm btn-primary" type="submit">Reply</button>
        </form>
      </div>
    `);
  }

  const bus = state?.agent_bus || {};
  const active = bus.active_tasks || [];
  const queued = bus.queued_tasks || [];
  const vpHtml = renderViewportCard(viewport, active[0] || null);
  if (vpHtml) parts.push(vpHtml);
  if (active.length || queued.length) {
    parts.push(`<div class="section-label">Background Bus (${active.length} running · ${queued.length} queued)</div>`);
    for (const t of active) {
      parts.push(`
        <div class="card">
          <div class="card-head">
            <span class="card-title">${esc(t.goal.slice(0, 48))}</span>
            <span class="meta-pill pill-emerald">${esc(t.status)}</span>
          </div>
          <div class="card-sub">${esc(t.summary || `Step ${t.step}/${t.max_steps} · ${t.mode}`)}</div>
          <form class="followup-form" data-followup-form="${esc(t.task_id)}">
            <input name="goal" placeholder="Send follow-up instruction…" autocomplete="off" />
            <button class="btn-sm" type="submit">Send</button>
          </form>
          <div class="btn-row">
            <button class="btn-sm" data-bus-act="${t.status === 'paused' ? 'resume' : 'pause'}" data-tid="${esc(t.task_id)}" type="button">${t.status === 'paused' ? 'Resume' : 'Pause'}</button>
            <button class="btn-sm btn-danger" data-bus-act="cancel" data-tid="${esc(t.task_id)}" type="button">Stop</button>
          </div>
        </div>
      `);
    }
    for (const t of queued) {
      parts.push(`
        <div class="card">
          <div class="card-head">
            <span class="card-title">${esc(t.goal.slice(0, 48))}</span>
            <span class="meta-pill">Queued</span>
          </div>
          <div class="btn-row">
            <button class="btn-sm" data-bus-act="front" data-tid="${esc(t.task_id)}" type="button">Move Up</button>
            <button class="btn-sm btn-danger" data-bus-act="drop" data-tid="${esc(t.task_id)}" type="button">Drop</button>
          </div>
        </div>
      `);
    }
  } else if (!pc && !pq) {
    parts.push(`
      <div class="card">
        <div class="card-title">Background Bus Idle</div>
        <div class="card-sub">Up to ${bus.max_parallel ?? 2} parallel tasks can run while voice stays live. Delegate from voice or the Tasks tab.</div>
      </div>
    `);
  }

  const trace = (state?.trace || []).slice(0, 8);
  if (trace.length) {
    parts.push('<div class="section-label">Recent Activity</div>');
    parts.push(trace.map((tr) => `
      <div class="tool-row" title="${esc(tr.detail)}">
        <span class="tool-dot ${tr.ok ? '' : 'is-err'}"></span>
        <span class="tool-name">${esc(tr.action)}</span>
        <span class="tool-detail">${esc(tr.detail)}</span>
        <span class="tool-ms">${fmtDur(tr.ms)}</span>
      </div>
    `).join(''));
  }
  el.innerHTML = parts.join('');
}

export function renderTasksPage(el, state, viewport = null) {
  const bus = state?.agent_bus || {};
  const active = bus.active_tasks || [];
  const queued = bus.queued_tasks || [];
  const recent = bus.recent_tasks || [];
  const vpHtml = renderViewportCard(viewport, active[0] || null);
  el.innerHTML = `
    <div class="page-grid-3">
      <div class="stat-tile"><div class="stat-val">${active.length}</div><div class="stat-lbl">Active (max ${bus.max_parallel ?? 2})</div></div>
      <div class="stat-tile"><div class="stat-val">${queued.length}</div><div class="stat-lbl">Queued</div></div>
      <div class="stat-tile"><div class="stat-val">${recent.length}</div><div class="stat-lbl">Recent Completed</div></div>
    </div>
    ${vpHtml}
    <div class="card">
      <div class="card-title">Launch Background Task</div>
      <form id="form-bus-new" class="inline-form">
        <input class="field-input field-grow" name="goal" placeholder="e.g. Search the latest MLX release notes and summarize key changes…" required />
        <select class="field-select" name="mode">
          <option value="planner">Planner (VLM)</option>
          <option value="coding">Coding (Tier 3)</option>
        </select>
        <button class="btn-sm btn-primary" type="submit">Delegate</button>
      </form>
    </div>
    <div class="section-label">Running & Queued</div>
    ${[...active, ...queued].length ? [...active, ...queued].map((t) => `
      <div class="card">
        <div class="card-head">
          <span class="card-title">${esc(t.goal)}</span>
          <span class="meta-pill ${t.status === 'running' ? 'pill-emerald' : ''}">${esc(t.status)}</span>
        </div>
        <div class="card-sub mono-text">${esc(t.task_id)} · ${esc(t.mode)} · step ${t.step}/${t.max_steps}</div>
        <div class="btn-row">
          ${t.status === 'queued'
            ? `<button class="btn-sm" data-bus-act="front" data-tid="${esc(t.task_id)}" type="button">Move Up</button><button class="btn-sm btn-danger" data-bus-act="drop" data-tid="${esc(t.task_id)}" type="button">Drop</button>`
            : `<form class="followup-form" data-followup-form="${esc(t.task_id)}"><input name="goal" placeholder="Steer this running task with a follow-up…" autocomplete="off" /><button class="btn-sm" type="submit">Follow-up</button></form><div class="btn-row"><button class="btn-sm" data-bus-act="${t.status === 'paused' ? 'resume' : 'pause'}" data-tid="${esc(t.task_id)}" type="button">${t.status === 'paused' ? 'Resume' : 'Pause'}</button><button class="btn-sm btn-danger" data-bus-act="cancel" data-tid="${esc(t.task_id)}" type="button">Stop</button></div>`}
        </div>
      </div>
    `).join('') : '<div class="card"><div class="card-sub">No active or queued tasks right now.</div></div>'}
    <div class="section-label">History</div>
    <div class="card">
      ${recent.length ? `<table class="kv-table"><thead><tr><th>Task</th><th>Status</th><th>Mode</th><th>Duration</th></tr></thead><tbody>${recent.map((r) => `<tr><td>${esc(r.goal)}</td><td>${esc(r.status)}</td><td class="mono-text">${esc(r.mode)}</td><td class="mono-text">${fmtDur(r.total_ms)}</td></tr>`).join('')}</tbody></table>` : '<div class="card-sub">Completed background tasks appear here.</div>'}
    </div>
  `;
}

export function renderMemoryPage(el, memData, lastQuery = '') {
  const profile = memData?.profile || {};
  const items = memData?.items || [];
  const st = memData?.status || {};
  el.innerHTML = `
    <div class="page-grid-3">
      <div class="stat-tile"><div class="stat-val">${st.memories ?? 0}</div><div class="stat-lbl">Long-Term Memories</div></div>
      <div class="stat-tile"><div class="stat-val">${st.profile_keys ?? 0}</div><div class="stat-lbl">L1 Profile Keys</div></div>
      <div class="stat-tile"><div class="stat-val">${st.fts_enabled ? 'FTS5' : 'LIKE'}</div><div class="stat-lbl">Hybrid Index (EN/ZH)</div></div>
    </div>
    <div class="card">
      <form id="form-mem-search" class="inline-form">
        <input class="field-input field-grow" name="q" value="${esc(lastQuery)}" placeholder="Search memories by keyword or meaning (EN/ZH)…" />
        <button class="btn-sm btn-primary" type="submit">Search</button>
      </form>
    </div>
    <div class="page-grid-2">
      <div class="card">
        <div class="card-head"><span class="card-title">L1 · Profile</span><span class="meta-pill">Injected</span></div>
        ${Object.keys(profile).length ? `<table class="kv-table"><thead><tr><th>Key</th><th>Value</th></tr></thead><tbody>${Object.entries(profile).map(([k, v]) => `<tr><td class="mono-text">${esc(k)}</td><td>${esc(v)}</td></tr>`).join('')}</tbody></table>` : '<div class="card-sub">No profile keys saved yet.</div>'}
        <form id="form-mem-profile" class="inline-form">
          <input class="field-input" name="key" placeholder="Key (e.g. name)" style="width:120px" required />
          <input class="field-input field-grow" name="value" placeholder="Value" required />
          <button class="btn-sm" type="submit">Set</button>
        </form>
      </div>
      <div class="card">
        <div class="card-head"><span class="card-title">Add L2 Memory</span><span class="meta-pill">Redacted</span></div>
        <form id="form-mem-add" class="inline-form">
          <input class="field-input field-grow" name="content" placeholder="Save a preference, workflow fact, or note…" required />
          <input class="field-input" name="category" value="fact" style="width:88px" />
          <input class="field-input" name="tags" placeholder="tags" style="width:100px" />
          <button class="btn-sm btn-primary" type="submit">Save</button>
        </form>
        <div class="card-sub">API keys, passwords, and card/SSN patterns are automatically masked before writing to ~/.skydive/memory.db.</div>
      </div>
    </div>
    <div class="section-label">L2 · Memories (${items.length})</div>
    <div class="card">
      ${items.length ? `<table class="kv-table"><thead><tr><th>Category</th><th>Content</th><th>Tags</th><th>Score</th><th></th></tr></thead><tbody>${items.map((m) => `<tr><td class="mono-text">${esc(m.category)}</td><td>${esc(m.content)}</td><td class="mono-text">${esc(m.tags || '')}</td><td class="mono-text">${m.score != null ? m.score.toFixed(2) : '—'}</td><td><button class="btn-sm btn-danger" data-mem-del="${m.id}" type="button">Delete</button></td></tr>`).join('')}</tbody></table>` : '<div class="card-sub">No matching memories found.</div>'}
    </div>
  `;
}

export function renderCapabilitiesPage(el, caps, mcpOutput = '') {
  const lean = Boolean(caps?.foreground_lean);
  const leanSet = new Set(caps?.lean_tool_names || []);
  const tools = caps?.all_tools || [];
  const mcp = caps?.mcp || {};
  const servers = mcp.servers || [];
  const agents = caps?.coding_agents?.available || {};
  const cua = caps?.cua_driver || {};
  el.innerHTML = `
    <div class="cap-bridge">
      <div class="card">
        <div class="card-head">
          <span class="card-title">Foreground · MiniCPM-o 5.5</span>
          <label class="toggle-switch" title="Lean 6-tool foreground mode">
            <input id="toggle-lean" type="checkbox" ${lean ? 'checked' : ''} />
            <span class="toggle-track"></span>
          </label>
        </div>
        <div class="card-sub">${lean ? 'Lean Mode ON — 6 low-latency tools' : `Full Mode — ${tools.length} direct tools`}</div>
        <div class="pill-wrap">
          ${(lean ? tools.filter((t) => leanSet.has(t.name)) : tools.slice(0, 8)).map((t) => `<span class="tool-chip ${leanSet.has(t.name) ? 'is-lean' : ''}">${esc(t.name)}</span>`).join('')}
        </div>
      </div>
      <div class="cap-arrow"><span>delegate_task →</span><span style="color:var(--text-tertiary)">async bus</span></div>
      <div class="card">
        <div class="card-head"><span class="card-title">Background · Bus, MCP & CUA</span><span class="meta-pill pill-emerald">${Object.keys(agents).length} CLIs</span></div>
        <div class="card-sub">MCP: ${mcp.server_count ?? 0} server(s) · CUA: ${cua.available ? 'ready' : 'offline'} · Vaults: ${caps?.vault_count ?? 19}</div>
        <div class="pill-wrap">
          ${Object.keys(agents).map((a) => `<span class="tool-chip is-lean">${esc(a)}</span>`).join('') || '<span class="tool-chip">no coding CLI</span>'}
          <span class="tool-chip">${cua.available ? 'cua-driver OK' : 'cua offline'}</span>
        </div>
      </div>
    </div>
    <div class="section-label">MCP Servers (${esc(mcp.config_path || '~/.skydive/mcp_servers.json')})</div>
    <div class="card">
      <form id="form-mcp-add" class="inline-form">
        <input class="field-input" name="name" placeholder="Name (e.g. filesystem)" style="width:140px" required />
        <input class="field-input field-grow" name="command" placeholder="Command (e.g. npx or python3)" required />
        <input class="field-input field-grow" name="args" placeholder="Args (space-separated, optional)" />
        <button class="btn-sm btn-primary" type="submit">Add Server</button>
        <button id="btn-mcp-reload" class="btn-sm" type="button">Reload</button>
      </form>
      ${servers.length ? `<table class="kv-table"><thead><tr><th>Name</th><th>Command</th><th>Status</th><th></th></tr></thead><tbody>${servers.map((s) => `<tr><td class="mono-text" style="color:var(--accent)">${esc(s.name)}</td><td class="mono-text">${esc(s.command)} ${esc((s.args || []).join(' '))}</td><td>${s.running ? '<span class="meta-pill pill-emerald">Running</span>' : '<span class="meta-pill">Lazy Idle</span>'}</td><td style="white-space:nowrap"><button class="btn-sm" data-mcp-tools="${esc(s.name)}" type="button">Tools</button> <button class="btn-sm btn-danger" data-mcp-del="${esc(s.name)}" type="button">Remove</button></td></tr>`).join('')}</tbody></table>` : '<div class="card-sub">No stdio MCP servers configured yet. Add one above to extend background &amp; voice capabilities.</div>'}
      <form id="form-mcp-call" class="inline-form" style="margin-top:4px">
        <input class="field-input" name="server" placeholder="Server" style="width:120px" required />
        <input class="field-input" name="tool" placeholder="Tool name" style="width:130px" required />
        <input class="field-input field-grow" name="args" placeholder='JSON args e.g. {"query":"test"}' />
        <button class="btn-sm" type="submit">Test Call</button>
      </form>
      ${mcpOutput ? `<div class="mcp-output">${esc(mcpOutput)}</div>` : ''}
    </div>
    <div class="section-label">Registered Tools (${tools.length})</div>
    <div class="card">
      <table class="kv-table"><thead><tr><th>Tool</th><th>Tier / Scope</th><th>Description</th></tr></thead><tbody>
        ${tools.map((t) => `<tr><td class="mono-text" style="color:var(--accent)">${esc(t.name)}</td><td>${leanSet.has(t.name) ? '<span class="meta-pill pill-emerald">Lean</span>' : '<span class="meta-pill">Full</span>'}</td><td style="color:var(--text-secondary)">${esc(t.description)}</td></tr>`).join('')}
      </tbody></table>
    </div>
  `;
}

export function renderAutomationPage(el, schData) {
  const items = schData?.schedules || [];
  const st = schData?.status || {};
  el.innerHTML = `
    <div class="page-grid-3">
      <div class="stat-tile"><div class="stat-val">${st.running ? 'ON' : 'OFF'}</div><div class="stat-lbl">Scheduler Daemon</div></div>
      <div class="stat-tile"><div class="stat-val">${st.enabled_count ?? 0}</div><div class="stat-lbl">Active Jobs</div></div>
      <div class="stat-tile"><div class="stat-val">${st.fired_count ?? 0}</div><div class="stat-lbl">Fired Total</div></div>
    </div>
    <div class="card">
      <div class="card-title">Create Reminder or Scheduled Task</div>
      <form id="form-sch-add" class="inline-form">
        <select class="field-select" name="kind">
          <option value="reminder">Reminder</option>
          <option value="task">Background Task</option>
        </select>
        <input class="field-input field-grow" name="text" placeholder="What should happen?" required />
        <input class="field-input" name="delay_s" type="number" min="0" value="60" style="width:92px" title="Delay (seconds)" />
        <input class="field-input" name="interval_s" type="number" min="0" value="0" style="width:102px" title="Repeat interval (0=once, >=30s)" />
        <button class="btn-sm btn-primary" type="submit">Schedule</button>
      </form>
      <div class="card-sub">Delay is in seconds. Set repeat interval &ge; 30 for recurring jobs (0 for one-shot).</div>
    </div>
    <div class="section-label">Schedules (${items.length})</div>
    <div class="card">
      ${items.length ? `<table class="kv-table"><thead><tr><th>Kind</th><th>Text</th><th>Next Fire</th><th>Repeat</th><th>Status</th><th></th></tr></thead><tbody>${items.map((s) => `<tr><td class="mono-text">${esc(s.kind)}</td><td>${esc(s.payload?.text || '')}</td><td class="mono-text">${fmtTime(s.fire_at)}</td><td class="mono-text">${s.interval_s > 0 ? `${s.interval_s}s` : 'Once'}</td><td>${s.enabled ? '<span class="meta-pill pill-emerald">Enabled</span>' : '<span class="meta-pill">Done</span>'}</td><td><button class="btn-sm btn-danger" data-sch-del="${esc(s.id)}" type="button">Delete</button></td></tr>`).join('')}</tbody></table>` : '<div class="card-sub">No scheduled reminders or tasks yet.</div>'}
    </div>
  `;
}
