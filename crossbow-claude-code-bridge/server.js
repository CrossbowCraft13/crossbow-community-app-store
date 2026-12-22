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
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { query } from "@anthropic-ai/claude-agent-sdk";

const PORT = Number(process.env.PORT || 8080);
// Persistent data dir (e.g. umbrel's APP_DATA_DIR volume). Falls back to ./data.
const DATA_DIR = process.env.DATA_DIR || (fs.existsSync("/data") ? "/data" : path.join(process.cwd(), "data"));
const AUTH_FILE = path.join(DATA_DIR, "auth.json");
const DEFAULT_CWD = process.env.WORKSPACE_ROOT || (fs.existsSync("/workspace") ? "/workspace" : process.cwd());
const DEFAULT_PERMISSION_MODE = process.env.PERMISSION_MODE || "acceptEdits";
// Optional API key for callers. Set via the setup page (stored in auth.json)
// or the API_KEY env var. If neither is set, the API is open (local/LAN use).
const API_KEY = process.env.API_KEY || "";

const app = express();
app.use(express.json({ limit: "10mb" }));

// ---------------------------------------------------------------------------
// Credentials (used when no ~/.claude login is mounted, e.g. on umbrel)
// ---------------------------------------------------------------------------

// Claude Code's own public OAuth client. This is the same PKCE flow that
// `claude setup-token` drives — we just drive it from the setup page.
const OAUTH = {
  clientId: "9d1c250a-e61b-44d9-88ed-5944d1962f5e",
  authorizeUrl: "https://claude.ai/oauth/authorize",
  tokenUrl: "https://console.anthropic.com/v1/oauth/token",
  redirectUri: "https://console.anthropic.com/oauth/code/callback",
  scope: "user:profile user:inference user:sessions:claude_code",
};

let pendingOAuth = null; // { state, verifier, expiresAt }
let refreshTimer = null;

const b64url = (buf) => buf.toString("base64url");

/** Build the Claude login URL (PKCE S256). */
function beginOAuth() {
  const verifier = b64url(crypto.randomBytes(32));
  const state = b64url(crypto.randomBytes(16));
  const challenge = b64url(crypto.createHash("sha256").update(verifier).digest());
  pendingOAuth = { state, verifier, expiresAt: Date.now() + 10 * 60 * 1000 };
  const params = new URLSearchParams({
    client_id: OAUTH.clientId,
    redirect_uri: OAUTH.redirectUri,
    response_type: "code",
    scope: OAUTH.scope,
    code_challenge: challenge,
    code_challenge_method: "S256",
    state,
  });
  return `${OAUTH.authorizeUrl}?${params}`;
}

/** Exchange an authorization code for tokens and store them. */
async function completeOAuth(code) {
  if (!pendingOAuth || Date.now() > pendingOAuth.expiresAt) {
    throw new Error("login expired — click the button again");
  }
  // The console callback page shows the code as "<code>#<state>"; accept both forms.
  const [cleanCode, pastedState] = String(code).trim().split("#");
  // Anthropic's token endpoint requires JSON (not form-encoded) and a state field.
  const res = await fetch(OAUTH.tokenUrl, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      grant_type: "authorization_code",
      code: cleanCode,
      state: pastedState || pendingOAuth.state,
      client_id: OAUTH.clientId,
      redirect_uri: OAUTH.redirectUri,
      code_verifier: pendingOAuth.verifier,
    }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || !data.access_token) {
    const detail = data.error_description || (typeof data.error === "string" ? data.error : JSON.stringify(data.error)) || `token exchange failed (HTTP ${res.status})`;
    throw new Error(detail);
  }
  pendingOAuth = null;
  const auth = {
    mode: "oauth",
    token: data.access_token,
    refreshToken: data.refresh_token || null,
    expiresAt: data.expires_in ? Date.now() + data.expires_in * 1000 : null,
  };
  saveAuth(auth);
  applyAuth();
  scheduleTokenRefresh(auth);
  return auth;
}

/** Keep the access token fresh using the refresh token. */
async function refreshAccessToken(auth) {
  if (!auth.refreshToken) return;
  const res = await fetch(OAUTH.tokenUrl, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      grant_type: "refresh_token",
      refresh_token: auth.refreshToken,
      client_id: OAUTH.clientId,
    }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || !data.access_token) {
    console.error("auth: token refresh failed:", data.error_description || data.error || res.status);
    return;
  }
  const updated = {
    ...auth,
    token: data.access_token,
    refreshToken: data.refresh_token || auth.refreshToken,
    expiresAt: data.expires_in ? Date.now() + data.expires_in * 1000 : null,
  };
  saveAuth(updated);
  applyAuth();
  console.log("auth: OAuth token refreshed");
  scheduleTokenRefresh(updated);
}

