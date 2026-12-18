"""Self-contained MCP App (SEP-1865) HTML for inline Maya viewport previews.

Pure standard library (one static HTML string). Rendered inside an isolated
iframe by MCP Apps-capable hosts (such as Antigravity) with zero external
assets and zero model-context token overhead. Non-App clients simply ignore
the tool ``_meta`` and ``ui://`` resource.
"""

from __future__ import annotations

from . import __version__

VIEWPORT_APP_URI = "ui://maya-agent/viewport"
VIEWPORT_APP_MIME = "text/html;profile=mcp-app"
VIEWPORT_APP_META = {
    "ui": {"prefersBorder": False},
    "com.google.antigravity/ui": {"scrollable": False},
}

VIEWPORT_APP_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Maya Viewport</title>
<style>
  :root {
    color-scheme: light dark;
    --bg: var(--color-background-primary, transparent);
    --surface: var(--color-background-secondary, rgba(245, 245, 247, 0.86));
    --fg: var(--color-text-primary, #18181b);
    --fg-muted: var(--color-text-secondary, #71717a);
    --border: var(--color-border-primary, rgba(0, 0, 0, 0.14));
    --danger: var(--color-text-danger, #dc2626);
    --font: var(--font-sans, ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif);
  }
  :root[data-theme="dark"] {
    --surface: var(--color-background-secondary, rgba(28, 28, 32, 0.82));
    --fg: var(--color-text-primary, #f4f4f5);
    --fg-muted: var(--color-text-secondary, #a1a1aa);
    --border: var(--color-border-primary, rgba(255, 255, 255, 0.16));
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    background: transparent;
    color: var(--fg);
    font: 12px/1.4 var(--font);
  }
  main {
    display: flex;
    flex-direction: column;
    align-items: center;
    padding: 2px 0;
  }
  #stage {
    position: relative;
    display: inline-block;
    max-width: 100%;
    line-height: 0;
  }
  #shot {
    display: block;
    max-width: 100%;
    max-height: 340px;
    width: auto;
    height: auto;
    border-radius: 8px;
    cursor: zoom-in;
    user-select: none;
    -webkit-user-drag: none;
  }
  #stage[data-zoom="1"] #shot {
    max-height: none;
    cursor: zoom-out;
  }
  :root[data-display="fullscreen"] #shot {
    max-height: calc(100vh - 24px);
    cursor: zoom-out;
  }
  .overlay {
    position: absolute;
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 4px 8px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--fg);
    backdrop-filter: blur(6px);
    -webkit-backdrop-filter: blur(6px);
    font: 500 12px/1.2 var(--font);
    transition: opacity 0.16s ease;
  }
  #refresh {
    top: 8px;
    right: 8px;
    cursor: pointer;
    opacity: 0.72;
  }
  #stage:hover #refresh, #refresh:focus-visible, #refresh:disabled {
    opacity: 1;
  }
  #refresh:disabled {
    cursor: default;
  }
  #refresh svg {
    width: 13px;
    height: 13px;
    flex: none;
  }
  #refresh[data-busy="1"] svg {
    animation: spin 0.8s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  #zoom-tip {
    right: 8px;
    bottom: 8px;
    pointer-events: none;
    opacity: 0;
    font-weight: 400;
  }
  #stage:hover #zoom-tip {
    opacity: 0.88;
  }
  #empty {
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 8px 10px;
    color: var(--fg-muted);
  }
  #empty button {
    font: 500 12px/1.2 var(--font);
    color: var(--fg);
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 4px 9px;
    cursor: pointer;
  }
  #error {
    color: var(--danger);
    padding: 4px 8px;
    max-width: 100%;
    word-break: break-word;
  }
  [hidden] { display: none !important; }
