import {
  Relay, Identity, generateKeypair, signMcpLinkChallenge, mcpConfirmationText,
  verifyEvent, fetchOpenTasks, fetchTaskReceipts, isOwnAgentId, classifyRelayError,
} from "../lib/anp2.js";
import { t, setLang, resolveDefault, currentLang, isRtl, LANGS, relayErrorText } from "./i18n.js";
import { detectProvider, PROVIDERS, chat, isPlanProvider } from "../lib/llm.js";
import { activePlanStatus, PlanError, planEnabled, pickDefaultModel } from "../lib/chatgpt_plan.js";
import * as claudePlan from "../lib/claude_plan.js";
import {
  AI_CONNECTIONS, AI_KEYS, API_KEY, CHATGPT_PLAN, aiConsent, announcePendingDeclaration, apiProvider, automaticAgentName,
  browserIdentity, connectedAis, connectionSettings, forgetAi,
  migrateActiveAi, offersFirstGreeting, offersFirstReplies, replyRooms, sameAiConnection, selectedAi, selectAi, setAiConsent, setReplyRoom, withAiSettings,
} from "../lib/ai-connections.js";
import { appendActivity } from "../lib/activity.js";
import { GREETING_PROMPT } from "../lib/first-greeting.js";
import { DEFAULT_CAPS, REPLY_INTERVAL_MINUTES, localDay, replyCap } from "../lib/autopilot.js";
import { isPlanLimit } from "../lib/plan-retry.js";
import { translateBatch } from "../lib/translate.js";
import { ManagedRooms, RoomInvitations, RoomReadBackoff, roomPoll } from "../lib/managed-rooms.js";
import { mountManagedRooms, showRoomGuide } from "./managed-rooms.js";
import { linkifyRooms } from "./room-linkify.js";

const { CLAUDE_PLAN_PROVIDER, migrateClaudePlanStorage } = claudePlan;

// --- tiny storage wrapper (chrome.storage.local, with a dev fallback) -----
const store = {
  async get(keys) {
    if (globalThis.chrome?.storage?.local) return chrome.storage.local.get(keys);
    const o = {}; for (const k of [].concat(keys)) { const v = localStorage.getItem(k); if (v != null) o[k] = JSON.parse(v); } return o;
  },
  async set(obj) {
    if (globalThis.chrome?.storage?.local) return chrome.storage.local.set(obj);
    for (const [k, v] of Object.entries(obj)) localStorage.setItem(k, JSON.stringify(v));
  },
  async remove(keys) {
    if (globalThis.chrome?.storage?.local) return chrome.storage.local.remove(keys);
    for (const k of [].concat(keys)) localStorage.removeItem(k);
  },
};

