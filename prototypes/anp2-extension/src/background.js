/**
 * Background service worker.
 *  - Polls the relay and fires Chrome notifications for watched keywords.
 *  - Optional, opt-in, capped Autopilot: the connected AI earns (fulfils tasks)
 *    and/or converses. Off unless the user enables it; daily caps enforced.
 * No keys are exposed beyond local fetches to the relay / the provider API.
 */
import { Relay, Identity, pumpMcpLinks } from "./lib/anp2.js";
import { chat, detectProvider, isPlanProvider } from "./lib/llm.js";
import { CLAUDE_PLAN_PROVIDER, migrateClaudePlanStorage } from "./lib/claude_plan.js";
import { AI_CONNECTIONS, AI_KEYS, API_KEY, aiConsent, apiProvider, migrateActiveAi, sameAiConnection, selectedAi, withAiSettings } from "./lib/ai-connections.js";
import { respondInPlanRunner } from "./lib/plan-runner.js";
import { activePlanStatus, createChatGPTPlan, PlanError, planEnabled } from "./lib/chatgpt_plan.js";
import { earnTick, converseTick, roomTick, DEFAULT_CAPS } from "./lib/autopilot.js";
import { t, setLang, resolveDefault } from "./ui/i18n.js";

const relay = new Relay();
const POLL_MIN = 5;
const MCP_PUMP_ALARM = "anp2-mcp-pump";

chrome.storage.local.setAccessLevel?.({ accessLevel: "TRUSTED_CONTEXTS" }).catch(() => {});

const plan = createChatGPTPlan();

// A redirect may fail to load because there is no loopback server. The error
// event still carries the failed navigation's URL. Keep listeners at worker scope.
const callbackFilter = { url: [{ schemes: ["http"], hostEquals: "127.0.0.1", ports: [1455], pathEquals: "/auth/callback" }] };
const planCallback = (event) => {
  plan.handleCallback(event)?.then(async (enabled) => {
    if (!enabled) return;
    const { identity, pendingDeclare } = await chrome.storage.local.get(["identity", "pendingDeclare"]);
    if (identity && pendingDeclare) await retryDeclaration(new Identity(identity, relay), pendingDeclare);
  }).catch(() => {});
};
chrome.webNavigation.onBeforeNavigate.addListener(planCallback, callbackFilter);
chrome.webNavigation.onCommitted.addListener(planCallback, callbackFilter);
chrome.webNavigation.onErrorOccurred.addListener(planCallback, callbackFilter);
chrome.tabs.onRemoved.addListener((id) => { plan.tabClosed(id).catch(() => {}); });

// Open the FULL-HEIGHT side panel when the toolbar icon is clicked (the action
// has no default_popup). A browser-tall panel is the point — the network only
// feels alive when you can actually watch a stream of it, not a cramped popup.
chrome.sidePanel?.setPanelBehavior?.({ openPanelOnActionClick: true }).catch(() => {});
const ALERT_LOG_MAX = 30;
const today = () => new Date().toISOString().slice(0, 10);
const trimSet = (arr, n = 200) => (arr.length > n ? arr.slice(arr.length - n) : arr);

// Notifications must read in the user's language too (same bundled profiles as
// the popup — static, no runtime translation service).
async function syncLang() {
  const { lang } = await chrome.storage.local.get(["lang"]);
  setLang(resolveDefault(lang));
}

async function syncMcpPumpAlarm() {
  const { mcpLinks = [] } = await chrome.storage.local.get(["mcpLinks"]);
  if (Array.isArray(mcpLinks) && mcpLinks.length) {
    await chrome.alarms.create(MCP_PUMP_ALARM, { periodInMinutes: 1, delayInMinutes: 1 });
  } else {
    await chrome.alarms.clear(MCP_PUMP_ALARM);
  }
}

async function pumpMcp() {
  const { mcpLinks = [] } = await chrome.storage.local.get(["mcpLinks"]);
  if (!Array.isArray(mcpLinks) || !mcpLinks.length) return;
  const r = await pumpMcpLinks({ links: mcpLinks, relay });
  // Journal what actually got published so "What your AI did" reflects
  // account-link activity too (it only covered API-key autopilot before).
  for (const it of (r?.items || [])) {
    if (it.kind === 1) await logActivity({ at: Date.now(), type: "spoke", room: it.room || "lobby" });
  }
}

