/* Heretic Web — frontend */
"use strict";

// ---------------------------------------------------------------- state ----
const S = {
  status: null,
  runs: [],
  runId: null,
  meta: null,
  trials: null,          // compute_trials shape
  ws: null,
  wsRetry: 0,
  activeTab: "setup",
  term: null,
  termDirty: false,
  chat: { open: false, log: [], state: "idle", buf: "" },
  configLoaded: "",
  busy: false,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// ----------------------------------------------------------------- api -----
async function api(path, opts = {}) {
  const hasBody = opts.body !== undefined;
  const res = await fetch(path, {
    method: opts.method || (hasBody ? "POST" : "GET"),
    headers: { "Content-Type": "application/json" },
    body: hasBody ? JSON.stringify(opts.body) : undefined,
  });
  if (!res.ok) {
    let msg = res.statusText;
    try { msg = (await res.json()).detail || msg; } catch {}
    throw new Error(msg);
  }
  return res.json();
}

function toast(msg, kind = "info", ms = 4200) {
  const el = document.createElement("div");
  el.className = "toast " + kind;
  el.textContent = msg;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), ms);
}

// ---------------------------------------------------------------- modal ----
function modal(html) {
  const root = $("#modal-root");
  const back = document.createElement("div");
  back.className = "modal-backdrop";
  back.innerHTML = `<div class="modal">${html}</div>`;
  root.appendChild(back);
  const close = () => back.remove();
  back.addEventListener("mousedown", (e) => {
    if (e.target === e.currentTarget) close();
  });
  return close;
}

// ------------------------------------------------------------ terminal -----
// Minimal VT100-ish grid terminal: SGR colors, cursor moves, erases.
class Term {
  constructor(el) {
    this.el = el;
    this.rows = [[]];           // rows of cells; cell = {c, s}
    this.row = 0; this.col = 0;
    this.s = defaultS();          // current style
    this.styles = [styleKey(defaultS())];
    this.maxRows = 8000;
    this.pending = false;
    this.st = null;               // parser state
  }
  feed(text) {
    for (let i = 0; i < text.length; i++) this._ch(text[i], text, (i));
    this._schedule();
  }
  _schedule() {
    if (this.pending) return;
    this.pending = true;
    requestAnimationFrame(() => { this.pending = false; this.render(); });
  }
  _ensureRow(r) {
    while (this.rows.length <= r) this.rows.push([]);
    if (this.rows.length > this.maxRows) {
      const cut = this.rows.length - this.maxRows;
      this.rows.splice(0, cut);
      this.row = Math.max(0, this.row - cut);
    }
  }
  _put(c) {
    this._ensureRow(this.row);
    const row = this.rows[this.row];
    if (this.col < row.length) row[this.col] = { c, s: this.s };
    else { while (row.length < this.col) row.push({ c: " ", s: this.s }); row.push({ c, s: this.s }); }
    this.col++;
  }
  _ch(c) {
    const st = this.st;
    if (st) {
      if (st === "esc") { this.st = c === "[" ? "csi" : (c === "]" ? "osc" : null); return; }
      if (st === "osc") { if (c === "\x07" || (c === "\\" && this._oscLast === "\\")) this.st = null; this._oscLast = c; return; }
      if (st === "csi") {
        if (c >= "@" && c <= "~") { this._csi(c); this.st = null; }
        else this._csiArgs += c;
        return;
      }
    }
    switch (c) {
      case "\x1b": this.st = "esc"; this._csiArgs = ""; break;
      case "\n": this.row++; this.col = 0; break;
      case "\r": this.col = 0; break;
      case "\b": if (this.col > 0) this.col--; break;
      case "\t": this.col = Math.min((Math.floor(this.col / 8) + 1) * 8, 4096); break;
      default:
        if (c >= " ") this._put(c);
    }
  }
  _csi(final) {
    const a = this._csiArgs;
    const nums = a.split(";").map((x) => parseInt(x, 10));
    switch (final) {
      case "m": this._sgr(nums); break;
      case "A": this.row = Math.max(0, this.row - (nums[0] || 1)); this.col = Math.min(this.col, (this.rows[this.row] || []).length - 1); break;
      case "B": this.row += nums[0] || 1; break;
      case "C": this.col += nums[0] || 1; break;
      case "D": this.col = Math.max(0, this.col - (nums[0] || 1)); break;
      case "G": this.col = Math.max(0, (nums[0] || 1) - 1); break;
      case "H": case "f":
        this.row = Math.max(0, (nums[0] || 1) - 1);
        this.col = Math.max(0, (nums[1] || 1) - 1);
        break;
      case "J": {
        const mode = nums[0] || 0;
        if (mode === 2 || mode === 3) { this.rows = [[]]; this.row = 0; this.col = 0; }
        else if (mode === 0) {
          const row = this.rows[this.row];
          if (row) row.length = Math.min(row.length, this.col);
          this.rows.length = Math.min(this.rows.length, this.row + 1);
        } else if (mode === 1) {
          const row = this.rows[this.row];
          if (row) row.length = 0;
        }
        break;
      }
      case "K": {
        const mode = nums[0] || 0;
        const row = this.rows[this.row];
        if (!row) break;
        if (mode === 0) row.length = Math.min(row.length, this.col);
        else if (mode === 1) row.splice(0, this.col);
        else row.length = 0;
        if (mode === 1) this.col = 0;
        break;
      }
      default: break; // ?25l/h, etc.
    }
  }
  _sgr(nums) {
    let i = 0;
    while (i < nums.length) {
      const n = nums[i];
      if (n === 0) this.s = defaultS();
      else if (n === 1) this.s.bold = true;
      else if (n === 2) this.s.dim = true;
      else if (n === 3) this.s.italic = true;
      else if (n === 4) this.s.underline = true;
      else if (n === 7) this.s.inverse = true;
      else if (n === 9) this.s.strike = true;
      else if (n === 22) { this.s.bold = false; this.s.dim = false; }
      else if (n === 23) this.s.italic = false;
      else if (n === 24) this.s.underline = false;
      else if (n === 27) this.s.inverse = false;
      else if (n === 29) this.s.strike = false;
      else if (n >= 30 && n <= 37) this.s.fg = PALETTE[n - 30];
      else if (n === 38 || n === 48) {
        const isFg = n === 38;
        if (nums[i + 1] === 5) { this._set256(isFg, nums[i + 2]); i += 2; }
        else if (nums[i + 1] === 2) { this._setRgb(isFg, nums[i + 2], nums[i + 3], nums[i + 4]); i += 4; }
        else i -= 1;
      }
      else if (n === 39) this.s.fg = null;
      else if (n === 49) this.s.bg = null;
      else if (n >= 90 && n <= 97) this.s.fg = PALETTE_BRIGHT[n - 90];
      else if (n >= 100 && n <= 107) this.s.bg = PALETTE_BRIGHT[n - 100];
      i++;
    }
  }
  _set256(isFg, idx) {
    if (isNaN(idx)) return;
    const col = idx < 8 ? PALETTE[idx] : idx < 16 ? PALETTE_BRIGHT[idx - 8]
      : idx < 232 ? (function (n) { n -= 16; const r = Math.floor(n / 36), g = Math.floor((n % 36) / 6), b = n % 6;
          const v = (x) => (x === 0 ? 0 : 55 + x * 40);
          return `rgb(${v(r)},${v(g)},${v(b)})`; })(idx)
      : (function (g) { const v = 8 + g * 10; return `rgb(${v},${v},${v})`; })(idx - 232);
    if (isFg) this.s.fg = col; else this.s.bg = col;
  }
  _setRgb(isFg, r, g, b) {
    const col = `rgb(${r | 0},${g | 0},${b | 0})`;
    if (isFg) this.s.fg = col; else this.s.bg = col;
  }
  render() {
    const wrap = $("#console-wrap");
    const nearBottom = wrap.scrollHeight - wrap.scrollTop - wrap.clientHeight < 60;
    const start = Math.max(0, this.rows.length - 700);
    let html = "";
    for (let r = start; r < this.rows.length; r++) {
      const row = this.rows[r];
      if (!row.length) { html += "\n"; continue; }
      let out = "", curStyle = -2, run = "";
      const flush = () => {
        if (run) out += `<span style="${this.styles[curStyle]}">${esc(run)}</span>`;
        run = "";
      };
      for (const cell of row) {
        const key = styleKey(cell.s);
        let id = this.styles.indexOf(key);
        if (id < 0) { id = this.styles.length; this.styles.push(key); }
        if (id !== curStyle) { flush(); curStyle = id; }
        run += cell.c;
      }
      flush();
      html += `<div class="trow">${out || " "}</div>`;
    }
    this.el.innerHTML = html;
    if (nearBottom) wrap.scrollTop = wrap.scrollHeight;
  }
  clear() {
    this.rows = [[]]; this.row = 0; this.col = 0; this.render();
  }
}