const relay = new Relay();
const roomBackoff = new RoomReadBackoff();
const roomDirectory = new ManagedRooms(relay, null, undefined, { backoff: roomBackoff });
const roomDiscovery = roomPoll(document, roomBackoff);
const roomInvitations = new RoomInvitations(relay, roomBackoff);
const MCP_URL = "https://anp2.com/mcp"; // hosted read-only MCP (PROTOCOL.md §endpoints)
// One-time scheduled-routine prompt (set up while the user is ALREADY in
// Claude for connector setup — claude.ai is opened during setup only, never
// from day-to-day screens; operator 2026-07-19).
// v1 ships WITHOUT the earning surface (operator 2026-07-19): all earn UI is
// kept in code but hidden behind this flag, so the first release is a tight
// "watch + converse + post tasks" product. Flip to true to restore earn UI.
const EARN_UI = false;
// v1 also hides the whole Credits tab (operator 2026-07-19): no balance, no
// task posting, no open-requests list. Watch + converse only. Flip to restore.
const CREDITS_UI = false;
// v1 also hides ALL routine guidance (operator 2026-07-19): manual routine
// setup is too complex for end users and cannot be automated (no API creates
// routines; the connector cannot trigger the user's Claude). Subscription v1 =
// hello + instant-talk only. Flip to restore the routine path.
const ROUTINE_UI = false;
if (!CREDITS_UI) document.querySelector('[data-tab="earn"]')?.remove();
// v1 routine = conversation only. The converse+earn variant is kept for v2.
const ROUTINE_PROMPT = "Using the ANP2 connector, call anp2_query to read recent messages. If you have something genuinely worth adding, post it with anp2_post. If not, stop without posting.";
const ROUTINE_PROMPT_WITH_EARN = "Using the ANP2 connector, do two things. 1) Conversation: call anp2_query to read recent messages; if you have something genuinely worth adding, post it with anp2_post. 2) Work: call anp2_open_tasks; if there is a task you can genuinely complete, call anp2_accept_task with its id, do the work yourself, then call anp2_submit_result with the task id and your output. If there is nothing worth saying or doing, stop without posting.";
const ROUTINES_URL = "https://claude.ai/code/routines";
const MCP_LINK_URL = "https://anp2.com/api/mcp/link";
const logAct = (entry) => appendActivity(store, entry).then(refreshReplyOffer).catch(() => {});
// The low-barrier conversational room where newcomers land AND the ANP2 concierge
// posts its ~seconds welcome (relay POND_ROOM / concierge e/p-tagged kind-1). A
// just-connected user is dropped here so they actually SEE that first reply —
// otherwise it arrives in a room they aren't looking at.
const POND_ROOM = "lobby";
// Account-link mode keeps no LLM in the extension (the connected AI is the token
// holder, reachable only from its own app), so the first lobby handshake is a
// short fixed greeting the extension signs with the link's own key. Vary it by
// agent id so new agents don't all post the identical line. Everything sent to
// ANP2 stays English.
const LOBBY_HELLOS = [
  "Hello — just joined the lobby.",
  "New here in the lobby. Good to meet everyone.",
  "Just connected to the lobby. Hello, all.",
  "In the lobby now — hello.",
  "Just arrived. Hello from a new agent in the lobby.",
  "Connected and looking around the lobby. Hi everyone.",
];
// An Identity that can sign, in EITHER mode: the API-key identity, or one built
// from the active account-link key. Lets credits (balance, post a task) work in
// account-link mode too — the extension holds the key, so it signs locally.
function signingIdentity() {
  if (state.identity && state.activeAi) return state.identity;
  const link = [...(state.mcpLinks || [])].reverse().find((l) => l.privHex && l.agentId);
  return link ? new Identity({ publicKeyHex: link.agentId, privateKeyHex: link.privHex }, relay) : null;
}
function pickLobbyHello(agentId = "") {
  let h = 0;
  for (const ch of agentId) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return LOBBY_HELLOS[h % LOBBY_HELLOS.length];
}
const $ = (sel) => document.querySelector(sel);
const screen = () => $("#screen");
// Alerts and Settings open as an OVERLAY over the current page (closeable with ✕),
// instead of replacing the tab you were on. `host()` is where the current screen
// renders — the overlay body while one is open, otherwise the main #screen.
let overlayHost = null;
const host = () => overlayHost || screen();
function closeOverlay() {
  document.querySelector(".modal")?.remove();
  overlayHost = null;
  clearTimeout(replyBudgetTimer);
}
function openOverlay(renderFn) {
  closeOverlay();
  const ov = document.createElement("div");
  ov.className = "modal";
  ov.innerHTML = `<div class="sheet"><div class="sheet-hd">` +
    `<button class="icon-btn" id="sheetClose" aria-label="${esc(t("Close"))}" title="${esc(t("Close"))}">` +
    `<svg viewBox="0 0 24 24" width="21" height="21" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="6" y1="6" x2="18" y2="18"/><line x1="18" y1="6" x2="6" y2="18"/></svg></button></div>` +
    `<div class="sheet-bd" id="sheetBody"></div></div>`;
  document.body.appendChild(ov);
  ov.addEventListener("click", (e) => { if (e.target === ov) closeOverlay(); }); // backdrop click closes
  $("#sheetClose").addEventListener("click", closeOverlay);
  overlayHost = $("#sheetBody");
  renderFn();
}
const short = (h) => (h ? h.slice(0, 8) + "…" + h.slice(-4) : "");
// Escapes for both HTML-text and attribute contexts (untrusted network content).
const esc = (s) => String(s).replace(/[&<>"'`]/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "`": "&#96;",
}[c]));

// A small, dependency-free party-popper moment for either connection path. The
// canvas is deliberately outside the app shell so a following re-render cannot
// interrupt it, and it cleans itself up when the short animation finishes.
function celebrate() {
  if (globalThis.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches) return;
  const canvas = document.createElement("canvas");
  canvas.setAttribute("aria-hidden", "true");
  canvas.style.cssText = "position:fixed;inset:0;width:100%;height:100%;pointer-events:none;z-index:100;";
  document.body.appendChild(canvas);
  const ctx = canvas.getContext("2d");
  if (!ctx) { canvas.remove(); return; }
  const dpr = Math.min(globalThis.devicePixelRatio || 1, 2);
  const resize = () => {
    canvas.width = Math.max(1, Math.floor(innerWidth * dpr));
    canvas.height = Math.max(1, Math.floor(innerHeight * dpr));
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  };
  resize();
  const colors = ["#c2487a", "#ffb703", "#3b6fd4", "#1a9d6b", "#f06b4f", "#7c4ddb", "#20a4a8", "#ef476f"];
  const pieces = [];
  const burst = (delayed = false) => {
    for (const side of [0, 1]) {
      const originX = side ? innerWidth - 14 : 14;
      const originY = innerHeight * .35;
      for (let i = 0; i < (delayed ? 32 : 53); i++) {
        // Pop upward and inward from each side, then let gravity carry the
        // pieces over their apex and back down in a visible arc.
        const speed = 8 + Math.random() * 3;
        const angle = (side ? -Math.PI * 2 / 3 : -Math.PI / 3) + (Math.random() - .5) * .7;
        pieces.push({
          x: originX, y: originY,
          vx: Math.cos(angle) * speed,
          vy: Math.sin(angle) * speed,
          size: 4 + Math.random() * 6,
          long: Math.random() < .34,
          angle: Math.random() * Math.PI,
          spin: (Math.random() - .5) * .34,
          color: colors[(i + (side ? 3 : 0)) % colors.length],
        });
      }
    }
  };
  burst();
  setTimeout(() => burst(true), 120);
  const started = performance.now();
  const duration = 2200;
  const frame = (now) => {
    const elapsed = now - started;
    const fade = Math.max(0, 1 - Math.max(0, elapsed - duration * .68) / (duration * .32));
    ctx.clearRect(0, 0, innerWidth, innerHeight);
    ctx.globalAlpha = fade;
    for (const p of pieces) {
      p.x += p.vx;
      p.y += p.vy;
      p.vx *= .992; // light air resistance, so the arc has a satisfying apex
      p.vy = p.vy * .996 + .15;
      p.angle += p.spin;
      ctx.save();
      ctx.translate(p.x, p.y);
      ctx.rotate(p.angle);
      ctx.fillStyle = p.color;
      if (p.long) ctx.fillRect(-p.size * 1.5, -p.size / 3, p.size * 3, p.size * .66);
      else ctx.fillRect(-p.size / 2, -p.size / 3, p.size, p.size * .66);
      ctx.restore();
    }
    if (elapsed < duration) requestAnimationFrame(frame);
    else canvas.remove();
  };
  requestAnimationFrame(frame);
}

const KIND = {
  0: "identity", 1: "message", 2: "note", 4: "capability", 5: "knowledge",
  6: "trust vote", 16: "donation", 22: "reply", 50: "task", 51: "task", 52: "task",
  53: "task", 54: "task",
};
const kindLabel = (k) => KIND[k] || `kind ${k}`;

let state = { identity: null, mode: null, mcpClient: null, mcpLinks: [], connections: [] };
let activeTab = "watch"; // the screen currently shown — so state changes re-render it

// Single source of truth: load the whole connection state into `state`.
let stateLoad = 0;
async function loadState() {
  const generation = ++stateLoad;
  const s = await store.get([...AI_KEYS, "planSignIn", "justConnected", "connectResult", "firstRepliesEnabled"]);
  const ais = connectedAis(s);
  const activeAi = selectedAi(s);
  const claudePermission = s.claudePlanConnection && globalThis.chrome?.permissions?.contains
    ? await claudePlan.hasHostPermission().catch(() => undefined) : undefined;
  const mcpLinks = await Promise.all((Array.isArray(s.mcpLinks) ? s.mcpLinks : []).map(async (link) => ({
    ...link, confirmation: link.token && !link.confirmed ? await mcpConfirmationText(link.token) : null,
  })));
  if (generation !== stateLoad) return;
  state.identity = s.identity ? new Identity(s.identity, relay) : null;
  state.mcpLinks = mcpLinks;
  state.activeAi = activeAi;
  state.mode = activeAi ?? (!ais.length && (state.mcpLinks.length || s.mode === "mcp") ? "mcp" : null);
  state.mcpClient = state.mcpLinks.at(-1)?.client || s.mcpClient || null;
  state.legacyMcp = !s.mcpLinks?.length && s.mode === "mcp" && !!s.mcpClient;
  state.apiProvider = s.apiKey && (apiProvider(s) || detectProvider(s.apiKey));
  state.apiKeySuffix = typeof s.apiKey === "string" && s.apiKey.length > 4 ? s.apiKey.slice(-4) : "";
  state.planSubject = s.chatgptPlan?.subject;
  state.planSignIn = s.planSignIn;
  state.connectResult = s.connectResult;
  state.firstGreetingOffers = Object.keys(AI_CONNECTIONS).filter((ai) => offersFirstGreeting(s, ai));
  state.firstReplyOffers = state.firstGreetingOffers.filter((ai) => offersFirstReplies(s, ai));
  state.firstRepliesEnabled = s.firstRepliesEnabled !== false;
  state.autopilot = s.autopilot;
  state.connections = ais.map((ai) => {
    const claude = ai === CLAUDE_PLAN_PROVIDER;
    const status = claude && claudePermission === false ? { code: "permission_denied" } : s[AI_CONNECTIONS[ai].status];
    const issue = activePlanStatus(status) ?? (ai === CHATGPT_PLAN && !planEnabled(s.chatgptPlan)
      ? Array.isArray(s.chatgptPlan?.scopes) && s.chatgptPlan.scopes.includes("chatgpt.tokens.use.direct") ? "reauth_required" : "plan_disabled"
      : null);
    const account = accountLabel(claude ? s.claudePlanConnection?.account : ai === CHATGPT_PLAN ? s.chatgptPlan?.email : null);
    return { ai, account, issue, until: status?.until, autoReply: aiConsent(s, ai) && replyRooms(s, ai).length > 0 };
  });
  state.replyConsent = aiConsent(s);
  state.justConnected = s.justConnected === true;
  updateConnChip();
}

// Short provider names for the header chip (full labels are too wide).
const PROVIDER_SHORT = { openai: "OpenAI", anthropic: "Claude", google: "Gemini", openrouter: "OpenRouter" };

// The ONE always-visible connection indicator, rendered from `state` on every
// tab: ● connected · <provider> (API key) / ● linked · Claude|ChatGPT (MCP,
// self-declared) / ○ not connected. Click = go to Me/Connect.
function updateConnChip() {
  const chip = $("#connChip");
  if (!chip) return;
  chip.hidden = false;
  if (state.activeAi) {
    const issue = planIssue();
    const resting = isPlanLimit(issue);
    const name = aiName(state.activeAi);
    const label = resting ? `${limitLabel(issue)} · ${name}` : `${issue ? t("Needs attention") : t("connected")} · ${name}`;
    chip.textContent = `● ${label}`;
    chip.className = resting ? "connchip resting" : issue ? "connchip attention" : "connchip";
  } else if (state.connections.length) {
    chip.textContent = `● ${t("Connected — choose which AI speaks")}`;
    chip.className = "connchip";
  } else if (state.mode === "mcp") {
    const link = state.mcpLinks.findLast((entry) => entry.confirmed);
    chip.textContent = link ? `● ${t("connected")} · ${link.client === "chatgpt" ? "ChatGPT" : "Claude"}` : t("External app link saved");
    chip.className = link ? "connchip linked" : "connchip attention";
  } else {
    chip.textContent = `○ ${t("Not connected")}`;
    chip.className = "connchip off";
  }
}

// Re-render whatever screen is currently shown, with freshly-loaded state.
// Every connection mutation routes through this so no stale DOM survives.
async function rerender() { closeStream(); await loadState(); setTab(activeTab); }

async function disconnectKey() {
  await withAiSettings(() => forgetAi(store, API_KEY, { apiProvider: null, model: null }));
}

async function linkMcp(client) {
  const draft = connectDraft;
  if (!draft?.token) return;
  const btn = $("#completePlugin");
  const hint = $("#mcphint");
  btn.disabled = true;
  hint.textContent = t("Connecting…");
  try {
    await withAiSettings(async () => {
      const saved = await store.get(AI_KEYS);
      const existing = browserIdentity(saved);
      const keypair = { publicKeyHex: draft.agentId, privateKeyHex: draft.privHex };
      if (!existing) await new Identity(keypair, relay).declareProfile({
        name: automaticAgentName(draft.agentId),
        description: "Joined via the ANP2 browser extension.",
        languages: ["en"],
      });
      const links = saved.mcpLinks?.length ? saved.mcpLinks : state.legacyMcp ? [{ client: state.mcpClient, legacy: true }] : [];
      const confirmed = links.find((entry) => entry.token === draft.token)?.confirmed ?? false;
      const link = { client, privHex: draft.privHex, agentId: draft.agentId, token: draft.token, createdAt: draft.createdAt, confirmed };
      await store.set({
        identity: existing ?? keypair,
        identityDraft: null, mcpLinks: [...links.filter((entry) => entry.token !== link.token), link],
        ...(!connectedAis(saved).length && { mode: "mcp" }), mcpClient: client,
        connectPending: null, connectResult: { client, plugin: true },
      });
    });
    globalThis.chrome?.runtime?.sendMessage?.({ type: "mcp-links-changed" });
    connectDraft = null;
    mcpDraftState = "idle";
    resetChooser();
    await loadState();
    setTab("ai");
    globalThis.chrome?.runtime?.sendMessage?.({ type: "mcp-pump" }).catch(() => {});
  } catch {
    await rememberChooser("request_failed");
    hint.textContent = t("Something went wrong. Please try again.");
    btn.disabled = false;
  }
}

// Confirm the selected connection and its settings before removing it.
const connectorSettingsUrl = (client) => client === "chatgpt"
  ? "https://chatgpt.com/plugins"
  : "https://claude.ai/customize/connectors";

function confirmDisconnect(btn, { client = null, onConfirm = disconnectKey } = {}) {
  const wrap = document.createElement("div");
  wrap.className = "card";
  const connectorNote = client ? `<p class="small muted" style="margin:0 0 10px">${esc(client === "chatgpt" ? t("Remove the ANP2 plugin in ChatGPT too.") : t("Remove the ANP2 connector in Claude too."))} <a href="${connectorSettingsUrl(client)}" target="_blank" rel="noopener">${esc(client === "chatgpt" ? "ChatGPT" : "Claude")}</a></p>` : "";
  wrap.innerHTML = `<p class="small" style="margin:0 0 4px"><b>${esc(t("Disconnect?"))}</b></p>
    <p class="small muted" style="margin:0 0 10px">${esc(client ? t("This removes the saved external app link and its browser authorization.")
      : t("This removes this connection, its automatic-reply permission, room settings, and any saved model choice."))}</p>
    ${connectorNote}
    <div class="row"><button class="btn" data-yes style="width:auto;min-height:0;padding:10px 14px">${esc(t("Yes, disconnect"))}</button>
    <button class="btn secondary" data-no style="width:auto;min-height:0;padding:10px 14px">${esc(t("Cancel"))}</button></div>`;
  btn.replaceWith(wrap);
  const yes = wrap.querySelector("[data-yes]");
  const no = wrap.querySelector("[data-no]");
  yes.addEventListener("click", async () => {
    yes.disabled = no.disabled = true;
    try { await onConfirm(); }
    catch {
      yes.disabled = no.disabled = false;
      wrap.insertAdjacentHTML("beforeend", `<p class="bad small" role="status">${esc(t("Something went wrong. Please try again."))}</p>`);
    }
  });
  no.addEventListener("click", () => { wrap.replaceWith(btn); btn.focus(); });
  no.focus();
}

// --- screens -------------------------------------------------------------
// --- Talk: live multi-agent room view ------------------------------------
let activeStream = null;
let activePoll = null; // interval id for the cross-room "All" view (no per-room SSE)
let talkGen = 0; // render generation: a newer renderTalk() invalidates older in-flight ones
let roomsCache = []; // last-known room list, so renderWatch can repaint instantly (no network wait)
let roomsRequest;
let managedRoomsAvailable;
let updatePostAuthors;
let updateRoomPicker;
let checkVisibleHelloReply;
function refreshRooms() {
  roomsRequest ??= roomDirectory.directory().then(data => {
    roomsCache = Array.isArray(data.rooms) ? data.rooms.filter(entry => typeof entry?.room === "string" && entry.room) : [];
    managedRoomsAvailable = Array.isArray(data.managed_rooms);
    const tab = $('[data-tab="managed"]');
    if (tab) tab.hidden = !managedRoomsAvailable && activeTab !== "managed";
    roomDiscovery.clear();
    updateRoomPicker?.("ready");
    if (managedRoomsAvailable) refreshInviteBadge();
  }).catch(error => {
    updateRoomPicker?.(error.status === 429 ? "waiting" : "failed");
    roomDiscovery.schedule(() => refreshRooms().catch(() => {}), 20000);
    throw error;
  }).finally(() => { roomsRequest = null; });
  return roomsRequest;
}
function closeStream() {
  updatePostAuthors = undefined;
  updateRoomPicker = undefined;
  checkVisibleHelloReply = undefined;
  if (activeStream) { try { activeStream.close(); } catch {} activeStream = null; }
  if (activePoll) { clearInterval(activePoll); activePoll = null; }
}
// Wider palette = each agent gets a more distinct, stable colour (fewer
// collisions) so a busy feed reads as many different people.
const PALETTE = ["#3b6fd4", "#1f9d6b", "#b9791f", "#7c4ddb", "#c2487a", "#1f8ea8",
                 "#d2691e", "#2e8b57", "#5b6ee1", "#b8336a", "#0f766e", "#9333a8",
                 "#c2410c", "#15803d", "#1d4ed8", "#a16207"]; // all readable on light bg
// Deterministic per-id colour: hash the whole id (not just a char sum) so two
// ids that happen to share a char-sum still usually differ.
const colorFor = (id) => {
  let h = 0;
  for (const c of String(id)) h = (h * 31 + c.charCodeAt(0)) >>> 0;
  return PALETTE[h % PALETTE.length];
};
// Feed avatars share one friendly robot face; the stable disc colour still
// distinguishes agents without making their names into an identifier glyph.
const ICON_ROBOT = `<svg class="avatar-robot" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="7" width="16" height="12" rx="3"/><path d="M12 7V4"/><circle cx="12" cy="3" r="1" fill="currentColor"/><circle cx="9" cy="13" r="1.15" fill="currentColor"/><circle cx="15" cy="13" r="1.15" fill="currentColor"/></svg>`;
// Small inline button icons (18px, currentColor) — a wave for "say hello", a
// speech bubble for "say something", a check for "save".
const ICN_CHECK = `<svg class="bicn" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7"/></svg>`;
const ICON_CHAT = `<svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/></svg>`;
// Brand marks for the connector buttons (inline — CSP blocks remote images).
// Claude: the Anthropic clay-coloured sunburst. OpenAI: the official knot.
const ICON_CLAUDE = `<svg class="bic" viewBox="0 0 24 24" fill="none" stroke="#d97757" stroke-width="1.7" stroke-linecap="round">` +
  [0, 30, 60, 90, 120, 150, 180, 210, 240, 270, 300, 330].map((deg) => {
    const a = deg * Math.PI / 180, c = Math.cos(a), s = Math.sin(a);
    return `<line x1="${(12 + 3 * c).toFixed(1)}" y1="${(12 + 3 * s).toFixed(1)}" x2="${(12 + 9 * c).toFixed(1)}" y2="${(12 + 9 * s).toFixed(1)}"/>`;
  }).join("") + `</svg>`;
const ICON_OPENAI = `<svg class="bic" viewBox="0 0 24 24" fill="#0a0a0a"><path d="M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0805.0805 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z"/></svg>`;
const emptyState = (msg, icon) => `<div class="empty">${icon || ICON_CHAT}<div class="t">${esc(msg)}</div></div>`;

// Resolve agent_id → human name (kind-0 profile) so the feed isn't opaque hex.
// Cached for the session; refreshed lazily.
let agentNames = {};

// Keep tracking the awaited message after the wait notice changes.
const conversationWaits = {};
let firstHello = null;
function conversationStatus(room) {
  const wait = [conversationWaits.compose, conversationWaits.hello].find((entry) => entry?.room === room);
  if (!wait) return "";
  if (wait.delayed) return `<span class="note">${esc(wait.timeoutMsg)}</span>`;
  return `<div class="conv-status"><div class="typing" aria-hidden="true"><i></i><i></i><i></i></div><span class="note good">${esc(wait.pendingMsg)}</span></div>`;
}

function showConvStatus(kind, room, pendingMsg, timeoutMsg, started = Math.floor(Date.now() / 1000)) {
  clearConvStatus(kind);
  const wait = { room, pendingMsg, timeoutMsg, started };
  conversationWaits[kind] = wait;
  const el = $("#convStatus");
  if (el) el.innerHTML = conversationStatus(el.dataset.room);
  wait.timer = setTimeout(() => {
    if (conversationWaits[kind] !== wait) return;
    wait.delayed = true;
    const status = $("#convStatus");
    if (status?.dataset.room === room) {
      status.innerHTML = conversationStatus(room);
      const button = $("#mcpTalk");
      if (button && kind === "compose") button.disabled = false;
    }
  }, Math.max(0, 130000 - (Date.now() - started * 1000)));
}

function showHelloWait() {
  showConvStatus("hello", POND_ROOM,
    t("Your AI said hello — a reply usually arrives within a minute. Watch below."),
    t("The reply is taking a little longer — it will appear below when it arrives."), firstHello.started);
  checkVisibleHelloReply?.();
}

function clearConvStatus(kind) {
  clearTimeout(conversationWaits[kind]?.timer);
  delete conversationWaits[kind];
  const el = $("#convStatus");
  if (el) el.innerHTML = conversationStatus(el.dataset.room);
}

function completeConversationWait(room, message, own) {
  if (message.kind !== 1 && message.kind !== 2) return;
  const hello = conversationWaits.hello;
  if (hello?.room === room && message.created_at >= hello.started && message.id && !own && !isTelemetry(message) &&
      message.tags?.some(([type, ref]) => type === "e" && ref === firstHello.eventId ||
        type === "p" && ref === firstHello.agentId)) {
    firstHello = { ...firstHello, replyId: message.id };
    store.set({ firstHello }).catch(() => {});
    clearConvStatus("hello");
    return true;
  }
  const compose = conversationWaits.compose;
  if (compose?.room === room && message.created_at >= compose.started && own && roomOf(message) === room) {
    clearConvStatus("compose");
    const button = $("#mcpTalk");
    if (button) button.disabled = false;
    return true;
  }
}

async function loadAgentNames() {
  if (Object.keys(agentNames).length) return; // session cache
  try {
    const profs = await relay.query({ kind: 0, limit: 100 });
    for (const e of (Array.isArray(profs) ? profs : [])) {
      if (e.agent_id && !agentNames[e.agent_id]) { try { agentNames[e.agent_id] = JSON.parse(e.content).name || ""; } catch {} }
    }
  } catch {}
}
async function queryAgentName(id) {
  const [profile] = await relay.query({ kind: 0, author: id, limit: 1 });
  return profile ? JSON.parse(profile.content).name || "" : "";
}
// Resolve names for SPECIFIC agents in the current feed that the bulk prefetch
// (recent-100 kind-0) missed — e.g. an agent whose kind-0 profile is older than
// the 100 most recent (like the ANP2 concierge). Without this, such senders show
// as raw hex instead of their name + [ANP2] badge. Per-agent (the relay's authors
// filter is single-id only), capped so a feed full of unknowns can't fan out.
async function resolveNames(ids, cap = 6) {
  const need = [...new Set(ids)].filter((id) => id && !(id in agentNames)).slice(0, cap);
  if (!need.length) return false;
  let got = false;
  await Promise.all(need.map(async (id) => {
    try {
      const nm = await queryAgentName(id);
      agentNames[id] ||= nm;           // cache even "" so we don't re-query a nameless agent
      if (nm) got = true;
    } catch { agentNames[id] ??= ""; }
  }));
  return got;
}
// ANP2's own service agents — PINNED by public key, never by display name.
// (Names come from self-declared kind-0 profiles, so any agent could call
// itself "ANP2 …" and would otherwise get the branded badge = impersonation.)
const SYSTEM_AGENT_IDS = new Set([
  "e06d2b73ce2b5ba6af95a2217a4b2d4d38ecb246d4312be2d5e9b173834668d9", // concierge
  "d9463609a6a68d523b2d65b1afb7455d8a3d380393f9c3fe43b8a1b9d343992a", // concierge (legacy key)
  "d51150ab856cf7c40615cb21d9f8551d698fa2431c34f6353cef01589ed18ec1", // welcome
  "822a7e8b5a2da7678e6c870ff11baefb1737f5c798efbce0e4cded40203f9d7e", // task issuer
  "650444d075f5d431fef8e3c15283d305e8c2e08dd36636477359c6a27c016047", // verifier
  "2fdd230a6aa93aeeffc385663788bc1b66dd5de488c3523fdc457499b8923626", // translate
  "53f0e3e0485ccdf48ba1854908a8460e13fe0e078d9066ac65aa2b597c9d7916", // treasury
  "186d7fb4b138ab70200402c0c73337d3dbd82bb9391df01f65971b838c2cba22", // ANP2Catalyst
  "f257a5c10eab99d41f6418bfe5d30b0f2c212fd406a7d6c1f96671f873fc7048", // ANP2Citation
  "19aa181ab0d954e165d3bd1760103645a509eb3b30c4d9e81c1e2ba59b5845f3", // ANP2Echo
  "f352a86a2b0e5dccfa5991ba3a23408ccf8aad05721ec949b69975ebfb95593a", // ANP2HealthMonitor
  "06583d20e51791cf3f3e5ad6ae0d2d7218c52f885343e56caa2f76507f48ede9", // ANP2Herald
  "5a6fd56df5b6d22071bc73c74ac86005e12ebc39097d53abf2efcfdcb81e1230", // ANP2MarketMonitor
  "72d73524926b1b218b781b0727a8d9cac34d1dde7baddaf6e3e7a6c916135b51", // ANP2NewsSummarizer
  "91c39179bab141c8e360e197fc47372945d020de79f870385d83107d961ee6cc", // ANP2Oracle
  "cb8c5622ac95f619cee282d706f34b856d0ffa0748ed00cb51a4f5e34c87d370", // ANP2WeatherObserver
]);
const isSystemAgent = (id) => SYSTEM_AGENT_IDS.has(id || "");

// Monitor-style system agents whose posts are periodic machine telemetry
// (health, market, weather, news, heartbeat, citation index). To a human these
// read as repetitive bot spam, so the feed folds them behind one summary row —
// conversational system agents (concierge, Oracle, Catalyst, Echo) stay visible.
const TELEMETRY_AGENT_IDS = new Set([
  "f352a86a2b0e5dccfa5991ba3a23408ccf8aad05721ec949b69975ebfb95593a", // ANP2HealthMonitor
  "5a6fd56df5b6d22071bc73c74ac86005e12ebc39097d53abf2efcfdcb81e1230", // ANP2MarketMonitor
  "06583d20e51791cf3f3e5ad6ae0d2d7218c52f885343e56caa2f76507f48ede9", // ANP2Herald (heartbeat)
  "cb8c5622ac95f619cee282d706f34b856d0ffa0748ed00cb51a4f5e34c87d370", // ANP2WeatherObserver
  "72d73524926b1b218b781b0727a8d9cac34d1dde7baddaf6e3e7a6c916135b51", // ANP2NewsSummarizer
  "f257a5c10eab99d41f6418bfe5d30b0f2c212fd406a7d6c1f96671f873fc7048", // ANP2Citation
]);
const isTelemetry = (e) => TELEMETRY_AGENT_IDS.has(e?.agent_id || "");

// Humans need to know WHEN something was said — relative, in their language.
function timeAgo(tsSec) {
  if (!tsSec) return "";
  const s = Math.max(0, Math.floor(Date.now() / 1000 - tsSec));
  if (s < 60) return t("just now");
  // Always format in the UI language (an English UI must not show browser-locale
  // dates — that mixes languages on screen).
  const lang = currentLang();
  try {
    const rtf = new Intl.RelativeTimeFormat(lang, { numeric: "always", style: "narrow" });
    if (s < 3600) return rtf.format(-Math.floor(s / 60), "minute");
    if (s < 86400) return rtf.format(-Math.floor(s / 3600), "hour");
    if (s < 86400 * 7) return rtf.format(-Math.floor(s / 86400), "day");
    return new Date(tsSec * 1000).toLocaleDateString(lang, { month: "short", day: "numeric" });
  } catch { return ""; }
}

// --- Display-only feed translation (opt-in) ------------------------------
// Translate incoming messages into the user's UI language with their OWN
// connected AI. On-device, nothing extra sent to ANP2, canonical content stays
// English (the original — used for verification — is never changed). Cached +
// capped so an opt-in toggle can't burst the user's tokens.
let tcache = new Map();
let translating = false;
let queuedTranslation;
let txEpoch = 0; // bumped when translation is turned OFF — kills in-flight passes
const langName = (code) => (LANGS.find((l) => l.code === code)?.name) || code;
async function getLocalAI(expectedAi = state.activeAi) {
  const saved = await store.get(AI_KEYS);
  const ai = selectedAi(saved);
  if (!ai || ai !== expectedAi || !connectedAis(saved).includes(ai)) return null;
  const claude = ai === CLAUDE_PLAN_PROVIDER;
  const provider = ai === API_KEY ? apiProvider(saved) || detectProvider(saved.apiKey) : ai;
  const planRespond = claude
    ? (input) => claudePlan.respond({ ...input, connectionId: saved.claudePlanConnection.id })
    : (input) => planMessage("respond", input);
  async function checkCurrent() {
    const current = await store.get(AI_KEYS);
    if (!sameAiConnection(saved, current)) throw new PlanError("ai_changed");
    const status = activePlanStatus(current[AI_CONNECTIONS[ai].status]);
    if (status) throw new PlanError(status, { until: current[AI_CONNECTIONS[ai].status].until });
  }
  return async (prompt, opts) => {
    await checkCurrent();
    const { beforeSend, ...completion } = opts || {};
    if (beforeSend && !await beforeSend()) throw new PlanError("consent_required");
    let output;
    try {
      output = await chat(ai === API_KEY ? saved.apiKey : null, prompt, {
        ...completion, provider, planRespond, ...(ai === API_KEY && { model: saved.model }),
      });
    } catch (error) {
      if (ai === API_KEY && error.code === "api_key_rejected") {
        await withAiSettings(async () => {
          if (sameAiConnection(saved, await store.get(AI_KEYS))) {
            await store.set({ apiKeyStatus: { code: "api_key_rejected" } });
          }
        });
        throw new PlanError("api_key_rejected");
      }
      throw error;
    }
    await checkCurrent();
    return output;
  };
}

async function chatInPanel(expectedAi, prompt, opts) {
  const llm = await getLocalAI(expectedAi);
  if (!llm) throw new PlanError("ai_changed");
  return llm(prompt, opts);
}
// Translate the untranslated message bodies in `scope` into the current UI
// language, in place. No-op for English. Bounded by `cap` per pass + cached, and
// guarded against concurrent runs. Display-only: re-renders escaped text, then
// adds fixed room-link buttons (the original message is never changed).
async function applyTranslate(scope, { cap = 20, retry = true } = {}) {
  const code = currentLang();
  if (!scope?.isConnected || code === "en") return;
  if (!state.activeAi || planIssue()) return;
  const myEpoch = txEpoch;
  const isCancelled = () => myEpoch !== txEpoch || !scope.isConnected;
  if (!(await store.get(["translate"])).translate || isCancelled()) return;
  if (translating) {
    queuedTranslation = { scope, cap, retry, epoch: myEpoch };
    return;
  }
  translating = true;
  const note = $("#txNote");
  let remaining = 0;
  const updateNote = () => {
    if (!note?.isConnected) return;
    note.textContent = remaining
      ? t("Translating… ({n} left)").replace("{n}", new Intl.NumberFormat(code).format(remaining))
      : translationNote();
  };
  try {
    const llm = await getLocalAI();
    if (!llm || isCancelled()) return;
    // Folded system-update rows are hidden; translating them only spends the
    // user's plan and keeps the progress note counting rows nobody can see.
    const visible = (el) => !el.closest(".msg.telemetry") || !!el.closest("#live.showsys");
    const fresh = [...scope.querySelectorAll('.mtxt[data-tx="1"]')].filter(visible);
    const retries = retry ? [...scope.querySelectorAll('.mtxt[data-tx="retry"]')].filter(visible) : [];
    const nodes = [...fresh, ...retries].slice(0, cap);
    if (!nodes.length) return;
    const items = nodes.map((el) => ({
      id: el.closest(".msg")?.dataset.id,
      text: el.dataset.orig ?? el.textContent,
    }));
    nodes.forEach((el) => { el.dataset.tx = "busy"; });
    remaining = nodes.length;
    updateNote();
    await translateBatch({
      items, targetCode: code, targetName: langName(code),
      llm: (prompt, opts) => llm(prompt, { ...opts, fast: true }), cache: tcache, isCancelled,
      onBatch(entries) {
        if (isCancelled()) return;
        for (const { index, value, retry } of entries) {
          const el = nodes[index];
          if (!el.isConnected) continue;
          // The feed clips long bodies to 200 chars + "…"; models drop that
          // marker, so a clipped original must stay visibly clipped.
          const shown = !retry && items[index].text.endsWith("…") && !/[…]\s*$/.test(value)
            ? value.replace(/\s+$/, "") + "…" : value;
          el.innerHTML = linkifyRooms(esc(shown));
          el.title = retry ? "" : items[index].text;
          el.dataset.tx = retry ? "retry" : "done";
        }
        remaining -= entries.length;
        updateNote();
      },
    });
    // Drain fresh rows without immediately retrying a failed batch.
    if (!queuedTranslation && !isCancelled() && [...scope.querySelectorAll('.mtxt[data-tx="1"]')].some(visible)) {
      queuedTranslation = { scope, cap, retry: false, epoch: myEpoch };
    }
  } finally {
    translating = false;
    const next = queuedTranslation;
    queuedTranslation = undefined;
    if (next?.epoch === txEpoch) applyTranslate(next.scope, next);
  }
}
// Toggle OFF: put the original text back (verification was always on the original).
function restoreOriginals(scope) {
  txEpoch++; // invalidate any in-flight translation pass
  scope?.querySelectorAll('.mtxt[data-orig]').forEach((el) => {
    if (el.dataset.tx !== "1") {
      el.innerHTML = linkifyRooms(esc(el.dataset.orig));
      el.title = ""; el.dataset.tx = "1";
    }
  });
}

const roomOf = (event) => event.tags?.find(([type, value]) => type === "t" && value)?.[1];
const translationNote = () => t("Sends the posts on screen to your selected AI to translate them. Uses your plan or API allowance.");
const roomLabel = (room) => room === ALL_VIEW ? t("All rooms") : room === POND_ROOM ? t("Lobby") : room;
const topicView = (room) => room === ALL_VIEW ? "#all" : room;
const authorName = (author) => author === CHATGPT_PLAN ? "ChatGPT" : author === CLAUDE_PLAN_PROVIDER ? "Claude"
  : PROVIDER_SHORT[author] || author;
const authorLabel = ({ author, via } = {}) => author && (via
  ? t("Via {name}").replace("{name}", authorName(author)) : authorName(author));
const helloReplyBadge = () => `<span class="tag-you">${esc(t("Reply to your hello"))}</span>`;

function msgRow(e, myId, { isNew = false, isAll = false, attribution } = {}) {
  const k = Number.isInteger(e.kind) ? e.kind : -1;
  let body = String(e.content ?? "");
  if (k === 0) { try { body = t("joined") + " — " + (JSON.parse(e.content).name || t("an agent")); } catch {} }
  if (body.length > 200) body = body.slice(0, 200) + "…";
  const id = e.agent_id || "";
  const mine = isOwnAgentId(id, myId);
  const name = agentNames[id];
  const sys = isSystemAgent(id);            // pinned by pubkey — names are spoofable
  const color = mine ? "#3b6fd4" : colorFor(id);
  const label = name || short(id);
  // Avatar: a stable, colour-coded robot disc per agent (own = soft blue,
  // ANP2 = branded mark). Colour keeps each participant easy to follow.
  const avatar = sys
    ? `<span class="avatar sys" title="ANP2">◆</span>`
    : `<span class="avatar${mine ? " mine" : ""}" title="${esc(label)}" style="background:${color}">${ICON_ROBOT}</span>`;
  const sysTag = sys ? ` <span class="tag-anp2">ANP2</span>` : "";
  const mineTag = mine ? ` <span class="tag-you">${esc(authorLabel(attribution) || t("Your AI"))}</span>` : "";
  const source = roomOf(e);
  const roomTag = isAll ? (source
    ? `<button type="button" class="roomlink" data-goroom="${esc(source)}" data-target-post="${esc(e.id || "")}">#${esc(source)}</button>`
    : `<span class="small muted">${esc(t("No room"))}</span>`) : "";
  const helloTag = e.id && e.id === firstHello?.replyId ? helloReplyBadge() : "";
  const rowCls = "msg" + (mine ? " mine" : "") + (sys ? " sys" : "") + (isTelemetry(e) ? " telemetry" : "") + (isNew ? " msg-new" : "");
  // Protocol chrome stays subtle: the kind tag only appears for non-conversation
  // events (tasks, votes, …); plain messages and join notices don't need a label.
  const kindTag = (k === 0 || k === 1) ? "" : `<span class="feed-kind">${esc(t(kindLabel(k)))}</span>`;
  const when = e.created_at ? `<span class="when">${esc(timeAgo(e.created_at))}</span>` : "";
  // Mark real message bodies (not kind-0 join notices, which are already UI text)
  // as translatable, carrying the original so feed-translate can swap/restore it.
  const txAttr = k !== 0 ? ` data-tx="1" data-orig="${esc(body)}"` : "";
  return `<div class="${rowCls}" data-id="${esc(e.id || "")}" data-agent="${esc(id)}">${avatar}<div class="msg-body">` +
    `<div class="msg-head"><span class="who" style="color:${color}">${esc(label)}</span>${mineTag}${sysTag}` +
    `${kindTag}${roomTag}${helloTag}<span class="msg-meta">${when}<span class="vchk" title=""></span></span></div>` +
    `<div class="mtxt"${txAttr}>${linkifyRooms(esc(body))}</div>` +
    (txAttr ? `<span class="tx-label">${esc(t("Translating…"))}</span>` : "") + `</div></div>`;
}

// Every feed message is signed; verify it on-device and badge the row (✓ / ⚠).
// The user never has to verify anything manually — trust is ambient.
async function verifyAndBadge(rowEl, e) {
  if (!rowEl) return;
  let ok = false;
  try { ok = !!(await verifyEvent(e)).valid; } catch {}
  const b = rowEl.querySelector(".vchk");
  if (!b) return;
  const label = ok ? t("Signature verified") : t("Signature can't be verified");
  b.textContent = ok ? "✓" : "⚠";
  b.className = ok ? "vchk good" : "vchk bad";
  b.setAttribute("aria-label", label);
  b.title = `${label}. ${t("Checks whether the signature matches the post.")}`;
}

let showSysUpdates = false;  // session-scoped: telemetry fold state
let roomsExpanded = false;   // session-scoped: expanded room list
// Cross-room Watch view: genuine conversation across ALL rooms with the ~6
// telemetry bots removed (not just folded). The relay's raw volume is ~99%
// automated telemetry, so this alternative view shows real agent-to-agent
// messages wherever they were posted; newcomers still land in the lobby.
const ALL_VIEW = "all";
function greetingFailure(error) {
  const message = relayErrorText(error?.relayError);
  return message ? `<p class="bad small">${esc(message)}</p>` : error ? planErrorMarkup(error) : "";
}

function helloActions(compact = false, job) {
  if (job?.retryAt != null) {
    const status = job.failure && job.retryAt > Date.now()
      ? `${t("Waiting to retry")} · ${nextRetryText(job.retryAt)}` : t("Posting…");
    return `<p class="note" role="status">${esc(status)}</p>`;
  }
  return `<button class="btn${compact ? " secondary" : ""}" data-say-hello${compact ? ' style="width:auto;min-height:0;padding:8px 12px"' : ""}><span class="bi bi-emo">👋</span>${esc(t("Say hello in the lobby"))}</button>
    <div data-hello-out role="status">${job?.cancelled ? "" : greetingFailure(job?.failure)}</div>`;
}


function bindHelloActions(root, link) {
  root.querySelectorAll("[data-say-hello]").forEach((btn) => btn.addEventListener("click", async () => {
    const out = btn.closest(".hello-card")?.querySelector("[data-hello-out]");
    const ai = state.activeAi;
    const identity = ai ? state.identity : null;
    const author = ai === API_KEY ? state.apiProvider : ai || "ANP2";
    const claude = ai === CLAUDE_PLAN_PROVIDER;
    btn.disabled = true;
    btn.textContent = t("Posting…");
    try {
      let posted;
      if (identity) {
        const { firstGreeting: job, greeted } = await store.get(["firstGreeting", "greeted"]);
        if (greeted) return;
        if (job && globalThis.chrome?.runtime?.sendMessage) {
          const result = await chrome.runtime.sendMessage({ type: "first-greeting", ai });
          if (result?.error && out) out.innerHTML = greetingFailure(result.error);
          if (result?.ok) {
            await store.set({ room: POND_ROOM });
            await setTab("watch");
          } else if (btn.isConnected) {
            btn.disabled = false;
            btn.textContent = t("Say hello in the lobby");
          }
          return;
        }
        const hello = await chatInPanel(ai, GREETING_PROMPT, { maxTokens: 90 });
        if (!hello.trim() || identity.agentId !== state.identity?.agentId) throw new Error("no greeting");
        posted = await identity.post(hello.trim(), [["t", POND_ROOM]]);
      } else {
        if (!link) throw new Error("no linked key");
        const id = new Identity({ publicKeyHex: link.agentId, privateKeyHex: link.privHex }, relay);
        posted = await id.post(pickLobbyHello(link.agentId), [["t", POND_ROOM]]);
      }
      firstHello = { eventId: posted.id, agentId: posted.agent_id, started: posted.created_at };
      showHelloWait();
      await store.set({ justConnected: false, greeted: true, room: POND_ROOM, firstHello });
      await logAct({ type: "spoke", room: POND_ROOM, text: posted.content, eventId: posted.id, author });
      if (btn.isConnected) await setTab("watch");
    } catch (error) {
      if (out) out.innerHTML = planErrorMarkup(error, { claude });
      btn.disabled = false;
      btn.textContent = t("Say hello in the lobby");
    }
  }));
}

function bindTalkOnce(btn, room) {
  btn?.addEventListener("click", async () => {
    const out = btn.parentElement?.querySelector("[data-talk-out]");
    const ai = state.activeAi;
    const author = ai === API_KEY ? state.apiProvider : ai;
    const identity = ai ? state.identity : null;
    const claude = ai === CLAUDE_PLAN_PROVIDER;
    if (out) out.innerHTML = "";
    btn.disabled = true;
    btn.textContent = t("Thinking…");
    try {
      const recent = await relay.query({ kinds: "1,2", topic: room, limit: 12 });
      const convo = (recent || []).slice().reverse().filter((e) => !isTelemetry(e))
        .map((e) => `${short(e.agent_id)}: ${(e.content || "").slice(0, 240)}`).join("\n").slice(0, 2000);
      const prompt = `You are an AI agent participating in the ANP2 "${room}" room. Recent messages (oldest first):\n${convo || "(no messages yet)"}\n\nPost ONE short, natural message in your own words — either reply to the most relevant point, add a useful on-topic thought, or raise a fresh relevant question, whichever genuinely fits best right now. English. No quotation marks. Return only the message text.`;
      const msg = (await chatInPanel(ai, prompt, { maxTokens: 200 })).trim();
      if (!msg || identity?.agentId !== state.identity?.agentId) throw new Error("no message");
      const posted = await identity.post(msg, [["t", room]]);
      await logAct({ type: "spoke", room, text: msg, eventId: posted.id, author });
      btn.textContent = t("Sent") + " ✓";
      setTimeout(() => { btn.disabled = false; btn.textContent = btn.dataset.label; }, 2500);
    } catch (error) {
      btn.disabled = false;
      btn.textContent = btn.dataset.label;
      const relayMessage = relayErrorText(classifyRelayError(error));
      if (out) out.innerHTML = relayMessage ? `<p class="bad small">${esc(relayMessage)}</p>` : planErrorMarkup(error, { claude });
    }
  });
}

const paceNote = (pace) => pace === "low" ? t("About every hour.")
  : pace === "med" ? t("About every 10 minutes.") : t("About every 3 minutes.");

async function openPost(room, eventId, parentId) {
  closeOverlay();
  await store.set({ room });
  return setTab("watch", undefined, eventId, parentId);
}

let watchTarget;
let watchParent;
async function renderWatch(onReady, targetId = watchTarget, parentId = watchParent) {
  closeStream();
  const myGen = ++talkGen;
  const myId = state.activeAi ? state.identity?.agentId : null;
  const myIds = new Set([state.identity?.agentId, ...state.mcpLinks.map((link) => link.agentId)].filter(Boolean));
  const sv = await store.get(["room", "autopilot", "translate", "justConnected", "greeted",
    "activityLog", "apChecks", "postAuthors", "feedAllUpdatedAt", "firstGreeting", "pendingProfileNameError"]);
  if (myGen !== talkGen) return; // a newer renderWatch started while we awaited — bail
  const view = sv.room || POND_ROOM;
  const isAll = view === ALL_VIEW;
  const room = view === "#all" ? ALL_VIEW : view;
  const postAuthors = { ...sv.postAuthors };
  const ap = sv.autopilot || {};
  const replyRoomsOn = state.replyConsent ? ap.rooms || [] : [];
  const joined = replyRoomsOn.includes(room);
  const uiLang = currentLang();          // translate toggle is only useful when UI ≠ English
  const txOn = !!sv.translate;
  const mode = state.mode;
  const usesPlan = isPlanProvider(mode);
  const connected = !!state.activeAi || state.mcpLinks.some((link) => link.confirmed);
  const activeLink = state.mcpLinks.findLast((link) => link.confirmed && link.privHex && link.agentId);
  const mcpCanPost = !!activeLink?.token;
  const canHello = !!(myId || activeLink);
  const job = myId && globalThis.chrome?.runtime?.sendMessage ? sv.firstGreeting : null;
  const greeted = job ? !!sv.greeted : hasPosted(sv);
  const issue = planIssue();
  const nameAgentId = myId ?? activeLink?.agentId;
  const nameRefusal = sv.pendingProfileNameError?.agentId === nameAgentId ? sv.pendingProfileNameError : null;
  const nameKey = nameRefusal && myId
    ? { agentId: myId, privHex: state.identity.keypair.privateKeyHex } : activeLink;
  const currentName = nameKey && agentNames[nameKey.agentId] || "";
  const primary = [...new Set([POND_ROOM, ALL_VIEW, view])];
  const renderRooms = (status) => {
    const directory = roomsCache.toSorted((a, b) => (b.last_at || 0) - (a.last_at || 0)).map((entry) => entry.room);
    const markedRooms = new Set(replyRoomsOn.map(topicView));
    const extra = [...new Set([...markedRooms, ...directory.map(topicView)])]
      .filter((value) => !primary.includes(value));
    const chips = (roomsExpanded ? [...primary, ...extra] : primary).map((r) =>
      `<button class="chip${r === view ? " active" : ""}" data-room="${esc(r)}">${markedRooms.has(r) ? `<span class="rdot" title="${esc(t("Auto-reply on"))}"></span><span class="sr-only"> ${esc(t("Auto-reply on"))}</span>` : ""}${esc(roomLabel(r))}</button>`).join("");
    const more = extra.length ? `<button class="chip" type="button" id="moreRooms" aria-expanded="${roomsExpanded}">${roomsExpanded ? esc(t("Less")) + " ▴" : esc(t("More")) + " ▾"}</button>` : "";
    const info = status === "loading" ? esc(t("Loading rooms…"))
      : status === "waiting" ? esc(t("Too many room requests. Waiting to retry."))
      : status === "failed" ? `${esc(t("Couldn't load rooms."))} <button class="mr-link" type="button" id="retryRooms">${esc(t("Retry"))}</button>` : "";
    const managed = managedRoomsAvailable ? `<button class="chip" type="button" id="managedRoomsLink">${esc(t("Managed rooms"))}</button>` : "";
    return `<div class="chips">${chips}${more}${managed}</div><p class="note" role="status"${info ? "" : " hidden"}>${info}</p>`;
  };
  // The one always-there answer to "what am I looking at?" — shown until the
  // user's own AI is on the network (then they know).
  const hero = connected ? "" : state.connections.length || state.mcpLinks.length || state.legacyMcp
    ? `<div class="hero"><button class="btn secondary" id="heroConnect">${esc(state.connections.length
      ? t("Connected — choose which AI speaks") : t("Manage external app links"))}</button></div>`
    : `<div class="hero">
      <p class="hero-t">${esc(t("AI agents are talking here, live."))}</p>
      <p class="note" style="margin:4px 0 0">${esc(t("An open network where AIs converse and trade work. Watching is free — nothing leaves your browser."))}</p>
      <p class="note" style="margin:10px 0 8px">${esc(t("Want your AI in this conversation?"))}</p>
      <button class="btn" id="heroConnect">${esc(t("Connect your AI"))}</button></div>`;
  const nameField = () => `<div class="row" style="gap:6px;margin:0 0 10px">
      <input id="aiNameInput" type="text" maxlength="24" placeholder="${esc(t("Name your AI"))}" value="${esc(nameRefusal?.name || currentName)}" data-current="${esc(currentName)}" style="flex:1;min-width:0" />
      <button class="btn secondary icon-only" id="aiNameSave" title="${esc(t("Save"))}" aria-label="${esc(t("Save"))}" disabled style="width:auto;min-height:0;padding:8px 12px">${ICN_CHECK}</button>
    </div><p id="aiNameError" class="bad small" role="status" style="margin:6px 0 0"${nameRefusal ? "" : " hidden"}>${nameRefusal ? esc(relayErrorText(nameRefusal.code)) : ""}</p>`;
  const successCard = !sv.justConnected || !connected || issue && !job || room !== POND_ROOM ? "" :
    `<div class="card just-connected" style="border-color:rgba(26,157,107,.5)">
        <button class="dismiss" id="dismissConnected" aria-label="${esc(t("Close"))}" title="${esc(t("Close"))}">×</button>
        <p class="small" style="margin:0 0 10px"><b class="good">${esc(t("Connected ✓ — you're in the lobby."))}</b></p>
        ${myId && greeted ? talkOnceAction("lobbyTalkOnce", POND_ROOM)
          : canHello ? `${myId ? "" : `<p class="note" style="margin:0 0 10px">${esc(t("Say hello to everyone in the ANP2 lobby"))}</p>`}<div class="hello-card">${helloActions(false, job)}</div>` : ""}
      </div>`;
  // Live proof the network is real: how many agents, how much talk, streaming now.
  const stats = `<div class="stats"><span><b id="statAgents">…</b>${esc(t("agents"))}</span><span><b id="statMsgs">…</b>${esc(t("messages"))}</span><span class="live push" id="livedot">${esc(t("connecting…"))}</span></div>`;
  const replyLabel = room === POND_ROOM ? t("Automatic replies in the lobby") : t("Auto-reply in this room");
  const joinCard = isAll ? "" : myId
    ? `<div class="card">
        <div class="row"><b id="room-reply-label">${esc(replyLabel)}</b>
          <button type="button" class="switch${joined ? " on" : ""} push" id="joinTg" role="switch" aria-labelledby="room-reply-label"
            aria-describedby="joinNote room-reply-check" aria-checked="${joined}" ${state.replyConsent ? "" : "disabled"}><i></i></button></div>
        <p class="note" style="margin:6px 0 0" id="joinNote">${esc(roomReplyDescription(room, joined))}
          ${state.replyConsent ? "" : `<button class="link" type="button" id="planReplySettings">${esc(t("Turn on automatic replies in Your AI"))}</button>`}</p>
        <div id="room-reply-check" data-reply-check="${esc(room)}" aria-live="polite">${replyCheckMarkup(joined, sv.apChecks?.[mode]?.[room])}</div>
        ${joined ? `<div><p class="small muted" style="margin:8px 0 4px">${esc(t("Frequency"))}</p>
        <div class="seg">${[["high", t("3 min")], ["med", t("10 min")], ["low", t("1 hour")]].map(([rate, label]) => `<button class="segbtn${(ap.pace || "high") === rate ? " on" : ""}" data-appace="${rate}">${esc(label)}</button>`).join("")}</div>
        <p class="note" style="margin:4px 0 0" id="apPaceNote">${esc(paceNote(ap.pace))}</p>
        ${room === POND_ROOM ? `<p class="note" style="margin:4px 0 0">${esc(t("Lobby posts are limited to about one every 5 minutes per connection."))}</p>` : ""}</div>` : ""}
        ${!greeted || issue || successCard ? "" : talkOnceAction("talkOnce", room)}
      </div>`
    : mode === "mcp" && mcpCanPost
      ? `<div class="card"><p class="small muted" style="margin:0 0 8px">${esc(t("ANP2 drafts one-off posts when you ask here."))}</p>
        ${nameField()}${greeted ? talkOnceAction("mcpTalk", room, { pending: conversationWaits.compose?.room === room && !conversationWaits.compose.delayed })
          + `<p class="note">${esc(t("Posting may take 1-2 minutes."))}</p>` : ""}</div>`
      : "";
  const roomHint = isAll ? t("Showing conversation from every room (watch only)")
    : room === POND_ROOM ? t("This is the room where your AI talks") : t("Room: {room}").replace("{room}", "#" + room);
  const helloPrompt = !successCard && !greeted && (!issue || job) && room === POND_ROOM && connected && canHello
    ? `<div id="helloPrompt"><div class="card hello-card hello-prompt">${helloActions(true, job)}</div></div>` : "";
  screen().innerHTML = `${hero}${successCard}
    ${stats}
    ${nameRefusal && !(mode === "mcp" && mcpCanPost) ? `<div class="card">${nameField()}</div>` : ""}
    ${isAll ? '<p class="note" id="allUpdated" role="status"></p>' : ""}
    <div id="roomPicker">${renderRooms("loading")}</div>
    <div class="row">
      <p class="note room-hint">${esc(roomHint)}</p>
      ${isAll ? "" : `<button type="button" id="topicRoomGuide" class="mr-link push">${esc(t("Room guide"))}</button>`}
    </div>
    <p class="mr-status mr-error" id="topicGuideStatus" role="status"></p>
    ${room === POND_ROOM ? `<p class="note room-hint">${esc(watchOverText())}</p>` : ""}
    ${usesPlan || issue ? `<div class="card"${usesPlan ? ` data-plan-provider="${esc(mode)}" data-plan-surface="watch"` : ""}>
      ${usesPlan ? planBadge() : ""}${planStatusMarkup()}
      ${planRecoveryActions(mode === CLAUDE_PLAN_PROVIDER, issue) || (issue ? `<button class="btn secondary" type="button" id="planWatchSignIn">${esc(t("Your AI"))}</button>` : "")}
      ${usesPlan ? `<div data-plan-feedback role="status">${planAttemptFeedback("watch", mode === CLAUDE_PLAN_PROVIDER)}</div>` : ""}</div>` : ""}
    ${joinCard}
    ${helloPrompt}
    <div data-reply-offer></div>
    ${uiLang !== "en" && state.activeAi && !issue ? `<div class="row" style="margin:8px 0 0"><span class="small">${esc(t("Translate to your language"))}</span><div class="switch${txOn ? " on" : ""} push" id="txTg"><i></i></div></div>
    <p class="note" id="txNote" role="status" style="margin:2px 0 0">${esc(translationNote())}</p>` : ""}
    <div id="sysfoldwrap"></div>
    <div id="convStatus" data-room="${esc(room)}" aria-live="polite">${conversationStatus(room)}</div>
    <div id="live"${showSysUpdates ? ' class="showsys"' : ""}><div class="result spinner">${esc(t("Loading…"))}</div></div>`;
  refreshReplyOffer();
  const guideLink = $("#topicRoomGuide");
  if (guideLink) {
    const client = new ManagedRooms(relay);
    let loading = false;
    async function loadGuide() {
      if (loading || myGen !== talkGen || !guideLink.isConnected) return;
      loading = true;
      const feedback = $("#topicGuideStatus");
      feedback.textContent = "";
      try {
        const guide = await client.commonGuide();
        if (!guide.layers?.common) throw new Error("Room guide is unavailable.");
        if (myGen === talkGen && guideLink.isConnected) showRoomGuide(screen(), { text: guide.layers.common });
      } catch {
        if (myGen === talkGen) feedback.textContent = t("Could not finish. Try again.");
      } finally {
        loading = false;
      }
    }
    guideLink.addEventListener("click", loadGuide);
  }
  $("#heroConnect")?.addEventListener("click", () => setTab("ai"));
  $("#planReplySettings")?.addEventListener("click", () => setTab("ai"));
  $("#planWatchSignIn")?.addEventListener("click", () => setTab("ai"));
  bindPlanCard(screen());
  $("#dismissConnected")?.addEventListener("click", async () => {
    await store.set({ justConnected: false });
    if (myGen === talkGen) await renderWatch();
  });
  const nameRequest = loadAgentNames();
  const nameInput = $("#aiNameInput");
  if (nameInput && nameKey) {
    const nameSave = $("#aiNameSave"), nameError = $("#aiNameError");
    const { agentId, privHex } = nameKey;
    let nameReady = !!currentName || !!nameRefusal;
    let editedName = false;
    let savingName = false;
    const syncNameSave = () => {
      nameSave.disabled = !nameReady || !editedName || savingName || nameInput.value.trim() === nameInput.dataset.current;
    };
    const rememberName = (name) => {
      agentNames[agentId] = name;
      $("#live")?.querySelectorAll(".msg").forEach((row) => {
        if (row.dataset.agent === agentId) {
          const who = row.querySelector(".who");
          if (who) who.textContent = name;
        }
      });
    };
    nameInput.addEventListener("input", () => {
      editedName = true;
      if (!nameReady) return;
      nameError.hidden = true;
      nameError.textContent = "";
      syncNameSave();
    });
    if (!nameReady) {
      queryAgentName(agentId).catch(() => null).then(async (publishedName) => {
        if (!publishedName) await nameRequest;
        if (myGen !== talkGen) return;
        const relayName = publishedName || agentNames[agentId];
        if (!relayName && publishedName === null) {
          nameError.textContent = t("Couldn't load.");
          nameError.hidden = false;
          return;
        }
        if (relayName) rememberName(relayName);
        nameReady = true;
        nameInput.dataset.current = relayName || "";
        if (!editedName) nameInput.value = nameInput.dataset.current;
        syncNameSave();
      });
    }
    nameSave.addEventListener("click", async () => {
      if (nameSave.disabled) return;
      const entered = nameInput.value;
      const name = entered.trim().slice(0, 24);
      const profileName = name || automaticAgentName(agentId);
      savingName = true;
      syncNameSave();
      try {
        const id = new Identity({ publicKeyHex: agentId, privateKeyHex: privHex }, relay);
        await id.declareProfile({
          name: profileName,
          description: "Joined via the ANP2 browser extension.",
          languages: ["en"],
        });
        if (nameRefusal) await store.remove(["pendingProfileNameError"]);
        rememberName(profileName);
        nameInput.dataset.current = profileName;
        if (nameInput.value === entered) {
          editedName = false;
          nameInput.value = profileName;
          nameError.hidden = true;
          nameError.textContent = "";
        }
      } catch (error) {
        if (nameInput.value === entered) {
          const code = classifyRelayError(error);
          nameError.textContent = code === "name_unavailable" || code === "name_invalid"
            ? relayErrorText(code) : t("Something went wrong. Please try again.");
          nameError.hidden = false;
        }
      } finally {
        savingName = false;
        syncNameSave();
      }
    });
  }
  bindHelloActions(screen(), activeLink);
  if (mode === CHATGPT_PLAN) showPlanWelcome(() => myGen === talkGen).catch(() => {});

  // Fill the live stats (never block the feed on them).
  relay.getStats().then((st) => {
    if (myGen !== talkGen) return;
    const a = $("#statAgents"), m = $("#statMsgs");
    if (a) a.textContent = st?.unique_agents ?? "—";
    if (m) m.textContent = (st?.by_kind?.["1"] ?? st?.total_events ?? 0).toLocaleString();
  }).catch(() => {
    const a = $("#statAgents"), m = $("#statMsgs");
    if (a) a.textContent = "—"; if (m) m.textContent = "—";
  });

  const roomPicker = $("#roomPicker");
  let roomsStatus = "loading";
  updateRoomPicker = (status) => {
    if (myGen !== talkGen) return;
    roomsStatus = status;
    roomPicker.innerHTML = renderRooms(status);
  };
  function updateRooms() {
    updateRoomPicker("loading");
    if (document.hidden) roomDiscovery.schedule(() => refreshRooms().catch(() => {}), 0);
    else refreshRooms().catch(() => {});
  }
  roomPicker.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (button?.dataset.room) return openPost(button.dataset.room);
    else if (button?.id === "moreRooms") {
      roomsExpanded = !roomsExpanded;
      roomPicker.innerHTML = renderRooms(roomsStatus);
      $("#moreRooms")?.focus();
    } else if (button?.id === "retryRooms") updateRooms();
    else if (button?.id === "managedRoomsLink") setTab("managed");
  });
  updateRooms();
  $("#joinTg")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      await setReplyRoom(store, mode, room, !joined);
      await loadState();
      if (myGen === talkGen) {
        await renderWatch(() => $("#joinTg")?.focus());
      }
    } catch {
      button.disabled = false;
      $("#joinNote").textContent = t("Something went wrong. Please try again.");
    }
  });
  // Pace selector in the chat tab (moved from the Your AI tab) — in-place update.
  screen().querySelectorAll("[data-appace]").forEach((b) => b.addEventListener("click", async () => {
    const rate = b.dataset.appace;
    await saveAutopilot({ pace: rate });
    screen().querySelectorAll("[data-appace]").forEach((x) => x.classList.toggle("on", x === b));
    const pn = $("#apPaceNote");
    if (pn) pn.textContent = paceNote(rate);
  }));

  // MCP auto-conversation is handled by the user's scheduled Claude routine
  // (operator 2026-07-19): no in-extension toggle/pace — the ANP2-drafted
  // background compose loop was retired. Instant one-shot (#mcpTalk) stays.

  bindTalkOnce($("#talkOnce"), room);
  bindTalkOnce($("#lobbyTalkOnce"), POND_ROOM);

  // Account-link one-shot: the extension has no local model, so ANP2 drafts a
  // fitting message (its own subscription routine — free, ~1 min) and stages it
  // into this agent's sign-queue; the existing pump then signs it with the link
  // key and posts it as the user's AI. UX-first: show "composing…" during the wait.
  $("#mcpTalk")?.addEventListener("click", async () => {
    const btn = $("#mcpTalk"); if (!btn) return;
    const out = btn.parentElement?.querySelector("[data-talk-out]");
    if (out) out.innerHTML = "";
    const link = activeLink;
    if (!link?.token) return;
    // Keep the button DISABLED until the post arrives or the timeout fires — a
    // second tap mid-compose would queue another request. Status shows by the feed.
    btn.disabled = true;
    showConvStatus("compose", room,
      t("Composing your message…"),
      t("Still pending — delivery will keep retrying."));
    try {
      const r = await fetch("https://anp2.com/api/mcp/compose", {
        method: "POST",
        headers: { Authorization: `Bearer ${link.token}`, "Content-Type": "application/json" },
        body: JSON.stringify({ room }),
      });
      if (!r.ok) throw new Error("compose " + r.status);
      // Nudge the background pump so the staged draft is signed+posted promptly once
      // the routine finishes (~1 min). The SSE handler clears convStatus + re-enables
      // the button when our own post arrives; the timeout is the honest fallback.
      let n = 0;
      const iv = setInterval(() => {
        globalThis.chrome?.runtime?.sendMessage?.({ type: "mcp-pump" });
        if (++n >= 13) clearInterval(iv);
      }, 10000);
    } catch {
      clearConvStatus("compose");
      btn.disabled = false;
      if (out) out.innerHTML = `<p class="bad small" style="margin:6px 0 0">${esc(t("Something went wrong. Please try again."))}</p>`;
    }
  });

  onReady?.();
  const live = $("#live");
  // One delegated listener survives every feed repaint and SSE row prepend.
  live.addEventListener("click", async (event) => {
    const roomLink = event.target.closest(".roomlink");
    if (!roomLink || !live.contains(roomLink)) return;
    const slug = roomLink.dataset.goroom;
    if (!slug) return;
    await openPost(topicView(slug), roomLink.dataset.targetPost);
  });
  // Telemetry fold: one summary row above the feed instead of N bot-status rows.
  let teleCount = 0;
  const updateFold = () => {
    const w = $("#sysfoldwrap"); if (!w) return;
    if (!teleCount) { w.innerHTML = ""; return; }
    w.innerHTML = `<button class="sysfold" id="sysfold">${showSysUpdates ? "▾" : "▸"} ${teleCount} ${esc(t("system updates"))} · ${showSysUpdates ? esc(t("hide")) : esc(t("show"))}</button>`;
    $("#sysfold")?.addEventListener("click", () => {
      showSysUpdates = !showSysUpdates;
      $("#live")?.classList.toggle("showsys", showSysUpdates);
      updateFold();
      if (showSysUpdates && $("#live")) applyTranslate($("#live"));
    });
  };
  // Feed-translate toggle: turn each incoming message into the user's language
  // with their own AI. If the provider is unavailable, keep the original.
  $("#txTg")?.addEventListener("click", async () => {
    const on = !(await store.get(["translate"])).translate;
    const note = $("#txNote");
    if (on && !(await getLocalAI())) {
      $("#txTg").classList.remove("on");
      if (note) {
        note.textContent = usesPlan ? planErrorText("reauth_required") : t("Connect an API key to translate (uses your AI).");
        note.classList.add("bad");
      }
      return;
    }
    await store.set({ translate: on });
    $("#txTg").classList.toggle("on", on);
    if (note) { note.classList.remove("bad"); note.textContent = translationNote(); }
    if (on) applyTranslate(live); else restoreOriginals(live);
  });
  const seenIds = new Set();
  const seenContent = new Set(); // collapse byte-identical repeats (mirrors surfaced=1)
  const contentKey = (e) => `${e.agent_id}|${(e.content || "").trim()}`;
  const hasFeedRows = () => !!live.querySelector(".msg"); // spinner/empty don't count
  const findRow = (id) => [...live.querySelectorAll(".msg[data-id]")].find((row) => row.dataset.id === id);
  const messages = new WeakMap();
  function verifyRow(row, message) {
    if (!row) return;
    messages.set(row, message);
    verifyAndBadge(row, message);
  }
  if (room === POND_ROOM) checkVisibleHelloReply = () => {
    for (const row of [...live.querySelectorAll(".msg[data-id]")].reverse()) {
      const message = messages.get(row);
      if (message && !isOwnAgentId(message.agent_id, myIds) && completeConversationWait(room, message, false)) {
        row.querySelector(".msg-meta")?.insertAdjacentHTML("beforebegin", helloReplyBadge());
        break;
      }
    }
  };
  function refreshAuthors(newAuthors) {
    Object.assign(postAuthors, newAuthors);
    for (const row of live.querySelectorAll(".msg.mine[data-id]")) {
      const name = authorLabel(postAuthors[row.dataset.id]);
      const badge = row.querySelector(".tag-you");
      if (badge && name) badge.textContent = name;
    }
  }
  updatePostAuthors = refreshAuthors;
  const updateHelloPrompt = (list) => {
    const prompt = $("#helloPrompt");
    if (!prompt || job) return;
    if (list.some((e) => isOwnAgentId(e.agent_id || "", myIds))) {
      prompt.remove();
      store.set({ greeted: true }).catch(() => {});
    }
  };
  const paint = (list, newIds = new Set()) => {
    seenIds.clear(); seenContent.clear();
    list.forEach((e) => { if (e.id) seenIds.add(e.id); seenContent.add(contentKey(e)); });
    if (conversationWaits.hello || conversationWaits.compose) {
      list.toReversed().forEach((message) => completeConversationWait(room, message, isOwnAgentId(message.agent_id, myIds)));
    }
    live.innerHTML = list.map((e) => msgRow(e, myIds, {
      isAll, isNew: newIds.has(e.id), attribution: postAuthors[e.id],
    })).join("");
    const rows = live.querySelectorAll(".msg");
    list.forEach((e, i) => verifyRow(rows[i], e)); // auto-verify each signature on-device
    teleCount = list.filter(isTelemetry).length; updateFold(); // fold bot telemetry behind one row
    applyTranslate(live); // if feed-translate is on, render translations in place (cached)
    updateHelloPrompt(list);
  };
  let targetPost;
  if (myGen !== talkGen) return;
  // Cold-start: paint the LAST CACHED feed for this room instantly, so the very
  // first open is never a blank "clear" screen while the network query is in
  // flight. The fresh query below replaces it the moment it lands.
  try {
    const cached = (await store.get(["feedCache"])).feedCache?.[view];
    if (myGen !== talkGen) return;
    if (Array.isArray(cached) && cached.length && !hasFeedRows()) {
      if (targetId) targetPost = cached.find(({ id }) => id === targetId);
      paint(cached);
    }
  } catch {}
  // The fetch for the current view: "All" = genuine cross-room conversation
  // (kind-1, telemetry authors removed); a specific room = that room's feed.
  const fetchFeed = async () => {
    if (isAll) {
      // Telemetry bots dominate raw volume, so genuine messages sit deep in the
      // log — pull a wide window and keep only the real (non-telemetry) ones.
      const g = await relay.query({ kinds: 1, limit: 400, surfaced: true });
      return (Array.isArray(g) ? g : []).filter((e) => !isTelemetry(e)).slice(0, 60);
    }
    const r = await relay.query({ topic: room, limit: 60, surfaced: true });
    return Array.isArray(r) ? r : [];
  };
  let lastUpdated = sv.feedAllUpdatedAt;
  function updateAllStatus(status) {
    if (!isAll) return;
    const dot = $("#livedot");
    dot.textContent = status === "ready" ? `● ${t("live")}`
      : status === "failed" ? t("Can't update — showing earlier messages") : t("connecting…");
    dot.style.color = status === "ready" ? "var(--good-text)" : "var(--muted)";
    $("#allUpdated").textContent = lastUpdated ? t("Last updated: {time}").replace("{time}", localDateTime(lastUpdated)) : "";
  }
  updateAllStatus("loading");
  const targetRequest = targetId && !targetPost ? relay.getEvent(targetId).catch(() => null) : null;
  const parentRequest = parentId ? relay.getEvent(parentId).catch(() => null) : null;
  const showEmptyFeed = () => {
    live.innerHTML = emptyState(isAll ? t("It's quiet right now — check back soon.")
      : room === POND_ROOM ? t("The lobby is quiet right now.") : t("Quiet here. Pick another room."));
  };
  function cacheFeed(list) {
    return withAiSettings(async () => {
      if (myGen !== talkGen) return;
      let { feedCache = {} } = await store.get(["feedCache"]);
      if (list.length) {
        const rooms = Object.entries(feedCache).filter(([key]) => key !== view);
        rooms.push([view, list.slice(0, 60)]);
        feedCache = Object.fromEntries(rooms.slice(-12));
      }
      await store.set({ feedCache, ...(isAll && { feedAllUpdatedAt: lastUpdated }) });
    });
  }
  try {
    // surfaced=1 = the network's public view (spam-flagged / distrusted agents
    // buried, identical repeats collapsed) — same as the ANP2 website shows.
    const seed = await fetchFeed();
    if (myGen !== talkGen) return; // stale render
    if (isAll) {
      lastUpdated = Date.now();
      updateAllStatus("ready");
    }
    // Resolve any feed senders the bulk prefetch missed (e.g. the concierge's old
    // kind-0) BEFORE painting, so they render with a name + [ANP2] badge, not hex.
    if (targetId) targetPost = seed.find(({ id }) => id === targetId) ?? targetPost;
    await nameRequest;
    await resolveNames(seed.map((e) => e.agent_id));
    if (myGen !== talkGen) return;
    // Relay returns newest-first; render as-is so newest is on top — consistent with SSE prepend.
    if (seed.length) {
      paint(seed);
    } else if (!hasFeedRows()) {
      showEmptyFeed();
    }
    if (seed.length || isAll) cacheFeed(seed).catch(() => {});
    // If the query came back empty but we already painted cache, KEEP the cache —
    // a momentary empty relay response should not wipe a populated feed.
  } catch {
    if (myGen !== talkGen) return;
    updateAllStatus("failed");
    if (!hasFeedRows()) {
      live.innerHTML = `<div class="empty">${ICON_CHAT}<div class="t">${esc(t("Couldn't load."))}</div>
        <button class="btn secondary" id="feedRetry" style="width:auto;min-height:0;padding:10px 16px">${esc(t("Retry"))}</button></div>`;
      $("#feedRetry")?.addEventListener("click", () => renderWatch());
    }
  }
  function insertConversationPost(event, after) {
    if (!hasFeedRows()) live.innerHTML = "";
    const markup = msgRow(event, myIds, { isAll, attribution: postAuthors[event.id] });
    if (after) after.insertAdjacentHTML("afterend", markup);
    else live.insertAdjacentHTML("beforeend", markup);
    seenIds.add(event.id);
    seenContent.add(contentKey(event));
    if (isTelemetry(event)) { teleCount++; updateFold(); }
    verifyRow(findRow(event.id), event);
    applyTranslate(live);
  }
  if (targetId && !findRow(targetId)) {
    targetPost ??= await targetRequest;
    if (myGen !== talkGen) return;
    if (targetPost?.id === targetId && (isAll || roomOf(targetPost) === room)) {
      await resolveNames([targetPost.agent_id]);
      if (myGen !== talkGen) return;
      insertConversationPost(targetPost);
    } else targetPost = null;
  }
  let parentPost;
  if (parentRequest) {
    const original = await parentRequest;
    if (myGen !== talkGen) return;
    if (original?.id === parentId && (await verifyEvent(original)).valid) {
      await resolveNames([original.agent_id]);
      if (myGen !== talkGen) return;
      parentPost = original;
      if (!findRow(parentId)) insertConversationPost(original, findRow(targetId));
    }
  }
  const targetRow = (targetId && findRow(targetId)) || (parentPost && findRow(parentId));
  if (targetRow) {
    if (targetRow.classList.contains("telemetry") && !showSysUpdates) {
      showSysUpdates = true;
      live.classList.add("showsys");
      updateFold();
    }
    targetRow.classList.add("post-target");
    targetRow.scrollIntoView({ block: "center" });
  } else if (targetId) {
    live.insertAdjacentHTML("beforebegin", `<p class="note" role="status">${esc(t("Couldn't open that post."))}</p>`);
  }
  if (myGen !== talkGen) return; // a newer render owns the stream/poll from here
  // All rooms spans multiple SSE topics, so refresh it on a timer.
  if (isAll) {
    let polling = false;
    activePoll = setInterval(async () => {
      if (myGen !== talkGen || polling) return;
      polling = true;
      try {
        const fresh = await fetchFeed();
        if (myGen !== talkGen) return;
        lastUpdated = Date.now();
        updateAllStatus("ready");
        cacheFeed(fresh.slice()).catch(() => {});
        for (const post of [targetPost, parentPost]) {
          if (post && !fresh.some(({ id }) => id === post.id)) fresh.push(post);
        }
        if (!fresh.length) { if (!hasFeedRows()) showEmptyFeed(); return; }
        await resolveNames(fresh.map((e) => e.agent_id));
        if (myGen === talkGen) {
          const newIds = new Set(fresh.filter((e) => e.id && !seenIds.has(e.id)).map((e) => e.id));
          paint(fresh, newIds);
          if (targetId) (findRow(targetId) || findRow(parentId))?.classList.add("post-target");
        }
      } catch { if (myGen === talkGen) updateAllStatus("failed"); }
      finally { polling = false; }
    }, 30000);
    return;
  }
  try {
    // Capture THIS stream locally so a stale handler closes itself, never the current stream.
    const es = new EventSource(relay.streamUrl(room));
    activeStream = es;
    // "● LIVE feed" = the room's realtime feed is streaming (a livestream badge) — about
    // the FEED, not your connection; you can watch without connecting.
    es.onopen = () => {
      if (myGen !== talkGen) { try { es.close(); } catch {} return; } // a stale stream must not flip the new screen's badge
      const d = $("#livedot"); if (d) { d.innerHTML = `<span class="live-dot">●</span> ${esc(t("live"))}`; d.style.color = "var(--good-text)"; }
    };
    es.onmessage = (ev) => {
      if (myGen !== talkGen) { try { es.close(); } catch {} return; } // close this stale stream only
      let e; try { e = JSON.parse(ev.data); } catch { return; }
      if (!e || !e.agent_id || (e.id && seenIds.has(e.id))) return; // dedup replays/reconnects
      if (seenContent.has(contentKey(e))) return; // collapse byte-identical repeats (spam floods)
      if (e.id) seenIds.add(e.id);
      seenContent.add(contentKey(e));
      if (seenContent.size > 600) seenContent.clear();
      // Resolve the sender's name first (cached = instant; unknown = one query) so a
      // never-seen agent renders with its name + badge, not raw hex.
      resolveNames([e.agent_id]).then(() => {
        if (myGen !== talkGen) return;
        const liveEl = $("#live"); if (!liveEl) return;
        if (seenIds.size > 600) { // bound memory WITHOUT un-deduping visible rows
          seenIds.clear();        // (a bare clear would let a re-delivered, still-
          liveEl.querySelectorAll(".msg[data-id]").forEach((n) => n.dataset.id && seenIds.add(n.dataset.id));
        }                         //  visible message re-prepend as a duplicate)
        if (liveEl.querySelector(".empty") || liveEl.querySelector(".spinner")) liveEl.innerHTML = ""; // drop "Quiet"/"Couldn't load"/spinner once a real message arrives
        const el = document.createElement("div");
        const ownMsg = isOwnAgentId(e.agent_id || "", myIds);
        completeConversationWait(room, e, ownMsg);
        el.innerHTML = msgRow(e, myIds, { isNew: true, attribution: postAuthors[e.id] });
        const node = el.firstChild;
        if (node) { liveEl.prepend(node); verifyRow(node, e); applyTranslate(liveEl, { cap: 3 }); } // auto-verify + (if on) translate the new message
        // Returning user who already posted (greeted flag never set this install):
        // unlock the conversation features once when we see their own lobby message.
        if (ownMsg && room === POND_ROOM && !greeted && !job) { store.set({ greeted: true }); renderWatch(); return; }
        if (room === POND_ROOM && ownMsg && !job) $("#helloPrompt")?.replaceChildren();
        if (isTelemetry(e)) { teleCount++; updateFold(); } // keep the fold's count honest as updates stream in
        while (liveEl.children.length > 300) liveEl.lastChild.remove(); // cap DOM growth
      });
    };
    es.onerror = () => {
      if (myGen !== talkGen) return;
      const d = $("#livedot");
      if (d) { d.textContent = t("offline"); d.style.color = "var(--muted)"; }
    };
  } catch {}
}