function scheduleTokenRefresh(auth) {
  if (refreshTimer) clearTimeout(refreshTimer);
  if (!auth?.refreshToken || !auth?.expiresAt) return;
  const delayMs = Math.max(auth.expiresAt - Date.now() - 10 * 60 * 1000, 60 * 1000);
  refreshTimer = setTimeout(() => {
    refreshAccessToken(readAuth()).catch((err) => console.error("auth: refresh error:", err.message));
  }, delayMs);
  // Don't hold the process open just for the timer.
  refreshTimer.unref?.();
}

function saveAuth(auth) {
  fs.mkdirSync(DATA_DIR, { recursive: true });
  fs.writeFileSync(AUTH_FILE, JSON.stringify(auth, null, 2), { mode: 0o600 });
}

function readAuth() {
  try {
    return JSON.parse(fs.readFileSync(AUTH_FILE, "utf8"));
  } catch {
    return null;
  }
}

/** Apply stored credentials to the process env so the SDK picks them up. */
function applyAuth() {
  const auth = readAuth();
  if (!auth) return;
  if (auth.mode === "oauth" && auth.token) {
    process.env.CLAUDE_CODE_OAUTH_TOKEN = auth.token;
    delete process.env.ANTHROPIC_API_KEY;
    console.log("auth: using stored Claude OAuth token");
  } else if (auth.mode === "api-key" && auth.token) {
    process.env.ANTHROPIC_API_KEY = auth.token;
    delete process.env.CLAUDE_CODE_OAUTH_TOKEN;
    console.log("auth: using stored Anthropic API key");
  }
}

function authStatus() {
  if (fs.existsSync(process.env.HOME + "/.claude") || fs.existsSync("/root/.claude")) {
    return { configured: true, source: "mounted ~/.claude login" };
  }
  if (process.env.CLAUDE_CODE_OAUTH_TOKEN) return { configured: true, source: "CLAUDE_CODE_OAUTH_TOKEN env" };
  if (process.env.ANTHROPIC_API_KEY) return { configured: true, source: "ANTHROPIC_API_KEY env" };
  const auth = readAuth();
  if (auth?.token) {
    const source = auth.mode === "oauth" ? "saved Claude OAuth login" : "saved Anthropic API key";
    return { configured: true, source: auth.expiresAt ? `${source} (auto-renews)` : source };
  }
  return { configured: false, source: null };
}

app.use(express.urlencoded({ extended: false }));