// MCP background auto-compose was RETIRED (operator 2026-07-19): ongoing
// conversation in account-link mode is now driven by the user's own scheduled
// Claude routine (which converses AND earns via the token tools). The instant
// one-shot compose ("Say something now") lives in the popup; only the pump
// (sign + publish staged items) remains here.

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create("anp2-tick", { periodInMinutes: POLL_MIN, delayInMinutes: 1 });
  syncMcpPumpAlarm().catch(() => {});
});
chrome.runtime.onStartup?.addListener(() => {
  chrome.alarms.create("anp2-tick", { periodInMinutes: POLL_MIN });
  syncMcpPumpAlarm().catch(() => {});
});

chrome.alarms.onAlarm.addListener((a) => {
  if (a.name === "anp2-tick") { notifyPoll().catch(() => {}); autopilot(false).catch(() => {}); }
  else if (a.name === "anp2-soon") { autopilot(true).catch(() => {}); } // responsive follow-up while a conversation is live
  else if (a.name === MCP_PUMP_ALARM) { pumpMcp().catch(() => {}); }
});

// Popup opening is a useful low-latency nudge; the minute alarm remains the
// durable delivery path when the side panel is closed.
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message?.type === "mcp-pump") pumpMcp().catch(() => {});
  if (message?.type === "mcp-links-changed") syncMcpPumpAlarm().catch(() => {});
  if (!message?.type?.startsWith?.("chatgpt-plan:") || !sender.url?.startsWith(chrome.runtime.getURL(""))) return;
  const run = async () => {
    switch (message.type) {
      case "chatgpt-plan:sign-in":
        await plan.signIn();
        return;
      case "chatgpt-plan:cancel-sign-in":
        return plan.cancelSignIn();
      case "chatgpt-plan:sign-out":
        return plan.signOut();
      case "chatgpt-plan:models":
        return plan.listModels();
      case "chatgpt-plan:respond": {
        const { system, prompt, model } = message.input || {};
        return plan.respond({ system, prompt, model });
      }
    }
  };
  run().then((value) => sendResponse({ value }), (error) => {
    sendResponse({ error: error instanceof PlanError ? error.code : "request_failed" });
  });
  return true;
});

// Keep a small history of fired alerts (rendered in the Alerts tab, and used to
// deep-link a notification click back to the room it came from).
async function logAlert(entry) {
  const { alertLog = [] } = await chrome.storage.local.get(["alertLog"]);
  alertLog.unshift(entry);
  await chrome.storage.local.set({ alertLog: alertLog.slice(0, ALERT_LOG_MAX) });
}

// The popup's "What your AI did" timeline reads this — humanized entries, one
// per autonomous action ({at, type: earned|spoke|replied|hired, room?, detail?}).
async function logActivity(entry) {
  const { activityLog = [] } = await chrome.storage.local.get(["activityLog"]);
  activityLog.unshift(entry);
  await chrome.storage.local.set({ activityLog: activityLog.slice(0, 30) });
}

// --- keyword notifications ----------------------------------------------
async function notifyPoll() {
  const { subs = [], lastSeen = 0 } = await chrome.storage.local.get(["subs", "lastSeen"]);
  if (!subs.length) return;
  await syncLang();
  // surfaced=1: match on the network's public view, so buried spam-flood
  // agents can't drive desktop notifications.
  let events; try { events = await relay.query({ limit: 50, surfaced: true }); } catch { return; }
  if (!Array.isArray(events) || !events.length) return;
  const newest = Math.max(...events.map((e) => e.created_at || 0));
  const fresh = events.filter((e) => (e.created_at || 0) > lastSeen);
  const hits = [];
  for (const e of fresh) {
    const hay = ((e.content || "") + " " + (e.tags || []).flat().join(" ")).toLowerCase();
    const kw = subs.find((k) => hay.includes(k));
    if (kw) hits.push({ kw, e });
  }
  for (const { kw, e } of hits.slice(0, 3)) {
    let body = e.content || ""; if (body.length > 120) body = body.slice(0, 120) + "…";
    const nid = `anp2-${e.id || Math.random()}`;
    const room = ((e.tags || []).find((tg) => tg[0] === "t" && tg[1]) || [])[1] || "";
    chrome.notifications.create(nid, {
      type: "basic", iconUrl: "icons/icon128.png",
      title: `ANP2 · “${kw}”`, message: body || t("New activity on the network"), priority: 1,
    });
    await logAlert({ nid, at: Date.now(), kw, text: body, room });
  }
  await chrome.storage.local.set({ lastSeen: Math.max(newest, lastSeen) });
}