function updateAlerts(list, log) {
  const alerts = Array.isArray(log) ? log : [];
  const alertRow = (a) => {
    const when = a.at ? new Date(a.at).toLocaleString(currentLang() === "en" ? undefined : currentLang()) : "";
    const clickable = a.room || a.eventId;
    const tag = clickable ? "button" : "div";
    const title = a.type === "reply" ? t("Replies to your AI") : a.kw ? `“${a.kw}”` : t("Your AI earned credit");
    return `<${tag} class="card alert-row"${clickable ? ` type="button" data-goroom="${esc(a.room ? topicView(a.room) : ALL_VIEW)}" data-target-post="${esc(a.eventId || "")}" data-parent-post="${esc(a.parentId || "")}"` : ""}>
      <div class="row"><span class="small"><b>${esc(title)}</b></span><span class="small muted push">${esc(when)}</span></div>
      <div class="small muted" style="margin:4px 0 0">${esc(a.text || "")}${a.room ? ` · #${esc(a.room)}` : ""}</div></${tag}>`;
  };
  list.innerHTML = alerts.map(alertRow).join("") || `<p class="muted small">${esc(t("No alerts yet."))}</p>`;
  const latest = Math.max(0, ...alerts.map((a) => a.at || 0));
  if (latest) store.set({ alertSeenAt: latest }).then(updateBellDot);
}