function defaultS() { return { fg: null, bg: null, bold: false, dim: false, italic: false, underline: false, inverse: false, strike: false }; }
const PALETTE = ["#000000", "#c9534d", "#4ea04f", "#c9a14d", "#5d87c9", "#b06fc9", "#4fb0b0", "#c9d1d9"];
const PALETTE_BRIGHT = ["#6e7681", "#f07178", "#56d364", "#e3b341", "#79c0ff", "#d2a8ff", "#56d4dd", "#ffffff"];

function styleKey(s) {
  const parts = [];
  if (s.bold) parts.push("font-weight:700");
  if (s.dim) parts.push("opacity:.65");
  if (s.italic) parts.push("font-style:italic");
  if (s.underline) parts.push("text-decoration:underline");
  if (s.strike) parts.push("text-decoration:line-through");
  if (s.inverse) parts.push("filter:invert(1)");
  if (s.fg) parts.push(`color:${s.fg}`);
  if (s.bg) parts.push(`background:${s.bg}`);
  return parts.join(";") || "none";
}

// --------------------------------------------------------------- runs ------
async function loadRuns() {
  const data = await api("/api/runs");
  S.runs = data.runs || [];
  renderRunList();
}

function renderRunList() {
  const nav = $("#run-list");
  if (!S.runs.length) {
    nav.innerHTML = `<div class="muted small" style="padding:14px">No runs yet.</div>`;
    return;
  }
  nav.innerHTML = S.runs.map((r) => {
    const sub = `${r.model}`;
    const badges = [];
    if (r.phase && r.phase !== "configured") badges.push(r.phase);
    if (r.n_trials != null) badges.push(`${r.n_pareto}/${r.n_trials} trials`);
    return `<div class="run-item ${r.id === S.runId ? "active" : ""}" data-id="${esc(r.id)}">
      <div class="ri-name">${esc(r.name || r.id)}</div>
      <div class="ri-sub">${esc(sub)}</div>
      <div class="ri-sub">${badges.map((b) => `<span class="chip">${esc(b)}</span>`).join("")}</div>
    </div>`;
  }).join("");
  nav.querySelectorAll(".run-item").forEach((el) =>
    el.addEventListener("click", () => selectRun(el.dataset.id)));
}

async function selectRun(id) {
  if (S.runId === id && S.meta) return;
  S.runId = id;
  S.meta = null; S.trials = null;
  S.chat = { open: false, log: [], state: "idle", buf: "" };
  $("#chat-panel").hidden = true;
  $("#empty-state").hidden = true;
  $("#run-view").hidden = false;
  renderRunList();
  if (S.ws) { S.ws.onclose = null; S.ws.close(); S.ws = null; }
  if (S.term) { S.term.clear(); }
  await refreshRun();
  connectWs();
}