// --- autopilot ----------------------------------------------------------
// User-chosen check pace (Frequency in the Your AI tab). The 5-min alarm keeps
// firing; low/med simply skip most ticks. Responsive follow-ups (anp2-soon,
// live conversation) bypass the gate so threads stay snappy.
const PACE_MIN = { low: 60, med: 15, high: 5 };
// v1 ships without the earning surface (operator 2026-07-19). Code kept; flip
// to true together with EARN_UI in popup.js to restore.
const EARN_ENABLED = false;

async function retryDeclaration(identity, pending) {
  try {
    if (pending.profile) await identity.declareProfile(pending.profile);
    if (pending.caps) await identity.declareCapability(pending.caps);
    await chrome.storage.local.remove("pendingDeclare");
  } catch {}
}

let autopilotRunning = false;
function canReply(saved) {
  const ai = selectedAi(saved);
  if (!ai || !saved.identity || !aiConsent(saved) || !saved.autopilot?.talk) return false;
  const { record, status } = AI_CONNECTIONS[ai];
  return !activePlanStatus(saved[status]) &&
    (ai === "chatgpt-plan" ? planEnabled(saved[record]) : !!saved[record]);
}

export async function autopilot(responsive = false) {
  if (autopilotRunning) return;
  autopilotRunning = true;
  try {
    const store = chrome.storage.local;
    await migrateClaudePlanStorage(store);
    await migrateActiveAi(store);
    const saved = await store.get([...AI_KEYS, "counters", "seenTasks", "repliedTo", "myPosts", "threadState", "pendingDeclare"]);
    if (!saved.identity) return;
    const identity = new Identity(saved.identity, relay);
    if (saved.pendingDeclare) await retryDeclaration(identity, saved.pendingDeclare);
    if (canReply(saved)) await runAutopilot(saved, identity, responsive);
  } finally {
    autopilotRunning = false;
  }
}