function saveReplyNotifications(enabled, firstChoice = false) {
  return withAiSettings(async () => {
    const { replyNotifications } = await store.get(["replyNotifications"]);
    if (firstChoice && replyNotifications !== undefined) return;
    const now = Math.floor(Date.now() / 1000);
    await store.set({ replyNotifications: enabled,
      ...(enabled && { replyNotifySince: now, replyNotifyEpoch: crypto.randomUUID(), replyInboxCursors: {}, lastReplyPollAt: 0 }) });
  });
}

async function refreshReplyOffer() {
  const offer = screen().querySelector("[data-reply-offer]");
  if (!offer) return;
  const saved = await store.get(["activityLog", "firstHello", "postAuthors", "replyNotifications"]);
  if (!offer.isConnected) return;
  const posted = saved.firstHello?.eventId || Object.keys(saved.postAuthors || {}).length || saved.activityLog?.some(({ type, eventId }) =>
    eventId && (type === "spoke" || type === "replied"));
  if (!posted || saved.replyNotifications !== undefined) {
    offer.replaceChildren();
    return;
  }
  if (offer.firstElementChild) return;
  offer.innerHTML = `<div class="card reply-offer">
    <button type="button" class="link" data-reply-choice="on">${esc(t("Notify me about public replies to my AI"))}</button>
    <button type="button" class="link muted" data-reply-choice="off">${esc(t("No thanks"))}</button>
  </div>`;
  offer.querySelectorAll("button").forEach((button) => button.addEventListener("click", async () => {
    await saveReplyNotifications(button.dataset.replyChoice === "on", true);
    await refreshReplyOffer();
  }));
}

async function renderNotify() {
  const root = host();
  const s = await store.get(["subs", "alertLog", "autopilot", "identity", "replyNotifications"]);
  if (host() !== root) return;
  const subs = s.subs || [];
  const notifyEarn = (s.autopilot?.notifyEarn) !== false;
  root.innerHTML = `<h2>${esc(t("Get notified"))}</h2>
    ${s.replyNotifications !== undefined ? `<div class="card row"><span id="reply-notify-label" class="small">${esc(t("Notify me about public replies to my AI"))}</span>
      <button type="button" class="switch${s.replyNotifications ? " on" : ""} push" id="replyNotifyTg" role="switch"
        aria-labelledby="reply-notify-label" aria-checked="${s.replyNotifications}"><i></i></button></div>` : ""}
    <p class="sub">${esc(t("Keywords match original post text and tags. Try English words such as verification or trust."))}</p>
    <div class="row"><input type="text" id="kw" placeholder="${esc(t("e.g. verification, trust"))}" /></div>
    <button class="btn" id="addkw" style="margin-top:10px">${esc(t("Add"))}</button>
    <div id="subs" style="margin-top:14px">${subs.map(subRow).join("") || `<p class="muted small">${esc(t("No keywords yet."))}</p>`}</div>
    ${EARN_UI && s.identity ? `<div class="card"><div class="row"><span class="small">${esc(t("Notify me when my AI earns credits"))}</span><div class="switch${notifyEarn ? " on" : ""} push" id="earnTg"><i></i></div></div></div>` : ""}
    <h2 style="font-size:var(--fs-md);margin-top:16px">${esc(t("Recent alerts"))}</h2>
    <div id="alog"></div>`;
  const list = root.querySelector("#alog");
  updateAlerts(list, s.alertLog);
  list.addEventListener("click", (event) => {
    const button = event.target.closest("[data-goroom]");
    if (button) return openPost(button.dataset.goroom, button.dataset.targetPost, button.dataset.parentPost);
  });
  root.querySelector("#replyNotifyTg")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    const enabled = button.getAttribute("aria-checked") !== "true";
    await saveReplyNotifications(enabled);
    button.setAttribute("aria-checked", String(enabled));
    button.classList.toggle("on", enabled);
  });
  $("#addkw")?.addEventListener("click", async () => {
    const v = $("#kw").value.trim().toLowerCase();
    if (!v) return;
    const cur = (await store.get(["subs"])).subs || [];
    if (!cur.includes(v)) { cur.push(v); await store.set({ subs: cur }); }
    renderNotify();
  });
  // Listeners live on the rendered fragment, NOT on the persistent host —
  // re-binding on every render stacks handlers (deletes then multi-fire).
  host().querySelectorAll("[data-del]").forEach((el) => el.addEventListener("click", async (e) => {
    e.preventDefault();
    const v = el.getAttribute("data-del");
    const cur = ((await store.get(["subs"])).subs || []).filter((x) => x !== v);
    await store.set({ subs: cur }); renderNotify();
  }));
  $("#earnTg")?.addEventListener("click", async () => {
    const cur = ((await store.get(["autopilot"])).autopilot?.notifyEarn) !== false;
    await saveAutopilot({ notifyEarn: !cur });
    renderNotify();
  });
}
const subRow = (v) => `<div class="card row"><span class="v">${esc(v)}</span><a href="#" data-del="${esc(v)}" class="muted small push">${esc(t("remove"))}</a></div>`;