</style>
</head>
<body>
<main>
  <div id="stage" hidden>
    <img id="shot" alt="Maya viewport" title="Click to inspect full size">
    <button id="refresh" class="overlay" type="button" title="Refresh Maya viewport">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="M21 12a9 9 0 1 1-2.64-6.36"/>
        <polyline points="21 3 21 9 15 9"/>
      </svg>
      <span id="refresh-label">Refresh</span>
    </button>
    <span id="zoom-tip" class="overlay">Zoom</span>
  </div>
  <div id="empty">
    <span id="empty-text">Waiting for Maya viewport…</span>
    <button id="empty-refresh" type="button" hidden>Refresh</button>
  </div>
  <div id="error" hidden></div>
</main>
<script>
(() => {
  const $ = (id) => document.getElementById(id);
  const state = {
    image: null,
    meta: null,
    args: {},
    busy: false,
    zoomed: false,
    displayMode: "inline",
  };
  let nextId = 0;
  const pending = new Map();

  const send = (msg) => window.parent.postMessage({ jsonrpc: "2.0", ...msg }, "*");
  const notify = (method, params = {}) => send({ method, params });
  const request = (method, params = {}, timeoutMs = 35000) =>
    new Promise((resolve, reject) => {
      const id = ++nextId;
      const timer = setTimeout(() => { pending.delete(id); reject(new Error(method + " timed out")); }, timeoutMs);
      pending.set(id, { resolve, reject, timer });
      send({ id, method, params });
    });

  function toFileUri(rawPath) {
    if (!rawPath || typeof rawPath !== "string") return null;
    const norm = rawPath.replace(/\\/g, "/");
    if (/^[a-zA-Z]:\//.test(norm)) return "file:///" + encodeURI(norm);
    if (norm.startsWith("/")) return "file://" + encodeURI(norm);
    return null;
  }

  function applyHost(ctx) {
    if (!ctx) return;
    if (ctx.theme) document.documentElement.dataset.theme = ctx.theme;
    for (const [k, v] of Object.entries(ctx.styles?.variables || {})) {
      if (v) document.documentElement.style.setProperty(k, v);
    }
    if (ctx.displayMode) {
      state.displayMode = ctx.displayMode;
      document.documentElement.dataset.display = ctx.displayMode;
    }
    render();
  }

  function showError(msg) {
    $("error").hidden = !msg;
    $("error").textContent = msg || "";
  }

  function applyResult(result) {
    if (!result) return;
    if (result.isError) {
      const text = result.content?.find((c) => c.type === "text")?.text || "Capture failed.";
      try {
        const parsed = JSON.parse(text);
        showError(parsed.error || text);
      } catch (_) {
        showError(text);
      }
      return;
    }
    showError(null);
    const textBlock = result.content?.find((c) => c.type === "text");
    if (textBlock?.text) {
      try {
        const parsed = JSON.parse(textBlock.text);
        if (parsed && typeof parsed === "object") state.meta = parsed;
      } catch (_) {}
    }
    const img = result.content?.find((c) => c.type === "image");
    if (img?.data) {
      state.image = img;
    } else if (state.meta?.path && !state.image) {
      $("empty-text").textContent = "Saved to " + state.meta.path.split(/[\\/]/).pop();
      $("empty-refresh").hidden = false;
    }
    render();
  }

  function reportSize() {
    notify("ui/notifications/size-changed", {
      width: Math.ceil(document.body.scrollWidth),
      height: Math.ceil(document.body.scrollHeight),
    });
  }

  function render() {
    const has = !!state.image;
    $("stage").hidden = !has;
    $("empty").hidden = has;
    if (has) {
      const src = "data:" + (state.image.mimeType || "image/jpeg") + ";base64," + state.image.data;
      if ($("shot").src !== src) $("shot").src = src;
      const isFull = state.displayMode === "fullscreen";
      $("stage").dataset.zoom = state.zoomed ? "1" : "0";
      $("zoom-tip").textContent = (state.zoomed || isFull) ? "Shrink" : "Zoom";
      $("shot").title = (state.zoomed || isFull) ? "Click to shrink" : "Click to inspect full size";
    }
    $("refresh").disabled = state.busy;
    $("refresh").dataset.busy = state.busy ? "1" : "0";
    $("refresh-label").textContent = state.busy ? "…" : "Refresh";
    $("empty-refresh").disabled = state.busy;
    reportSize();
  }

  async function doRefresh(event) {
    if (event) event.stopPropagation();
    if (state.busy) return;
    state.busy = true;
    render();
    try {
      const args = Object.assign({}, state.args);
      delete args.output_path;
      args.return_image = true;
      if (!args.session_id && state.meta?.session_id) args.session_id = state.meta.session_id;
      const res = await request("tools/call", { name: "maya_capture_viewport", arguments: args });
      applyResult(res);
    } catch (e) {
      showError(e.message || "Refresh failed");
    } finally {
      state.busy = false;
      render();
    }
  }

  async function toggleInspect() {
    if (!state.image) return;
    if (state.displayMode === "fullscreen") {
      try {
        const r = await request("ui/request-display-mode", { mode: "inline" }, 3000);
        if (r?.mode) applyHost({ displayMode: r.mode });
      } catch (_) {}
      state.zoomed = false;
      render();
      return;
    }
    if (!state.zoomed) {
      const uri = toFileUri(state.meta?.path);
      if (uri) {
        try {
          const opened = await request("com.google.antigravity/toggle-aux-pane", { tabType: "fileView", uri }, 2500);
          if (opened && !opened.isError) return;
        } catch (_) {}
      }
      try {
        const r = await request("ui/request-display-mode", { mode: "fullscreen" }, 2500);
        if (r?.mode === "fullscreen") {
          applyHost({ displayMode: "fullscreen" });
          return;
        }
      } catch (_) {}
    }
    state.zoomed = !state.zoomed;
    render();
  }

  window.addEventListener("message", (event) => {
    const msg = event.data;
    if (event.source !== window.parent || !msg || msg.jsonrpc !== "2.0") return;
    if (msg.id != null && !msg.method) {
      const call = pending.get(msg.id);
      if (!call) return;
      pending.delete(msg.id);
      clearTimeout(call.timer);
      msg.error ? call.reject(new Error(msg.error.message || "RPC error")) : call.resolve(msg.result);
      return;
    }
    if (msg.method === "ui/notifications/tool-input") {
      const incoming = msg.params?.arguments;
      if (incoming && typeof incoming === "object") state.args = Object.assign({}, incoming);
    } else if (msg.method === "ui/notifications/tool-result") {
      applyResult(msg.params);
    } else if (msg.method === "ui/notifications/host-context-changed") {
      applyHost(msg.params);
    } else if (msg.method === "ui/resource-teardown" || msg.method === "ping") {
      if (msg.id != null) send({ id: msg.id, result: {} });
    } else if (msg.id != null) {
      send({ id: msg.id, error: { code: -32601, message: "Unsupported method: " + msg.method } });
    }
  });

  $("refresh").addEventListener("click", doRefresh);
  $("empty-refresh").addEventListener("click", doRefresh);
  $("shot").addEventListener("click", toggleInspect);
  $("shot").addEventListener("load", reportSize);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && (state.zoomed || state.displayMode === "fullscreen")) toggleInspect();
  });

  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver(reportSize).observe(document.body);
  }
  if (window.parent === window) return;

  request("ui/initialize", {
    protocolVersion: "2026-01-26",
    appInfo: { name: "maya-agent-viewport", version: "__MAYA_MCP_VERSION__" },
    appCapabilities: {},
  }).then((res) => {
    notify("ui/notifications/initialized");
    applyHost(res?.hostContext);
  }).catch((e) => showError(e.message || "Failed to initialize viewport view"));
})();
</script>
</body>
</html>
""".replace("__MAYA_MCP_VERSION__", __version__)