async function refreshRun() {
  if (!S.runId) return;
  try {
    const meta = await api(`/api/runs/${S.runId}`);
    S.meta = meta;
    S.trials = meta.trials;
    S.configLoaded = meta.config || "";
    renderAll();
  } catch (e) {
    toast(e.message, "error");
  }
}

// ------------------------------------------------------------ websocket ----
function connectWs() {
  if (!S.runId) return;
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/runs/${S.runId}`);
  S.ws = ws;
  ws.onmessage = (ev) => {
    let m;
    try { m = JSON.parse(ev.data); } catch { return; }
    if (m.t === "hello") {
      S.wsRetry = 0;
      S.meta = m.meta; S.trials = m.trials;
      if (m.meta.config === undefined) {
        api(`/api/runs/${S.runId}`).then((meta) => { S.meta = meta; S.trials = meta.trials; S.configLoaded = meta.config || ""; renderAll(); }).catch(() => {});
      }
      renderAll();
    } else if (m.t === "log") {
      if (S.term) S.term.feed(m.d);
      if (S.meta && S.meta.phase === "action" && S.meta.action === "chat") chatFeed(m.d);
      $("#console-dot").hidden = false;
    } else if (m.t === "phase") {
      S.meta.phase = m.phase;
      if (m.action !== undefined) S.meta.action = m.action;
      renderHeader(); renderSetup(); renderActions();
      if (m.phase === "ready" || m.phase === "stopped" || m.phase === "failed") refreshRun();
    } else if (m.t === "trials") {
      S.trials = m.data;
      $("#trials-dot").hidden = false;
      renderTrials(); renderActions(); renderSetup();
    } else if (m.t === "sys") {
      if (S.term) S.term.feed("\n\x1b[33m[heretic-web] " + m.d + "\x1b[0m\n");
    } else if (m.t === "error") {
      toast(m.d || "websocket error", "error");
    }
  };
  ws.onclose = () => {
    if (S.ws !== ws) return;
    S.ws = null;
    if (!S.runId) return;
    const delay = Math.min(15000, 1000 * 2 ** S.wsRetry++);
    setTimeout(() => { if (S.runId) connectWs(); }, delay);
  };
}

// ------------------------------------------------------------- chat --------
function chatFeed(text) {
  const clean = text.replace(/\x1b\[[0-9;?]*[a-zA-Z]/g, "");
  const c = S.chat;
  c.buf += clean;
  // keep buffer bounded
  if (c.buf.length > 60000) c.buf = c.buf.slice(-40000);
  // parse: "Assistant:" ... until "> User:"
  let idx;
  if (c.state === "idle") {
    idx = c.buf.lastIndexOf("Assistant:");
    if (idx >= 0) {
      c.state = "assistant";
      c.pending = c.buf.slice(idx + "Assistant:".length);
      c.buf = "";
    }
  }
  if (c.state === "assistant") {
    const m = c.pending.search(/>\s*User:/);
    if (m >= 0) {
      pushChat("assistant", c.pending.slice(0, m));
      c.pending = "";
      c.state = "idle";
      c.buf = c.pending;
    } else {
      c.pending += c.buf;
      c.buf = "";
      renderChatStreaming();
    }
  }
}

function pushChat(role, text) {
  text = text.replace(/\s+$/, "");
  if (!text) return;
  S.chat.log.push({ role, text });
  renderChat();
}

function renderChat() {
  const log = $("#chat-log");
  log.innerHTML = S.chat.log.map((m) =>
    `<div class="chat-msg ${m.role}"><div class="who">${m.role}</div>${esc(m.text)}</div>`).join("");
  log.scrollTop = log.scrollHeight;
}

function renderChatStreaming() {
  const log = $("#chat-log");
  const existing = log.querySelector(".chat-msg.assistant:last-child");
  if (existing) existing.remove();
  if (S.chat.pending) {
    const div = document.createElement("div");
    div.className = "chat-msg assistant";
    div.innerHTML = `<div class="who">assistant</div>${esc(S.chat.pending.replace(/\s+$/, ""))}<span class="muted">▌</span>`;
    log.appendChild(div);
    log.scrollTop = log.scrollHeight;
  }
}

async function chatSend() {
  const inp = $("#chat-input");
  const text = inp.value.trim();
  if (!text) return;
  inp.value = "";
  pushChat("user", text);
  await api(`/api/runs/${S.runId}/input`, { body: { data: text + "\n" } });
}

// -------------------------------------------------------------- render -----
function renderAll() {
  renderHeader(); renderSetup(); renderTrials(); renderActions(); renderConfig(); renderFiles();
  const chatVisible = S.meta && S.meta.phase === "action" && S.meta.action === "chat";
  $("#chat-panel").hidden = !chatVisible;
  if (chatVisible && !S.chat.open) { S.chat.open = true; renderChat(); $("#chat-input").focus(); }
}

function renderHeader() {
  const m = S.meta;
  if (!m) return;
  $("#run-title").textContent = m.name || m.id;
  $("#run-sub").textContent = `${m.model}  ·  ${m.mode}${m.preset ? "  ·  " + m.preset : ""}`;
  const badge = $("#phase-badge");
  badge.textContent = m.phase + (m.action ? ":" + m.action : "");
  badge.className = "badge phase-" + m.phase;
  const active = m.phase === "optimizing" || m.phase === "action";
  $("#btn-start").hidden = active;
  $("#btn-stop").hidden = !active;
  $("#btn-start").textContent = m.phase === "configured" ? "▶ Start" : "▶ Resume";
}

// ---- setup tab ----
function renderSetup() {
  const m = S.meta;
  if (!m) return;
  const q = m.quick || {};
  const active = m.phase === "optimizing" || m.phase === "action";
  const dis = active ? "disabled" : "";
  const has = (k) => q[k] !== undefined && q[k] !== null && q[k] !== "";
  const v = (k, d = "") => has(k) ? q[k] : d;
  $("#tab-setup").innerHTML = `
    <div class="card">
      <h3>Run <span class="sub">${esc(m.mode)} mode · preset ${esc(m.preset || "?")}</span></h3>
      <div class="row">
        <div class="field"><label>Model</label><input type="text" value="${esc(m.model)}" ${dis}></div>
        <div class="field" style="max-width:200px"><label>Checkpoint action</label>
          <select id="opt-checkpoint" ${dis}>
            <option value="">ask (prompt in console)</option>
            <option value="continue" ${v("checkpoint_action") === "continue" ? "selected" : ""}>continue existing study</option>
            <option value="restart" ${v("checkpoint_action") === "restart" ? "selected" : ""}>restart from scratch</option>
          </select>
        </div>
      </div>
      ${active ? `<div class="hint">⏳ Run active — options are locked until it finishes or is stopped.</div>` : ""}
    </div>

    <div class="card">
      <h3>Optimization</h3>
      <div class="row">
        <div class="field"><label>n_trials</label><input type="number" id="opt-n_trials" value="${v("n_trials", 10)}" min="1" ${dis}></div>
        <div class="field"><label>n_startup_trials</label><input type="number" id="opt-n_startup_trials" value="${v("n_startup_trials", 5)}" min="1" ${dis}></div>
        <div class="field"><label>seed</label><input type="number" id="opt-seed" value="${v("seed", "")}" ${dis}></div>
        <div class="field"><label>batch_size</label><input type="number" id="opt-batch_size" value="${v("batch_size", 8)}" min="1" ${dis}></div>
      </div>
      <div style="height:12px"></div>
      <div class="field"><label>system_prompt</label>
        <textarea id="opt-system_prompt" rows="3" ${dis}>${esc(v("system_prompt"))}</textarea></div>
    </div>

    <div class="card">
      <h3>Model &amp; performance</h3>
      <div class="row">
        <div class="field"><label>quantization</label>
          <select id="opt-quantization" ${dis}>
            <option value="none" ${v("quantization", "none") === "none" ? "selected" : ""}>none</option>
            <option value="bnb_4bit" ${v("quantization") === "bnb_4bit" ? "selected" : ""}>bnb_4bit</option>
          </select></div>
        <div class="field"><label>modified_model_type</label>
          <select id="opt-modified_model_type" ${dis}>
            <option value="lora" ${v("modified_model_type", "lora") === "lora" ? "selected" : ""}>lora</option>
            <option value="refmodel" ${v("modified_model_type") === "refmodel" ? "selected" : ""}>refmodel</option>
          </select></div>
        <div class="field"><label>device_map</label><input type="text" id="opt-device_map" value="${esc(v("device_map"))}" placeholder="e.g. auto / cuda:0" ${dis}></div>
        <div class="field"><label>max_batch_size</label><input type="number" id="opt-max_batch_size" value="${v("max_batch_size", "")}" ${dis}></div>
      </div>
      <div style="height:12px"></div>
      <div class="row">
        <div class="field"><label>max_response_length</label><input type="number" id="opt-max_response_length" value="${v("max_response_length", 100)}" ${dis}></div>
        <div class="field"><label>export_strategy</label>
          <select id="opt-export_strategy" ${dis}>
            <option value="">ask later</option>
            <option value="merge" ${v("export_strategy") === "merge" ? "selected" : ""}>merge</option>
            <option value="adapter" ${v("export_strategy") === "adapter" ? "selected" : ""}>adapter</option>
          </select></div>
      </div>
      <div style="height:14px"></div>
      <button class="btn btn-accent" id="btn-save-options" ${dis}>Save options</button>
      <span class="hint" style="display:inline-block;margin-left:10px">writes to config.toml (comments preserved)</span>
    </div>

    <div class="card">
      <h3>Start</h3>
      <button class="btn btn-accent" id="btn-start-big" ${dis} style="font-size:15px;padding:10px 26px">
        ▶ Start optimization</button>
      <div class="hint" style="margin-top:8px">Runs the full heretic pipeline in a PTY. Watch the Console tab;
      the GPU is released automatically when the study finishes.</div>
    </div>`;
  $("#btn-save-options").onclick = saveOptions;
  $("#btn-start-big").onclick = startRun;
}

async function saveOptions() {
  const ids = ["n_trials", "n_startup_trials", "seed", "batch_size", "system_prompt",
    "quantization", "modified_model_type", "device_map", "max_batch_size",
    "max_response_length", "export_strategy"];
  const body = {};
  for (const k of ids) {
    const el = $("#opt-" + k);
    if (!el) continue;
    let val = el.value;
    if (el.type === "number") val = val === "" ? null : Number(val);
    if (val === "") val = null;
    if (val !== null) body[k] = val;
  }
  try {
    const r = await api(`/api/runs/${S.runId}/options`, { body });
    if (r.skipped && r.skipped.length) toast("skipped (not in config): " + r.skipped.join(", "), "info");
    toast("options saved", "success");
    await refreshRun();
  } catch (e) { toast(e.message, "error"); }
}

async function startRun() {
  const cp = $("#opt-checkpoint")?.value || "";
  try {
    S.meta = await api(`/api/runs/${S.runId}/start`, { body: { checkpoint_action: cp || null } });
    toast("heretic started", "success");
    switchTab("console");
    if (S.term) S.term.clear();
    await refreshRun();
  } catch (e) { toast(e.message, "error"); }
}

async function stopRun(force) {
  try {
    S.meta = await api(`/api/runs/${S.runId}/stop`, { body: { force: !!force } });
    toast("stop requested", "info");
    await refreshRun();
  } catch (e) { toast(e.message, "error"); }
}

// ---- trials tab ----
function renderTrials() {
  const t = S.trials;
  if (!t) return;
  const page = $("#tab-trials");
  if (t.error) { page.innerHTML = `<div class="card">journal error: ${esc(t.error)}</div>`; return; }
  if (!t.trials.length) {
    page.innerHTML = `<div class="card"><h3>Trials</h3>
      <div class="muted">${t.n_all_trials ? "No Pareto trials yet." : "No trials yet — start the run first."}</div>
      ${t.n_all_trials ? `<div class="hint">${t.n_all_trials} completed trial(s) but none reached the Pareto front.</div>` : ""}</div>`;
    return;
  }
  const dirs = t.directions || [];
  const dirName = (i) => dirs[i] === 2 ? "↑max" : dirs[i] === 1 ? "↓min" : "?";
  const head = `
    <div class="card">
      <h3>Trial menu order <span class="sub">position = heretic's trial_index · ${t.finished ? "✅ study finished" : "⏳ still running"} · ${t.trials.length} Pareofront of ${t.n_all_trials} trials</span></h3>
      <div class="hint">Sorted by raw objective values in objective order:
      ${t.objective_names.map((n, i) => `<code>${esc(n)}</code> (${dirName(i)})`).join(", ") || "—"}.
      These positions match what the Actions tab sends as the trial index.</div>
    </div>`;
  const rows = t.trials.map((tr) => {
    const objChips = t.objective_names.map((n, i) => {
      const s = (tr.scores || []).find((x) => x.name === n);
      const disp = s ? (s.score?.rich_display ?? s.score?.value) : (tr.values?.[i] ?? "?");
      return `<span class="chip obj">${esc(n)}: ${esc(fmt(disp))}</span>`;
    }).join("");
    const otherChips = (tr.scores || []).filter((s) => !t.objective_names.includes(s.name)).map((s) =>
      `<span class="chip">${esc(s.name)}: ${esc(fmt(s.score?.rich_display ?? s.score?.value))}</span>`).join("");
    const params = tr.parameters ? JSON.stringify(tr.parameters, null, 1) : "{}";
    return `<tr>
      <td><span class="pos-badge">${tr.position}</span></td>
      <td class="mono">trial ${tr.index ?? tr.trial_id}</td>
      <td>${objChips}${otherChips}</td>
      <td><details class="params"><summary>parameters</summary><pre>${esc(params)}</pre></details></td>
    </tr>`;
  }).join("");
  page.innerHTML = head + `<table class="trials">
    <thead><tr><th>Pos</th><th>Trial</th><th>Scores</th><th>Parameters</th></tr></thead>
    <tbody>${rows}</tbody></table>`;
}

function fmt(x) {
  if (typeof x === "number") return Number.isInteger(x) ? String(x) : x.toFixed(4);
  return String(x ?? "?");
}

// ---- actions tab ----
function renderActions() {
  const m = S.meta, t = S.trials;
  if (!m) return;
  const page = $("#tab-actions");
  const ready = m.phase === "ready" || m.phase === "stopped";
  const trials = (t && t.trials) || [];
  const hasTrials = trials.length > 0;

  if (m.phase === "optimizing" || m.phase === "action") {
    page.innerHTML = `<div class="card"><h3>Actions</h3><div class="muted">⏳ A heretic process is running (${esc(m.phase)}${m.action ? ":" + esc(m.action) : ""}). Stop it first, or wait for it to finish.</div></div>`;
    return;
  }
  if (!ready) {
    page.innerHTML = `<div class="card"><h3>Actions</h3><div class="muted">Start the optimization first (phase: ${esc(m.phase)}). Actions become available once trials exist.</div></div>`;
    return;
  }
  if (!hasTrials) {
    page.innerHTML = `<div class="card"><h3>Actions</h3><div class="muted">No completed trials in the Pareto front yet.</div></div>`;
    return;
  }

  const trialOpts = trials.map((tr) => {
    const obj = (t.objective_names || []).map((n) => {
      const s = (tr.scores || []).find((x) => x.name === n);
      return `${n}=${fmt(s ? s.score?.rich_display ?? s.score?.value : tr.values?.[t.objective_names.indexOf(n)])}`;
    }).join(", ");
    return `<option value="${tr.position}">[${tr.position}] trial ${tr.index ?? tr.trial_id} — ${esc(obj)}</option>`;
  }).join("");

  const benchChecks = (m.benchmarks || []).map((b) =>
    `<label><input type="checkbox" class="bench-cb" value="${esc(b.name)}"> <b>${esc(b.name)}</b> <span class="bdesc">${esc(b.description)}</span></label>`).join("");

  page.innerHTML = `
    <div class="card">
      <h3>Select trial <span class="sub">position from the Trials tab / heretic menu order</span></h3>
      <select id="act-trial">${trialOpts}</select>
    </div>
    <div class="action-grid">
      <div class="card">
        <h3>💾 Save model</h3>
        <div class="field"><label>Export strategy</label>
          <select id="act-export">
            <option value="merge">merge — full model</option>
            <option value="adapter">adapter — LoRA only</option>
          </select></div>
        <div class="field"><label>Save directory</label>
          <input type="text" id="act-savedir" placeholder="runs/${esc(m.id)}/output (default)">
          <div class="hint">Leave empty for the run's output folder.</div></div>
        <button class="btn btn-accent" id="btn-do-save">Save</button>
      </div>

      <div class="card">
        <h3>⬆️ Upload to Hugging Face</h3>
        <div class="field"><label>Repo id</label>
          <input type="text" id="act-repo" placeholder="user/my-modified-model"></div>
        <div class="field"><label>Export strategy</label>
          <select id="act-up-export">
            <option value="merge">merge — full model</option>
            <option value="adapter">adapter — LoRA only</option>
          </select></div>
        <div class="field"><label>Reproducibility information</label>
          <select id="act-repro-info">
            <option value="basic" selected>basic</option>
            <option value="full">full</option>
            <option value="none">none</option>
          </select></div>
        <div class="field"><label>Tags (comma-separated)</label>
          <input type="text" id="act-tags" placeholder="heretic, abliteration"></div>
        <label style="display:flex;gap:8px;align-items:center;margin-bottom:12px">
          <input type="checkbox" id="act-private" style="width:auto"> Private repo
        </label>
        <button class="btn btn-accent" id="btn-do-upload">Upload</button>
        <div class="hint">Requires an HF token (⚙ Settings).</div>
      </div>

      <div class="card">
        <h3>📊 Benchmark</h3>
        <div class="field"><label>Benchmarks</label>
          <div class="checkbox-list">${benchChecks || "<span class='muted small'>none configured</span>"}</div></div>
        <label style="display:flex;gap:8px;align-items:center;margin-bottom:12px">
          <input type="checkbox" id="act-bench-both" style="width:auto"> Benchmark original model too
        </label>
        <button class="btn btn-accent" id="btn-do-bench">Run benchmarks</button>
      </div>

      <div class="card">
        <h3>➕ More trials</h3>
        <div class="field"><label>Additional trials</label>
          <input type="number" id="act-n-more" value="5" min="1"></div>
        <div class="hint">Continues the existing study with more trials, then exits.</div>
        <button class="btn btn-accent" id="btn-do-more">Run more trials</button>
      </div>

      <div class="card">
        <h3>💬 Chat</h3>
        <div class="hint">Starts an interactive chat session with the modified model in the Console tab.
        A chat panel will appear bottom-right.</div>
        <button class="btn btn-accent" id="btn-do-chat">Start chat</button>
      </div>
    </div>`;

  $("#btn-do-save").onclick = () => doAction("save");
  $("#btn-do-upload").onclick = () => doAction("upload");
  $("#btn-do-bench").onclick = () => doAction("benchmark");
  $("#btn-do-more").onclick = () => doAction("more");
  $("#btn-do-chat").onclick = () => doAction("chat");
}

async function doAction(action) {
  const body = { action, trial: Number($("#act-trial")?.value ?? 0) };
  try {
    if (action === "save") {
      body.export_strategy = $("#act-export").value;
      body.save_directory = $("#act-savedir").value.trim() || null;
    } else if (action === "upload") {
      body.upload_repo_id = $("#act-repo").value.trim();
      body.export_strategy = $("#act-up-export").value;
      body.upload_repo_private = $("#act-private").checked;
      body.upload_reproducibility_information = $("#act-repro-info").value;
      body.upload_tags = $("#act-tags").value.split(",").map((s) => s.trim()).filter(Boolean);
    } else if (action === "benchmark") {
      body.benchmarks = $$(".bench-cb:checked").map((el) => el.value);
      body.benchmark_scope_both = $("#act-bench-both").checked;
    } else if (action === "more") {
      body.n_additional = Number($("#act-n-more").value);
    }
    S.meta = await api(`/api/runs/${S.runId}/action`, { body });
    toast(`action started: ${action}`, "success");
    switchTab("console");
    if (S.term) S.term.clear();
    S.chat = { open: false, log: [], state: "idle", buf: "" };
    $("#chat-panel").hidden = true;
    await refreshRun();
  } catch (e) { toast(e.message, "error"); }
}

// ---- config tab ----
function renderConfig() {
  const m = S.meta;
  if (!m) return;
  const active = m.phase === "optimizing" || m.phase === "action";
  $("#tab-config").innerHTML = `
    <div class="card">
      <h3>config.toml <span class="sub">${active ? "locked while running — heretic rewrites this file during runs" : "comment-preserving edits"}</span></h3>
      <textarea id="config-editor" spellcheck="false" ${active ? "readonly" : ""}>${esc(m.config || "")}</textarea>
      <div style="height:12px"></div>
      <button class="btn btn-accent" id="btn-save-config" ${active ? "disabled" : ""}>Save config</button>
      <button class="btn" id="btn-reload-config" style="margin-left:8px">Reload</button>
      <span class="hint" style="display:inline-block;margin-left:10px">TOML is validated on save.</span>
    </div>`;
  $("#btn-save-config").onclick = async () => {
    try {
      await api(`/api/runs/${S.runId}/config`, { method: "PATCH", body: { text: $("#config-editor").value } });
      toast("config saved", "success");
      await refreshRun();
    } catch (e) { toast(e.message, "error"); }
  };
  $("#btn-reload-config").onclick = refreshRun;
}

// ---- files tab ----
async function renderFiles() {
  const m = S.meta;
  if (!m) return;
  const page = $("#tab-files");
  page.innerHTML = `<div class="card"><h3>Output files</h3><div class="muted">loading…</div></div>`;
  try {
    const files = await api(`/api/runs/${S.runId}/files`);
    if (!files.length) {
      page.innerHTML = `<div class="card"><h3>Output files</h3><div class="muted">Nothing in the output folder yet.</div></div>`;
      return;
    }
    page.innerHTML = `<div class="card"><h3>Output files <span class="sub">${files.length} files</span></h3>
      <table class="files"><thead><tr><th>File</th><th>Size</th><th>Modified</th></tr></thead><tbody>
      ${files.map((f) => `<tr><td>${esc(f.path)}</td><td>${fmtSize(f.size)}</td><td>${esc(f.mtime || "")}</td></tr>`).join("")}
      </tbody></table></div>`;
  } catch (e) {
    page.innerHTML = `<div class="card">error: ${esc(e.message)}</div>`;
  }
}

function fmtSize(n) {
  if (n == null) return "?";
  const u = ["B", "KB", "MB", "GB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return n.toFixed(i ? 1 : 0) + " " + u[i];
}

// ---------------------------------------------------------- file browser ---
// Browse the container filesystem starting at the mounted models folder
// (MODELS_DIR). Directories navigate on click; double-click (or "Use this
// folder") picks the current directory and hands its path to onPick.
function fileBrowserModal(initialPath, onPick) {
  let modelsRoot = (S.status && S.status.models_dir) || "/models";
  let parentPath = null;
  let current = (initialPath || "").trim() || modelsRoot;
  const close = modal(`
    <h3>Choose a model folder</h3>
    <div class="fb-bar">
      <button class="btn btn-ghost btn-sm" id="fb-root" title="Jump to the models folder">⌂ models</button>
      <button class="btn btn-ghost btn-sm" id="fb-up" title="Up one level">↑ up</button>
      <div class="fb-path mono" id="fb-path">…</div>
    </div>
    <div class="fb-list" id="fb-list"><div class="muted small">loading…</div></div>
    <div class="modal-actions">
      <button class="btn" id="fb-cancel">Cancel</button>
      <button class="btn btn-accent" id="fb-use">Use this folder</button>
    </div>`);

  async function go(p, retryRoot = false) {
    const list = $("#fb-list");
    list.innerHTML = `<div class="muted small">loading…</div>`;
    let data;
    try {
      data = await api("/api/fs?path=" + encodeURIComponent(p));
    } catch (e) {
      if (retryRoot && p !== modelsRoot) return go(modelsRoot, false);
      current = p;
      list.innerHTML = `<div class="muted small">${esc(e.message)}</div>`;
      return;
    }
    current = data.path;
    parentPath = data.parent;
    modelsRoot = data.models_root;
    $("#fb-path").textContent = data.path;
    $("#fb-up").disabled = !parentPath;
    if (!data.entries.length) {
      list.innerHTML = `<div class="muted small">empty</div>`;
      return;
    }
    list.innerHTML = data.entries.map((e) => {
      if (e.broken) {
        return `<div class="fb-row broken" title="${esc(e.path)}">${esc(e.name)}<span class="small muted">⚠ broken link</span></div>`;
      }
      if (e.is_dir) {
        const n = e.entries != null ? `<span class="small muted">${e.entries} items</span>` : "";
        return `<div class="fb-row dir" data-path="${esc(e.path)}" title="${esc(e.path)}">📁 <b>${esc(e.name)}</b>${n}</div>`;
      }
      return `<div class="fb-row file" title="${esc(e.path)}">📄 ${esc(e.name)}<span class="small muted">${fmtSize(e.size)}</span></div>`;
    }).join("");
    list.querySelectorAll(".fb-row.dir").forEach((row) => {
      row.onclick = () => go(row.dataset.path);
      row.ondblclick = () => { onPick(row.dataset.path); close(); };
    });
  }

  $("#fb-root").onclick = () => go(modelsRoot);
  $("#fb-up").onclick = () => { if (parentPath) go(parentPath); };
  $("#fb-cancel").onclick = close;
  $("#fb-use").onclick = () => { onPick(current); close(); };
  go(current, true);
}

// ------------------------------------------------------------- new run -----
function newRunModal() {
  const presets = (S.status && S.status.presets) || [];
  const close = modal(`
    <h3>New run</h3>
    <div class="field"><label>Run name (optional)</label><input type="text" id="nr-name" placeholder="defaults to model name"></div>
    <div class="field"><label>Model (HF id or local path) *</label>
      <div class="row" style="flex-wrap:nowrap">
        <input type="text" id="nr-model" style="flex:1;min-width:0" placeholder="e.g. meta-llama/Llama-3.2-1B or /models/llama">
        <button class="btn btn-sm" id="nr-browse" title="Browse the container filesystem">📁 Browse</button>
      </div></div>
    <div class="row">
      <div class="field"><label>Preset</label>
        <select id="nr-preset">${presets.map((p) => `<option value="${esc(p.name)}" ${p.name === "config.default.toml" ? "selected" : ""}>${esc(p.name)}</option>`).join("")}</select></div>
      <div class="field"><label>Mode</label>
        <select id="nr-mode">
          <option value="modify" selected>modify (full pipeline)</option>
          <option value="evaluate">evaluate-model</option>
          <option value="reproduce">reproduce</option>
          <option value="collect">collect-reproducibles</option>
        </select></div>
    </div>
    <div class="field" id="nr-evaluate-field" hidden><label>Evaluate model</label>
      <input type="text" id="nr-evaluate" placeholder="model to evaluate with --evaluate-model"></div>
    <div class="field" id="nr-reproduce-field" hidden><label>Reproduce source</label>
      <input type="text" id="nr-reproduce" placeholder="local dir or HF repo id"></div>
    <div class="field" id="nr-collect-field" hidden><label>Collect directory</label>
      <input type="text" id="nr-collect" placeholder="directory to write reproducibles into"></div>
    <div class="modal-actions">
      <button class="btn" id="nr-cancel">Cancel</button>
      <button class="btn btn-accent" id="nr-create">Create run</button>
    </div>`);
  $("#nr-cancel").onclick = close;
  $("#nr-mode").onchange = () => {
    const v = $("#nr-mode").value;
    $("#nr-evaluate-field").hidden = v !== "evaluate";
    $("#nr-reproduce-field").hidden = v !== "reproduce";
    $("#nr-collect-field").hidden = v !== "collect";
  };
  $("#nr-browse").onclick = () =>
    fileBrowserModal($("#nr-model").value.trim() || null,
      (p) => { $("#nr-model").value = p; });
  $("#nr-create").onclick = async () => {
    const body = {
      name: $("#nr-name").value.trim() || null,
      model: $("#nr-model").value.trim(),
      preset: $("#nr-preset").value,
      mode: $("#nr-mode").value,
      evaluate_model: $("#nr-evaluate").value.trim() || null,
      reproduce: $("#nr-reproduce").value.trim() || null,
      collect_reproducibles: $("#nr-collect").value.trim() || null,
    };
    if (!body.model) { toast("model is required", "error"); return; }
    try {
      const meta = await api("/api/runs", { body });
      close();
      await loadRuns();
      await selectRun(meta.id);
      toast("run created", "success");
    } catch (e) { toast(e.message, "error"); }
  };
}

// ------------------------------------------------------------- settings ----
function settingsModal() {
  const st = S.status || {};
  const tok = st.hf_token || {};
  const close = modal(`
    <h3>Server settings</h3>
    <div class="field"><label>Hugging Face token (stored in server memory only)</label>
      <input type="password" id="st-token" placeholder="${tok.set ? "•••••••••• (" + esc(tok.source) + ")" : "hf_…"}"></div>
    <div class="hint" style="margin-bottom:14px">Needed for uploads and private models. Sent to the server over localhost;
    cleared when the server restarts. Cached CLI tokens are also detected.</div>
    <div class="card" style="margin-bottom:0">
      <div class="small mono muted">
        heretic: <code>${esc((st.heretic_cmd || []).join(" "))}</code> ${st.heretic_exists ? "✅" : "❌ not found"}<br>
        runs dir: <code>${esc(st.runs_dir || "")}</code>
      </div>
    </div>
    <div class="modal-actions">
      <button class="btn" id="st-cancel">Cancel</button>
      <button class="btn btn-accent" id="st-save">Save</button>
    </div>`);
  $("#st-cancel").onclick = close;
  $("#st-save").onclick = async () => {
    const tokv = $("#st-token").value.trim();
    try {
      await api("/api/settings", { method: "PUT", body: { hf_token: tokv || null } });
      toast(tokv ? "token stored (memory)" : "token cleared", "success");
      await loadStatus();
      close();
    } catch (e) { toast(e.message, "error"); }
  };
}

// ------------------------------------------------------------- status ------
async function loadStatus() {
  try {
    S.status = await api("/api/status");
    const g = S.status.gpu;
    $("#gpu-info").innerHTML = g
      ? g.map((x) => `${esc(x.name)}<br>${x.memory_used_mb}/${x.memory_total_mb} MB · ${x.utilization_pct}%`).join("<br><br>")
      : "no GPU detected";
    if (!S.status.heretic_exists) toast("heretic CLI not found on PATH", "error", 8000);
  } catch { $("#gpu-info").textContent = "status unavailable"; }
}

// ---------------------------------------------------------------- tabs -----
function switchTab(name) {
  S.activeTab = name;
  $$(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  $$(".tab-page").forEach((p) => { p.hidden = p.id !== "tab-" + name; });
  if (name === "console") {
    const wrap = $("#console-wrap");
    wrap.scrollTop = wrap.scrollHeight;
    $("#console-dot").hidden = true;
  }
  if (name === "trials") $("#trials-dot").hidden = true;
  if (name === "files") renderFiles();
}

// ---------------------------------------------------------------- init -----
function init() {
  S.term = new Term($("#console"));
  // prime with existing log
  $$(".tab").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));
  $("#btn-new-run").onclick = newRunModal;
  $("#btn-settings").onclick = settingsModal;
  $("#btn-start").onclick = startRun;
  $("#btn-stop").onclick = () => stopRun(false);
  $("#btn-refresh").onclick = async () => { await refreshRun(); toast("refreshed", "info", 1200); };
  $("#btn-delete-run").onclick = async () => {
    if (!S.runId) return;
    if (!confirm(`Delete run ${S.runId} and all its files?`)) return;
    try {
      await api(`/api/runs/${S.runId}`, { method: "DELETE" });
      S.runId = null; S.meta = null; S.trials = null;
      $("#run-view").hidden = true; $("#empty-state").hidden = false;
      await loadRuns();
      toast("run deleted", "success");
    } catch (e) { toast(e.message, "error"); }
  };

  // console d-pad + input
  $$(".dpad button").forEach((b) => b.addEventListener("click", async () => {
    const seq = b.dataset.seq;
    if (!S.runId) return;
    try { await api(`/api/runs/${S.runId}/input`, { body: { keys: [seq] } }); }
    catch (e) { toast(e.message, "error"); }
  }));
  const sendLine = async () => {
    const inp = $("#console-input");
    const text = inp.value;
    if (!text) return;
    inp.value = "";
    try { await api(`/api/runs/${S.runId}/input`, { body: { data: text + "\n" } }); }
    catch (e) { toast(e.message, "error"); }
  };
  $("#btn-send-line").onclick = sendLine;
  $("#console-input").addEventListener("keydown", (e) => { if (e.key === "Enter") sendLine(); });

  // chat
  $("#chat-send").onclick = chatSend;
  $("#chat-input").addEventListener("keydown", (e) => { if (e.key === "Enter") chatSend(); });
  $("#chat-close").onclick = async () => {
    try { await api(`/api/runs/${S.runId}/input`, { body: { keys: ["ctrlc"] } }); } catch {}
  };

  loadStatus();
  loadRuns().then(() => {
    if (S.runs.length) selectRun(S.runs[0].id);
  });
}

document.addEventListener("DOMContentLoaded", init);