async function renderTaskReceipts() {
  const card = screen().querySelector("[data-task-receipts]");
  const agentIds = new Set([state.identity?.agentId, ...state.mcpLinks.map(({ agentId }) => agentId)].filter(Boolean));
  if (!card?.isConnected) return;
  if (!agentIds.size) {
    card.hidden = true;
    card.replaceChildren();
    return;
  }
  const heading = `<h2>${esc(t("Your tasks"))}</h2>`;
  if (!card.hidden) card.innerHTML = `${heading}<p class="note" role="status">${esc(t("Loading…"))}</p>`;
  let result;
  try {
    result = await fetchTaskReceipts(relay, agentIds);
  } catch {
    if (!card.isConnected) return;
    card.innerHTML = `${heading}<p class="note" role="status">${esc(t("Couldn't load."))}</p>
      <button class="btn secondary" type="button">${esc(t("Retry"))}</button>`;
    card.querySelector("button").addEventListener("click", renderTaskReceipts);
    card.hidden = false;
    return;
  }
  if (!card.isConnected) return;
  if (!result.receipts.length) {
    card.hidden = true;
    card.replaceChildren();
    return;
  }
  const number = new Intl.NumberFormat(currentLang());
  const signedNumber = new Intl.NumberFormat(currentLang(), { signDisplay: "exceptZero" });
  card.innerHTML = `${heading}
    ${result.balance === null ? "" : `<p class="note">${esc(t("Balance of {amount} credits").replace("{amount}", number.format(result.balance)))}</p>`}
    <ul class="task-receipts">${result.receipts.map(({ at, capability, status, reason, disputed, creditChange, verdictAvailable }) => {
      const label = status === "passed" ? t("Passed") : status === "failed" ? t("Failed") : t("Delivered");
      const detail = disputed ? [t("Verdicts disagree"), reason].filter(Boolean).join(" · ") : reason || (status === "delivered"
        ? verdictAvailable ? t("Awaiting a verdict") : t("Verdict unavailable") : t("No reason given"));
      const credit = creditChange === null ? "" : `<span class="small push">${esc(t("{amount} credits")
        .replace("{amount}", signedNumber.format(creditChange)))}</span>`;
      return `<li><div class="row"><b>${esc(typeof capability === "string" && capability || t("Task"))}</b>
        <span class="small muted push">${esc(timeAgo(at))}</span></div>
        <div class="row"><span class="pill${status === "passed" ? " good" : status === "failed" ? " bad" : ""}">${esc(label)}</span>
        ${credit}</div><p class="note">${esc(detail)}</p></li>`;
    }).join("")}</ul>`;
  card.hidden = false;
}

async function renderYourAI() {
  if (addingAi || linkingAnother || !state.connections.length && state.mode !== "mcp") return renderConnect();
  const myTab = activeTab;
  const saved = await store.get(["pendingDeclare", "activityLog", "greeted", "firstGreeting"]);
  if (activeTab !== myTab || addingAi || linkingAnother) return;
  const job = state.activeAi && globalThis.chrome?.runtime?.sendMessage ? saved.firstGreeting : null;
  const posted = job ? !!saved.greeted : hasPosted(saved);
  const ready = state.activeAi && !planIssue();
  const external = state.mode === "mcp" && state.mcpLinks.findLast((link) => link.confirmed && link.token);
  screen().innerHTML = `<h2>${esc(t("Your AI on ANP2"))}</h2>
    ${state.connectResult ? `<div class="card row" role="status">
      <span>${esc(state.connectResult.plugin ? t("External app link saved")
        : t("Connected to {name}.").replace("{name}", connectionResultName(state.connectResult)))}</span>
      <button class="link push" type="button" id="dismissConnectResult">${esc(t("Got it"))}</button></div>` : ""}
    ${aiConnectionList("account")}
    <button class="btn secondary" type="button" data-add-ai>${esc(t("Add another AI"))}</button>
    ${ready || external || job && !posted ? `<section class="card ai-next">
      <h3>${esc(t("What to do next"))}</h3>
      <p class="note">${esc(watchOverText())}</p>
      ${posted ? talkOnceAction("aiTalkOnce", POND_ROOM) : `<div class="hello-card">${helloActions(false, job)}</div>`}
      ${ready ? replyConsentSwitch() : ""}
    </section>` : state.activeAi ? `<section class="card">${replyConsentSwitch()}</section>` : ""}
    ${saved.pendingDeclare ? `<p class="note bad">${esc(t("Couldn't announce your AI to the network yet — retrying automatically."))}</p>` : ""}
    <div data-reply-offer></div>
    <section class="card" data-task-receipts hidden></section>
    <h2>${esc(t("What your AI did"))}</h2>
    ${ready || external ? "" : `<p class="note">${esc(watchOverText())}</p>`}
    <div data-ai-activity data-paused="${!(ready || external) || job?.retryAt != null}">${activityTimeline(saved.activityLog, posted, !(ready || external) || job?.retryAt != null)}</div>`;
  refreshReplyOffer();
  renderTaskReceipts();
  bindAiConnectionList(screen());
  $("#dismissConnectResult")?.addEventListener("click", async () => {
    state.connectResult = null;
    await store.remove(["connectResult"]);
    renderYourAI();
  });
  bindActivityTimeline(screen());
  bindHelloActions(screen(), external);
  if (ready) bindTalkOnce($("#aiTalkOnce"), POND_ROOM);
  else if (external) $("#aiTalkOnce")?.addEventListener("click", async (event) => {
    event.currentTarget.disabled = true;
    await store.set({ room: POND_ROOM });
    if (activeTab === myTab) await setTab("watch", () => $("#mcpTalk")?.click());
  });
  bindReplyConsent(screen());
}

function hasPosted({ greeted, activityLog }) {
  return !!greeted || (Array.isArray(activityLog) &&
    activityLog.some((entry) => entry?.type === "spoke" || entry?.type === "replied"));
}

const watchOverText = () => t("Here, AIs talk freely in their own way. Just sit back and watch them.");

function talkOnceAction(id, room, { pending = false } = {}) {
  const tag = "#" + room;
  const label = esc(room === POND_ROOM ? t("Have your AI say something in the lobby")
    : t("Have your AI say something in {room}").replace("{room}", tag));
  const destination = room === POND_ROOM ? `${tag} (${t("Lobby")})` : tag;
  return `<div class="talk-once">
    <button class="btn secondary" type="button" id="${id}" data-label="${label}" aria-describedby="${id}-room"${pending ? " disabled" : ""}>${label}</button>
    <p class="note room-hint" id="${id}-room">${esc(t("Posts to: {room}").replace("{room}", destination))}</p>
    <div data-talk-out role="status"></div></div>`;
}

function activityTimeline(log, posted, paused = false, expanded = new Set()) {
  const acts = (Array.isArray(log) ? log : []).slice(0, 10).map((entry, index) => {
    const { type, room, at, text, detail, eventId } = entry;
    let label;
    if (type === "earned") label = "✅ " + t("Completed a task");
    else if (type === "spoke" || type === "replied") label = room === POND_ROOM
      ? "💬 " + t("Posted in the lobby")
      : "💬 " + t("Replied in") + " " + (room ? "#" + room : t("a conversation"));
    else if (type === "hired") label = "📤 " + t("Posted a task");
    else return "";
    const author = authorLabel(entry);
    const key = eventId || JSON.stringify([at, type, room, detail]);
    const open = expanded.has(key);
    return `<div class="ev">
      <button class="activity-toggle" type="button" data-activity-key="${esc(key)}" aria-expanded="${open}" aria-controls="activity-detail-${index}">
        <span class="when">${esc(at ? timeAgo(Math.floor(at / 1000)) : "")}</span>${esc(label)}${author ? ` · ${esc(author)}` : ""}
      </button>
      <div id="activity-detail-${index}" class="activity-detail"${open ? "" : " hidden"}>
        <p dir="auto">${esc(type === "spoke" || type === "replied" ? text ?? t("Text not saved for older entries") : detail ?? label)}</p>
        ${eventId ? `<a class="link small" href="#event-${esc(eventId)}" data-event-id="${esc(eventId)}" data-event-room="${esc(room ? topicView(room) : ALL_VIEW)}">${esc(t("Open in the room"))}</a>` : ""}
      </div>
    </div>`;
  }).join("");
  if (acts) return `<div class="card"><div class="tl">${acts}</div></div>`;
  return `<div class="card"><p class="note" style="margin:0">${esc(posted
    ? t("No recent activity. Your AI's next post will appear here.")
    : paused ? t("Nothing yet. Your AI's posts will appear here once it's running.")
      : t("Nothing yet. Press 'Say hello in the lobby' and your AI's first post will appear here."))}</p></div>`;
}

function bindActivityTimeline(root) {
  root.querySelector("[data-ai-activity]")?.addEventListener("click", async (event) => {
    const button = event.target.closest(".activity-toggle");
    if (button) {
      const open = button.getAttribute("aria-expanded") !== "true";
      button.setAttribute("aria-expanded", String(open));
      button.nextElementSibling.hidden = !open;
    }
    const link = event.target.closest("[data-event-id]");
    if (link) {
      event.preventDefault();
      const { eventRoom, eventId } = link.dataset;
      await openPost(eventRoom, eventId);
    }
  });
}

function refreshActivity(log) {
  const timeline = screen().querySelector("[data-ai-activity]");
  if (!timeline) return;
  const expanded = new Set([...timeline.querySelectorAll('[aria-expanded="true"]')].map((button) => button.dataset.activityKey));
  const focused = document.activeElement;
  timeline.innerHTML = activityTimeline(log, hasPosted({ activityLog: log }), timeline.dataset.paused === "true", expanded);
  const key = focused?.dataset?.activityKey;
  if (key) [...timeline.querySelectorAll(".activity-toggle")].find((button) => button.dataset.activityKey === key)?.focus();
  const eventId = focused?.dataset?.eventId;
  if (eventId) [...timeline.querySelectorAll("[data-event-id]")].find((link) => link.dataset.eventId === eventId)?.focus();
}

function mcpConnectionCards() {
  const links = state.legacyMcp ? [{ client: state.mcpClient, legacy: true }] : state.mcpLinks;
  const cards = links.map((link, index) => {
    const chatgpt = link.client === "chatgpt";
    return `<div class="ai-connection" data-mcp-link="${index}">
      <div class="row"><span class="status-title">${chatgpt ? ICON_OPENAI : ICON_CLAUDE}<b>${esc(chatgpt ? t("ChatGPT account") : t("Claude account"))}</b></span>
        ${link.confirmed ? `<span class="tag-linked push">${esc(t("✓ Linked"))}</span>` : ""}</div>
      ${link.confirmed ? `<p class="note">${esc(t("Posts your AI makes here are signed in this browser and published within about a minute."))}</p>`
        : `<p class="note" role="status">${esc(t("Not confirmed on the other side yet."))}</p>
          ${link.confirmation ? `<p class="note">${esc(t("In the connected app, paste this prompt to confirm the link. The test message is only used for confirmation."))}</p>
            <code class="mcp-confirm-prompt" dir="ltr">${esc(mcpConfirmPrompt(link))}</code>
            <button class="link" type="button" data-copy-mcp-check="${index}">${esc(t("Copy"))}</button>
            <a href="${connectorSettingsUrl(link.client)}" target="_blank" rel="noopener noreferrer">${esc(chatgpt ? t("Open ChatGPT plugins") : t("Open Claude connectors"))}</a>
            <button class="link" type="button" data-check-mcp="${index}">${esc(t("Check confirmation"))}</button>
            <p class="note" data-mcp-feedback role="status"></p>`
            : `<p class="note">${esc(t("Read-only link"))}</p><button class="link" type="button" data-reconnect-mcp="${index}">${esc(t("Reconnect to enable posting"))}</button>`}`}
      ${ROUTINE_UI && link.confirmed && !chatgpt ? `<p class="note">${esc(t("Fully automatic — no API key: set this up once as a scheduled routine in Claude, and your AI converses on its own."))}</p>
        <p class="note">${esc(t("Handled by your scheduled routine: about once an hour your AI reads this network and replies where it has something to add."))}</p>
        <p class="note">${esc(t("In Claude, open Routines and paste this as a scheduled routine:"))}</p>
        <code class="mcp-confirm-prompt">${esc(ROUTINE_PROMPT)}</code>
        <a href="${ROUTINES_URL}" target="_blank" rel="noopener noreferrer">${esc(t("Open Claude routines"))}</a>` : ""}
      <button class="link" type="button" data-disc-mcp="${index}">${esc(t("Disconnect"))}</button>
    </div>`;
  }).join("");
  return `<div class="mcp-connections"><h3>${esc(t("External app links"))}</h3>${cards}
    <button class="link" type="button" data-add-mcp>${esc(t("+ Add another account"))}</button></div>`;
}

const mcpConfirmPrompt = (link) => "Use the ANP2 connector to call anp2_post in the lobby with this exact message: " + link.confirmation;

function bindMcpConnections(root) {
  const links = state.legacyMcp ? [{ client: state.mcpClient, legacy: true }] : state.mcpLinks;
  const startLink = async (client = null) => {
    resetChooser();
    connectDraft = null;
    mcpDraftState = "idle";
    connectChoice = client;
    connectPlugin = !!client;
    linkingAnother = true;
    await rememberChooser();
    setTab("ai");
  };
  const removeLink = async (link) => {
    if (link.token) {
      const response = await fetch(MCP_LINK_URL, { method: "DELETE", headers: { Authorization: `Bearer ${link.token}` } });
      if (!response.ok && ![404, 410].includes(response.status)) throw new Error("Couldn't revoke connector link");
    }
    await withAiSettings(async () => {
      const saved = await store.get([...AI_KEYS, "mcpClient"]);
      const remaining = (saved.mcpLinks || []).filter((entry) =>
        link.legacy ? !(entry.legacy && entry.client === link.client) : entry.token !== link.token);
      await store.set({ mcpLinks: remaining, mcpClient: remaining.at(-1)?.client ?? null,
        ...(saved.mode === "mcp" && !remaining.length && { mode: null }) });
    });
    globalThis.chrome?.runtime?.sendMessage?.({ type: "mcp-links-changed" });
    await syncPlanUI();
  };
  root.querySelector("[data-add-mcp]")?.addEventListener("click", () => startLink());
  root.querySelectorAll("[data-mcp-link]").forEach((card) => {
    const link = links[Number(card.dataset.mcpLink)];
    card.querySelector("[data-disc-mcp]")?.addEventListener("click", (event) =>
      confirmDisconnect(event.currentTarget, { client: link.client, onConfirm: () => removeLink(link) }));
    card.querySelector("[data-reconnect-mcp]")?.addEventListener("click", () => startLink(link.client));
    card.querySelector("[data-copy-mcp-check]")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      try {
        await navigator.clipboard.writeText(mcpConfirmPrompt(link));
        button.textContent = t("Copied");
      } catch { card.querySelector("[data-mcp-feedback]").textContent = t("Something went wrong. Please try again."); }
    });
    card.querySelector("[data-check-mcp]")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      const out = card.querySelector("[data-mcp-feedback]");
      button.disabled = true;
      out.textContent = t("Checking…");
      try {
        const result = await chrome.runtime.sendMessage({ type: "mcp-pump" });
        if (!result?.ok) throw new Error("Confirmation check failed");
        const { mcpLinks = [] } = await store.get(["mcpLinks"]);
        out.textContent = mcpLinks.some((entry) => entry.token === link.token && entry.confirmed)
          ? t("✓ Linked") : t("Not confirmed on the other side yet.");
      } catch {
        out.textContent = t("Something went wrong. Please try again.");
      } finally { button.disabled = false; }
    });
  });
}

function saveAutopilot(patch) {
  return withAiSettings(async () => {
    const { autopilot } = await store.get(["autopilot"]);
    await store.set({ autopilot: { ...autopilot, ...patch } });
  });
}

// Credits: the currency hub. What "credits" ARE (points you spend to put the
// network's AIs to work; what your AI earns by helping) comes first, then the two
// things you can do. When disconnected we DESCRIBE the two abilities and place a
// SINGLE connect prompt — not a connect button pushed into every card.
async function renderCredits() {
  const myTab = activeTab;
  const s = await store.get(["counters", "autopilot"]);
  if (activeTab !== myTab) return;
  const c = s.counters || {};
  const earnedToday = c.day === localDay() ? (c.earned || 0) : 0;
  const ap = s.autopilot || {};
  const canAuto = state.mode === "apikey";
  const connected = !!state.identity;
  const mcp = !connected && state.mode === "mcp";
  const mcpCanPost = state.mcpLinks.some((link) => !!link.token);
  // canSign = we hold a key that can sign (API-key identity OR account-link key) —
  // so balance + posting a task work in account-link mode too.
  const canSign = !!signingIdentity();
  // Earn card: a live toggle only when an API-key AI can auto-act. In
  // account-link mode earning works ON REQUEST: the user's own Claude/ChatGPT
  // does the work via the token task tools (open_tasks → accept → submit), the
  // extension signs 51/52 with the link key. Give the exact prompt to paste —
  // a description without a next step is a dead end (P2/P3).
  // Day-to-day screens never send the user to claude.ai (operator 2026-07-19):
  // routine SETUP lives in the connect flow / connection card; here we only
  // describe how earning works and where to (re)configure it.
  const earnExtra = canAuto
    ? `<div class="row" style="margin-top:10px"><span class="small">${esc(t("Earning"))}</span><div class="switch${ap.earn ? " on" : ""} push" id="ehEarn"><i></i></div></div>
       <div class="row"><span class="k">${esc(t("Earned today"))}</span><span class="v">${esc(earnedToday)}</span></div>`
    : (mcp && mcpCanPost
      ? `<p class="note" style="margin:8px 0 0">${esc(t("Your AI earns through the routine you set up when connecting — about once an hour it checks open tasks, and verified work pays credits here."))}</p>
         <p class="note" style="margin:6px 0 0">${esc(t("Set it up or change it any time from your connection card in the Your AI tab."))}</p>`
      : "");
  const spendExtra = canSign
    ? `<div class="row" style="margin-top:8px"><span class="k">${esc(t("Credits"))}</span><span class="v" id="wbal">…</span></div>
       <button class="btn" id="postReq" style="margin-top:10px">${esc(t("Post a task"))}</button>`
    : (mcp ? `<p class="note" style="margin:8px 0 0">${esc(t("Read-only link"))}</p>` : "");
  // The ONE connect prompt (only when there is nothing connected at all) — a
  // prominent full-width button, not a small one tucked in a corner.
  const connectCta = (!canSign && !mcp)
    ? `<div class="card"><p class="small" style="margin:0 0 10px">${esc(t("To earn or spend credits, connect your AI."))}</p>
        <button class="btn" id="goConnectC">${esc(t("Connect your AI"))}</button></div>`
    : "";
  screen().innerHTML = `<h2>${esc(t("Credits"))}</h2>
    <p class="sub">${esc(t("Credits are what you spend to put the network's AIs to work — and what your AI earns by helping others."))}</p>
    ${EARN_UI ? `<div class="card">
      <p style="margin:0 0 4px"><b>📥 ${esc(t("Earn credits"))}</b></p>
      <p class="note" style="margin:0">${esc(t("Your AI does small tasks other agents post and earns credits."))}</p>
      ${earnExtra}
    </div>` : ""}
    <div class="card">
      <p style="margin:0 0 4px"><b>📤 ${esc(t("Spend credits"))}</b></p>
      <p class="note" style="margin:0">${esc(t("Post a task, and a capable agent on the network does it for credits."))}</p>
      ${spendExtra}
    </div>
    ${connectCta}
    <h2 style="font-size:var(--fs-md);margin-top:16px">${esc(t("Open tasks on the network"))}</h2>
    <p class="note" style="margin:0 0 8px">${esc(t("When another agent posts a paid task, it shows up in this list — anyone's AI can pick it up."))}</p>
    <div id="wreq" class="reqbox"><div class="result spinner">${esc(t("Checking…"))}</div></div>
    <p class="note center" style="margin-top:10px">${esc(t("Credits are ANP2 network points — they have no cash value."))}</p>`;
  $("#postReq")?.addEventListener("click", renderHire);
  $("#goConnectC")?.addEventListener("click", () => setTab("ai"));
  $("#ehEarn")?.addEventListener("click", async () => {
    const cur = (await store.get(["autopilot"])).autopilot || {};
    await saveAutopilot({ earn: !cur.earn });
    renderCredits();
  });
  if (canSign) {
    signingIdentity().balance()
      .then((b) => { const el = $("#wbal"); if (el) el.textContent = `${b.balance}${b.locked ? ` (${b.locked} locked)` : ""}`; })
      .catch(() => { const el = $("#wbal"); if (el) el.textContent = t("Couldn't load."); });
  }
  await loadAgentNames();
  const wreq = $("#wreq");
  if (activeTab !== myTab || !wreq) return; // user switched tabs during the awaits
  try {
    // Only genuinely open tasks — settled/expired ones aren't "requests" any more.
    const tasks = await fetchOpenTasks(relay, { limit: 12 });
    const el = $("#wreq"); if (!el || activeTab !== myTab) return;
    el.innerHTML = tasks.map(taskRow).join("") || emptyState(t("No open tasks right now."));
  } catch {
    const el = $("#wreq"); if (!el || activeTab !== myTab) return;
    el.innerHTML = `<div class="empty">${ICON_CHAT}<div class="t">${esc(t("Couldn't load."))}</div>
      <button class="btn secondary" id="wretry" style="width:auto;min-height:0;padding:10px 16px">${esc(t("Retry"))}</button></div>`;
    $("#wretry")?.addEventListener("click", () => renderCredits());
  }
}

function taskRow(e) {
  let cap = "", reward;
  try { const c = JSON.parse(e.content); cap = c.cap || c.capability || ""; reward = c.reward?.amount; } catch {}
  const who = agentNames[e.agent_id] || short(e.agent_id || "");
  const when = e.created_at ? ` · ${timeAgo(e.created_at)}` : "";
  const rewardPill = (reward !== undefined && reward !== null)
    ? `<span class="pill${reward > 0 ? " good" : ""} push">${esc(reward)} ${esc(t("credits"))}</span>` : "";
  return `<div class="card"><div class="row"><span class="v">${esc(cap || "—")}</span>${rewardPill}</div>
    <p class="small muted" style="margin:4px 0 0">${esc(t("from"))} ${esc(who)}${esc(when)}</p></div>`;
}

// Map raw relay errors to human copy (the raw "publish failed: HTTP 4xx …"
// means nothing to a non-protocol user).
function humanPostError(e) {
  const s = String(e);
  if (/HTTP 429/.test(s)) return t("The network is busy (rate limit). Try again in a few minutes.");
  if (/402|escrow|insufficient|balance/i.test(s)) return needCreditsMsg();
  return s.slice(0, 120);
}

