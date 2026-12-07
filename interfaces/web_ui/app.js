/*
 * interfaces/web_ui/app.js — JARVIS web UI client.
 *
 * Connects to the FastAPI WebSocket at /ws and:
 *   - sends typed messages and renders streamed replies token by token
 *   - shows JARVIS's live status (idle / listening / thinking / speaking)
 *     from status events broadcast by the voice pipeline, Discord and web
 *   - mirrors conversations that happened over voice or Discord
 *   - shows the memory context used for each reply in a collapsible panel
 *   - drives push-to-talk (hold the mic button or Ctrl+Space)
 * Reconnects automatically if the server restarts.
 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const chat = $("chat");
  const scroller = $("scroller");
  const input = $("input");
  const sendBtn = $("sendBtn");
  const pttBtn = $("pttBtn");
  const stopBtn = $("stopBtn");

  const STATUS_LABELS = {
    idle: "Standing by",
    listening: "Listening",
    thinking: "Thinking",
    speaking: "Speaking",
  };

  let ws = null;
  let reconnectDelay = 1000;
  let assistantName = "JARVIS";
  let userName = "You";
  let pttActive = false;
  const pending = new Map(); // client message id -> { bubble, text, debugEl }

  /** Escape HTML so model output can never inject markup. */
  function escapeHtml(s) {
    return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  /** Very small, safe markdown renderer: code blocks, inline code, bold, italics, line breaks. */
  function renderMarkdown(text) {
    const parts = text.split(/```/);
    return parts.map((part, i) => {
      if (i % 2 === 1) {
        const body = part.replace(/^[\w+-]*\n/, "");
        return `<pre><code>${escapeHtml(body)}</code></pre>`;
      }
      let html = escapeHtml(part);
      html = html.replace(/`([^`\n]+)`/g, "<code>$1</code>");
      html = html.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
      html = html.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
      return html.replace(/\n/g, "<br>");
    }).join("");
  }

  /** Is the user scrolled near the bottom? (only autoscroll if so) */
  function nearBottom() {
    return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 120;
  }

  function scrollToBottom(force = false) {
    if (force || nearBottom()) scroller.scrollTop = scroller.scrollHeight;
  }

  function formatTime(ts) {
    const d = ts ? new Date(ts) : new Date();
    return isNaN(d) ? "" : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  /** Append a chat bubble and return its parts. */
  function addMessage(role, text, opts = {}) {
    const empty = $("empty");
    if (empty) empty.remove();
    const wrap = document.createElement("div");
    wrap.className = `msg ${role}`;
    const meta = document.createElement("div");
    meta.className = "meta";
    const who = role === "user" ? userName : assistantName;
    meta.innerHTML = `${escapeHtml(who)} · ${formatTime(opts.timestamp)}` +
      (opts.source && opts.source !== "web" ? `<span class="src">via ${escapeHtml(opts.source)}</span>` : "");
    const bubble = document.createElement("div");
    bubble.className = "bubble";
    bubble.innerHTML = renderMarkdown(text || "");
    if (opts.streaming) bubble.classList.add("cursor");
    wrap.append(meta, bubble);
    let debugEl = null;
    if (role === "assistant") {
      debugEl = document.createElement("details");
      debugEl.className = "debug";
      debugEl.hidden = true;
      wrap.append(debugEl);
      if (opts.context) renderDebug(debugEl, opts.context);
    }
    chat.append(wrap);
    scrollToBottom(true);
    return { wrap, bubble, debugEl };
  }

  /** Fill a debug panel with the memory/context that was used for a reply. */
  function renderDebug(el, ctx) {
    if (!el || !ctx) return;
    const k = ctx.knowledge || [];
    const c = ctx.conversations || [];
    const integrations = ctx.integrations || {};
    const notes = ctx.notes || [];
    const total = k.length + c.length + Object.keys(integrations).length + (ctx.tools || []).length;
    let html = "";
    if (ctx.handled_by_skill) html += `<h4>Handled by skill</h4><div class="item">${escapeHtml(ctx.handled_by_skill)}</div>`;
    html += `<h4>Facts (${k.length})</h4>` +
      (k.length ? k.map((m) => `<div class="item">${escapeHtml(m.content)} <span class="dist">${m.distance ?? ""}</span></div>`).join("")
                : `<div class="item">none</div>`);
    html += `<h4>Past conversations (${c.length})</h4>` +
      (c.length ? c.map((m) => {
        const md = m.metadata || {};
        const when = (md.timestamp || "").replace("T", " ").slice(0, 16);
        return `<div class="item">[${escapeHtml(when)} ${escapeHtml(md.speaker || "")}] ${escapeHtml(m.content)} <span class="dist">${m.distance ?? ""}</span></div>`;
      }).join("") : `<div class="item">none</div>`);
    const integrationKeys = Object.keys(integrations);
    if (integrationKeys.length) {
      html += `<h4>Live context</h4>` + integrationKeys.map((n) => `<div class="item">[${escapeHtml(n)}] ${escapeHtml(String(integrations[n]))}</div>`).join("");
    }
    const status = ctx.status || {};
    if (Object.keys(status).length) {
      html += `<h4>Status hooks</h4>` + Object.keys(status).map((n) => `<div class="item">[${escapeHtml(n)}] ${escapeHtml(String(status[n])).replace(/\n/g, "<br>")}</div>`).join("");
    }
    const toolsUsed = ctx.tools || [];
    if (toolsUsed.length) {
      html += `<h4>Tools used (${toolsUsed.length})</h4>` + toolsUsed.map((t) =>
        `<div class="item">${t.ok ? "✔" : "✖"} ${escapeHtml(t.name)}(${escapeHtml(JSON.stringify(t.arguments || {}))}) <span class="dist">${escapeHtml(t.preview || "")}</span></div>`).join("");
    }
    if (notes.length) html += `<h4>Notes</h4>` + notes.map((n) => `<div class="item">${escapeHtml(n)}</div>`).join("");
    if (ctx.short_term_count !== undefined) {
      html += `<h4>Window</h4><div class="item">${ctx.short_term_count} recent messages · ${ctx.message_count} total prompt messages</div>`;
    }
    el.innerHTML = `<summary>Memory context · ${total} item${total === 1 ? "" : "s"}</summary><div class="debug-body">${html}</div>`;
    el.hidden = false;
  }

  /* ------------------------------------------------------------ status */
  function setStatus(status, source) {
    document.body.dataset.status = status || "idle";
    const label = STATUS_LABELS[status] || status;
    $("statusText").textContent = source && status !== "idle" ? `${label} · ${source}` : label;
  }

  function setPill(id, state, title) {
    const el = $(id);
    el.classList.remove("on", "off", "warn");
    if (state) el.classList.add(state);
    if (title) el.title = title;
  }

  function applySystemStatus(s) {
    if (s.name) { assistantName = s.name; $("name").textContent = s.name; document.title = s.name; }
    if (s.user_name) userName = s.user_name;
    setPill("pillBrain", s.brain && s.brain.connected ? "on" : "off", s.brain ? `Model: ${s.brain.model}` : "");
    if (s.voice) applyVoiceStatus(s.voice);
    if (s.discord) {
      const d = s.discord;
      setPill("pillDiscord", d.connected ? "on" : d.error ? "off" : "warn", d.error || d.user || "connecting");
    }
    if (s.memory) {
      const m = s.memory;
      setPill("pillMemory", m.long_term_available ? "on" : "off",
        `${m.conversations || 0} messages · ${m.knowledge || 0} facts · ${m.short_term || 0}/${m.short_term_max || 0} in window`);
    }
    if (s.status) setStatus(s.status, s.status_source);
  }

  function applyVoiceStatus(v) {
    const title = v.ready ? `Mode: ${v.mode}${v.wake_word ? ` · say "${v.wake_word}"` : ""}` : (v.error || "loading models…");
    setPill("pillVoice", v.ready ? "on" : v.error ? "off" : "warn", title);
    pttBtn.disabled = !v.ready;
    stopBtn.disabled = !v.ready;
  }

  /* --------------------------------------------------------- websocket */
  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws`);

    ws.onopen = () => {
      reconnectDelay = 1000;
      setPill("pillLink", "on", "Connected to JARVIS server");
    };

    ws.onclose = () => {
      setPill("pillLink", "off", "Disconnected — retrying");
      $("statusText").textContent = "Offline · reconnecting";
      document.body.dataset.status = "idle";
      setTimeout(connect, reconnectDelay);
      reconnectDelay = Math.min(reconnectDelay * 2, 15000);
    };

    ws.onerror = () => { /* onclose handles reconnection */ };

    ws.onmessage = (event) => {
      let msg;
      try { msg = JSON.parse(event.data); } catch { return; }
      handleEvent(msg);
    };
  }

  function send(payload) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(payload));
      return true;
    }
    return false;
  }

  function handleEvent(msg) {
    switch (msg.type) {
      case "hello":
        applySystemStatus(msg);
        chat.querySelectorAll(".msg").forEach((n) => n.remove());
        (msg.history || []).forEach((h) => addMessage(h.role, h.content, { timestamp: h.timestamp, source: h.source }));
        break;
      case "history":
        chat.querySelectorAll(".msg").forEach((n) => n.remove());
        break;
      case "status":
        setStatus(msg.status, msg.source);
        break;
      case "voice_status":
        applyVoiceStatus(msg);
        break;
      case "context": {
        const p = pending.get(msg.id);
        if (p) renderDebug(p.debugEl, msg.context);
        break;
      }
      case "token": {
        const p = pending.get(msg.id);
        if (!p) break;
        p.text += msg.text;
        p.bubble.innerHTML = renderMarkdown(p.text);
        scrollToBottom();
        break;
      }
      case "done": {
        const p = pending.get(msg.id);
        if (!p) break;
        p.bubble.classList.remove("cursor");
        p.bubble.innerHTML = renderMarkdown(msg.text || p.text);
        if (msg.context) renderDebug(p.debugEl, msg.context);
        pending.delete(msg.id);
        scrollToBottom();
        refreshStatus();
        break;
      }
      case "error": {
        const p = pending.get(msg.id);
        if (p) {
          p.bubble.classList.remove("cursor");
          p.bubble.innerHTML = renderMarkdown(msg.message || "Error");
          pending.delete(msg.id);
        }
        break;
      }
      case "tool_call": {
        const account = msg.arguments && msg.arguments.account ? ` · ${msg.arguments.account}` : "";
        $("statusText").textContent = `Running ${msg.name}${account}`;
        break;
      }
      case "tool_result":
        break;
      case "voice_transcript":
        // Shown when the full exchange arrives; just reflect it in the status line.
        $("statusText").textContent = `Heard: “${msg.text}”`;
        break;
      case "external_exchange":
        addMessage("user", msg.user, { source: msg.source });
        addMessage("assistant", msg.assistant, { source: msg.source, context: msg.context });
        refreshStatus();
        break;
      default:
        break;
    }
  }

  /** Re-read subsystem status (memory counts etc.) after each reply. */
  async function refreshStatus() {
    try {
      const res = await fetch("/api/status");
      if (res.ok) applySystemStatus(await res.json());
    } catch { /* offline */ }
  }

  /* ----------------------------------------------------------- actions */
  function sendMessage() {
    const text = input.value.trim();
    if (!text) return;
    const id = `m${Date.now()}${Math.random().toString(16).slice(2, 6)}`;
    if (!send({ type: "message", text, id })) {
      addMessage("assistant", "I'm not connected to the server right now, sir. Reconnecting…");
      return;
    }
    addMessage("user", text);
    const { bubble, debugEl } = addMessage("assistant", "", { streaming: true });
    pending.set(id, { bubble, debugEl, text: "" });
    input.value = "";
    autoResize();
  }

  function autoResize() {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 180) + "px";
  }

  function pttStart() {
    if (pttActive || pttBtn.disabled) return;
    pttActive = true;
    pttBtn.classList.add("active");
    send({ type: "ptt_start" });
  }

  function pttStop() {
    if (!pttActive) return;
    pttActive = false;
    pttBtn.classList.remove("active");
    send({ type: "ptt_stop" });
  }

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage();
    }
  });
  input.addEventListener("input", autoResize);
  sendBtn.addEventListener("click", sendMessage);
  stopBtn.addEventListener("click", () => send({ type: "stop_speaking" }));
  $("clearBtn").addEventListener("click", () => {
    if (confirm("Start a fresh conversation thread? Long-term memory is kept.")) send({ type: "clear_short_term" });
  });

  pttBtn.addEventListener("pointerdown", (e) => { e.preventDefault(); pttBtn.setPointerCapture(e.pointerId); pttStart(); });
  pttBtn.addEventListener("pointerup", pttStop);
  pttBtn.addEventListener("pointercancel", pttStop);
  document.addEventListener("keydown", (e) => {
    if (e.code === "Space" && e.ctrlKey && !e.repeat) { e.preventDefault(); pttStart(); }
  });
  document.addEventListener("keyup", (e) => {
    if (e.code === "Space" || e.key === "Control") pttStop();
  });
  window.addEventListener("blur", pttStop);

  setPill("pillLink", "warn", "Connecting");
  connect();
  input.focus();
})();
