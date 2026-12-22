/**
 * claude-code-bridge
 *
 * A small HTTP server that wraps the Claude Code Agent SDK and exposes it
 * as a local endpoint other apps can call.
 *
 * Endpoints:
 *   GET  /health         -> liveness check
 *   POST /query          -> run a prompt, wait for the final result (JSON)
 *   POST /query/stream   -> same, but streams SDK messages as SSE events
 *
 * Auth with your Claude Code account happens automatically when you mount
 * ~/.claude into the container (docker-compose does this), or via the
 * CLAUDE_CODE_OAUTH_TOKEN / ANTHROPIC_API_KEY environment variables.
 */

import express from "express";
import fs from "node:fs";
import path from "node:path";
import { query } from "@anthropic-ai/claude-agent-sdk";

const PORT = Number(process.env.PORT || 8080);
// Persistent data dir (e.g. umbrel's APP_DATA_DIR volume). Falls back to ./data.
const DATA_DIR = process.env.DATA_DIR || (fs.existsSync("/data") ? "/data" : path.join(process.cwd(), "data"));
const AUTH_FILE = path.join(DATA_DIR, "auth.json");
const DEFAULT_CWD = process.env.WORKSPACE_ROOT || (fs.existsSync("/workspace") ? "/workspace" : process.cwd());
const DEFAULT_PERMISSION_MODE = process.env.PERMISSION_MODE || "acceptEdits";
// Optional shared secret: if set (or if umbrel provides APP_PASSWORD), callers
// must send it as `x-api-key` header or `Authorization: Bearer <key>`.
const API_KEY = process.env.API_KEY || process.env.APP_PASSWORD || "";

const app = express();
app.use(express.json({ limit: "10mb" }));

// ---------------------------------------------------------------------------
// Credentials (used when no ~/.claude login is mounted, e.g. on umbrel)
// ---------------------------------------------------------------------------

/** Apply stored credentials to the process env so the SDK picks them up. */
function applyAuth() {
  try {
    if (!fs.existsSync(AUTH_FILE)) return;
    const auth = JSON.parse(fs.readFileSync(AUTH_FILE, "utf8"));
    if (auth.mode === "oauth" && auth.token) {
      process.env.CLAUDE_CODE_OAUTH_TOKEN = auth.token;
      delete process.env.ANTHROPIC_API_KEY;
      console.log("auth: using stored Claude OAuth token");
    } else if (auth.mode === "api-key" && auth.token) {
      process.env.ANTHROPIC_API_KEY = auth.token;
      delete process.env.CLAUDE_CODE_OAUTH_TOKEN;
      console.log("auth: using stored Anthropic API key");
    }
  } catch (err) {
    console.error("auth: failed to load credentials:", err.message);
  }
}

function authStatus() {
  if (fs.existsSync(process.env.HOME + "/.claude") || fs.existsSync("/root/.claude")) {
    return { configured: true, source: "mounted ~/.claude login" };
  }
  if (process.env.CLAUDE_CODE_OAUTH_TOKEN) return { configured: true, source: "CLAUDE_CODE_OAUTH_TOKEN env" };
  if (process.env.ANTHROPIC_API_KEY) return { configured: true, source: "ANTHROPIC_API_KEY env" };
  try {
    const auth = JSON.parse(fs.readFileSync(AUTH_FILE, "utf8"));
    if (auth.token) return { configured: true, source: auth.mode === "oauth" ? "saved Claude OAuth token" : "saved Anthropic API key" };
  } catch {}
  return { configured: false, source: null };
}

app.use(express.urlencoded({ extended: false }));