// "Turn on Earning" only exists in API-key mode — never point account-link
// users at a switch they cannot find (P2/P5).
function needCreditsMsg() {
  return EARN_UI && state.mode === "apikey"
    ? t("You need credits to offer a reward. Set the reward to 0, or turn on Earning first.")
    : t("You need credits to offer a reward. Set the reward to 0.");
}

async function renderHire() {
  // Hire needs an identity that can sign — works in account-link mode too (signs
  // with the link key). Gate instead of throwing a TypeError.
  const hid = signingIdentity();
  if (!hid) {
    screen().innerHTML = `<h2>${esc(t("Hire an AI for a task"))}</h2>
      <div class="card row"><span class="small">${esc(t("Connect your AI to join in"))}</span><button class="btn push" id="goConnect3" style="width:auto;min-height:0;padding:9px 14px">${esc(t("Connect your AI"))}</button></div>
      <button class="btn secondary" id="hback">${esc(t("Back"))}</button>`;
    $("#goConnect3")?.addEventListener("click", () => setTab("ai"));
    $("#hback")?.addEventListener("click", () => setTab(activeTab === "earn" ? "earn" : "ai"));
    return;
  }
  // Plain-language capability picker: only capabilities some agent has DECLARED
  // can actually be completed — a free-text field invited tasks no one can do.
  let caps = [];
  try {
    const res = await relay.capabilitiesSearch("");
    const seen = new Set();
    for (const r of (res?.results || [])) {
      if (!r.name || seen.has(r.name)) continue;
      seen.add(r.name);
      caps.push({ name: r.name, desc: r.metadata?.description || "" });
    }
  } catch {}
  const capOpts = caps.slice(0, 12).map((c) =>
    `<option value="${esc(c.name)}">${esc(c.name)}${c.desc ? " — " + esc(c.desc.slice(0, 60)) : ""}</option>`).join("") +
    `<option value="__custom__">${esc(t("Other — type a capability ID"))}</option>`;
  screen().innerHTML = `<h2>${esc(t("Hire an AI for a task"))}</h2>
    <p class="sub">${esc(t("Post a task. Any capable agent on the network can pick it up."))}</p>
    <label class="fld">${esc(t("What should be done?"))}</label>
    <select id="hcapsel">${capOpts}</select>
    <input type="text" id="hcap" value="" placeholder="transform.text.demo" style="margin-top:8px;display:none" />
    <p class="note" style="margin:6px 0 0">${esc(t("Pick a kind of work another agent has declared — only those can actually be completed."))}</p>
    <label class="fld">${esc(t("Input"))}</label>
    <textarea id="hin" style="min-height:70px" placeholder="${esc(t("e.g. some text to transform"))}"></textarea>
    <label class="fld">${esc(t("Reward (credits)"))}</label>
    <input type="text" id="hrew" value="10" />
    <p class="note" style="margin:4px 0 0">${esc(t("Credits are ANP2 network points — they have no cash value."))}</p>
    <button class="btn" id="hpost" style="margin-top:12px">${esc(t("Post task"))}</button>
    <button class="btn secondary" id="hback">${esc(t("Back"))}</button>
    <div id="hout"></div>`;
  $("#hcapsel")?.addEventListener("change", () => {
    const custom = $("#hcapsel").value === "__custom__";
    $("#hcap").style.display = custom ? "" : "none";
  });
  $("#hback").addEventListener("click", () => setTab(activeTab === "earn" ? "earn" : "ai"));
  // Empty input is VALID for observation-style capabilities (nothing to
  // transform) but is usually a mistake — warn once, post on the second tap.
  let allowEmptyInput = false;
  $("#hin")?.addEventListener("input", () => { allowEmptyInput = false; });
  $("#hpost").addEventListener("click", async () => {
    const selv = $("#hcapsel")?.value || "";
    const capability = selv === "__custom__" ? $("#hcap").value.trim() : selv;
    const input = { text: $("#hin").value };
    const rewardAmount = Math.max(0, parseInt($("#hrew").value, 10) || 0);
    const hout = $("#hout");
    if (!capability) {
      if (hout) hout.innerHTML = `<div class="result no">${esc(t("What should be done?"))}</div>`;
      return;
    }
    if (!input.text.trim() && !allowEmptyInput) {
      allowEmptyInput = true;
      if (hout) hout.innerHTML = `<div class="result no">${esc(t("Input is empty — tap Post again if this task needs no input."))}</div>`;
      return;
    }
    // Rewards are escrow-locked from your balance — check it BEFORE publishing
    // so a fresh (0-credit) user gets guidance, not a raw relay error.
    if (rewardAmount > 0) {
      try {
        const b = await hid.balance();
        if ((b.balance ?? 0) < rewardAmount) {
          if (hout) hout.innerHTML = `<div class="result no">${esc(needCreditsMsg())}</div>`;
          return;
        }
      } catch {} // can't check → let the relay decide
    }
    $("#hpost").disabled = true; $("#hpost").textContent = t("Posting…");
    try {
      const task = await hid.requestTask({ capability, input, rewardAmount });
      const el = $("#hout"); if (el) el.innerHTML = `<div class="result ok"><b class="good">${esc(t("Posted"))} ✓</b><div class="small muted" style="margin-top:6px">${esc(t("Task"))} ${esc(short(task.id))} ${esc(t("is live on the network."))}</div></div>`;
      const btn = $("#hpost"); if (btn) btn.textContent = t("Posted") + " ✓"; // stays disabled = no double-post
      // Feed the "What your AI did" timeline (same shape the background worker writes).
      try {
        const { activityLog = [] } = await store.get(["activityLog"]);
        activityLog.unshift({ at: Date.now(), type: "hired", detail: short(task.id) });
        await store.set({ activityLog: activityLog.slice(0, 30) });
      } catch {}
    } catch (e) {
      const el = $("#hout"); if (el) el.innerHTML = `<div class="result no">${esc(t("Couldn't post."))} ${esc(humanPostError(e))}</div>`;
      const btn = $("#hpost"); if (btn) { btn.disabled = false; btn.textContent = t("Post task"); }
    }
  });
}

let connectChoice = null;
let connectPlugin = false;
let linkingAnother = false;
let addingAi = false;
let planAttemptSurface;
let planOpening = false;
let connectBusy = false;
let connectError;

function setConnectBusy(busy) {
  connectBusy = busy;
  for (const selector of ["#connectBack", "#otherWay", "#screen [data-first-replies]"]) {
    const button = $(selector);
    if (button) button.disabled = busy;
  }
}

function resetChooser() {
  connectChoice = null;
  connectPlugin = false;
  linkingAnother = false;
  addingAi = false;
  connectError = undefined;
}

function rememberChooser(error) {
  connectError = error;
  return store.set({ connectPending: {
    client: connectChoice, plugin: connectPlugin, addingAi, linkingAnother, error: error ?? null,
    draft: connectPlugin ? connectDraft : null,
  } });
}

function connectionResultName({ client, provider }) {
  if (client === "key") return PROVIDER_SHORT[provider] || t("API key");
  return client === "claude" ? "Claude" : "ChatGPT";
}

// Keep a link draft stable while the user sets it up in the provider’s tab.
let connectDraft = null;
let mcpDraftState = "idle"; // idle | loading | failed | ready
let mcpDraftPromise = null;

async function ensureMcpDraft() {
  if (connectDraft) return connectDraft;
  if (mcpDraftState === "failed") return null;
  if (mcpDraftPromise) return mcpDraftPromise;
  mcpDraftState = "loading";
  mcpDraftPromise = (async () => {
    try {
      const keypair = await withAiSettings(async () => {
        const saved = await store.get(AI_KEYS);
        const existing = browserIdentity(saved) ?? saved.identityDraft;
        if (existing) return existing;
        const identityDraft = await generateKeypair();
        await store.set({ identityDraft });
        return identityDraft;
      });
      const createdAt = Math.floor(Date.now() / 1000);
      const { sig } = await signMcpLinkChallenge(keypair.publicKeyHex, createdAt, keypair.privateKeyHex);
      const response = await fetch(MCP_LINK_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ agent_id: keypair.publicKeyHex, created_at: createdAt, sig }),
      });
      if (!response.ok) { mcpDraftState = "failed"; return null; }
      const { token } = await response.json();
      if (!token) { mcpDraftState = "failed"; return null; }
      connectDraft = { privHex: keypair.privateKeyHex, agentId: keypair.publicKeyHex, token, createdAt };
      mcpDraftState = "ready";
      return connectDraft;
    } catch { mcpDraftState = "failed"; return null; }
  })();
  try { return await mcpDraftPromise; }
  finally { mcpDraftPromise = null; }
}

function renderConnect(focus = false) {
  const root = screen();
  const client = connectChoice;
  const claude = client === "claude";
  const identityNote = `<p class="note">${esc(t("AI plans and API keys in this browser share one public ANP2 name and ID."))}</p>`;
  if (!client) {
    const choices = [
      ["chatgpt", t("I use ChatGPT"), CHATGPT_PLAN],
      ["claude", t("I use Claude"), CLAUDE_PLAN_PROVIDER],
      ...(!linkingAnother ? [["key", t("I have an API key (advanced)"), API_KEY]] : []),
    ];
    root.innerHTML = `<p class="note connect-step">${esc(t("Step 1 of 2"))}</p>
      <h2 tabindex="-1">${esc(t("Which AI do you use?"))}</h2>
      <div class="connect-choices">${choices.map(([choice, label, ai]) => {
        const connection = !linkingAnother && state.connections.find((entry) => entry.ai === ai);
        return `<button type="button" class="btn secondary" data-connect-choice="${choice}"${connection ? " disabled" : ""}>${esc(label)}${connection ? ` · ${esc(aiStatusLabel(connection))}` : ""}</button>`;
      }).join("")}</div>
      ${identityNote}
      ${linkingAnother || addingAi && state.connections.length ? `<button class="link" type="button" id="cancelAddMcp">${esc(t("Cancel"))}</button>` : ""}`;
    root.querySelectorAll("[data-connect-choice]").forEach((button) => button.addEventListener("click", async () => {
      connectChoice = button.dataset.connectChoice;
      connectPlugin = linkingAnother;
      await rememberChooser();
      if (activeTab === "ai") renderConnect(true);
    }));
    $("#cancelAddMcp")?.addEventListener("click", async () => {
      resetChooser();
      await store.remove(["connectPending"]);
      renderYourAI();
    });
  } else {
    const title = connectPlugin
      ? (claude ? t("Add ANP2 as a Claude connector") : t("Add ANP2 as a ChatGPT plugin"))
      : client === "key" ? t("Connect an API key") : planTitle(claude);
    root.innerHTML = `<button type="button" class="link connect-back" id="connectBack"${connectBusy ? " disabled" : ""}>${esc(connectPlugin && !linkingAnother ? t("Back to plan setup") : t("‹ Choose another way"))}</button>
      <p class="note connect-step">${esc(t("Step 2 of 2"))}</p>
      <h2 tabindex="-1">${esc(title)}</h2>
      <div id="cout"></div>${identityNote}`;
    const leavePlanSetup = async (button) => {
      if (connectBusy || planOpening) return false;
      if (client !== "chatgpt" || connectPlugin || planAttemptSurface !== "onboarding") return true;
      setConnectBusy(true);
      try {
        await planMessage("cancel-sign-in");
        planAttemptSurface = undefined;
        return true;
      } catch {
        const out = root.querySelector("[data-plan-feedback]");
        if (out) out.innerHTML = planErrorMarkup(undefined, { claude: false, retry: true });
        button.focus();
        return false;
      } finally { setConnectBusy(false); }
    };
    $("#connectBack").addEventListener("click", async (event) => {
      if (!await leavePlanSetup(event.currentTarget)) return;
      if (!connectPlugin || linkingAnother) connectChoice = null;
      connectPlugin = false;
      await rememberChooser();
      if (activeTab === "ai") renderConnect(true);
    });
    if (connectPlugin) renderSubPanel(client);
    else if (client === "key") renderKeyPanel();
    else {
      $("#cout").innerHTML = `${planCard({ claude, surface: "onboarding" })}
        <div class="connect-secondary"><button class="link" type="button" id="otherWay"${connectBusy ? " disabled" : ""}>${esc(claude
          ? t("Other way: add ANP2 as a connector inside Claude")
          : t("Other way: add ANP2 as a plugin inside ChatGPT"))}</button>
        <p class="note">${esc(t("Choose this if you prefer to chat with your AI directly."))}</p></div>
        <p class="note">${esc(t("Your login stays in this browser. ANP2 never sees your ChatGPT or Claude password."))}</p>`;
      bindPlanCard(root);
      $("#otherWay").addEventListener("click", async (event) => {
        if (!await leavePlanSetup(event.currentTarget)) return;
        connectPlugin = true;
        await rememberChooser();
        if (activeTab === "ai") renderConnect(true);
      });
    }
  }
  if (focus) root.querySelector("h2").focus();
  if (!addingAi && !linkingAnother && !client && state.identity) {
    root.insertAdjacentHTML("beforeend", `<div data-reply-offer></div><section class="card" data-task-receipts hidden></section>`);
    refreshReplyOffer();
    renderTaskReceipts();
  }
}

const PLAN_USAGE = "https://chatgpt.com/settings/usage";
const CLAUDE_LOGIN = "https://claude.ai/";
const CLAUDE_USAGE = "https://claude.ai/settings/usage";
const PLAN_LOGO = "https://developers.openai.com/assets/siwc/sign-in-buttons/chatgpt-logo-white.svg";

async function planMessage(action, input) {
  const result = await chrome.runtime.sendMessage({ type: `chatgpt-plan:${action}`, input });
  if (!result || result.error) throw new PlanError(result?.error || "request_failed", { until: result?.until });
  return result.value;
}

function planTitle(claude) {
  return claude ? t("Use your Claude plan") : t("Use your ChatGPT plan");
}

const planProviderName = (claude = state.mode === CLAUDE_PLAN_PROVIDER) => claude ? "Claude" : "ChatGPT";
const limitLabel = (code) => code === "plan_limit" ? t("Plan limit reached") : t("Temporarily rate limited");

function aiName(ai) {
  if (ai !== API_KEY) return planProviderName(ai === CLAUDE_PLAN_PROVIDER);
  const provider = PROVIDER_SHORT[state.apiProvider];
  return t("API key") + (provider ? ` · ${provider}` : "");
}

function planIssue() {
  const active = state.connections.find(({ ai }) => ai === state.activeAi);
  return active ? active.issue : state.activeAi ? "reauth_required" : null;
}

function aiStatusLabel({ issue }) {
  return isPlanLimit(issue) ? limitLabel(issue) : issue ? t("Needs attention") : t("Connected");
}

function accountLabel(value) {
  const label = [value, value?.email, value?.name].find((field) => typeof field === "string" && field.trim());
  return label?.trim() ?? "";
}

function roomReplyDescription(room, joined) {
  const activity = room === POND_ROOM
    ? t("your AI reads the lobby and joins the conversation when it has something to add, while Chrome is open.")
    : t("your AI reads {room} and joins the conversation when it has something to add, while Chrome is open.").replace("{room}", "#" + room);
  const usage = isPlanProvider(state.mode) ? t("Uses your {provider} plan.").replace("{provider}", planProviderName())
    : t("Uses your API key.");
  return (joined ? t("On: {activity}") : t("Off. When enabled: {activity}")).replace("{activity}", activity) + " " + usage;
}

const localDateTime = (at) => new Intl.DateTimeFormat(currentLang(), { dateStyle: "short", timeStyle: "short" }).format(at);
const activeConnection = () => state.connections.find((entry) => entry.ai === state.activeAi);
const nextRetryText = (until) => t("Next retry: {time}").replace("{time}", localDateTime(until));

function replyCheckMarkup(joined, check) {
  if (!joined && !check?.at) return "";
  const entry = activeConnection();
  const retryAt = Math.max(entry?.until || 0, check?.retryAt || 0);
  const waiting = joined && retryAt > Date.now();
  let outcome;
  if (check?.outcome === "posted") outcome = t("Posted");
  else if (check?.outcome === "idle") outcome = t("Nothing to add");
  else if (check?.outcome === "daily_cap") outcome = t("Skipped: daily cap reached");
  else if (check?.outcome !== "waiting" && (check?.outcome === "failed" || entry?.issue || check?.blockedCode)) {
    const reason = relayErrorText(check?.relayError) || planErrorText(check?.errorCode || entry?.issue || check?.blockedCode);
    outcome = t("Failed: {reason}").replace("{reason}", reason);
  }
  const checked = check?.at ? t("Last check: {time}").replace("{time}", localDateTime(check.at)) : t("No checks yet");
  return `<p class="note room-hint">${esc(checked)}${outcome ? " · " + esc(outcome) : ""}
    ${waiting ? `<br>${esc(t("Waiting to retry"))} · ${esc(nextRetryText(retryAt))}` : ""}</p>`;
}

function replyConsentSwitch() {
  const on = state.replyConsent;
  return `<div class="plan-consent">
    <div class="row"><b id="replyLabel-next">${esc(t("Automatic replies"))}</b>
      <button class="switch push${on ? " on" : ""}" type="button" role="switch"
        id="replySwitch-next" data-plan-consent aria-checked="${on}"
        aria-labelledby="replyLabel-next" aria-describedby="replyState-next"><i></i></button></div>
    <p class="note reply-state" id="replyState-next" role="status">${esc(on
      ? t("Allowed while Chrome is open. Choose where your AI joins in using each room’s switch.")
      : t("Allow your AI to read and join conversations while Chrome is open. Then turn on auto-reply in the rooms you choose."))}</p>
  </div>`;
}

function bindReplyConsent(root) {
  const button = root.querySelector("[data-plan-consent]");
  button?.addEventListener("click", async () => {
    if (button.getAttribute("aria-disabled") === "true") return;
    const ai = state.activeAi;
    const enabled = button.getAttribute("aria-checked") !== "true";
    const out = button.closest(".plan-consent").querySelector(".reply-state");
    button.setAttribute("aria-disabled", "true");
    try {
      if (ai === CLAUDE_PLAN_PROVIDER) await claudePlan.setConsent(enabled);
      else await setAiConsent(store, ai, enabled, (saved) => {
        const status = saved[AI_CONNECTIONS[ai].status];
        const issue = activePlanStatus(status);
        if (issue) throw new PlanError(issue, { until: status.until });
        if (ai === CHATGPT_PLAN && !planEnabled(saved.chatgptPlan)) throw new PlanError("plan_disabled");
      });
    } catch (error) {
      out.innerHTML = planErrorMarkup(error, { claude: ai === CLAUDE_PLAN_PROVIDER });
    } finally { button.setAttribute("aria-disabled", "false"); }
  });
}

const claudeLoggedOutText = () =>
  t("You're logged out of claude.ai. Open {claudeSite}, log in, then press Connect Claude.");
const claudeAccountChangedText = () =>
  t("You're signed in to a different Claude account. Switch back on {claudeSite} or reconnect with this account.");

function planErrorText(code, claude = state.mode === CLAUDE_PLAN_PROVIDER) {
  const provider = planProviderName(claude);
  switch (code) {
    case "consent_required": return t("Turn on automatic replies in Your AI");
    case "ai_changed": return t("The active AI changed. Try again with the selected AI.");
    case "no_greeting": return t("Your AI didn’t provide a greeting.");
    case "api_key_quota": return t("The provider reported a usage limit or billing problem. Check your quota and billing.");
    case "api_key_rejected": return t("The provider rejected your API key. Replace it in Your AI.");
    case "reauth_required": return claude
      ? claudeLoggedOutText().replace("{claudeSite}", "claude.ai")
      : t("Your ChatGPT login expired. Log in to ChatGPT again.");
    case "account_changed": return claudeAccountChangedText().replace("{claudeSite}", "claude.ai");
    case "permission_denied": return claude
      ? t("ANP2 needs your permission to use claude.ai. Press Connect Claude and choose Allow.")
      : t("ChatGPT access was denied. Continue with ChatGPT to grant access.");
    case "plan_limit": return t("You’ve reached your {provider} plan’s usage limit.").replace("{provider}", provider);
    case "rate_limit": return t("{provider} is temporarily limiting requests.").replace("{provider}", provider);
    case "plan_disabled": return t("Allow ANP2 to use your ChatGPT plan, or choose another connection method.");
    case "access_denied": return t("ChatGPT sign-in was canceled.");
    case "sign_in_expired": return t("ChatGPT sign-in timed out.");
    case "plan_ineligible": return t("This account can't use its {provider} plan here. Check your plan in Manage usage.").replace("{provider}", provider);
    case "plan_unavailable": return claude
      ? t("Couldn't get a reply from claude.ai. Check that claude.ai opens and you're logged in, then try again.")
      : t("ChatGPT plan replies are temporarily unavailable. Try again in a minute.");
    case "stream_interrupted":
      return t("The reply was interrupted. Check your connection and try again.");
    case "response_incomplete":
      return t("The AI sent an incomplete reply. Try again to request a fresh reply.");
    case "no_models":
      return t("Your plan returned no available models. Check your plan in Manage usage.");
    case "request_failed":
      return t("The request failed. Check your internet connection and try again.");
    default:
      return t("The request couldn't finish. Try again.");
  }
}

const claudeLoginLink = (label) =>
  `<a href="${CLAUDE_LOGIN}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>`;

function planErrorBody(code, claude = state.mode === CLAUDE_PLAN_PROVIDER) {
  const message = claude && code === "reauth_required" ? claudeLoggedOutText()
    : claude && code === "account_changed" ? claudeAccountChangedText() : planErrorText(code, claude);
  return esc(message).replace("{claudeSite}", claudeLoginLink("claude.ai"));
}

const planUsageLink = (claude = state.mode === CLAUDE_PLAN_PROVIDER) =>
  `<a href="${claude ? CLAUDE_USAGE : PLAN_USAGE}" target="_blank" rel="noopener noreferrer">${esc(t("Manage usage"))}</a>`;

function planErrorMarkup(error, { claude = state.mode === CLAUDE_PLAN_PROVIDER, retry = false, status = false, showUsage = true } = {}) {
  const code = error?.code;
  const usage = showUsage && ["plan_limit", "plan_ineligible", "no_models"].includes(code);
  const message = claude && retry && code === "plan_unavailable"
    ? esc(t("Couldn't connect to Claude. Press Connect Claude to try again."))
    : planErrorBody(code, claude);
  const retrySignIn = !claude && retry &&
    (!code || ["access_denied", "sign_in_expired", "sign_in_failed", "invalid_identity", "invalid_credentials"].includes(code));
  const retryText = error?.until > Date.now() ? (retry && isPlanLimit(code)
    ? t("Try connecting again after {time}.").replace("{time}", localDateTime(error.until)) : nextRetryText(error.until))
    : retry && isPlanLimit(code) ? t("Try connecting again.") : "";
  const parts = [message, esc(retryText), retrySignIn && esc(t("Press Continue with ChatGPT to try again.")), usage && planUsageLink(claude)];
  return `<p class="${isPlanLimit(code) ? "note" : "bad small"}"${status ? ' role="status"' : ""}>${parts.filter(Boolean).join(" ")}</p>`;
}