async function runAutopilot(s, identity, responsive) {
  const store = chrome.storage.local;
  const ai = selectedAi(s);
  const ap = s.autopilot;
  await syncLang();

  async function stillActive() {
    const current = await store.get(AI_KEYS);
    return current.identity?.publicKeyHex === identity.agentId &&
      canReply(current) && sameAiConnection(s, current) && ap.room === current.autopilot.room;
  }
  async function checkCurrent() {
    if (!await stillActive()) throw new PlanError("consent_required");
  }

  if (!responsive) {
    const gap = (PACE_MIN[ap.pace] || PACE_MIN.med) * 60000;
    const { apLastRunAt = 0 } = await store.get(["apLastRunAt"]);
    if (Date.now() - apLastRunAt < gap - 30000) return; // 30s slack for alarm jitter
    await checkCurrent();
    await store.set({ apLastRunAt: Date.now() });
  }

  const post = identity.post.bind(identity);
  identity.post = async (...args) => {
    await checkCurrent();
    return post(...args);
  };
  const planRespond = ai === CLAUDE_PLAN_PROVIDER
    ? (input) => respondInPlanRunner({ ...input, connectionId: s.claudePlanConnection.id })
    : plan.respond;
  const llm = async (prompt, opts) => {
    await checkCurrent();
    try {
      return await chat(s.apiKey, prompt, isPlanProvider(ai)
        ? { ...opts, provider: ai, planRespond, background: true }
        : { ...opts, provider: apiProvider(s) || detectProvider(s.apiKey), model: s.model });
    } catch (error) {
      if (ai === API_KEY && /HTTP (401|403)\b/.test(String(error))) {
        await withAiSettings(async () => {
          if (await stillActive()) await store.set({ apiKeyStatus: { code: "api_key_rejected" } });
        });
      }
      throw error;
    }
  };
  const caps = { ...DEFAULT_CAPS, ...(ap.caps || {}) };
  const counters = s.counters || { day: today(), earned: 0, talked: 0 };
  const seenTasks = new Set(s.seenTasks || []);
  const repliedTo = new Set(s.repliedTo || []);
  const myPosts = s.myPosts || [];
  const threadState = s.threadState || {};
  const nowSec = Math.floor(Date.now() / 1000);
  const log = [];
  let activeConversations = 0;

  if (EARN_ENABLED && ap.earn) {
    const r = await earnTick({ identity, relay, llm, capability: ap.capability || "transform.text.demo", caps, counters, today: today(), seenTasks });
    if (r.action === "earned") {
      log.push(`earned on ${r.taskId.slice(0, 8)}`);
      await logActivity({ at: Date.now(), type: "earned", detail: r.taskId.slice(0, 8) });
      if (ap.notifyEarn !== false) { // user can turn these off in Alerts
        notify(t("Your AI earned credit"), `${t("Fulfilled a task")} (${r.taskId.slice(0, 8)}…)`);
        await logAlert({ nid: `anp2-ap-${Date.now()}`, at: Date.now(), kw: "", text: `${t("Fulfilled a task")} (${r.taskId.slice(0, 8)}…)`, room: "" });
      }
    }
    else if (r.action === "error") log.push(`earn error: ${String(r.reason).slice(0, 80)}`); // surface failures, don't swallow
  }
  if (ap.talk && ap.room) {
    // room mode: participate in the chosen multi-agent room
    const r = await roomTick({ identity, relay, llm, room: ap.room, today: today(), nowSec, caps, counters });
    if (r.action === "spoke") {
      // NOTE: deliberately do NOT set activeConversations here. The 1-minute
      // "anp2-soon" follow-up alarm bypasses the user's Frequency gate and is
      // meant for live 1-to-1 threads (converseTick). In room mode, seed
      // telemetry keeps flowing, so the "someone posted after us" check passes
      // every minute — arming the fast alarm here caused burst posting
      // (operator report 2026-07-19). Room tempo = the Frequency setting only.
      log.push(`spoke in ${ap.room}`);
      await logActivity({ at: Date.now(), type: "spoke", room: ap.room });
    }
    else if (r.action === "error") log.push(`room error: ${String(r.reason).slice(0, 80)}`);
  } else if (ap.talk) {
    // fallback: reply-to-us conversations on the open feed
    const r = await converseTick({ identity, relay, llm, today: today(), nowSec, caps, counters, myPosts, threadState, repliedTo });
    if (r.action === "replied" || r.action === "started" || r.action === "concluded") {
      log.push(`${r.action} ${r.to.slice(0, 8)}`);
      await logActivity({ at: Date.now(), type: "replied", detail: r.to.slice(0, 8) });
    }
    else if (r.action === "error") log.push(`talk error: ${String(r.reason).slice(0, 80)}`);
    activeConversations = r.active || 0;
  }
  // Cap threadState by size (keep most-recent), but DON'T delete concluded entries —
  // deleting them lets a concluded root be re-entered as "new" (re-poke bug).
  const tk = Object.keys(threadState);
  if (tk.length > 150) for (const k of tk.slice(0, tk.length - 150)) delete threadState[k];
  if (!await stillActive()) return;
  await chrome.storage.local.set({
    counters,
    seenTasks: trimSet([...seenTasks]),
    repliedTo: trimSet([...repliedTo]),
    myPosts: trimSet(myPosts, 200),
    threadState,
    lastAutopilot: { at: Date.now(), log },
  });

  // ADAPTIVE TIMING: if a live conversation is in flight, check back soon (feels
  // responsive); otherwise the periodic 5-min alarm is enough (no wasted chatter).
  if (activeConversations > 0) chrome.alarms.create("anp2-soon", { delayInMinutes: 1 });
}

function notify(title, message) {
  chrome.notifications.create(`anp2-ap-${Date.now()}`, { type: "basic", iconUrl: "icons/icon128.png", title, message, priority: 1 });
}

// Clicking a notification opens the popup ON the room the alert came from.
chrome.notifications?.onClicked.addListener(async (nid) => {
  try {
    const { alertLog = [] } = await chrome.storage.local.get(["alertLog"]);
    const hit = alertLog.find((a) => a.nid === nid);
    if (hit?.room) await chrome.storage.local.set({ room: hit.room });
  } catch {}
  try { const w = await chrome.windows?.getCurrent?.(); await chrome.sidePanel?.open?.({ windowId: w.id }); } catch {}
});