/** Minimal setup/status page (handy where there is no shell access, e.g. umbrel). */
app.get("/", (_req, res) => {
  const status = authStatus();
  res.type("html").send(`<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Claude Code Bridge</title>
<style>body{font-family:system-ui,sans-serif;max-width:640px;margin:40px auto;padding:0 16px;color:#222}
card,input,button{box-sizing:border-box;width:100%}code{background:#f4f4f4;padding:2px 5px;border-radius:4px}
input,button,select{padding:10px;margin:6px 0;border-radius:8px;border:1px solid #ccc}button{background:#d97757;color:#fff;border:0;cursor:pointer}
.badge{padding:3px 10px;border-radius:99px;font-size:13px}.ok{background:#dcfce7;color:#166534}.no{background:#fee2e2;color:#991b1b}
section{border:1px solid #e5e5e5;border-radius:12px;padding:16px 20px;margin:16px 0}h1{font-size:22px}details{margin:8px 0}</style></head><body>
<h1>Claude Code Bridge</h1>
<p>Status: <span class="badge ${status.configured ? "ok" : "no"}">${status.configured ? "connected — " + status.source : "not connected"}</span></p>
<section>
<strong>Connect your Claude account</strong>
<p>Paste a Claude Code OAuth token (from <code>claude setup-token</code>) or an Anthropic API key. Stored at <code>${AUTH_FILE}</code> inside the app's data volume.</p>
<form onsubmit="save(event)">
<select id="mode" onchange="ph()"><option value="oauth">Claude Code OAuth token</option><option value="api-key">Anthropic API key</option></select>
<input id="token" type="password" placeholder="sk-ant-... / Claude OAuth token" required>
${API_KEY ? `<input id="key" type="password" placeholder="App password (required)" required>` : ""}
<button>Save &amp; connect</button>
</form>
<p id="msg"></p>
</section>
<details><summary>API usage</summary>
<p><code>POST /query</code> with <code>{"prompt":"..."}</code> — returns <code>{ result, sessionId, usage, totalCostUsd }</code>.<br>
<code>POST /query/stream</code> — same, streamed as Server-Sent Events.<br>
<code>GET /health</code> — liveness.</p>
${API_KEY ? `<p>Requests must send header <code>x-api-key: &lt;app password&gt;</code></p>` : ""}
</details>
<script>
async function save(e){e.preventDefault();const r=await fetch('/setup',{method:'POST',headers:{'Content-Type':'application/json'${API_KEY ? ",'x-api-key':document.getElementById('key').value" : ""}},body:JSON.stringify({mode:mode.value,token:token.value})});const j=await r.json();document.getElementById('msg').textContent=j.error?('Error: '+j.error):'Saved. Bridge is connected.'}
function ph(){token.placeholder=mode.value==='oauth'?'Claude OAuth token':'sk-ant-...'}
</script></body></html>`);
});

/** Save credentials from the setup page. */
app.post("/setup", async (req, res) => {
  try {
    const { mode, token } = req.body || {};
    if (!token || typeof token !== "string") throw new Error("missing token");
    if (!['oauth', 'api-key'].includes(mode)) throw new Error('mode must be "oauth" or "api-key"');
    fs.mkdirSync(DATA_DIR, { recursive: true });
    fs.writeFileSync(AUTH_FILE, JSON.stringify({ mode, token }, null, 2), { mode: 0o600 });
    applyAuth();
    const status = authStatus();
    res.json({ ok: true, configured: status.configured, source: status.source });
  } catch (err) {
    sendError(res, err);
  }
});

applyAuth();

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/** Simple API-key guard (no-op unless API_KEY env var is set). */
function checkAuth(req, res, next) {
  if (!API_KEY) return next();
  const provided =
    req.header("x-api-key") ||
    (req.header("authorization") || "").replace(/^Bearer\s+/i, "");
  if (provided === API_KEY) return next();
  return res.status(401).json({ error: "unauthorized: missing or invalid API key" });
}

/** Restrict cwd to the workspace root so requests can't roam the container. */
function resolveCwd(requested) {
  let root = path.resolve(DEFAULT_CWD);
  // Standalone (non-Docker) runs may not have the container's /workspace;
  // fall back to the directory the server was started in.
  if (!fs.existsSync(root)) root = process.cwd();
  if (!requested) return root;
  const resolved = path.resolve(root, requested);
  if (resolved !== root && !resolved.startsWith(root + path.sep)) {
    throw new Error(`cwd must stay inside the workspace root (${root})`);
  }
  return resolved;
}