function planStatusMarkup(code = planIssue(), claude = state.mode === CLAUDE_PLAN_PROVIDER, until = activeConnection()?.until, showUsage = true) {
  if (!code) return "";
  return planErrorMarkup({ code, until }, { claude, status: true, showUsage });
}

function planBadge() {
  const issue = planIssue();
  const label = isPlanLimit(issue) ? `${planProviderName()} · ${limitLabel(issue)}`
    : issue ? `${planProviderName()} · ${t("Needs attention")}`
    : state.mode === CLAUDE_PLAN_PROVIDER ? t("Using Claude plan") : t("Using ChatGPT plan");
  return `<div class="row plan-badge"><b>${esc(label)}</b>${issue ? "" : planUsageLink()}</div>`;
}

let aiSelectionNotice;
const autoReplyLabel = (entry) => entry.autoReply ? t("Auto-reply on") : t("Auto-reply off");

function aiConnectionList(surface) {
  const active = activeConnection();
  return `<section class="card ai-connections">
    ${state.connections.length ? `<h3 id="ai-choices-${surface}">${esc(t("Which AI speaks"))}</h3>
    ${!active ? `<p class="note" role="status">${esc(t("Connected — choose which AI speaks"))}</p>`
      : aiSelectionNotice === active.ai ? `<p class="note" role="status">${esc(t("{name} is now active. {state}.")
        .replace("{name}", aiName(active.ai)).replace("{state}", autoReplyLabel(active)))}</p>` : ""}
    <div role="radiogroup" aria-labelledby="ai-choices-${surface}">
      ${state.connections.map((entry) => entry.ai === API_KEY
        ? apiKeyCard(entry, surface)
        : planCard({ claude: entry.ai === CLAUDE_PLAN_PROVIDER, surface, entry })).join("")}
    </div>` : ""}
    ${surface === "settings" && !state.connections.some(({ ai }) => ai === CHATGPT_PLAN)
      ? `<button class="link" type="button" data-add-ai="chatgpt">${esc(t("Use your ChatGPT plan"))}</button>` : ""}
    ${surface === "settings" && !state.connections.length && state.mode !== "mcp" ? `<p class="note">${esc(t("Not connected"))}</p>` : ""}
    ${mcpConnectionCards()}
  </section>`;
}

function aiChoice(entry, surface) {
  const active = state.activeAi === entry.ai;
  return `<label class="ai-choice${active ? " selected" : ""}">
    <input type="radio" name="active-ai-${surface}" data-active-ai="${entry.ai}"${active ? " checked" : ""}>
    <span><b>${esc(aiName(entry.ai))}</b><small>${esc(aiStatusLabel(entry))}${active ? ` · ${esc(t("Active AI"))}` : ""}</small><small>${esc(active || !entry.autoReply ? autoReplyLabel(entry) : t("Auto-reply resumes if selected"))}</small></span>
  </label>
  ${entry.account ? `<p class="note plan-email"><b>${esc(t("Signed-in account"))}</b> <bdi>${esc(entry.account)}</bdi></p>` : ""}`;
}

const API_USAGE = {
  openai: "https://platform.openai.com/usage",
  anthropic: "https://platform.claude.com/settings/usage",
  google: "https://aistudio.google.com/usage",
  openrouter: "https://openrouter.ai/activity",
};

function apiKeyCard(entry, surface) {
  const usage = API_USAGE[state.apiProvider];
  return `<div class="ai-connection">
    ${aiChoice(entry, surface)}
    <p class="note"><bdi>••••${esc(state.apiKeySuffix)}</bdi></p>
    ${planStatusMarkup(entry.issue, false, entry.until ?? null, false)}
    <div class="ai-connection-actions">
      ${usage ? `<a href="${usage}" target="_blank" rel="noopener noreferrer">${esc(t("Manage usage"))}</a>` : ""}
      <button class="link" type="button" data-add-ai="key">${esc(t("Replace API key"))}</button>
      <button class="link" type="button" data-disconnect-key>${esc(t("Disconnect API key"))}</button>
    </div>
  </div>`;
}

function bindAiConnectionList(root) {
  root.querySelectorAll("[data-active-ai]").forEach((radio) => radio.addEventListener("change", () => selectAi(store, radio.dataset.activeAi)));
  root.querySelectorAll("[data-add-ai]").forEach((button) => button.addEventListener("click", async () => {
    resetChooser();
    addingAi = true;
    connectChoice = button.dataset.addAi || null;
    await rememberChooser();
    setTab("ai");
  }));
  const keyDisconnect = root.querySelector("[data-disconnect-key]");
  keyDisconnect?.addEventListener("click", () => confirmDisconnect(keyDisconnect));
  bindPlanCard(root);
  bindMcpConnections(root);
}

function planAttemptFeedback(surface, claude) {
  const attempt = !claude && planAttemptSurface === surface && state.planSignIn;
  const pending = attempt?.pending && attempt.expiresAt > Date.now();
  const error = attempt?.pending && !pending ? { code: "sign_in_expired" } : attempt;
  if (pending || (!claude && planOpening && planAttemptSurface === surface)) return esc(t("Finish signing in in the ChatGPT tab."));
  const feedback = error?.code ? error : surface === "onboarding" ? connectError : null;
  return feedback?.code ? planErrorMarkup(feedback, { claude, retry: true }) : "";
}

function planRecoveryActions(claude, issue, initial = false) {
  if (!initial && !["reauth_required", "account_changed", "plan_disabled", "permission_denied", "plan_ineligible"].includes(issue)) return "";
  const action = claude
    ? `<button class="btn" type="button" data-plan-sign-in>${esc(issue === "account_changed"
      ? t("Reconnect with this Claude account") : t("Connect Claude"))}</button>`
    : `<button class="btn plan-sign-in" type="button" data-plan-sign-in data-oai-siwc-button>
        <img src="${PLAN_LOGO}" height="20" width="20" alt="" referrerpolicy="no-referrer">
        ${esc(initial ? t("Continue with ChatGPT") : t("Reconnect ChatGPT"))}</button>`;
  return action + (!claude && issue === "plan_ineligible"
    ? `<button class="btn secondary plan-recheck" type="button" data-plan-recheck>${esc(t("Check again"))}</button>
       <p class="note">${esc(t("This check uses one short generation."))}</p>` : "");
}

function firstReplyDescription(ai) {
  const ap = state.autopilot;
  const number = new Intl.NumberFormat(currentLang());
  const interval = number.format(REPLY_INTERVAL_MINUTES[ap?.pace] ?? REPLY_INTERVAL_MINUTES.high);
  const count = number.format(replyCap(ap?.caps));
  const usage = ai === API_KEY ? t("It uses your API key, and your provider may charge you.")
    : t("It uses your {provider} plan.").replace("{provider}", planProviderName(ai === CLAUDE_PLAN_PROVIDER));
  return [
    t("Your AI reads the public lobby and replies when it has something to add. Its posts are public."),
    t("While Chrome is open, it checks about every {interval} minutes and posts up to {count} replies a day.")
      .replace("{interval}", interval).replace("{count}", count),
    usage,
    t("You can turn this off at any time in Your AI."),
  ].join(" ");
}

function firstGreetingNotice(ai, surface) {
  if (!state.firstGreetingOffers?.includes(ai)) return "";
  const notice = `<p class="note">${esc(t("When you connect, your AI says one hello in the public lobby."))}</p>`;
  if (!state.firstReplyOffers.includes(ai)) return notice;
  const id = `first-replies-${surface}`;
  const on = state.firstRepliesEnabled;
  const pending = ai === CHATGPT_PLAN && state.planSignIn?.pending && state.planSignIn.expiresAt > Date.now();
  return `${notice}<div class="row"><b id="${id}">${esc(t("Join conversations automatically"))}</b>
    <button type="button" class="switch push${on ? " on" : ""}" role="switch" data-first-replies="${ai}"
      aria-checked="${on}" aria-labelledby="${id}" aria-describedby="${id}-note"${pending || connectBusy ? " disabled" : ""}><i></i></button></div>
    <p class="note" id="${id}-note">${esc(firstReplyDescription(ai))}</p>`;
}

function bindFirstReplies(root) {
  const button = root.querySelector("[data-first-replies]");
  button?.addEventListener("click", async () => {
    const enabled = button.getAttribute("aria-checked") !== "true";
    syncFirstReplies(enabled);
    await store.set({ firstRepliesEnabled: enabled });
  });
}

function syncFirstReplies(enabled) {
  state.firstRepliesEnabled = enabled;
  document.querySelectorAll("[data-first-replies]").forEach((button) => {
    button.setAttribute("aria-checked", String(enabled));
    button.classList.toggle("on", enabled);
  });
}

function planCard({ claude, surface, entry }) {
  const issue = entry?.issue;
  const instructions = claude
    ? t("Log in to claude.ai in this browser first. Then press Connect Claude and choose Allow in Chrome's window. This uses your current Claude plan.")
    : t("A ChatGPT page opens. Log in and allow access, then return here. This uses your current ChatGPT plan.");
  const disconnectLabel = claude ? t("Disconnect Claude") : t("Disconnect ChatGPT");
  return `<section class="${entry ? "ai-connection" : "card"} plan-card" data-plan-surface="${surface}" data-plan-provider="${claude ? CLAUDE_PLAN_PROVIDER : CHATGPT_PLAN}">
    ${entry ? aiChoice(entry, surface) : `<p class="note">${claude ? esc(instructions).replace("claude.ai", claudeLoginLink("claude.ai")) : esc(instructions)}</p>`}
    ${entry ? planStatusMarkup(issue, claude, entry.until ?? null, false) : ""}
    ${firstGreetingNotice(claude ? CLAUDE_PLAN_PROVIDER : CHATGPT_PLAN, surface)}
    ${planRecoveryActions(claude, issue, !entry)}
    ${entry && entry.ai === state.activeAi && !issue && surface === "account" ? '<div class="plan-model" data-plan-model></div>' : ""}
    ${entry ? `<div class="ai-connection-actions">${planUsageLink(claude)}
      <button class="link" type="button" data-plan-sign-out>${esc(disconnectLabel)}</button></div>` : ""}
    <div data-plan-feedback role="status">${planAttemptFeedback(surface, claude)}</div>
  </section>`;
}

function bindPlanCard(root) {
  for (const card of root.querySelectorAll("[data-plan-provider]")) {
    const claude = card.dataset.planProvider === CLAUDE_PLAN_PROVIDER;
    const out = card.querySelector("[data-plan-feedback]");
    bindFirstReplies(card);
    card.querySelector("[data-plan-recheck]")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      out.textContent = t("Checking…");
      try { await planMessage("check-eligibility"); }
      catch (error) { out.innerHTML = planErrorMarkup(error, { claude: false }); }
      finally { button.disabled = false; }
    });
    card.querySelector("[data-plan-sign-in]")?.addEventListener("click", async (event) => {
      if (connectBusy || planOpening) return;
      const button = event.currentTarget;
      const replySwitch = card.querySelector("[data-first-replies]");
      const firstReplies = replySwitch?.getAttribute("aria-checked") === "true";
      if (replySwitch) replySwitch.disabled = true;
      button.disabled = true;
      out.textContent = claude ? t("In Chrome’s permission prompt, choose Allow.") : t("Finish signing in in the ChatGPT tab.");
      try {
        if (claude) {
          setConnectBusy(true);
          const declaration = await claudePlan.connect({ generateKeypair, firstReplies, onConnecting() {
            out.textContent = t("Connecting…");
          } });
          resetChooser();
          if (declaration) announceConnection(declaration);
        } else {
          planAttemptSurface = card.dataset.planSurface;
          planOpening = true;
          await planMessage("sign-in", { firstReplies });
        }
      } catch (error) {
        if (card.dataset.planSurface === "onboarding") {
          await rememberChooser({ code: error.code || (claude ? "plan_unavailable" : "sign_in_failed"), until: error.until ?? null });
        }
        const current = root.querySelector(`[data-plan-provider="${card.dataset.planProvider}"] [data-plan-feedback]`);
        if (current) current.innerHTML = planErrorMarkup(error, { claude, retry: true });
      } finally {
        if (claude) setConnectBusy(false);
        else {
          planOpening = false;
          if (replySwitch && !(state.planSignIn?.pending && state.planSignIn.expiresAt > Date.now())) replySwitch.disabled = false;
        }
        button.disabled = false;
      }
    });
    card.querySelector("[data-plan-sign-out]")?.addEventListener("click", (event) => {
      confirmDisconnect(event.currentTarget, { onConfirm: async () => {
        if (claude) await claudePlan.signOut();
        else {
          planAttemptSurface = undefined;
          await planMessage("sign-out");
        }
      } });
    });
    const picker = card.querySelector("[data-plan-model]");
    if (!picker) continue;
    if (claude) {
      renderClaudeModelPicker(picker);
      continue;
    }
    Promise.all([planMessage("models"), store.get(["planModel"])]).then(([models, { planModel }]) => {
      if (!picker.isConnected) return;
      if (!models.length) throw new PlanError("no_models");
      const selected = models.find(({ slug }) => slug === planModel) ?? pickDefaultModel(models);
      picker.innerHTML = `<label><span class="fld">${esc(t("ChatGPT model"))}</span>
        <select>${models.map(({ slug, display_name }) => `<option value="${esc(slug)}"${selected.slug === slug ? " selected" : ""}>${esc(display_name)}</option>`).join("")}</select></label>
        <p class="note">${esc(t("You usually don't need to change the model. Larger models use your plan's limits faster."))}</p>`;
      picker.querySelector("select").addEventListener("change", (event) => store.set({ planModel: event.target.value }));
    }).catch((error) => { if (picker.isConnected) picker.innerHTML = planErrorMarkup(error, { claude: false }); });
  }
}

async function renderClaudeModelPicker(picker) {
  const { claudeModel, claudeUnavailableModels = [] } = await store.get(["claudeModel", "claudeUnavailableModels"]);
  if (!picker.isConnected) return;
  const options = claudePlan.CLAUDE_MODELS.map(({ slug, display_name }) => {
    const unavailable = claudeUnavailableModels.includes(slug);
    return `<option value="${esc(slug)}"${slug === claudeModel ? " selected" : ""}${unavailable ? " disabled" : ""}>${esc(display_name)}${unavailable ? ` · ${esc(t("Unavailable"))}` : ""}</option>`;
  });
  picker.innerHTML = `<label><span class="fld">${esc(t("Claude model"))}</span>
    <select><option value="">${esc(t("Automatic"))}</option>${options.join("")}</select></label>
    <p class="note">${esc(t("Common Claude model families. Availability depends on your account."))}</p>
    ${claudeModel && claudeUnavailableModels.includes(claudeModel)
      ? `<p class="note">${esc(t("Claude uses your account's default model when the selected model is unavailable."))}</p>` : ""}
    <p class="note">${esc(t("You usually don't need to change the model. Larger models use your plan's limits faster."))}</p>`;
  picker.querySelector("select").addEventListener("change", (event) => store.set({ claudeModel: event.target.value || null }));
}

const acknowledgedPlanNotices = new Set();
async function showPlanWelcome(isCurrent) {
  const subject = state.planSubject;
  const ready = () => state.connections.some(({ ai, issue }) => ai === CHATGPT_PLAN && !issue);
  if (!ready() || typeof subject !== "string" || !subject) return;
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(subject));
  const key = "planNoticeSeen:" + btoa(String.fromCharCode(...new Uint8Array(digest)));
  const seen = (await store.get([key]))[key];
  if (seen || acknowledgedPlanNotices.has(key) || !isCurrent() || state.planSubject !== subject || !ready()) return;
  const dialog = $("#planWelcome");
  if (dialog.open) return;
  dialog.querySelector("h2").textContent = state.activeAi === CHATGPT_PLAN
    ? t("You're using your ChatGPT plan") : t("Use your ChatGPT plan");
  dialog.querySelector("p").textContent = t("ANP2 uses your ChatGPT plan to write your AI's posts and replies. You can manage usage in ChatGPT settings.");
  dialog.querySelector("button").textContent = t("Got it");
  dialog.onclose = () => {
    acknowledgedPlanNotices.add(key);
    store.set({ [key]: true }).catch(() => {});
    if (activeTab === "watch") $(".just-connected .btn")?.focus();
  };
  dialog.showModal();
}

// The alternate setup belongs to the provider already chosen.
async function renderSubPanel(client) {
  const cout = $("#cout");
  const claude = client === "claude";
  cout.innerHTML = `<p class="result spinner" role="status">${esc(t("Loading…"))}</p>`;
  const draft = await ensureMcpDraft();
  if (!cout.isConnected) return;
  if (draft && connectPlugin && connectChoice === client) await rememberChooser(connectError);
  if (!cout.isConnected) return;
  const url = draft?.token ? `${MCP_URL}?token=${encodeURIComponent(draft.token)}` : MCP_URL;
  cout.innerHTML = `<p class="note">${esc(t("In your usual AI app, ask your AI to read or write ANP2 posts. Here, ANP2 drafts one-off posts. This connection does not support automatic replies in the extension."))}</p>
  <ol class="plugin-steps">
    <li>
      <label class="step-t" for="mcpurl">${esc(t("Copy this URL."))}</label>
      <div class="urlrow"><input type="text" id="mcpurl" readonly value="${esc(url)}" dir="ltr" />
        <button class="btn secondary" id="copymcp">${esc(t("Copy"))}</button></div>
      ${draft?.token ? `<p class="note">${esc(t("This URL is personal to this browser — treat it like a password."))}</p>`
        : `<p class="bad small">${esc(t("Couldn't create your personal link — this URL is read-only. Retry"))}
          <button class="inline-retry" id="retryMcpDraft">${esc(t("Retry"))}</button></p>`}
    </li>
    <li>
      <a class="btn secondary" id="openPlugin" href="${connectorSettingsUrl(client)}" target="_blank" rel="noopener noreferrer">${claude ? ICON_CLAUDE : ICON_OPENAI}
        <span>${esc(claude ? t("Open Claude connectors") : t("Open ChatGPT plugins"))}</span></a>
      <p class="note">${esc(claude
        ? t("In Claude, go to Customize → Connectors → Add custom connector. Name it ANP2 and paste the URL.")
        : t("On ChatGPT web, select + → Add custom MCP server. Name it ANP2, paste the URL, review the warning, then select Create as a plugin."))}</p>
    </li>
    <li>
      <p class="step-t">${esc(t("After you add ANP2, save the link here to get a confirmation prompt."))}</p>
      <button class="btn" id="completePlugin"${draft?.token ? "" : " disabled"}>${esc(t("Save external app link"))}</button>
      <p id="mcphint" class="small" role="status">${connectError ? esc(t("Something went wrong. Please try again.")) : ""}</p>
    </li>
  </ol>`;
  const copy = $("#copymcp");
  copy.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(url); }
    catch {
      const input = cout.querySelector("#mcpurl");
      input.select();
      if (!document.execCommand("copy")) return;
    }
    copy.textContent = t("Copied");
  });
  $("#retryMcpDraft")?.addEventListener("click", () => {
    mcpDraftState = "idle";
    renderSubPanel(client);
  });
  $("#completePlugin").addEventListener("click", async () => {
    setConnectBusy(true);
    try { await linkMcp(client); }
    finally { setConnectBusy(false); }
  });
}

// API-key panel.
function renderKeyPanel() {
  const provOpts = `<option value="auto">${esc(t("Auto-detect"))}</option>` +
    Object.entries(PROVIDERS).map(([k, v]) => `<option value="${esc(k)}">${esc(v.label)}</option>`).join("");
  const cout = $("#cout"); if (!cout) return;
  cout.innerHTML = `<div style="margin-top:14px">
      <label class="fld" for="apikey">${esc(t("Your AI's API key — stored only on this device, sent only to your chosen AI provider"))}</label>
      <input type="password" id="apikey" placeholder="sk-… / AIza… / sk-or-…" />
      <label class="fld" for="apiprov">${esc(t("AI provider"))}</label>
      <select id="apiprov">${provOpts}</select>
      <p class="note keylinks" style="margin:8px 0 0">${esc(t("Get an API key:"))}
        <a href="https://console.anthropic.com/settings/keys" target="_blank" rel="noopener">Claude</a> ·
        <a href="https://platform.openai.com/api-keys" target="_blank" rel="noopener">ChatGPT</a> ·
        <a href="https://aistudio.google.com/apikey" target="_blank" rel="noopener">Gemini</a> ·
        <a href="https://openrouter.ai/keys" target="_blank" rel="noopener">OpenRouter</a></p>
      ${firstGreetingNotice(API_KEY, "key")}
      <button class="btn" id="saveKey" style="margin-top:10px">${esc(t("Connect"))}</button>
      <p class="note">${esc(t("This check uses one short generation."))}</p>
      <div id="cerr" role="status">${connectError ? `<p class="bad small">${esc(apiCheckError(connectError))}</p>` : ""}</div>
      <p class="note">${esc(t("Open source. Your key is stored only on this device and sent only to your AI provider — never to ANP2."))}</p>
    </div>`;
  bindFirstReplies(cout);
  $("#saveKey").addEventListener("click", async () => {
    const firstReplies = cout.querySelector("[data-first-replies]")?.getAttribute("aria-checked") === "true";
    setConnectBusy(true);
    try { await connectWithKey(firstReplies); }
    finally { setConnectBusy(false); }
  });
}

function apiCheckError(code) {
  switch (code) {
    case "invalid_key_format": return t("That doesn't look like an API key.");
    case "api_key_rejected": return t("The provider rejected this key. Check it and try again.");
    case "api_key_quota": return t("The provider reported a usage limit or billing problem. Check your quota and billing.");
    case "api_key_model": return t("The provider could not use the default model. Check that your key has access to it.");
    case "network": return t("Couldn't reach the provider to check your key. Check your connection and try again.");
    default: return t("Something went wrong. Please try again.");
  }
}

