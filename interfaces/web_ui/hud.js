/*
 * interfaces/web_ui/hud.js — behaviour of the JARVIS HUD (hud.html), a live copy of
 * "JARVIS Custom Hood.jpg".
 *
 * Live data:
 *   /ws                   status (idle/listening/thinking/speaking), what you said, replies,
 *                         tool activity (name + ok/failed/waiting), mic level (audio_level)
 *   /api/hud              polled every 2 s: CPU / memory / SSD / Wi-Fi / GPU, brain, connections,
 *                         approvals waiting, next events, mail, weather, music, "looking" state
 *   /api/hud/screen.jpg   the centre's visual feed, about once a second while JARVIS looks
 *
 * Everything is plain canvas 2D at ~30 fps (the globe ~15 fps), paused while the tab is hidden.
 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const css = getComputedStyle(document.documentElement);
  const v = (n) => css.getPropertyValue(n).trim();
  const C = { cyan: v("--cyan"), hi: v("--cyan-hi"), lo: v("--cyan-lo"), orange: v("--orange"), green: v("--green"),
              red: v("--red"), muted: v("--muted"), line: v("--line"), soft: v("--line-soft") };
  const TAU = Math.PI * 2;

  // ------------------------------------------------------------------ state
  const S = {
    status: "idle", source: "",
    levels: new Array(56).fill(0), level: 0,
    cpu: [], ram: [], down: [], up: [],
    data: null,
    tools: 0, lastTool: "", lastReply: "", replyStarted: 0,
    activity: 0,            // recent tool activity 0..1 (neural gauge)
    pulse: 0,               // neural flash on each tool call
    streaming: null,
    tab: "schedule",
    feedOn: false,
  };
  const STATE_TEXT = {
    idle: "CORE ONLINE // STANDING BY",
    listening: "CORE ACTIVE // VOICE INPUT RECEIVED",
    thinking: "CORE ACTIVE // PROCESSING",
    speaking: "CORE ACTIVE // TRANSMITTING",
  };

  // ------------------------------------------------------------------ helpers
  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const pad = (n) => String(n).padStart(2, "0");
  const hms = (d = new Date()) => `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  const clamp = (x, a = 0, b = 1) => Math.max(a, Math.min(b, x));
  const kbs = (k) => (k >= 1024 ? `${(k / 1024).toFixed(1)}` : `${Math.round(k)}`);
  const kbsUnit = (k) => (k >= 1024 ? "MB/s" : "KB/s");
  const dur = (s) => `${pad(Math.floor(s / 3600))}:${pad(Math.floor(s / 60) % 60)}:${pad(s % 60)}`;

  function fit(canvas) {
    const r = canvas.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = Math.max(1, Math.round(r.width * dpr)), h = Math.max(1, Math.round(r.height * dpr));
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, r.width, r.height);
    return { ctx, w: r.width, h: r.height };
  }
  function glow(ctx, color, blur) { ctx.shadowColor = color; ctx.shadowBlur = blur; }
  function noGlow(ctx) { ctx.shadowBlur = 0; }

  // ------------------------------------------------------------------ console + trace
  function log(html, cls = "") {
    const box = $("log"), form = $("cmd");
    const row = document.createElement("div");
    row.className = cls;
    row.innerHTML = html;
    box.insertBefore(row, form);
    while (box.children.length > 60) box.removeChild(box.firstChild);
    return row;
  }
  function trace(html) {
    const box = $("trace");
    const row = document.createElement("div");
    row.innerHTML = html;
    box.appendChild(row);
    while (box.children.length > 40) box.removeChild(box.firstChild);
  }

  // ------------------------------------------------------------------ websocket
  let ws = null, retry = 1000;
  function connect() {
    ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
    ws.onopen = () => { retry = 1000; setOnline(true); };
    ws.onclose = () => { setOnline(false); setTimeout(connect, retry); retry = Math.min(retry * 2, 10000); };
    ws.onmessage = (e) => { try { onEvent(JSON.parse(e.data)); } catch (err) { console.warn(err); } };
  }
  function setOnline(on) {
    $("offline").classList.toggle("on", !on);
    for (const id of ["online", "online2"]) { $(id).textContent = on ? "ONLINE" : "OFFLINE"; $(id).className = on ? "ok" : "bad"; }
  }
  function send(text) {
    if (!ws || ws.readyState !== 1) { log("NOT CONNECTED TO JARVIS", "bad"); return false; }
    ws.send(JSON.stringify({ type: "message", text, id: `hud-${Date.now()}` }));
    return true;
  }

  function setStatus(status, source) {
    if (status !== S.status) trace(`<span class="k">core</span>.state = <span class="o">"${esc(status)}"</span>; <span class="k">src</span> = ${esc(source || "-")};`);
    S.status = status || "idle"; S.source = source || "";
    $("state").textContent = STATE_TEXT[S.status] || S.status.toUpperCase();
    $("state").style.color = S.status === "thinking" ? C.orange : "";
  }

  function onEvent(m) {
    switch (m.type) {
      case "hello":
        setStatus(m.status, m.status_source);
        log(`STREAMING TELEMETRY // JARVIS ONLINE // BRAIN ${esc((m.brain?.active_model || m.brain?.model || "?").toUpperCase())}`, "ok");
        break;
      case "status": setStatus(m.status, m.source); break;
      case "audio_level": {
        const lv = m.threshold > 0 ? clamp(m.rms / (m.threshold * 2.2)) : 0;
        S.levels.push(lv); S.levels.shift();
        S.rms = m.rms; S.threshold = m.threshold;
        break;
      }
      case "voice_transcript":
        log(`<span class="you">YOU:</span> ${esc(m.text)}`);
        break;
      case "token":
        if (S.streaming === null) S.streaming = log(`<span class="jv">JARVIS:</span> `);
        S.streaming.innerHTML += esc(m.text || "");
        break;
      case "done":
        if (S.streaming) S.streaming.innerHTML = `<span class="jv">JARVIS:</span> ${esc(m.text || "")}`;
        else if (m.text) log(`<span class="jv">JARVIS:</span> ${esc(m.text)}`);
        S.streaming = null;
        if (S.replyStarted) { S.lastReply = `${((Date.now() - S.replyStarted) / 1000).toFixed(1)} S`; S.replyStarted = 0; }
        break;
      case "external_exchange": {
        const where = (m.source || "voice").replace("_", " ").toUpperCase();
        if (m.user) log(`<span class="you">YOU (${esc(where)}):</span> ${esc(m.user)}`);
        if (m.assistant) log(`<span class="jv">JARVIS:</span> ${esc(m.assistant)}`);
        break;
      }
      case "tool_activity": {
        S.tools += 1; S.lastTool = m.name; S.activity = clamp(S.activity + 0.35); S.pulse = 1;
        const word = { ok: "OK", failed: "FAILED", waiting: "AWAITING YOUR YES" }[m.status] || m.status;
        const cls = { ok: "ok", failed: "bad", waiting: "you" }[m.status] || "";
        log(`TOOL ${esc(m.name.toUpperCase())} // <span class="${cls}">${word}</span>${m.detail ? " · " + esc(m.detail) : ""}`);
        trace(`<span class="k">tool</span>(<span class="o">"${esc(m.name)}"</span>) -&gt; <span class="${m.status === "failed" ? "r" : "g"}">${esc(m.status)}</span>;`);
        if (m.status === "waiting" || /screen|click|focus|vision/.test(m.name)) poll();
        break;
      }
      case "error": log(esc(m.message || "ERROR"), "bad"); break;
    }
  }

  // ------------------------------------------------------------------ polling /api/hud
  async function poll() {
    try {
      const r = await fetch("/api/hud", { cache: "no-store" });
      if (r.ok) render(await r.json());
    } catch (_) { /* the offline banner says so */ }
  }

  function meter(id, pct, left, right) {
    const track = $(`m${id}`);
    track.firstElementChild.style.width = `${clamp((pct ?? 0) / 100) * 100}%`;
    track.classList.toggle("hot", (pct ?? 0) >= 85);
    $(`v${id}1`).textContent = left; $(`v${id}2`).textContent = right;
  }
  function hbars(id, values) {
    [...$(id).querySelectorAll("i")].forEach((el, i) => {
      const p = clamp((values[i] ?? 0) / 100);
      el.style.width = `${p * 100}%`; el.classList.toggle("hot", p >= 0.85);
    });
  }

  function render(d) {
    S.data = d;
    const s = d.system || {};
    // header + footer
    $("coreModel").textContent = (d.brain?.model || "--").toUpperCase();
    $("footRight").textContent = `${location.host.toUpperCase()} // UPTIME ${dur(s.uptime_seconds || 0)} // ${d.connections?.length || 0} LINKS`;

    // bars: CPU, memory, SSD, Wi-Fi, GPU
    meter("Ssd", s.ssd, `${Math.round(s.ssd ?? 0)}% · R ${(s.ssd_read_mbs ?? 0).toFixed(1)} W ${(s.ssd_write_mbs ?? 0).toFixed(1)} MB/S`, `${s.ssd_free_gb ?? "-"} GB FREE`);
    const wf = s.wifi || {};
    if (wf.connected) meter("Wifi", wf.signal, `${wf.signal}% · ${wf.ssid}`, `${wf.rate_mbps} MBPS`);
    else meter("Wifi", 0, wf.connected === false ? "DISCONNECTED" : "READING...", "");
    meter("Gpu", s.gpu ?? 0, s.gpu == null ? "READING..." : `${Math.round(s.gpu)}%`, (s.gpu_name || "GPU").replace(/Intel|Graphics/gi, "").trim().toUpperCase() || "GPU");

    // history for the charts
    S.cpu.push(s.cpu ?? 0); S.ram.push(s.ram ?? 0); S.down.push(s.net_down_kbs ?? 0); S.up.push(s.net_up_kbs ?? 0);
    for (const a of [S.cpu, S.ram, S.down, S.up]) if (a.length > 90) a.shift();
    drawDiag(); drawNetChart();

    // telemetry tiles
    $("dataUsage").innerHTML = `${kbs(s.net_down_kbs ?? 0)}/ ${kbs(s.net_up_kbs ?? 0)}<small>${kbsUnit(Math.max(s.net_down_kbs ?? 0, s.net_up_kbs ?? 0))}</small>`;
    const cores = s.cores || [];
    const third = Math.max(1, Math.ceil(cores.length / 3));
    hbars("coreBars", [0, 1, 2].map((g) => { const part = cores.slice(g * third, (g + 1) * third); return part.length ? part.reduce((a, b) => a + b, 0) / part.length : 0; }));
    hbars("memBars", [s.ram ?? 0, s.swap ?? 0, s.ram_total_gb ? (s.jarvis_ram_mb / 1024 / s.ram_total_gb) * 100 * 4 : 0]);

    // centre top: alerts, widgets, activity
    const waiting = d.waiting || [];
    $("alAlert").textContent = waiting.length ? `ALERT: AWAITING YES — ${waiting[0].replace(/_/g, " ")}` : (s.locked ? "ALERT: LAPTOP LOCKED" : "ALERT: NONE");
    $("alButtons").style.display = waiting.length ? "block" : "none";
    const w = d.widgets || {};
    $("alWidgets").textContent = `WIDGETS: ${w.events?.next?.length ?? 0} EVENTS · ${w.unread == null ? "-" : Number(w.unread).toLocaleString()} MAIL`;
    $("alData").textContent = `DATA-ACTIVITY: ${S.tools} TOOLS`;
    $("ctopLeft").innerHTML = `SOURCE: <b>${esc((d.status_source || "-").toUpperCase())}</b><br>LAST TOOL: <b>${esc((S.lastTool || "-").toUpperCase())}</b><br>`
      + `LAST REPLY: <b>${esc(S.lastReply || "-")}</b><br>MODE: <b>${esc((d.voice?.mode || "off").replace("_", " ").toUpperCase())}</b>`;
    $("ctopRight").innerHTML = `SYSTEM TIME<br><b>LOCAL ${hms()}</b><br>UPTIME ${dur(s.uptime_seconds || 0)}<br>BACKUPS ${d.brain?.backups ?? 0}`;
    const scr = d.screen || {};
    $("radarText").innerHTML = `VISION ${scr.active ? "<b>ACTIVE</b>" : "STANDBY"}<br>FEED ${scr.active ? "<b>LIVE</b>" : "OFF"}<br>${esc((scr.reason || "idle").replace(/_/g, " ").toUpperCase())}<br>LOCK ${s.locked ? "<b>YES</b>" : "NO"}<br>FOCUS ${esc((scr.app || "-").toUpperCase())}`;
    $("stageLeft").innerHTML = `⊡ voice ${d.voice?.ready ? "nominal" : "offline"}<br>⊟ wake word ${esc(d.voice?.wake_word || "jarvis")}`;
    setFeed(scr);

    // diagnostics summary
    const issues = d.health || [];
    $("diagBig").textContent = issues.length ? `DIAGNOSTICS: ${issues.length} WARNING${issues.length > 1 ? "S" : ""}` : "SYSTEM DIAGNOSTICS: NOMINAL";
    $("diagBig").classList.toggle("warn", issues.length > 0);
    $("diagSub").textContent = issues.length ? issues.join(" · ") : `ALL ${d.connections?.length || 0} LINKS ONLINE · BRAIN ${(d.brain?.model || "").toUpperCase()}`;

    // right column
    $("tabMail").textContent = `MAIL · ${w.unread == null ? "-" : Number(w.unread).toLocaleString()}`;
    $("tabMedia").textContent = w.music?.playing ? "MEDIA · PLAYING" : "MEDIA";
    renderTab();
    const wx = w.weather;
    if (wx && wx.latitude != null && wx.longitude != null) HOME = [wx.latitude, wx.longitude];
    const coords = HOME ? `${Math.abs(HOME[0]).toFixed(1)}°${HOME[0] >= 0 ? "N" : "S"} ${Math.abs(HOME[1]).toFixed(1)}°${HOME[1] >= 0 ? "E" : "W"}` : "";
    $("globeWx").innerHTML = wx ? `<b>${esc((wx.city || "").toUpperCase())}</b> ${coords}<br>${Math.round(wx.temperature)}°C ${esc((wx.conditions || "").toUpperCase())}<br>H ${Math.round(wx.today_high)}° L ${Math.round(wx.today_low)}° · HUM ${wx.humidity}%` : "";
    $("audioText").innerHTML = w.music?.playing ? `♪ <b>${esc(w.music.name)}</b> — ${esc(w.music.artists)}` : "";
    trace(`<span class="k">SYSTEM</span>.CPU = ${Math.round(s.cpu ?? 0)}; <span class="k">MEM</span> = ${s.ram}; <span class="k">GPU</span> = ${s.gpu ?? "null"}; <span class="k">NET</span> = ${kbs(s.net_down_kbs ?? 0)}/${kbs(s.net_up_kbs ?? 0)};`);
  }

  function fmtWhen(iso) {
    const t = new Date(iso);
    if (isNaN(t)) return String(iso || "");
    const today = new Date(), tomorrow = new Date(Date.now() + 864e5);
    const day = t.toDateString() === today.toDateString() ? "TODAY" : t.toDateString() === tomorrow.toDateString() ? "TOMORROW"
      : t.toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" }).toUpperCase();
    return `${day} ${pad(t.getHours())}:${pad(t.getMinutes())}`;
  }
  function renderTab() {
    const w = S.data?.widgets || {};
    let html = "";
    if (S.tab === "schedule") {
      const next = w.events?.next || [];
      html = next.length ? next.map((e) => `<div class="ev"><b>${esc(e.title)}</b>${esc(fmtWhen(e.start))} · ${esc(e.calendar)}</div>`).join("")
        : "NO UPCOMING EVENTS<br>ALL CALENDARS CLEAR";
    } else if (S.tab === "mail") {
      html = `UNREAD (MAIN)<br><b style="font-size:1.6em">${w.unread == null ? "-" : Number(w.unread).toLocaleString()}</b>`;
    } else {
      html = w.music?.playing ? `NOW PLAYING<br><b>${esc(w.music.name)}</b>${esc(w.music.artists)}` : "SPOTIFY IDLE";
    }
    $("tabInfo").innerHTML = html;
  }
  document.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => {
    S.tab = b.dataset.tab;
    document.querySelectorAll(".tabs button").forEach((x) => x.classList.toggle("on", x === b));
    renderTab();
  }));

  // ------------------------------------------------------------------ the visual feed
  let feedTimer = null;
  function setFeed(scr) {
    const on = !!scr.active;
    $("feedApp").textContent = (scr.app || "SCREEN").toUpperCase();
    if (on === S.feedOn) return;
    S.feedOn = on;
    $("feed").classList.toggle("on", on);
    clearInterval(feedTimer);
    if (on) {
      log(`VISUAL FEED // ONLINE${scr.app ? " // " + esc(scr.app.toUpperCase()) : ""}`, "ok");
      $("feedWait").style.display = "flex";
      const load = () => {
        if (document.hidden) return;
        fetch(`/api/hud/screen.jpg?t=${Date.now()}`, { cache: "no-store" }).then((r) => (r.status === 200 ? r.blob() : null)).then((b) => {
          if (!b) return;
          const url = URL.createObjectURL(b), img = $("feedImg"), old = img.src;
          img.onload = () => { if (old.startsWith("blob:")) URL.revokeObjectURL(old); };
          img.src = url; $("feedWait").style.display = "none";
        }).catch(() => {});
      };
      load(); feedTimer = setInterval(load, 1000);
    } else {
      log("VISUAL FEED // OFFLINE");
    }
  }

  // ------------------------------------------------------------------ world map (5° cells, rows 90N..90S, cols 180W..180E)
  const LAND = [
    [], [[26, 30]], [[14, 22], [25, 31], [39, 40], [52, 56]], [[10, 23], [24, 32], [55, 64]],
    [[2, 8], [9, 23], [25, 31], [40, 42], [43, 71]], [[1, 8], [9, 16], [20, 24], [26, 29], [32, 33], [38, 71]],
    [[3, 7], [8, 15], [19, 26], [37, 68]], [[9, 25], [35, 36], [37, 70]], [[11, 25], [35, 35], [36, 71]],
    [[11, 23], [35, 63], [64, 64]], [[12, 21], [34, 36], [38, 38], [41, 60], [61, 61], [63, 64]],
    [[12, 20], [34, 42], [43, 60], [62, 63]], [[13, 19], [33, 42], [43, 60]], [[14, 18], [32, 47], [50, 54], [55, 60]],
    [[15, 18], [19, 20], [32, 47], [50, 53], [56, 58]], [[17, 19], [32, 46], [51, 52], [56, 58], [60, 61]],
    [[18, 19], [21, 25], [33, 46], [51, 51], [56, 57], [60, 60]], [[21, 26], [34, 44], [56, 57], [59, 60]],
    [[20, 29], [37, 44], [55, 57], [58, 61], [63, 66]], [[20, 30], [38, 44], [57, 59], [63, 66]],
    [[21, 30], [38, 44], [62, 64]], [[21, 29], [38, 44], [45, 46], [60, 65]], [[22, 29], [38, 43], [45, 46], [59, 66]],
    [[22, 28], [39, 42], [59, 66]], [[22, 27], [39, 42], [59, 66]], [[22, 26], [59, 60], [63, 65], [70, 70]],
    [[22, 25], [65, 65], [69, 70]], [[22, 24], [69, 69]], [[22, 23]], [[22, 23]], [], [[23, 24]],
    [[0, 71]], [[0, 71]], [[0, 71]], [[0, 71]],
  ];
  const CELLS = [];
  LAND.forEach((ranges, r) => ranges.forEach(([a, b]) => { for (let c = a; c <= b; c++) CELLS.push([90 - r * 5 - 2.5, -180 + c * 5 + 2.5]); }));
  let HOME = null;  // [lat, lon] of the weather city (weather.city in config), set when weather loads

  // ------------------------------------------------------------------ drawing: frame
  function drawFrame() {
    const { ctx, w, h } = fit($("frame"));
    const u = Math.min(w / 100, h / 56);
    ctx.strokeStyle = C.line; ctx.lineWidth = 1;
    // outer frame with chamfered corners and the left/right side rails of the reference
    const m = u * 1.1, ch = u * 2.2;
    ctx.beginPath();
    ctx.moveTo(m + ch, m); ctx.lineTo(w - m - ch, m); ctx.lineTo(w - m, m + ch); ctx.lineTo(w - m, h - m - ch);
    ctx.lineTo(w - m - ch, h - m); ctx.lineTo(m + ch, h - m); ctx.lineTo(m, h - m - ch); ctx.lineTo(m, m + ch); ctx.closePath();
    ctx.globalAlpha = 0.6; ctx.stroke(); ctx.globalAlpha = 1;
    // inner side rails (left: step in under the header; right: mirrored)
    ctx.beginPath();
    ctx.moveTo(u * 2.6, u * 4); ctx.lineTo(u * 2.6, h * 0.34); ctx.lineTo(u * 4.0, h * 0.37); ctx.lineTo(u * 4.0, h - u * 5);
    ctx.moveTo(w - u * 2.6, u * 4); ctx.lineTo(w - u * 2.6, h * 0.36); ctx.lineTo(w - u * 4.0, h * 0.39); ctx.lineTo(w - u * 4.0, h - u * 5);
    ctx.stroke();
    // ticks on the rails
    ctx.strokeStyle = C.cyan; ctx.globalAlpha = 0.7;
    for (let i = 0; i < 14; i++) {
      const y = h * 0.4 + i * u * 1.3;
      ctx.beginPath(); ctx.moveTo(u * 1.9, y); ctx.lineTo(u * 2.6, y); ctx.moveTo(w - u * 1.9, y); ctx.lineTo(w - u * 2.6, y); ctx.stroke();
    }
    ctx.globalAlpha = 1;
    // bright corner hooks
    ctx.strokeStyle = C.hi; ctx.lineWidth = 3; glow(ctx, C.cyan, 10);
    ctx.beginPath(); ctx.moveTo(m + u * 0.4, m + ch + u * 1.4); ctx.lineTo(m + ch + u * 1.4, m + u * 0.4); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(w - m - u * 0.4, m + ch + u * 1.4); ctx.lineTo(w - m - ch - u * 1.4, m + u * 0.4); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(m + u * 0.4, h - m - ch - u * 1.4); ctx.lineTo(m + ch + u * 1.4, h - m - u * 0.4); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(w - m - u * 0.4, h - m - ch - u * 1.4); ctx.lineTo(w - m - ch - u * 1.4, h - m - u * 0.4); ctx.stroke();
    noGlow(ctx); ctx.lineWidth = 1;
    // lens flares on the left and right edges (the reference's glowing streaks)
    for (const [x, y, s] of [[0, h * 0.5, 1], [w, h * 0.5, 1], [0, h * 0.13, 0.6], [w, h * 0.52, 0.5]]) {
      const g = ctx.createRadialGradient(x, y, 0, x, y, u * 12 * s);
      g.addColorStop(0, "rgba(220, 245, 255, 0.85)"); g.addColorStop(0.08, "rgba(120, 210, 255, 0.45)"); g.addColorStop(1, "rgba(40, 140, 220, 0)");
      ctx.fillStyle = g; ctx.fillRect(x - u * 12 * s, y - u * 12 * s, u * 24 * s, u * 24 * s);
      const streak = ctx.createLinearGradient(x, y, x + (x ? -1 : 1) * u * 18 * s, y);
      streak.addColorStop(0, "rgba(200, 240, 255, 0.7)"); streak.addColorStop(1, "rgba(80, 180, 255, 0)");
      ctx.fillStyle = streak; ctx.fillRect(Math.min(x, x + (x ? -1 : 1) * u * 18 * s), y - 1, u * 18 * s, 2);
    }
    // bottom rule
    ctx.strokeStyle = C.line; ctx.beginPath(); ctx.moveTo(u * 4.6, h - u * 2.0); ctx.lineTo(w - u * 4.3, h - u * 2.0); ctx.stroke();

    // centre decorations: crosshair, top rules and the diagonal guides around the reactor
    const ctop = $("centre-top-rect") || document.querySelector(".ctop");
    const stage = document.querySelector(".stage");
    if (ctop && stage) {
      const a = ctop.getBoundingClientRect(), b = stage.getBoundingClientRect();
      const cx = a.left + a.width / 2, cy = a.top + u * 1.6;
      ctx.strokeStyle = C.cyan; ctx.globalAlpha = 0.75;
      ctx.beginPath(); ctx.arc(cx, cy, u * 0.6, 0, TAU); ctx.stroke();
      ctx.beginPath(); ctx.moveTo(cx - u * 1.1, cy); ctx.lineTo(cx + u * 1.1, cy); ctx.moveTo(cx, cy - u * 1.1); ctx.lineTo(cx, cy + u * 1.1); ctx.stroke();
      ctx.globalAlpha = 0.5;
      ctx.beginPath();
      ctx.moveTo(cx - u * 2, cy + u * 0.3); ctx.lineTo(cx - u * 2.4, cy - u * 0.3); ctx.lineTo(a.left + a.width * 0.2, cy - u * 0.3);
      ctx.moveTo(cx + u * 2, cy + u * 0.3); ctx.lineTo(cx + u * 2.4, cy - u * 0.3); ctx.lineTo(a.right - a.width * 0.2, cy - u * 0.3);
      ctx.stroke();
      // corner brackets of the centre area
      ctx.globalAlpha = 0.8;
      for (const [x, y, dx, dy] of [[a.left, a.top + u * 1.6, 1, 1], [a.right, a.top + u * 1.6, -1, 1]]) {
        ctx.beginPath(); ctx.moveTo(x + dx * u, y); ctx.lineTo(x, y); ctx.lineTo(x, y + dy * u); ctx.stroke();
      }
      // guides from the top text blocks down to the reactor
      ctx.globalAlpha = 0.45;
      const gy = a.bottom - u * 1.2;
      ctx.beginPath();
      ctx.moveTo(a.left + u * 0.5, gy); ctx.lineTo(a.left + a.width * 0.26, gy); ctx.lineTo(b.left + b.width * 0.36, b.top + b.height * 0.3);
      ctx.moveTo(a.right - u * 0.5, gy); ctx.lineTo(a.right - a.width * 0.26, gy); ctx.lineTo(b.right - b.width * 0.36, b.top + b.height * 0.3);
      ctx.moveTo(b.left + u * 0.5, b.bottom - u * 2.6); ctx.lineTo(b.left + b.width * 0.18, b.bottom - u * 2.6); ctx.lineTo(b.left + b.width * 0.32, b.bottom - b.height * 0.24);
      ctx.moveTo(b.right - u * 0.5, b.bottom - u * 2.6); ctx.lineTo(b.right - b.width * 0.18, b.bottom - u * 2.6); ctx.lineTo(b.right - b.width * 0.32, b.bottom - b.height * 0.24);
      ctx.stroke();
      ctx.globalAlpha = 1;
    }
  }

  // ------------------------------------------------------------------ drawing: left column
  function areaLine(ctx, arr, x0, y0, w, h, color, fill) {
    if (arr.length < 2) return;
    const off = 90 - arr.length;
    const pts = arr.map((val, i) => [x0 + w * ((i + off) / 89), y0 + h * (1 - clamp(val / 100))]);
    if (fill) {
      const g = ctx.createLinearGradient(0, y0, 0, y0 + h);
      g.addColorStop(0, fill); g.addColorStop(1, "rgba(57, 201, 244, 0.02)");
      ctx.beginPath(); ctx.moveTo(pts[0][0], y0 + h); pts.forEach(([x, y]) => ctx.lineTo(x, y)); ctx.lineTo(pts[pts.length - 1][0], y0 + h); ctx.closePath();
      ctx.fillStyle = g; ctx.fill();
    }
    ctx.beginPath(); pts.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
    ctx.strokeStyle = color; ctx.lineWidth = 1.6; glow(ctx, color, 6); ctx.stroke(); noGlow(ctx);
  }

  function drawDiag() {
    const { ctx, w, h } = fit($("diag"));
    const x0 = w * 0.1, y0 = h * 0.08, cw = w * 0.86, chh = h * 0.72;
    ctx.strokeStyle = "rgba(64, 200, 255, 0.13)"; ctx.lineWidth = 1;
    for (let i = 0; i <= 5; i++) { const y = y0 + chh * (i / 5); ctx.beginPath(); ctx.moveTo(x0, y); ctx.lineTo(x0 + cw, y); ctx.stroke(); }
    for (let i = 0; i <= 9; i++) { const x = x0 + cw * (i / 9); ctx.beginPath(); ctx.moveTo(x, y0); ctx.lineTo(x, y0 + chh); ctx.stroke(); }
    ctx.fillStyle = C.cyan; ctx.font = `${Math.max(8, h * 0.075)}px Saira, sans-serif`; ctx.textAlign = "right";
    for (let i = 0; i <= 5; i++) ctx.fillText(String(100 - i * 20), x0 - 4, y0 + chh * (i / 5) + 3);
    ctx.textAlign = "center";
    for (let i = 0; i <= 9; i++) ctx.fillText(pad((9 - i) * 20), x0 + cw * (i / 9), y0 + chh + h * 0.13);
    areaLine(ctx, S.ram, x0, y0, cw, chh, C.orange, null);
    areaLine(ctx, S.cpu, x0, y0, cw, chh, C.hi, "rgba(57, 201, 244, 0.45)");
  }

  function drawNetChart() {
    const { ctx, w, h } = fit($("netChart"));
    const max = Math.max(50, ...S.down, ...S.up);
    const scale = (arr) => arr.map((x) => (x / max) * 100);
    areaLine(ctx, scale(S.up), 0, 2, w, h - 4, C.orange, null);
    areaLine(ctx, scale(S.down), 0, 2, w, h - 4, C.hi, "rgba(57, 201, 244, 0.5)");
  }

  const NN = [5, 5, 5, 4, 4, 1];
  function drawNeural(t) {
    const { ctx, w, h } = fit($("neural"));
    const busy = S.status === "thinking" ? 1 : S.status === "idle" ? 0.25 : 0.6;
    S.pulse *= 0.95; S.activity *= 0.997;
    const gx = w * 0.88;  // the vertical gauge on the right
    const xs = NN.map((_, i) => w * 0.27 + (gx - w * 0.34) * (i / (NN.length - 1)));
    const nodes = NN.map((n, i) => Array.from({ length: n }, (_, j) => [xs[i], h * 0.18 + (h * 0.64) * (n === 1 ? 0.5 : j / (n - 1))]));
    for (let i = 0; i < nodes.length - 1; i++) {
      const orange = i >= 3;
      for (const a of nodes[i]) for (const b of nodes[i + 1]) {
        ctx.strokeStyle = orange ? "rgba(255, 157, 46, 0.35)" : "rgba(57, 201, 244, 0.28)";
        ctx.lineWidth = 0.8; ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.stroke();
      }
      // signals travelling through the network while JARVIS works
      for (let k = 0; k < 3; k++) {
        const a = nodes[i][(Math.floor(t / 400) + k + i) % nodes[i].length], b = nodes[i + 1][(k * 2 + i) % nodes[i + 1].length];
        const p = ((t / (1400 - busy * 900)) + k / 3 + i * 0.13) % 1;
        ctx.fillStyle = orange ? C.orange : C.hi; ctx.globalAlpha = 0.25 + busy * 0.75;
        ctx.beginPath(); ctx.arc(a[0] + (b[0] - a[0]) * p, a[1] + (b[1] - a[1]) * p, 1.6, 0, TAU); ctx.fill(); ctx.globalAlpha = 1;
      }
    }
    nodes.forEach((layer, i) => layer.forEach(([x, y], j) => {
      const orange = i >= 4, col = orange ? C.orange : C.cyan;
      const lit = (Math.sin(t / 300 + i * 1.7 + j) + 1) / 2 * busy + S.pulse * 0.6;
      ctx.beginPath(); ctx.arc(x, y, Math.max(2.5, h * 0.035), 0, TAU);
      ctx.fillStyle = `rgba(8, 30, 46, 1)`; ctx.fill();
      ctx.strokeStyle = col; ctx.lineWidth = 1.4; glow(ctx, col, 4 + lit * 10); ctx.stroke(); noGlow(ctx);
    }));
    // labels (real values)
    ctx.fillStyle = C.cyan; ctx.font = `${Math.max(7, h * 0.06)}px "Saira Condensed", sans-serif`; ctx.textAlign = "left";
    ctx.fillText("MODEL", w * 0.03, h * 0.11);
    ctx.fillText(((S.data?.brain?.model || "-").toUpperCase()).slice(0, 22), w * 0.03, h * 0.19);
    ctx.fillText("BACKUPS", w * 0.03, h * 0.86);
    ctx.fillText(`${S.data?.brain?.backups ?? "-"} READY · ${(S.data?.brain?.resting || []).length} RESTING`, w * 0.03, h * 0.94);
    ctx.fillStyle = C.orange; ctx.fillText("OUT", xs[5] - 6, h * 0.42);
    // segmented gauge: recent tool activity (bottom segments orange)
    const segs = 22, sh = (h * 0.8) / segs, lvl = Math.round(clamp(S.activity + (S.status === "thinking" ? 0.3 : 0)) * segs);
    ctx.strokeStyle = C.line; ctx.strokeRect(gx, h * 0.1, w * 0.05, h * 0.8);
    for (let i = 0; i < segs; i++) {
      const on = i < lvl, y = h * 0.9 - (i + 1) * sh;
      ctx.fillStyle = on ? (i < 5 ? C.orange : C.cyan) : "rgba(57, 201, 244, 0.1)";
      ctx.fillRect(gx + 2, y + 1, w * 0.05 - 4, sh - 2);
    }
  }

  // ------------------------------------------------------------------ drawing: centre
  function drawReactor(t) {
    const { ctx, w, h } = fit($("reactor"));
    const cx = w / 2, cy = h / 2, R = Math.min(w * 0.36, h * 0.5);
    const st = S.status;
    const target = st === "listening" ? Math.max(...S.levels.slice(-3)) : st === "speaking" ? 0.35 + 0.35 * Math.abs(Math.sin(t / 170)) : st === "thinking" ? 0.2 : 0.04;
    S.level += (target - S.level) * 0.22;
    const speed = st === "thinking" ? 3 : st === "idle" ? 0.4 : 1.2;
    const dim = S.feedOn ? 0.45 : 1;

    // side brackets "( )" and the horizontal waveform
    ctx.strokeStyle = C.cyan; ctx.lineWidth = 1.5; ctx.globalAlpha = 0.6;
    for (const s of [-1, 1]) {
      ctx.beginPath(); ctx.arc(cx, cy, R * 1.32, s < 0 ? Math.PI * 0.82 : -Math.PI * 0.18, s < 0 ? Math.PI * 1.18 : Math.PI * 0.18); ctx.stroke();
      ctx.beginPath(); ctx.moveTo(cx + s * R * 1.25, cy - R * 0.62); ctx.lineTo(cx + s * R * 1.32, cy - R * 0.62); ctx.stroke();
      ctx.beginPath(); ctx.moveTo(cx + s * R * 1.25, cy + R * 0.62); ctx.lineTo(cx + s * R * 1.32, cy + R * 0.62); ctx.stroke();
    }
    ctx.globalAlpha = 1;
    ctx.save(); glow(ctx, C.cyan, 8); ctx.strokeStyle = C.hi; ctx.lineWidth = 1.6;
    const span = w * 0.47, bars = 120;
    for (let i = 0; i < bars; i++) {
      const x = cx - span + (i / (bars - 1)) * span * 2, dist = Math.abs(x - cx) / span;
      if (dist < 0.3) continue;
      const env = Math.pow(1 - dist, 0.9) * (dist > 0.88 ? (1 - dist) / 0.12 : 1);
      const amp = (h * 0.012 + S.level * h * 0.22 + (st === "idle" ? 0 : h * 0.02)) * env * (0.35 + 0.65 * Math.abs(Math.sin(i * 1.9 + t / (st === "idle" ? 700 : 110))));
      ctx.globalAlpha = 0.5 + 0.5 * env;
      ctx.beginPath(); ctx.moveTo(x, cy - amp); ctx.lineTo(x, cy + amp); ctx.stroke();
    }
    ctx.restore();
    ctx.strokeStyle = "rgba(57, 201, 244, 0.5)"; ctx.beginPath(); ctx.moveTo(cx - span * 1.04, cy); ctx.lineTo(cx + span * 1.04, cy); ctx.stroke();

    ctx.save(); ctx.translate(cx, cy);
    // [radius, width, dash, gap, speed, colour, alpha]
    const rings = [
      [1.08, 1, 1, 0, 0, C.cyan, 0.35],
      [1.0, 3, 50, 10, 0.2, C.cyan, 0.75],
      [0.94, 9, 90, 16, -0.35, C.cyan, 0.55],
      [0.86, 2, 3, 3, 0.6, C.hi, 0.7],
      [0.8, 12, 140, 40, 0.5, "#1e9fd0", 0.7],
      [0.71, 4, 70, 30, -0.9, C.orange, 0.9],
      [0.65, 7, 20, 8, 1.1, C.cyan, 0.6],
      [0.57, 2, 160, 50, -0.6, C.hi, 0.85],
      [0.5, 10, 6, 5, 0.4, C.cyan, 0.35],
      [0.42, 4, 40, 18, -1.5, C.orange, 0.85],
      [0.35, 2, 2, 4, 0.9, C.hi, 0.6],
    ];
    for (const [f, lw, dash, gap, sp, col, a] of rings) {
      ctx.save(); ctx.rotate((t / 1000) * sp * speed * 0.5);
      ctx.beginPath(); ctx.arc(0, 0, R * f * (1 + S.level * 0.03), 0, TAU);
      ctx.setLineDash(gap ? [dash, gap] : []); ctx.lineWidth = lw; ctx.strokeStyle = col; ctx.globalAlpha = a * dim;
      glow(ctx, col, 10); ctx.stroke(); ctx.restore();
    }
    // tick ring
    ctx.save(); ctx.rotate(-(t / 1000) * 0.08 * speed); ctx.strokeStyle = C.cyan; ctx.globalAlpha = 0.55 * dim; ctx.lineWidth = 1;
    for (let i = 0; i < 180; i++) {
      const a = (i / 180) * TAU, long = i % 15 === 0, r1 = R * 1.12, r2 = R * (long ? 1.2 : 1.15);
      ctx.beginPath(); ctx.moveTo(Math.cos(a) * r1, Math.sin(a) * r1); ctx.lineTo(Math.cos(a) * r2, Math.sin(a) * r2); ctx.stroke();
    }
    ctx.restore();
    // core
    if (!S.feedOn) {
      const core = R * (0.2 + S.level * 0.05);
      const g = ctx.createRadialGradient(0, 0, 0, 0, 0, core * 1.6);
      g.addColorStop(0, "rgba(255, 236, 200, 0.95)"); g.addColorStop(0.3, "rgba(255, 170, 70, 0.85)");
      g.addColorStop(0.65, "rgba(255, 140, 40, 0.25)"); g.addColorStop(1, "rgba(57, 201, 244, 0)");
      ctx.fillStyle = g; ctx.beginPath(); ctx.arc(0, 0, core * 1.6, 0, TAU); ctx.fill();
      for (const [rf, col, lw] of [[0.55, C.orange, 2], [0.8, C.orange, 3], [1.05, "#ffc070", 1.5], [1.3, C.cyan, 1.5]]) {
        ctx.beginPath(); ctx.arc(0, 0, core * rf, 0, TAU); ctx.lineWidth = lw; ctx.strokeStyle = col; glow(ctx, col, 12); ctx.stroke();
      }
    }
    ctx.restore();
  }

  function drawRadar(canvas, t, opts) {
    const { ctx, w, h } = fit(canvas);
    const cx = w / 2, cy = h / 2, R = Math.min(w, h) * 0.46;
    ctx.strokeStyle = C.cyan; ctx.lineWidth = 1;
    for (const f of [1, 0.75, 0.5, 0.25]) { ctx.globalAlpha = 0.55; ctx.beginPath(); ctx.arc(cx, cy, R * f, 0, TAU); ctx.stroke(); }
    ctx.beginPath(); ctx.moveTo(cx - R * 1.1, cy); ctx.lineTo(cx + R * 1.1, cy); ctx.moveTo(cx, cy - R * 1.1); ctx.lineTo(cx, cy + R * 1.1); ctx.stroke();
    ctx.globalAlpha = 1;
    const ang = opts.angle;
    if (ang != null) {
      const g = ctx.createConicGradient ? ctx.createConicGradient(ang - 0.9, cx, cy) : null;
      if (g) { g.addColorStop(0, "rgba(57, 201, 244, 0)"); g.addColorStop(0.14, "rgba(57, 201, 244, 0.35)"); g.addColorStop(0.145, "rgba(57, 201, 244, 0)"); ctx.fillStyle = g; ctx.beginPath(); ctx.arc(cx, cy, R, 0, TAU); ctx.fill(); }
      ctx.strokeStyle = C.hi; glow(ctx, C.cyan, 8); ctx.lineWidth = 2;
      ctx.beginPath(); ctx.moveTo(cx, cy); ctx.lineTo(cx + Math.cos(ang) * R, cy + Math.sin(ang) * R); ctx.stroke(); noGlow(ctx);
    }
    for (const b of opts.blips || []) {
      ctx.fillStyle = b.color || C.orange; glow(ctx, ctx.fillStyle, 8);
      ctx.beginPath(); ctx.arc(cx + Math.cos(b.a) * R * b.r, cy + Math.sin(b.a) * R * b.r, b.size || 3, 0, TAU); ctx.fill(); noGlow(ctx);
    }
    if (opts.labels) {
      ctx.fillStyle = C.muted; ctx.font = `${Math.max(7, R * 0.11)}px "Saira Condensed", sans-serif`; ctx.textAlign = "center";
      [["00", 0], ["06", 0.25], ["12", 0.5], ["18", 0.75]].forEach(([l, f]) => {
        const a = f * TAU - Math.PI / 2; ctx.fillText(l, cx + Math.cos(a) * R * 1.12, cy + Math.sin(a) * R * 1.12 + 3);
      });
    }
  }

  // ------------------------------------------------------------------ drawing: right column
  function project(lat, lon, lon0, tilt) {
    const p = (lat * Math.PI) / 180, l = ((lon - lon0) * Math.PI) / 180, t = (tilt * Math.PI) / 180;
    const cosc = Math.sin(t) * Math.sin(p) + Math.cos(t) * Math.cos(p) * Math.cos(l);
    return { x: Math.cos(p) * Math.sin(l), y: Math.cos(t) * Math.sin(p) - Math.sin(t) * Math.cos(p) * Math.cos(l), vis: cosc };
  }
  function drawGlobe(t) {
    const { ctx, w, h } = fit($("globe"));
    // flat dotted world map behind (like the reference)
    ctx.fillStyle = "rgba(57, 201, 244, 0.22)";
    for (const [lat, lon] of CELLS) {
      if (lat < -60) continue;
      const x = w * 0.08 + ((lon + 180) / 360) * w * 0.84, y = h * 0.12 + ((90 - lat) / 150) * h * 0.7;
      ctx.fillRect(x, y, 1.6, 1.6);
    }
    const cx = w / 2, cy = h * 0.47, R = Math.min(w * 0.3, h * 0.38), lon0 = 73 + Math.sin(t / 9000) * 70, tilt = 18;
    // holo base rings
    ctx.strokeStyle = C.cyan;
    for (const [rf, a, lw] of [[1.45, 0.5, 2], [1.25, 0.8, 1], [1.05, 0.4, 3]]) {
      ctx.globalAlpha = a; ctx.lineWidth = lw; glow(ctx, C.cyan, 8);
      ctx.beginPath(); ctx.ellipse(cx, cy + R * 1.05, R * rf, R * rf * 0.16, 0, 0, TAU); ctx.stroke();
    }
    noGlow(ctx); ctx.globalAlpha = 1;
    // sphere
    const g = ctx.createRadialGradient(cx - R * 0.3, cy - R * 0.3, R * 0.1, cx, cy, R);
    g.addColorStop(0, "rgba(57, 201, 244, 0.18)"); g.addColorStop(1, "rgba(10, 40, 60, 0.55)");
    ctx.fillStyle = g; ctx.beginPath(); ctx.arc(cx, cy, R, 0, TAU); ctx.fill();
    ctx.strokeStyle = C.hi; ctx.lineWidth = 1.4; glow(ctx, C.cyan, 12); ctx.stroke(); noGlow(ctx);
    // graticule
    ctx.strokeStyle = "rgba(127, 227, 255, 0.55)"; ctx.lineWidth = 0.7;
    const line = (pts) => { let on = false; ctx.beginPath(); for (const [la, lo] of pts) { const q = project(la, lo, lon0, tilt); if (q.vis > 0) { const x = cx + q.x * R, y = cy - q.y * R; on ? ctx.lineTo(x, y) : ctx.moveTo(x, y); on = true; } else on = false; } ctx.stroke(); };
    for (let la = -75; la <= 75; la += 15) line(Array.from({ length: 73 }, (_, i) => [la, -180 + i * 5]));
    for (let lo = -180; lo < 180; lo += 15) line(Array.from({ length: 37 }, (_, i) => [-90 + i * 5, lo]));
    // land on the globe
    ctx.fillStyle = C.hi;
    for (const [lat, lon] of CELLS) {
      const q = project(lat, lon, lon0, tilt);
      if (q.vis > 0.05) { ctx.globalAlpha = 0.3 + q.vis * 0.6; ctx.fillRect(cx + q.x * R - 1, cy - q.y * R - 1, 2.2, 2.2); }
    }
    ctx.globalAlpha = 1;
    // home marker (the weather city)
    const hm = HOME ? project(HOME[0], HOME[1], lon0, tilt) : { vis: 0 };
    if (hm.vis > 0) {
      const x = cx + hm.x * R, y = cy - hm.y * R, pulse = (t / 900) % 1;
      ctx.strokeStyle = C.orange; ctx.globalAlpha = 1 - pulse; ctx.lineWidth = 1.5;
      ctx.beginPath(); ctx.arc(x, y, 3 + pulse * 10, 0, TAU); ctx.stroke(); ctx.globalAlpha = 1;
      ctx.fillStyle = C.orange; glow(ctx, C.orange, 10); ctx.beginPath(); ctx.arc(x, y, 2.6, 0, TAU); ctx.fill(); noGlow(ctx);
    }
  }

  function drawAudio(t) {
    const { ctx, w, h } = fit($("audio"));
    const n = 40, gap = w * 0.006, bw = (w * 0.94 - gap * n) / n, base = h * 0.74;
    for (let i = 0; i < n; i++) {
      let lv = S.levels[S.levels.length - n + i] ?? 0;
      if (S.status === "speaking") lv = Math.max(lv, 0.25 + 0.6 * Math.abs(Math.sin(i * 0.9 + t / 120) * Math.sin(i * 0.37 + t / 310)));
      const x = w * 0.03 + i * (bw + gap), bh = Math.max(2, lv * base * 0.92);
      ctx.fillStyle = "rgba(57, 201, 244, 0.1)"; ctx.fillRect(x, base - base * 0.92, bw, base * 0.92);
      const g = ctx.createLinearGradient(0, base, 0, base - bh);
      g.addColorStop(0, C.cyan); g.addColorStop(0.6, C.hi); g.addColorStop(1, lv > 0.55 ? C.orange : C.hi);
      ctx.fillStyle = g; ctx.fillRect(x, base - bh, bw, bh);
      ctx.globalAlpha = 0.18; ctx.fillRect(x, base + 2, bw, bh * 0.3); ctx.globalAlpha = 1;  // reflection
    }
  }

  // fixed, irregular layout like the reference (JARVIS in the middle)
  const NET_POS = [[0.5, 0.5], [0.32, 0.25], [0.68, 0.18], [0.86, 0.45], [0.7, 0.8], [0.3, 0.75], [0.12, 0.45], [0.15, 0.18], [0.5, 0.15], [0.88, 0.8], [0.12, 0.85], [0.55, 0.88]];
  function drawNet(t) {
    const { ctx, w, h } = fit($("net"));
    const list = S.data?.connections || [];
    const pts = [{ name: "JARVIS", up: true, core: true }, ...list].slice(0, NET_POS.length)
      .map((c, i) => ({ ...c, x: w * (0.08 + NET_POS[i][0] * 0.84), y: h * (0.1 + NET_POS[i][1] * 0.8) }));
    const hub = pts[0];
    for (let i = 1; i < pts.length; i++) {
      const p = pts[i], q = pts[(i % (pts.length - 1)) + 1];
      ctx.lineWidth = 1; ctx.setLineDash(p.up ? [] : [3, 4]);
      ctx.strokeStyle = p.up ? "rgba(57, 201, 244, 0.5)" : "rgba(255, 90, 100, 0.5)";
      ctx.beginPath(); ctx.moveTo(hub.x, hub.y); ctx.lineTo(p.x, p.y); ctx.stroke();
      ctx.strokeStyle = "rgba(57, 201, 244, 0.18)"; ctx.beginPath(); ctx.moveTo(p.x, p.y); ctx.lineTo(q.x, q.y); ctx.stroke();
      ctx.setLineDash([]);
      if (p.up) { const k = ((t / 1800) + i * 0.17) % 1; ctx.fillStyle = C.hi; ctx.beginPath(); ctx.arc(hub.x + (p.x - hub.x) * k, hub.y + (p.y - hub.y) * k, 1.8, 0, TAU); ctx.fill(); }
    }
    const fs = Math.max(7, Math.min(w, h) * 0.045);
    ctx.font = `${fs}px "Saira Condensed", sans-serif`; ctx.textAlign = "center";
    for (const p of pts) {
      const col = p.core ? C.orange : p.up ? C.hi : C.red, r = p.core ? fs * 1.0 : fs * 0.55;
      ctx.strokeStyle = col; ctx.lineWidth = 1; ctx.globalAlpha = 0.7;
      ctx.beginPath(); ctx.arc(p.x, p.y, r * 1.8, 0, TAU); ctx.stroke(); ctx.globalAlpha = 1;
      ctx.fillStyle = col; glow(ctx, col, 12); ctx.beginPath(); ctx.arc(p.x, p.y, r, 0, TAU); ctx.fill(); noGlow(ctx);
      ctx.fillStyle = p.up ? C.cyan : C.red;
      ctx.fillText(p.name.toUpperCase(), p.x, p.y + r * 1.8 + fs);
    }
  }

  // ------------------------------------------------------------------ main loop
  let last = 0, lastGlobe = 0, lastFrame = 0;
  function frame(t) {
    if (t - last > 33) {
      last = t;
      drawReactor(t);
      drawNeural(t);
      drawAudio(t);
      drawNet(t);
      drawRadar($("miniRadar"), t, { angle: S.feedOn ? (t / 600) % TAU : null, blips: S.feedOn ? [{ a: 0, r: 0, size: 4, color: C.hi }] : [] });
      $("audioStats").innerHTML = `MIC ${Math.round((S.levels[S.levels.length - 1] || 0) * 100)}% &nbsp; RMS ${Math.round(S.rms || 0)} &nbsp; GATE ${Math.round(S.threshold || 0)} &nbsp; ${S.status.toUpperCase()}`;
    }
    if (t - lastGlobe > 66) { lastGlobe = t; drawGlobe(t); }
    if (t - lastFrame > 1000) { lastFrame = t; drawFrame(); $("clock").textContent = hms().slice(0, 5); }
    requestAnimationFrame(frame);
  }

  // ------------------------------------------------------------------ inputs
  $("cmd").addEventListener("submit", (e) => {
    e.preventDefault();
    const text = $("cmdInput").value.trim();
    if (!text) return;
    if (send(text)) { log(`<span class="you">YOU:</span> ${esc(text)}`); S.replyStarted = Date.now(); $("cmdInput").value = ""; }
  });
  const answer = (word) => { if (send(word)) { log(`<span class="you">YOU:</span> ${word.toUpperCase()}`); S.replyStarted = Date.now(); $("alButtons").style.display = "none"; } };
  $("yesBtn").addEventListener("click", () => answer("yes"));
  $("noBtn").addEventListener("click", () => answer("no"));

  // ------------------------------------------------------------------ start
  $("host").textContent = location.host.toUpperCase();
  $("clock").textContent = hms().slice(0, 5);
  setInterval(() => { if (!document.hidden) poll(); }, 2000);
  window.addEventListener("resize", () => { drawFrame(); drawDiag(); drawNetChart(); });
  connect();
  poll();
  requestAnimationFrame(frame);
})();