/** Map the JSON request body onto ClaudeAgentOptions. */
function buildOptions(body) {
  const opts = {
    cwd: resolveCwd(body.cwd),
    permissionMode: body.permissionMode || DEFAULT_PERMISSION_MODE,
    maxTurns: body.maxTurns,
    model: body.model,
    allowedTools: body.allowedTools,
    disallowedTools: body.disallowedTools,
    // Reuse a previous conversation when a session id is supplied.
    resume: body.sessionId,
    // `continue: true` picks up the most recent session in the cwd instead.
    continue: body.continue === true,
    includePartialMessages: body.stream === true,
  };

  if (body.systemPrompt) {
    opts.systemPrompt =
      typeof body.systemPrompt === "string"
        ? { type: "preset", preset: "claude_code", append: body.systemPrompt }
        : body.systemPrompt; // e.g. { type: "text", text: "..." }
  } else {
    opts.systemPrompt = { type: "preset", preset: "claude_code" };
  }

  if (opts.permissionMode === "bypassPermissions") {
    opts.dangerouslyAllowBypassPermissions = true;
  }

  // Drop undefined keys so SDK defaults apply.
  for (const k of Object.keys(opts)) if (opts[k] === undefined) delete opts[k];
  return opts;
}

/** Pull the fields callers care about out of a result message. */
function summarizeResult(resultMsg) {
  return {
    ok: resultMsg.subtype === "success",
    subtype: resultMsg.subtype,
    sessionId: resultMsg.session_id,
    result: resultMsg.result ?? null,
    usage: resultMsg.usage,
    totalCostUsd: resultMsg.total_cost_usd,
    durationMs: resultMsg.duration_ms,
    numTurns: resultMsg.num_turns,
    isError: resultMsg.is_error,
  };
}

/** Run query() and invoke onMessage for every SDK message; resolves to the result summary. */
async function runQuery(prompt, options, onMessage) {
  let summary = null;
  for await (const message of query({ prompt, options })) {
    if (message.type === "system" && message.subtype === "init") {
      onMessage?.(message);
      continue;
    }
    if (message.type === "result") {
      onMessage?.(message);
      summary = summarizeResult(message);
      continue;
    }
    onMessage?.(message);
  }
  if (!summary) {
    throw new Error("the agent finished without producing a result message");
  }
  return summary;
}

/** Validate that the body has a usable prompt. */
function getPrompt(body) {
  const prompt = body?.prompt;
  if (typeof prompt !== "string" || prompt.trim() === "") {
    throw new Error('request body must include a non-empty "prompt" string');
  }
  return prompt;
}

/** Convert an error into a JSON response. */
function sendError(res, err, status = 400) {
  res.status(status).json({ error: err.message ?? String(err) });
}

// ---------------------------------------------------------------------------
// Routes
// ---------------------------------------------------------------------------

app.get("/health", (_req, res) => {
  res.json({ ok: true, service: "claude-code-bridge", defaultCwd: DEFAULT_CWD });
});

// POST /query — run a prompt and return the final result as JSON.
app.post("/query", checkAuth, async (req, res) => {
  try {
    const prompt = getPrompt(req.body);
    const options = buildOptions(req.body);
    const summary = await runQuery(prompt, options);
    res.json(summary);
  } catch (err) {
    sendError(res, err);
  }
});

// POST /query/stream — stream every SDK message as Server-Sent Events.
// Events: `message` (raw SDK message), `result` (final summary), `error`.
app.post("/query/stream", checkAuth, async (req, res) => {
  try {
    const prompt = getPrompt(req.body);
    const options = buildOptions({ ...req.body, stream: true });

    res.writeHead(200, {
      "Content-Type": "text/event-stream",
      "Cache-Control": "no-cache, no-transform",
      Connection: "keep-alive",
      "X-Accel-Buffering": "no",
    });
    const send = (event, data) =>
      res.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`);

    try {
      const summary = await runQuery(prompt, options, (m) => send("message", m));
      send("result", summary);
    } catch (err) {
      send("error", { error: err.message ?? String(err) });
    }
    res.end();
  } catch (err) {
    sendError(res, err);
  }
});

app.listen(PORT, "0.0.0.0", () => {
  console.log(`claude-code-bridge listening on http://0.0.0.0:${PORT}`);
  console.log(`  workspace root: ${DEFAULT_CWD}`);
  console.log(`  permission mode: ${DEFAULT_PERMISSION_MODE}`);
  console.log(`  api key required: ${API_KEY ? "yes" : "no"}`);
});