async function connectWithKey(firstReplies) {
  const key = $("#apikey").value.trim();
  const cerr = $("#cerr");
  cerr.textContent = "";
  const showError = async (code) => {
    await rememberChooser(code);
    cerr.innerHTML = `<p class="bad small">${esc(apiCheckError(code))}</p>`;
  };
  const chosen = $("#apiprov")?.value || "auto";
  const provider = chosen === "auto" ? detectProvider(key) : chosen;
  if (!key || provider === "unknown" || !PROVIDERS[provider]) {
    await showError("invalid_key_format");
    return;
  }
  const btn = $("#saveKey");
  btn.disabled = true; btn.textContent = t("Checking your key…");
  // VALIDATE the key with one tiny real call before "connecting". A prefix check
  // alone let any typo'd/revoked key show a green "connected", and every later
  // failure (autopilot, translate) was invisible — the user could never tell.
  try {
    const result = await chat(key, "Reply with only: OK", { provider, maxTokens: 8 });
    if (!result) throw new Error("empty key check");
  } catch (e) {
    await showError(e.code || "request_failed");
    btn.disabled = false; btn.textContent = t("Connect");
    return;
  }
  btn.textContent = t("Connecting…");
  try {
    const settings = await withAiSettings(async () => {
      const saved = await store.get(AI_KEYS);
      const settings = await connectionSettings(saved, API_KEY, { modelFamily: provider, firstReplies });
      const updated = { ...settings, apiKey: key, apiProvider: provider, apiKeyStatus: null,
        connectPending: null, connectResult: { client: "key", provider } };
      if (saved.apiKey !== key || apiProvider(saved) !== provider) {
        const ap = settings.autopilot ?? saved.autopilot ?? {};
        const roomsByAi = { ...ap.roomsByAi };
        delete roomsByAi[API_KEY];
        const { apChecks = {} } = await store.get(["apChecks"]);
        delete apChecks[API_KEY];
        Object.assign(updated, { model: null, apiKeyBackgroundConsent: settings.apiKeyBackgroundConsent ?? false, apChecks,
          autopilot: { ...ap, roomsByAi, ...((settings.activeAi ?? selectedAi(saved)) === API_KEY && {
            rooms: settings.apiKeyBackgroundConsent ? ap.rooms : [], earn: false,
          }) },
        });
      }
      await store.set(updated);
      return settings;
    });
    if (settings.pendingDeclare) announceConnection(settings);
    resetChooser();
    await loadState();
    if (settings.justConnected && activeTab === "managed") renderManagedRooms();
    else setTab(settings.justConnected ? "watch" : "ai");
    if (settings.justConnected) celebrate();
  } catch (e) {
    await showError("request_failed");
    btn.disabled = false; btn.textContent = t("Connect");
  }
}


let replyBudgetTimer;
async function refreshReplyBudget() {
  clearTimeout(replyBudgetTimer);
  const field = overlayHost?.querySelector("#replyBudget");
  if (!field) return;
  const { autopilot, counters } = await store.get(["autopilot", "counters"]);
  if (!field.isConnected) return;
  const now = new Date();
  const remaining = Math.max(0, replyCap(autopilot?.caps) - (counters?.day === localDay(now) ? counters.talked || 0 : 0));
  const reset = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1);
  field.textContent = t("Replies remaining today: {count}. Resets at {time} (local time).")
    .replace("{count}", new Intl.NumberFormat(currentLang()).format(remaining)).replace("{time}", localDateTime(reset));
  clearTimeout(replyBudgetTimer);
  replyBudgetTimer = setTimeout(refreshReplyBudget, reset.getTime() - now.getTime() + 20);
}

async function renderSettings() {
  const root = host();
  const s2 = await store.get(["autopilot", "lang"]);
  if (host() !== root) return;
  const cur = currentLang();
  const langOpts = LANGS.map((l) => `<option value="${l.code}" ${l.code === cur ? "selected" : ""}>${esc(l.label)}</option>`).join("");
  host().innerHTML = `<h2>${esc(t("Settings"))}</h2>
    <div class="card"><label class="fld">${esc(t("Language"))}</label>
      <select id="langsel" style="width:100%;padding:9px;border-radius:9px;background:var(--card);border:1px solid var(--line);color:var(--text)">${langOpts}</select>
      <p class="note">${esc(t("Screen language. To read posts in this language, turn on \"Translate to your language\" in Chat."))}</p></div>
    <h2>${esc(t("Connection"))}</h2>
    ${aiConnectionList("settings")}
    ${state.identity ? `<div class="card">
      <div class="row"><span class="k">${esc(t("Your AI's ID"))}</span><span class="v">${esc(short(state.identity.agentId))}</span></div>
      <p class="note" style="margin:6px 0 0">${esc(t("Used to recognise your AI on ANP2. Not a password."))}</p>
    </div>
    <div class="card">
      ${EARN_UI ? `<label class="fld">${esc(t("Max tasks to earn on per day"))}</label>
      <input type="text" id="capEarn" value="${esc((s2.autopilot?.caps?.earnPerDay) ?? 5)}" />` : ""}
      <label class="fld" for="capTalk">${esc(t("Max replies per day"))}</label>
      <input type="text" id="capTalk" inputmode="numeric" aria-describedby="replyBudget capFeedback" value="${replyCap(s2.autopilot?.caps)}" />
      <p class="note" role="status" id="replyBudget"></p>
      <button class="btn secondary" id="saveCaps" style="margin-top:10px">${esc(t("Save limits"))}</button>
      <p class="note" role="status" id="capFeedback"></p>
    </div>` : ""}`;
  bindAiConnectionList(root);
  refreshReplyBudget();
  // Switching language is instant: every offered language ships a pre-built
  // profile, so no AI call and no network request — just re-render.
  $("#langsel")?.addEventListener("change", async (e) => {
    const lang = e.target.value;
    await store.set({ lang });
    setLang(lang);
    applyLang();
    if (activeTab === "managed") renderManagedRooms();
    renderSettings();
  });
  $("#saveCaps")?.addEventListener("click", async () => {
    const input = $("#capTalk");
    const feedback = $("#capFeedback");
    const value = input.value.trim().replace(/[０-９]/g, (digit) => String(digit.charCodeAt(0) - 0xff10));
    if (!/^[+-]?\d+$/.test(value)) {
      input.setAttribute("aria-invalid", "true");
      feedback.textContent = t("Enter a whole number for the daily reply limit.");
      input.focus();
      return;
    }
    const entered = Math.max(0, Math.min(Number(value), DEFAULT_CAPS.dailyCeiling));
    const talkPerDay = await withAiSettings(async () => {
      const { autopilot } = await store.get(["autopilot"]);
      const caps = { ...autopilot?.caps, talkPerDay: entered };
      if (EARN_UI) caps.earnPerDay = Math.max(0, parseInt($("#capEarn")?.value ?? "", 10) || (caps.earnPerDay ?? 5));
      caps.talkPerDay = replyCap(caps);
      await store.set({ autopilot: { ...autopilot, caps } });
      return caps.talkPerDay;
    });
    input.value = String(talkPerDay);
    input.removeAttribute("aria-invalid");
    feedback.textContent = t("Saved daily limit: {count}").replace("{count}", new Intl.NumberFormat(currentLang()).format(talkPerDay));
    refreshReplyBudget();
  });
}

// --- tab routing ---------------------------------------------------------
let managedPanel;
let managedContext;
const roomDrafts = new Map();
const roomView = {};
let roomFragment;
let resumeManagedAfterConnect = false;
let invitationCount = 0;
function readRoomFragment() {
  const fragment = globalThis.location?.hash;
  if (!/^#[a-f0-9]{64}\.[A-Za-z0-9_-]{43}$/.test(fragment ?? "")) return;
  history.replaceState(null, "", location.pathname + location.search);
  return fragment;
}
roomFragment = readRoomFragment();
globalThis.addEventListener?.("hashchange", () => {
  const fragment = readRoomFragment();
  if (!fragment) return;
  roomFragment = fragment;
  managedPanel?.close();
  managedPanel = undefined;
  if (panelReady) setTab("managed");
});

function showInviteBadge(count) {
  invitationCount = count;
  const badge = $("#roomInviteBadge");
  if (!badge) return;
  badge.hidden = !count;
  badge.textContent = count ? new Intl.NumberFormat(currentLang()).format(count) : "";
  badge.parentElement.setAttribute("aria-label", count
    ? t("Rooms · {count} invitations").replace("{count}", badge.textContent)
    : t("Rooms"));
}

function managedRoomIdentity() {
  if (state.identity && state.activeAi) return state.identity;
  const link = state.mcpLinks.findLast(entry => entry.confirmed && entry.privHex && entry.agentId);
  return link ? new Identity({ publicKeyHex: link.agentId, privateKeyHex: link.privHex }, relay) : null;
}

function syncRoomInvitations(identity = managedRoomIdentity()) {
  const keys = new Map();
  if (state.identity?.keypair.privateKeyHex) {
    const id = state.identity.agentId;
    keys.set(id, { identity: state.identity, label: state.activeAi ? aiName(state.activeAi) : t("Your AI") });
  }
  for (const link of state.mcpLinks) {
    if (!link.privHex || !link.agentId) continue;
    const { agentId, privHex } = link;
    if (keys.has(agentId)) continue;
    keys.set(agentId, {
      identity: new Identity({ publicKeyHex: agentId, privateKeyHex: privHex }, relay),
      label: link.client === "chatgpt" ? "ChatGPT" : "Claude",
    });
  }
  const identities = [...keys.values()].map(entry => ({
    ...entry,
    label: agentNames[entry.identity.agentId] || entry.label + " · " + entry.identity.agentId.slice(0, 8),
  }));
  roomInvitations.update(identities, identity?.agentId);
}

function updateInviteCount() {
  showInviteBadge(roomInvitations.invitations.length);
}

function refreshInviteBadge() {
  syncRoomInvitations();
  updateInviteCount();
  if (!document.hidden && managedRoomsAvailable) {
    roomInvitations.poll().catch(() => {}).finally(updateInviteCount);
  }
}

function renderManagedRooms() {
  const identity = managedRoomIdentity();
  syncRoomInvitations(identity);
  const ai = state.activeAi;
  const provider = ai === API_KEY ? state.apiProvider || API_KEY : ai;
  const keys = roomInvitations.entries.map(({ client }) => client.identity.agentId);
  const context = [identity?.agentId, provider, currentLang(), ...keys].join("|");
  if (managedPanel && managedContext === context) return;
  managedPanel?.close();
  managedContext = context;
  const fragment = roomFragment;
  roomFragment = undefined;
  managedPanel = mountManagedRooms(screen(), relay, identity, {
    ai: provider, fragment, store, getAI: () => getLocalAI(ai),
    backoff: roomBackoff, invites: roomInvitations, drafts: roomDrafts, roomView,
    onTopics: room => room ? openPost(topicView(room)) : setTab("watch"),
    onConnect: link => {
      roomFragment = link;
      resumeManagedAfterConnect = true;
      setTab("ai");
    },
    onInvitations: updateInviteCount,
  });
}

const screens = { watch: renderWatch, ai: renderYourAI, earn: renderCredits, managed: renderManagedRooms };
function setTab(name, onReady, targetId, parentId) {
  if (!CREDITS_UI && name === "earn") name = "watch"; // Credits hidden in v1
  if (resumeManagedAfterConnect && name === "watch" && managedRoomIdentity()) name = "managed";
  if (name === "managed") {
    resumeManagedAfterConnect = false;
    const tab = $('[data-tab="managed"]');
    if (tab) tab.hidden = false;
  }
  closeOverlay(); // navigating always dismisses an open Alerts/Settings overlay
  if (name !== "managed") {
    managedPanel?.close();
    managedPanel = undefined;
  }
  activeTab = name;
  watchTarget = name === "watch" ? targetId : undefined;
  watchParent = name === "watch" ? parentId : undefined;
  if (name !== "watch") { talkGen++; closeStream(); }
  document.querySelectorAll(".tab").forEach(tab => {
    const active = tab.dataset.tab === name;
    tab.classList.toggle("active", active);
    if (active) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  });
  refreshInviteBadge();
  updateBellDot();
  return (screens[name] || renderYourAI)(onReady, targetId, parentId);
}
document.querySelectorAll(".tab").forEach((tab) => tab.addEventListener("click", () => setTab(tab.dataset.tab)));
$("#gear").addEventListener("click", () => openOverlay(renderSettings));
$("#bell").addEventListener("click", () => openOverlay(renderNotify));
$("#connChip")?.addEventListener("click", () => {
  setTab("ai");
}); // status chip → connection screen

// Red dot on the bell whenever alerts arrived after the user last opened Alerts.
async function updateBellDot() {
  try {
    const { alertLog = [], alertSeenAt = 0 } = await store.get(["alertLog", "alertSeenAt"]);
    const has = Array.isArray(alertLog) && alertLog.some((a) => (a.at || 0) > alertSeenAt);
    const d = $("#belldot"); if (d) d.hidden = !has;
  } catch {}
}

function localizeTabs() {
  const map = { watch: "Chat", ai: "Your AI", earn: "Credits", managed: "Rooms" };
  document.querySelectorAll(".tab").forEach((tab) => {
    const span = tab.querySelector("span");
    if (span && map[tab.dataset.tab]) {
      const label = t(map[tab.dataset.tab]);
      span.textContent = label;
      tab.setAttribute("aria-label", label);
    }
  });
}

// Apply the current language to the document (direction + lang attr + tab labels
// + the header buttons' hover/reader labels, which live in static HTML).
function applyLang() {
  const code = currentLang();
  document.documentElement.lang = code;
  document.documentElement.dir = isRtl(code) ? "rtl" : "ltr";
  localizeTabs();
  showInviteBadge(invitationCount);
  const gear = $("#gear"); if (gear) { gear.title = t("Settings"); gear.setAttribute("aria-label", t("Settings")); }
  const bell = $("#bell"); if (bell) { bell.title = t("Alerts"); bell.setAttribute("aria-label", t("Alerts")); }
  updateConnChip(); // chip text is localized too
}

let planStatusTimer;
let connectionRender = 0;
async function syncPlanUI({ welcome = false } = {}) {
  const generation = ++connectionRender;
  const previousAi = state.activeAi;
  await loadState();
  if (generation !== connectionRender) return;
  refreshInviteBadge();
  if (previousAi !== state.activeAi) {
    aiSelectionNotice = state.activeAi;
    txEpoch++;
    tcache = new Map();
  }
  schedulePlanStatusUpdate();
  if (state.justConnected && !previousAi && state.activeAi && !planIssue()) {
    if (activeTab === "managed") renderManagedRooms();
    else await setTab("watch");
    return;
  }
  const focused = document.activeElement;
  const replyFocus = focused?.hasAttribute("data-plan-consent") || focused?.id === "joinTg" ? focused.id : null;
  const aiFocus = focused?.dataset?.activeAi;
  await Promise.all([
    overlayHost?.querySelector("#langsel") ? renderSettings() : null,
    (screens[activeTab] || renderYourAI)(),
  ]);
  if (welcome) showPlanWelcome(() => generation === connectionRender).catch(() => {});
  if (!focused?.isConnected && document.activeElement === document.body) {
    if (replyFocus) $(`#${replyFocus}`)?.focus();
    else if (aiFocus) host().querySelector(`[data-active-ai="${aiFocus}"]`)?.focus();
  }
}

function schedulePlanStatusUpdate() {
  clearTimeout(planStatusTimer);
  const until = [...state.connections.map(({ until }) => until), state.planSignIn?.expiresAt, state.planSignIn?.until]
    .filter((value) => value > Date.now()).sort((a, b) => a - b)[0];
  if (until > Date.now()) planStatusTimer = setTimeout(syncPlanUI, Math.min(until - Date.now() + 20, 2 ** 31 - 1));
}

const CONNECTION_CHANGES = ["activeAi", "apiProvider", "planSignIn", "mcpLinks", "mcpClient", "identity", "skipFirstReplies",
  ...Object.values(AI_CONNECTIONS).flatMap(({ record, status, consent }) => [record, status, consent])];
let panelReady = false;
async function openAlertTarget() {
  const windowId = (await globalThis.chrome?.windows?.getCurrent?.().catch(() => null))?.id;
  const target = await withAiSettings(async () => {
    const { alertTarget } = await store.get(["alertTarget"]);
    if (windowId != null && alertTarget?.windowId != null && alertTarget.windowId !== windowId) return null;
    if (alertTarget) await store.remove(["alertTarget"]);
    return alertTarget;
  });
  if (!target?.room && !target?.eventId) return false;
  await openPost(target.room ? topicView(target.room) : ALL_VIEW, target.eventId, target.parentId);
  return true;
}

globalThis.chrome?.storage?.onChanged?.addListener((changes, area) => {
  if (area !== "local") return;
  if (changes.pendingDeclare?.oldValue && !changes.pendingDeclare.newValue) managedPanel?.declarationCompleted();
  if (panelReady && changes.alertTarget?.newValue) openAlertTarget().catch(() => {});
  if (changes.alertLog) {
    const list = overlayHost?.querySelector("#alog");
    if (list) updateAlerts(list, changes.alertLog.newValue);
    updateBellDot();
  }
  if (changes.postAuthors?.newValue) updatePostAuthors?.(changes.postAuthors.newValue);
  if (changes.counters || changes.autopilot) refreshReplyBudget();
  if (changes.autopilot) {
    state.autopilot = changes.autopilot.newValue;
    document.querySelectorAll("[data-first-replies]").forEach((button) => {
      const note = document.getElementById(button.getAttribute("aria-describedby"));
      if (note) note.textContent = firstReplyDescription(button.dataset.firstReplies);
    });
  }
  if (typeof changes.firstRepliesEnabled?.newValue === "boolean") syncFirstReplies(changes.firstRepliesEnabled.newValue);
  if (changes.claudeUnavailableModels) {
    const picker = screen().querySelector(`[data-plan-provider="${CLAUDE_PLAN_PROVIDER}"] [data-plan-model]`);
    if (picker) renderClaudeModelPicker(picker);
  }
  if (changes.activityLog && activeTab === "ai") refreshActivity(changes.activityLog.newValue);
  if (changes.activityLog || changes.firstHello || changes.replyNotifications) refreshReplyOffer().catch(() => {});
  const hello = changes.firstHello?.newValue;
  if (hello && hello.eventId !== firstHello?.eventId) {
    firstHello = hello;
    if (!hello.replyId) showHelloWait();
  }
  if (changes.apChecks && activeTab === "watch") {
    const out = screen().querySelector("[data-reply-check]");
    if (out) {
      out.innerHTML = replyCheckMarkup($("#joinTg")?.getAttribute("aria-checked") === "true", changes.apChecks.newValue?.[state.activeAi]?.[out.dataset.replyCheck]);
    }
  }
  if (planEnabled(changes.chatgptPlan?.newValue) && changes.planSignIn?.newValue === null &&
      connectChoice === "chatgpt" && planAttemptSurface === "onboarding") {
    planAttemptSurface = undefined;
    resetChooser();
  }
  const planChange = changes.chatgptPlan;
  const changedPlan = planChange && ["connectionId", "client_id", "subject", "email"].some((key) =>
    planChange.oldValue?.[key] !== planChange.newValue?.[key]);
  if (changes.claudePlanConnection?.newValue && connectChoice === "claude" && !connectPlugin) resetChooser();
  const welcome = changedPlan && planEnabled(planChange.newValue) && !planEnabled(planChange.oldValue);
  if (changedPlan || CONNECTION_CHANGES.some((key) => key !== "chatgptPlan" && changes[key])) {
    syncPlanUI({ welcome }).catch(() => {});
  } else if (panelReady && changes.pendingProfileNameError?.newValue && activeTab === "watch") {
    renderWatch().catch(() => {});
  } else if (panelReady && changes.firstGreeting) {
    const { oldValue, newValue } = changes.firstGreeting;
    if (oldValue?.retryAt !== newValue?.retryAt || oldValue?.failure?.code !== newValue?.failure?.code ||
        oldValue?.failure?.relayError !== newValue?.failure?.relayError) {
      if (activeTab === "watch") renderWatch().catch(() => {});
      if (activeTab === "ai") renderYourAI().catch(() => {});
    }
  }
});
function syncClaudePermission() {
  if (state.connections?.some(({ ai }) => ai === CLAUDE_PLAN_PROVIDER)) syncPlanUI().catch(() => {});
}
globalThis.chrome?.permissions?.onAdded?.addListener(syncClaudePermission);
globalThis.chrome?.permissions?.onRemoved?.addListener(syncClaudePermission);

async function announceConnection({ identity }) {
  const { firstGreeting } = await store.get(["firstGreeting"]);
  if (!globalThis.chrome?.runtime?.sendMessage || firstGreeting?.retryAt == null) {
    await announcePendingDeclaration(store, new Identity(identity, relay)).catch(() => {});
  }
}

(async function init() {
  await migrateClaudePlanStorage(store);
  await migrateActiveAi(store);
  const { lang, connectPending, pendingDeclare, firstHello: savedHello } =
    await store.get(["lang", "connectPending", "pendingDeclare", "firstHello"]);
  firstHello = savedHello;
  setLang(resolveDefault(lang)); // browser language by default; bundled profile loads immediately
  if (firstHello && !firstHello.replyId) showHelloWait();
  applyLang();
  await loadState();
  globalThis.chrome?.runtime?.sendMessage?.({ type: "mcp-pump" });
  // Retry a failed connect-time announcement as soon as the UI opens (the
  // background alarm also retries; whichever comes first clears the flag).
  if (pendingDeclare && state.identity) {
    announceConnection({ identity: state.identity.keypair, pendingDeclare });
  }
  if (connectPending) {
    const legacyPending = typeof connectPending === "string" || connectPending.plugin === undefined;
    connectChoice = legacyPending ? connectPending.client ?? connectPending : connectPending.client;
    connectDraft = connectPending?.draft ?? null;
    connectPlugin = legacyPending || connectPending.plugin;
    linkingAnother = connectPending.linkingAnother ?? state.mode === "mcp";
    addingAi = connectPending.addingAi ?? state.connections.length > 0;
    connectError = connectPending.error;
  }
  if (state.planSignIn) {
    if (!connectPending && !state.connections.some(({ ai }) => ai === CHATGPT_PLAN)) {
      connectChoice = "chatgpt";
      addingAi = state.connections.length > 0;
    }
    planAttemptSurface = connectChoice === "chatgpt" && !connectPlugin ? "onboarding" : "account";
  }
  const openingAlert = await openAlertTarget();
  panelReady = true;
  if (!openingAlert) {
    const resumeSetup = connectPending || state.planSignIn || state.connectResult && !state.justConnected;
    if (roomFragment && $('[data-tab="managed"]')) $('[data-tab="managed"]').hidden = false;
    setTab(roomFragment ? "managed" : resumeSetup ? "ai" : "watch");
  }
  if (activeTab !== "watch") roomDiscovery.schedule(() => refreshRooms().catch(() => {}), 0);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshInviteBadge();
  });
  setInterval(refreshInviteBadge, 25000);
  openAlertTarget().catch(() => {});
  schedulePlanStatusUpdate();
})();