/** Minimal setup/status page (handy where there is no shell access, e.g. umbrel). */
app.get("/", (_req, res) => {
  const status = authStatus();
  const apiKeySet = callerApiKey();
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
<p>One click — sign in with your Claude account and this bridge is connected.</p>
<button style="max-width:280px" onclick="login(event)">Log in with Claude</button>
<p id="codeStep" style="display:none">
After signing in, Claude shows you a code (or a URL containing one). Paste it here:<br>
<input id="code" placeholder="paste the full code (including anything after #)" style="max-width:420px">
<button onclick="finish(event)">Finish</button>
</p>
<p id="msg"></p>
<details><summary>Or connect manually</summary>
<form onsubmit="save(event)">
<select id="mode" onchange="ph()"><option value="oauth">Claude Code OAuth token</option><option value="api-key">Anthropic API key</option></select>
<input id="token" type="password" placeholder="sk-ant-... / Claude OAuth token" required>
<button>Save &amp; connect</button>
</form>
</details>
</section>
<section>
<strong>API access</strong>
<p>Apps that call this bridge ${apiKeySet ? `must send this key as <code>x-api-key</code>:</p><p><code id="curKey" style="user-select:all">${apiKeySet}</code></p>
<details><summary>Change or remove the key</summary>` : `currently need no key. Recommended: set one so only your apps can use your account.</p>`}
<form onsubmit="setKey(event)">
<input id="newKey" type="text" placeholder="choose an API key for your apps">
<button>Save key</button>
</form>
<p style="font-size:13px;color:#666">Leave empty and save to disable the key requirement.</p>
${apiKeySet ? "</details>" : ""}
</section>
<details><summary>API usage</summary>
<p><code>POST /query</code> with <code>{"prompt":"..."}</code> — returns <code>{ result, sessionId, usage, totalCostUsd }</code>.<br>
<code>POST /query/stream</code> — same, streamed as Server-Sent Events.<br>
<code>GET /health</code> — liveness.</p>
${API_KEY ? `<p>Requests must send header <code>x-api-key</code> (set via the API_KEY env var).</p>` : `<p>Callers must send header <code>x-api-key: &lt;your key&gt;</code> if you set one above.</p>`}
</details>
<script>
function jsonHeaders(){return {'Content-Type':'application/json'}}
async function login(e){e.preventDefault();msg.textContent='Opening Claude...';const r=await fetch('/oauth/start',{method:'POST'});const j=await r.json();if(j.error){msg.textContent='Error: '+j.error;return}window.open(j.authorizeUrl,'_blank','noopener');msg.innerHTML='If the Claude login did not open, <a href="'+j.authorizeUrl+'" target="_blank" rel="noopener">click here to sign in</a>.';document.getElementById('codeStep').style.display='block'}
async function finish(e){e.preventDefault();msg.textContent='Connecting...';const r=await fetch('/oauth/finish',{method:'POST',headers:jsonHeaders(),body:JSON.stringify({code:document.getElementById('code').value})});const j=await r.json();msg.textContent=j.error?('Error: '+j.error):'Connected! This bridge can now answer queries.';if(!j.error)msg.innerHTML='<span class="badge ok">connected</span> — you can close this page and start calling the API.'}
async function save(e){e.preventDefault();msg.textContent='Saving...';const r=await fetch('/setup',{method:'POST',headers:jsonHeaders(),body:JSON.stringify({mode:document.getElementById('mode').value,token:document.getElementById('token').value})});const j=await r.json();msg.textContent=j.error?('Error: '+j.error):'Saved. Bridge is connected.';if(!j.error)location.reload()}
async function setKey(e){e.preventDefault();msg.textContent='Saving key...';const r=await fetch('/apikey',{method:'POST',headers:jsonHeaders(),body:JSON.stringify({key:document.getElementById('newKey').value})});const j=await r.json();msg.textContent=j.error?('Error: '+j.error):'API key updated.';if(!j.error)location.reload()}
function ph(){const m=document.getElementById('mode');document.getElementById('token').placeholder=m.value==='oauth'?'Claude OAuth token':'sk-ant-...'}
</script></body></html>`);
});

/** Set or clear the API key that callers must present. */
app.post("/apikey", async (req, res) => {
  try {
    const { key } = req.body || {};
    if (key != null && typeof key !== "string") throw new Error("invalid key");
    const auth = readAuth() || { mode: null, token: null };
    auth.apiKey = key && key.trim() ? key.trim() : null;
    saveAuth(auth);
    res.json({ ok: true, keyRequired: Boolean(callerApiKey()) });
  } catch (err) {
    sendError(res, err);
  }
});

/** Save credentials from the setup page (manual fallback). */
app.post("/setup", async (req, res) => {
  try {
    const { mode, token } = req.body || {};
    if (!token || typeof token !== "string") throw new Error("missing token");
    if (!['oauth', 'api-key'].includes(mode)) throw new Error('mode must be "oauth" or "api-key"');
    saveAuth({ mode, token, refreshToken: null, expiresAt: null });
    applyAuth();
    const status = authStatus();
    res.json({ ok: true, configured: status.configured, source: status.source });
  } catch (err) {
    sendError(res, err);
  }
});

/** Begin the OAuth login: returns the Claude sign-in URL. */
app.post("/oauth/start", checkAuth, (_req, res) => {
  res.json({ authorizeUrl: beginOAuth() });
});

/** Complete the OAuth login with the code from Claude's console page. */
app.post("/oauth/finish", checkAuth, async (req, res) => {
  try {
    const { code } = req.body || {};
    if (!code || typeof code !== "string") throw new Error("missing code — paste the code Claude showed you");
    const auth = await completeOAuth(code);
    res.json({ ok: true, configured: true, source: "saved Claude OAuth login (auto-renews)" });
  } catch (err) {
    sendError(res, err);
  }
});

applyAuth();
scheduleTokenRefresh(readAuth());

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/** The API key callers must present (env override, else the one set in the UI). */
function callerApiKey() {
  if (API_KEY) return API_KEY;
  const auth = readAuth();
  return auth?.apiKey || "";
}

/** Simple API-key guard (no-op unless a key has been set). */
function checkAuth(req, res, next) {
  const expected = callerApiKey();
  if (!expected) return next();
  const provided =
    req.header("x-api-key") ||
    (req.header("authorization") || "").replace(/^Bearer\s+/i, "");
  if (provided === expected) return next();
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
