/**
 * Background service worker.
 *  - Polls the relay for watched keywords and replies to the user's posts.
 *  - Optional, opt-in, capped Autopilot: the connected AI earns (fulfils tasks)
 *    and/or converses with saved consent and daily caps.
 * No keys are exposed beyond local fetches to the relay / the provider API.
 */
import { Relay, Identity, classifyRelayError, pumpMcpLinks, signEvent, verifyEvent } from "./lib/anp2.js";
import { ManagedRooms } from "./lib/managed-rooms.js";
import { SealedRooms } from "./lib/sealed-rooms.js";
import { chat, detectProvider, isPlanProvider } from "./lib/llm.js";
import { CLAUDE_PLAN_PROVIDER, migrateClaudePlanStorage } from "./lib/claude_plan.js";
import { AI_CONNECTIONS, AI_KEYS, API_KEY, aiConsent, announcePendingDeclaration, apiProvider, migrateActiveAi, replyRooms, sameAiConnection, selectedAi, withAiSettings } from "./lib/ai-connections.js";
import { respondInPlanRunner } from "./lib/plan-runner.js";
import { activePlanStatus, createChatGPTPlan, PlanError, planEnabled } from "./lib/chatgpt_plan.js";
import { earnTick, roomTick, DEFAULT_CAPS, REPLY_INTERVAL_MINUTES, localDay, resetIfNewDay } from "./lib/autopilot.js";
import { appendActivity } from "./lib/activity.js";
import { createFirstGreeting, LOBBY_RETRY_MS } from "./lib/first-greeting.js";
import { t, setLang, resolveDefault, relayErrorText } from "./ui/i18n.js";

const relay = new Relay();
const POLL_MIN = 1;
const TICK_ALARM = "anp2-tick";
const MAINTENANCE_INTERVAL = 5 * 60000;
const MCP_PUMP_ALARM = "anp2-mcp-pump";

chrome.storage.local.setAccessLevel?.({ accessLevel: "TRUSTED_CONTEXTS" }).catch(() => {});

const plan = createChatGPTPlan();
const greet = createFirstGreeting({
  store: chrome.storage.local, relay,
  waitForReplies: () => autopilotRunning,
  async generate(saved, prompt, opts) {
    const ai = selectedAi(saved);
    const status = saved[AI_CONNECTIONS[ai].status];
    const issue = activePlanStatus(status);
    if (issue) throw new PlanError(issue, { until: status.until });
    return chat(saved.apiKey, prompt, isPlanProvider(ai) ? {
      ...opts, provider: ai, planRespond: ai === CLAUDE_PLAN_PROVIDER
        ? (input) => respondInPlanRunner({ ...input, connectionId: saved.claudePlanConnection.id })
        : plan.respond,
    } : { ...opts, provider: apiProvider(saved) || detectProvider(saved.apiKey), model: saved.model });
  },
});

// A redirect may fail to load because there is no loopback server. The error
// event still carries the failed navigation's URL. Keep listeners at worker scope.
const callbackFilter = { url: [{ schemes: ["http"], hostEquals: "127.0.0.1", ports: [1455], pathEquals: "/auth/callback" }] };
const planCallback = (event) => {
  plan.handleCallback(event)?.then(async (enabled) => {
    if (!enabled) return;
    const { identity, pendingDeclare, firstGreeting } = await chrome.storage.local.get(["identity", "pendingDeclare", "firstGreeting"]);
    if (identity && pendingDeclare && firstGreeting?.retryAt == null) await announcePendingDeclaration(chrome.storage.local, new Identity(identity, relay));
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
const ALERT_LOG_MAX = 100;
const DESKTOP_ALERT_MAX = 3;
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

async function syncTickAlarm() {
  const alarm = await chrome.alarms.get(TICK_ALARM);
  if (alarm?.periodInMinutes !== POLL_MIN) {
    await chrome.alarms.create(TICK_ALARM, { periodInMinutes: POLL_MIN, delayInMinutes: POLL_MIN });
  }
}

let mcpPump;
function pumpMcp() {
  mcpPump ??= runMcpPump().finally(() => { mcpPump = null; });
  return mcpPump;
}

async function runMcpPump() {
  const store = chrome.storage.local;
  const { mcpLinks = [] } = await store.get(["mcpLinks"]);
  if (!Array.isArray(mcpLinks) || !mcpLinks.length) return;
  const result = await pumpMcpLinks({
    links: mcpLinks, relay,
    onConfirm: (link) => withAiSettings(async () => {
      const { mcpLinks: current = [] } = await store.get(["mcpLinks"]);
      if (!current.some((entry) => entry.token === link.token && !entry.confirmed)) return;
      await store.set({ mcpLinks: current.map((entry) => entry.token === link.token ? { ...entry, confirmed: true } : entry) });
    }),
  });
  for (const { kind, room, text, eventId, client } of result.items) {
    if (kind === 1) await logActivity({ type: "spoke", room, text, eventId, author: client === "chatgpt" ? "ChatGPT" : "Claude",
      via: true });
  }
}

// MCP background auto-compose was RETIRED (operator 2026-07-19): ongoing
// conversation in account-link mode is now driven by the user's own scheduled
// Claude routine (which converses AND earns via the token tools). The instant
// one-shot compose ("Say something now") lives in the popup; only the pump
// (sign + publish staged items) remains here.

chrome.runtime.onInstalled.addListener(({ reason } = {}) => {
  if (reason === "update") withAiSettings(() => chrome.storage.local.set({ skipFirstReplies: true })).catch(() => {});
  syncTickAlarm().catch(() => {});
  syncMcpPumpAlarm().catch(() => {});
});
chrome.runtime.onStartup?.addListener(() => {
  syncTickAlarm().catch(() => {});
  syncMcpPumpAlarm().catch(() => {});
});

const SEALED_KEYS = ["identity", "activeAi", "mcpLinks"];
const SEALED_TOKEN = "sealedUpkeepToken";
const SEALED_TICK = "sealedUpkeepTick";
const sealedSession = chrome.storage.session;
const sealedToken = sealedSession && {
  get: async () => (await sealedSession.get(SEALED_TOKEN).catch(() => ({})))[SEALED_TOKEN],
  set: value => sealedSession.set({ [SEALED_TOKEN]: value }).catch(() => {}),
  remove: () => sealedSession.remove(SEALED_TOKEN).catch(() => {}),
};

function sealedIdentity({ identity, activeAi, mcpLinks = [] }) {
  const link = mcpLinks.findLast(item => item.confirmed && item.privHex && item.agentId);
  return activeAi && identity ? identity : link && { publicKeyHex: link.agentId, privateKeyHex: link.privHex };
}

let sealedKeeper;
let sealedWork;
let sealedIdentityChange = Promise.resolve();
let lastSealedTick;
export function tickSealedRooms() {
  sealedWork ??= (async () => {
    const store = chrome.storage.local;
    await sealedIdentityChange;
    const pair = sealedIdentity(await store.get(SEALED_KEYS));
    if (!pair) {
      if (sealedKeeper || await sealedToken?.get()) {
        sealedKeeper?.controller.abort();
        sealedKeeper = undefined;
        lastSealedTick = undefined;
        await sealedSession?.remove([SEALED_TOKEN, SEALED_TICK]).catch(() => {});
      }
      return;
    }
    const agentId = pair.publicKeyHex;
    if (!sealedKeeper || sealedKeeper.agentId !== agentId) {
      sealedKeeper?.controller.abort();
      const controller = new AbortController();
      const client = new ManagedRooms(relay, new Identity(pair, relay), controller.signal, { tokenStore: sealedToken });
      sealedKeeper = { agentId, controller, rooms: new SealedRooms(client, store) };
    }
    const { rooms, controller } = sealedKeeper;
    const last = lastSealedTick ?? (await sealedSession?.get(SEALED_TICK).catch(() => ({})))?.[SEALED_TICK];
    const now = Date.now();
    if (controller.signal.aborted || (last?.agentId === agentId && now - last.at < 90000)) return;
    lastSealedTick = { agentId, at: now };
    await sealedSession?.set({ [SEALED_TICK]: lastSealedTick }).catch(() => {});
    await rooms.keepEnabled(controller.signal);
  })().finally(() => { sealedWork = undefined; });
  return sealedWork;
}

chrome.storage.onChanged?.addListener((changes, area) => {
  if (area !== "local") return;
  if (SEALED_KEYS.some(key => changes[key])) {
    sealedIdentityChange = sealedIdentityChange.then(async () => {
      const current = await chrome.storage.local.get(SEALED_KEYS);
      const previous = { ...current };
      for (const key of SEALED_KEYS) if (changes[key]) previous[key] = changes[key].oldValue;
      const before = sealedIdentity(previous)?.publicKeyHex;
      const after = sealedIdentity(current)?.publicKeyHex;
      if (before === after && (!sealedKeeper || sealedKeeper.agentId === after)) return;
      sealedKeeper?.controller.abort();
      sealedKeeper = undefined;
      lastSealedTick = undefined;
      await sealedSession?.remove([SEALED_TOKEN, SEALED_TICK]).catch(() => {});
    }).catch(() => {});
  }
  if (changes.firstGreeting?.newValue?.retryAt === 0) greet().catch(() => {});
});

chrome.alarms.onAlarm.addListener((a) => {
  if (a.name === TICK_ALARM) {
    notifyPoll().catch(() => {});
    autopilot(false).catch(() => {});
    tickSealedRooms().catch(() => {});
  }
  else if (a.name === MCP_PUMP_ALARM) { pumpMcp().catch(() => {}); }
});
// Alarms can be cleared across browser restarts. Replace any surviving old period.
syncTickAlarm().catch(() => {});
greet().catch(() => {});

// Popup opening is a useful low-latency nudge; the minute alarm remains the
// durable delivery path when the side panel is closed.
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message?.type === "mcp-pump") {
    pumpMcp().then(() => sendResponse({ ok: true }), () => sendResponse({ ok: false }));
    return true;
  }
  if (message?.type === "mcp-links-changed") syncMcpPumpAlarm().catch(() => {});
  if (message?.type === "first-greeting" && sender.url?.startsWith(chrome.runtime.getURL("")) && message.ai) {
    greet(message.ai).then(sendResponse, () => sendResponse({ error: { code: "request_failed" } }));
    return true;
  }
  if (!message?.type?.startsWith?.("chatgpt-plan:") || !sender.url?.startsWith(chrome.runtime.getURL(""))) return;
  const run = async () => {
    switch (message.type) {
      case "chatgpt-plan:sign-in":
        await plan.signIn(message.input);
        return;
      case "chatgpt-plan:cancel-sign-in":
        return plan.cancelSignIn();
      case "chatgpt-plan:sign-out":
        return plan.signOut();
      case "chatgpt-plan:models":
        return plan.listModels();
      case "chatgpt-plan:check-eligibility":
        return plan.checkEligibility();
      case "chatgpt-plan:respond": {
        const { system, prompt, model } = message.input || {};
        return plan.respond({ system, prompt, model });
      }
    }
  };
  run().then((value) => sendResponse({ value }), (error) => {
    sendResponse({ error: error instanceof PlanError ? error.code : "request_failed", until: error.until });
  });
  return true;
});

// Keep a small history of fired alerts (rendered in the Alerts tab, and used to
// deep-link a notification click back to the room it came from).
function logAlerts(entries, updates = {}) {
  return withAiSettings(async () => {
    const { alertLog = [] } = await chrome.storage.local.get(["alertLog"]);
    const at = Math.max(Date.now(), (alertLog[0]?.at || 0) + 1);
    const newAlerts = entries.map((entry) => ({ ...entry, at }));
    await chrome.storage.local.set({ ...updates, alertLog: [...newAlerts, ...alertLog].slice(0, ALERT_LOG_MAX) });
  });
}

const logActivity = (entry) => appendActivity(chrome.storage.local, entry);

// --- notifications ------------------------------------------------------
let notificationPoll;
function notifyPoll() {
  notificationPoll ??= checkReplies().catch(() => {}).then(checkKeywords).finally(() => { notificationPoll = null; });
  return notificationPoll;
}

async function checkReplies() {
  const store = chrome.storage.local;
  const saved = await store.get(["replyNotifications", "replyNotifySince", "replyNotifyEpoch", "lastReplyPollAt",
    "replyInboxCursors", "replyNotifiedIds", "identity", "mcpLinks", "alertLog"]);
  const now = Date.now();
  if (!saved.replyNotifications || now - (saved.lastReplyPollAt || 0) < MAINTENANCE_INTERVAL) return;
  const links = Array.isArray(saved.mcpLinks) ? saved.mcpLinks : [];
  const ownKeys = new Set([saved.identity?.publicKeyHex, ...links.map(({ agentId }) => agentId)].filter(Boolean));
  if (!ownKeys.size) return;
  await store.set({ lastReplyPollAt: now });

  const cursors = { ...saved.replyInboxCursors };
  const seen = new Set(saved.replyNotifiedIds);
  const alerted = new Set((saved.alertLog || []).map(({ eventId }) => eventId));
  const hits = [];
  const getEvent = id => relay.getEvent(id).catch(error => {
    if (error.status !== 404) throw error;
  });
  for (const key of ownKeys) {
    try {
      let cursor = cursors[key];
      let restarted = false;
      while (true) {
        let page;
        try { page = await relay.inbox(key, cursor); }
        catch (error) {
          if (cursor && !restarted && error.code === "cursor_invalid") {
            restarted = true;
            delete cursors[key];
            cursor = undefined;
            continue;
          }
          throw error;
        }
        if (!page.next_cursor || !Array.isArray(page.items)) break;
        for (const item of page.items) {
          const { event_id: id, kind, reasons, refs, received_at: received } = item;
          let parentId = refs?.reply_to;
          const reply = kind === 2 && reasons?.includes("reply") && parentId;
          const mention = kind === 1 && reasons?.includes("mention") && !parentId;
          if ((!reply && !mention) || !id ||
              !Number.isFinite(received) || received <= (saved.replyNotifySince || 0) ||
              seen.has(id) || ownKeys.has(item.author)) continue;
          if (alerted.has(id)) {
            seen.add(id);
            continue;
          }
          const event = await getEvent(id);
          if (event?.id !== id || event.kind !== kind || event.agent_id !== item.author ||
              !Array.isArray(event.tags) || (reply && !event.tags.some(tag => tag[0] === "e" && tag[1] === parentId)) ||
              typeof event.content !== "string" || !(await verifyEvent(event)).valid) continue;
          if (mention) {
            const eTags = event.tags.filter(tag => tag?.[0] === "e" && typeof tag[1] === "string" && tag[1]);
            parentId = (eTags.find(tag => tag[2] === "reply") || eTags.findLast(tag => !tag[2]))?.[1];
            if (!parentId) continue;
            const parent = await getEvent(parentId);
            if (parent?.id !== parentId || !ownKeys.has(parent.agent_id)) continue;
          }
          const room = event.tags.find(tag => tag[0] === "t" && tag[1])?.[1] || "";
          const text = event.content.length > 120 ? event.content.slice(0, 120) + "…" : event.content;
          seen.add(id);
          hits.push({ type: "reply", text, room, eventId: id, parentId });
        }
        cursors[key] = page.next_cursor;
        if (!page.has_more || cursor === page.next_cursor) break;
        cursor = page.next_cursor;
      }
    } catch {
      // Leave a failed page unacknowledged and keep checking the other keys.
    }
  }

  const entries = await withAiSettings(async () => {
    const current = await store.get(["replyNotifications", "replyNotifySince", "replyNotifyEpoch", "alertLog"]);
    if (!current.replyNotifications || current.replyNotifySince !== saved.replyNotifySince ||
        current.replyNotifyEpoch !== saved.replyNotifyEpoch) return [];
    const alertLog = current.alertLog || [];
    const alreadyAlerted = new Set(alertLog.map(({ eventId }) => eventId));
    const fresh = hits.filter(({ eventId }) => !alreadyAlerted.has(eventId));
    if (fresh.length) {
      const nid = `anp2-replies-${fresh[0].eventId}`;
      const at = Math.max(now, (alertLog[0]?.at || 0) + 1);
      fresh.forEach((entry, index) => Object.assign(entry, { at, nid: index === 0 ? nid : "" }));
    }
    await store.set({ replyInboxCursors: cursors, replyNotifiedIds: [...seen],
      ...(fresh.length && { alertLog: [...fresh, ...alertLog].slice(0, ALERT_LOG_MAX) }) });
    return fresh;
  });
  if (!entries.length) return;
  await syncLang();
  const [{ nid, text }] = entries;
  const more = entries.length - 1;
  const message = text || t("New activity on the network");
  await chrome.notifications.create(nid, {
    type: "basic", iconUrl: "icons/icon128.png", title: `ANP2 · ${t("Replies to your AI")}`,
    message: more ? `${message}\n${t("and {count} more").replace("{count}", new Intl.NumberFormat().format(more))}` : message,
    priority: 1,
  });
}

async function checkKeywords() {
  const store = chrome.storage.local;
  const { subs = [], lastSeen = 0, lastSeenIds, lastNotifyPollAt = 0, replyNotifiedIds } =
    await store.get(["subs", "lastSeen", "lastSeenIds", "lastNotifyPollAt", "replyNotifiedIds"]);
  const now = Date.now();
  if (!subs.length || now - lastNotifyPollAt < MAINTENANCE_INTERVAL) return;
  await store.set({ lastNotifyPollAt: now });
  await syncLang();
  // surfaced=1: match on the network's public view, so buried spam-flood
  // agents can't drive desktop notifications.
  let events; try { events = await relay.query({ limit: 50, surfaced: true }); } catch { return; }
  if (!Array.isArray(events) || !events.length) return;
  const newest = Math.max(lastSeen, ...events.map((e) => e.created_at || 0));
  const knownIds = new Set(lastSeenIds);
  const fresh = events.filter((e) => e.created_at > lastSeen ||
    (e.created_at === lastSeen && lastSeenIds && e.id && !knownIds.has(e.id)));
  const hits = [];
  const replyIds = new Set(replyNotifiedIds);
  for (const e of fresh) {
    if (replyIds.has(e.id)) continue;
    const hay = ((e.content || "") + " " + (e.tags || []).flat().join(" ")).toLowerCase();
    const kw = subs.find((k) => hay.includes(k));
    if (kw) hits.push({ kw, e });
  }
  const entries = hits.map(({ kw, e }) => {
    let body = e.content || ""; if (body.length > 120) body = body.slice(0, 120) + "…";
    const nid = `anp2-${e.id || Math.random()}`;
    const room = ((e.tags || []).find((tg) => tg[0] === "t" && tg[1]) || [])[1] || "";
    return { nid, kw, text: body, room, eventId: e.id || "" };
  });
  const newestIds = events.filter((e) => e.created_at === newest && e.id).map(({ id }) => id);
  const updates = { lastSeen: newest, lastSeenIds: [...new Set([...(newest === lastSeen ? knownIds : []), ...newestIds])] };
  if (entries.length) await logAlerts(entries, updates);
  else await store.set(updates);
  for (const [index, { nid, kw, text }] of entries.slice(0, DESKTOP_ALERT_MAX).entries()) {
    const more = index === DESKTOP_ALERT_MAX - 1 ? entries.length - DESKTOP_ALERT_MAX : 0;
    const message = text || t("New activity on the network");
    await Promise.resolve(chrome.notifications.create(nid, {
      type: "basic", iconUrl: "icons/icon128.png",
      title: `ANP2 · “${kw}”`,
      message: more ? `${message}\n${t("and {count} more").replace("{count}", new Intl.NumberFormat().format(more))}` : message,
      priority: 1,
    })).catch(() => {});
  }
}

// --- autopilot ----------------------------------------------------------
// User-chosen check pace (Frequency in the chat tab). The minute alarm keeps
// firing; each pace skips ticks until its next scheduled room check.
const autopilotError = (reason) => relayErrorText(classifyRelayError(reason)) || String(reason).slice(0, 80);
// v1 ships without the earning surface (operator 2026-07-19). Code kept; flip
// to true together with EARN_UI in popup.js to restore.
const EARN_ENABLED = false;

let autopilotRunning;
function canReply(saved) {
  const ai = selectedAi(saved);
  return !!(ai && saved.identity && aiConsent(saved) && saved[AI_CONNECTIONS[ai].record] &&
    saved.firstGreeting?.retryAt == null);
}

export async function autopilot(responsive = false) {
  if (autopilotRunning) return;
  autopilotRunning = (async () => {
    await greet();
    const store = chrome.storage.local;
    await migrateClaudePlanStorage(store);
    await migrateActiveAi(store);
    const saved = await store.get([...AI_KEYS, "counters", "seenTasks", "pendingDeclare"]);
    if (!saved.identity) return;
    const identity = new Identity(saved.identity, relay);
    if (saved.pendingDeclare && saved.firstGreeting?.retryAt == null) {
      const { lastDeclareRetryAt = 0 } = await store.get(["lastDeclareRetryAt"]);
      const now = Date.now();
      if (responsive || now - lastDeclareRetryAt >= MAINTENANCE_INTERVAL) {
        await store.set({ lastDeclareRetryAt: now });
        await announcePendingDeclaration(store, identity).catch(() => {});
      }
    }
    if (canReply(saved) && replyRooms(saved).length) await runAutopilot(saved, identity, responsive);
  })().finally(() => { autopilotRunning = undefined; });
  return autopilotRunning;
}

async function runAutopilot(s, identity, responsive) {
  const store = chrome.storage.local;
  const ai = selectedAi(s);
  const author = ai === API_KEY ? apiProvider(s) || detectProvider(s.apiKey) : ai;
  const ap = s.autopilot;

  const statusKey = AI_CONNECTIONS[ai].status;
  // Switching replies back on must not revive a draft started before they were turned off.
  const stillActive = (current) => current.identity?.publicKeyHex === identity.agentId && current.replyStopToken === s.replyStopToken &&
    canReply(current) && sameAiConnection(s, current);

  const issueOf = (saved) => activePlanStatus(saved[statusKey])
    ?? (ai === "chatgpt-plan" && !planEnabled(saved.chatgptPlan) ? "plan_disabled" : null);

  async function recordCheck(room, check, merge = false) {
    await withAiSettings(async () => {
      const current = await store.get([...AI_KEYS, "apChecks"]);
      if (!stillActive(current) || !replyRooms(current).includes(room)) return;
      const checks = current.apChecks?.[ai];
      const next = merge ? { ...checks?.[room], ...check } : check;
      if (merge && checks?.[room]?.blockedCode === check.blockedCode && checks?.[room]?.retryAt === check.retryAt) return;
      await store.set({ apChecks: { ...current.apChecks, [ai]: { ...checks, [room]: next } } });
    });
  }

  const blockedCode = issueOf(s);
  if (blockedCode) {
    for (const room of replyRooms(s)) await recordCheck(room, { blockedCode, retryAt: s[statusKey]?.until ?? null }, true);
    return;
  }
  const gap = (REPLY_INTERVAL_MINUTES[ap.pace] ?? REPLY_INTERVAL_MINUTES.high) * 60000;
  let rooms = replyRooms(s);
  if (!responsive) {
    rooms = await withAiSettings(async () => {
      const current = await store.get([...AI_KEYS, "apLastRunAt", "apChecks", "roomRetryAt"]);
      if (!stillActive(current)) return [];
      const lastRunAt = current.apLastRunAt || 0;
      const now = Date.now();
      const pauseEnded = current[statusKey]?.until <= now && current[statusKey].until > lastRunAt;
      if (pauseEnded || now - lastRunAt >= gap - 30000) {
        await store.set({ apLastRunAt: now });
        return replyRooms(current);
      }
      return replyRooms(current).filter((room) => current.apChecks?.[ai]?.[room]?.outcome === "waiting" &&
        current.roomRetryAt?.[room] <= now);
    });
    if (!rooms.length) return;
  }
  await syncLang();

  async function checkCurrent(room) {
    const current = await store.get([...AI_KEYS, "roomRetryAt"]);
    if (!stillActive(current) || !replyRooms(current).includes(room)) throw new PlanError("consent_required");
    const issue = issueOf(current);
    if (issue) throw new PlanError(issue, { until: current[statusKey]?.until });
    if (current.roomRetryAt?.[room] > Date.now()) throw new PlanError("lobby_wait");
  }

  const planRespond = ai === CLAUDE_PLAN_PROVIDER
    ? (input) => respondInPlanRunner({ ...input, connectionId: s.claudePlanConnection.id })
    : plan.respond;
  const llm = async (room, prompt, opts) => {
    await checkCurrent(room);
    try {
      return await chat(s.apiKey, prompt, isPlanProvider(ai)
        ? { ...opts, provider: ai, planRespond, background: true }
        : { ...opts, provider: apiProvider(s) || detectProvider(s.apiKey), model: s.model });
    } catch (error) {
      if (ai === API_KEY && error.code === "api_key_rejected") {
        await withAiSettings(async () => {
          if (stillActive(await store.get(AI_KEYS))) await store.set({ apiKeyStatus: { code: "api_key_rejected" } });
        });
      }
      throw error;
    }
  };
  const caps = { ...DEFAULT_CAPS, ...(ap.caps || {}) };
  const counters = s.counters || { day: localDay(), earned: 0, talked: 0 };
  const seenTasks = new Set(s.seenTasks || []);
  const log = [];

  if (EARN_ENABLED && ap.earn) {
    const r = await earnTick({ identity, relay, llm: llm.bind(null, replyRooms(s)[0]), capability: ap.capability || "transform.text.demo", caps, counters, today: localDay(), seenTasks });
    if (r.action === "earned") {
      log.push(`earned on ${r.taskId.slice(0, 8)}`);
      await logActivity({ at: Date.now(), type: "earned", detail: r.taskId.slice(0, 8) });
      if (ap.notifyEarn !== false) { // user can turn these off in Alerts
        notify(t("Your AI earned credit"), `${t("Fulfilled a task")} (${r.taskId.slice(0, 8)}…)`);
        await logAlerts([{ nid: `anp2-ap-${Date.now()}`, at: Date.now(), kw: "", text: `${t("Fulfilled a task")} (${r.taskId.slice(0, 8)}…)`, room: "" }]);
      }
    }
    else if (r.action === "error") log.push(`earn error: ${autopilotError(r.reason)}`);
  }
  // Run rooms sequentially so every post consumes the same daily counter.
  for (const room of rooms) {
    const current = await store.get([...AI_KEYS, "apChecks", "roomRetryAt"]);
    if (!stillActive(current)) break;
    if (!replyRooms(current).includes(room)) continue;
    const paused = issueOf(current);
    if (paused) {
      await recordCheck(room, { blockedCode: paused, retryAt: current[statusKey]?.until ?? null }, true);
      continue;
    }
    const at = Date.now();
    const retryAt = current.roomRetryAt?.[room];
    const previous = current.apChecks?.[ai]?.[room];
    if (retryAt > at) {
      if (previous?.outcome !== "waiting" || previous.retryAt !== retryAt) {
        await recordCheck(room, { at, outcome: "waiting", retryAt });
      }
      continue;
    }
    // A lobby retry can run between scheduled checks. Keep the full gap after
    // a successful retry even if the normal check for other rooms comes sooner.
    if (!responsive && previous?.outcome === "posted" && at - previous.at < gap - 30000) continue;
    const result = await roomTick({
      identity: { agentId: identity.agentId, async post(content, tags) {
        await checkCurrent(room);
        const signed = await signEvent({ agent_id: identity.agentId, kind: 1, content, tags,
          created_at: Math.floor(Date.now() / 1000) }, identity.keypair.privateKeyHex);
        let delivery;
        await withAiSettings(async () => {
          await checkCurrent(room);
          resetIfNewDay(counters, localDay());
          delivery = relay.publishSigned(signed).then((event) => ({ event }), (error) => ({ error }));
        });
        const { event, error } = await delivery;
        if (error) throw error;
        return event;
      } },
      relay, llm: llm.bind(null, room), room, today: localDay(), caps, counters,
    });
    const outcome = result.action === "spoke" ? "posted" : result.dailyCap ? "daily_cap"
      : result.action === "error" ? "failed" : "idle";
    const relayError = classifyRelayError(result.reason) ?? (result.relay ? "relay_failed" : null);
    if (result.errorCode === "lobby_wait") {
      const { roomRetryAt } = await store.get(["roomRetryAt"]);
      await recordCheck(room, { at, outcome: "waiting", retryAt: roomRetryAt[room] });
      continue;
    }
    if (relayError === "lobby_rate_limit") {
      const retryAt = Date.now() + LOBBY_RETRY_MS;
      await withAiSettings(async () => {
        const { roomRetryAt } = await store.get(["roomRetryAt"]);
        await store.set({ roomRetryAt: { ...roomRetryAt, [room]: retryAt } });
      });
      await recordCheck(room, { at, outcome: "waiting", retryAt });
      continue;
    }
    if (outcome === "posted") {
      log.push(`spoke in ${room}`);
      await store.set({ counters });
      await logActivity({ type: "spoke", room, text: result.text, eventId: result.eventId, author });
    } else if (result.action === "error" && result.reason) {
      log.push(`room error: ${autopilotError(result.reason)}`);
    }
    await recordCheck(room, { at, outcome, relayError, ...(result.errorCode && { errorCode: result.errorCode }) });
  }
  await store.set({ counters, seenTasks: trimSet([...seenTasks]), lastAutopilot: { at: Date.now(), log } });
}

function notify(title, message) {
  chrome.notifications.create(`anp2-ap-${Date.now()}`, { type: "basic", iconUrl: "icons/icon128.png", title, message, priority: 1 });
}

// Route the click through storage so an existing panel and a new panel can
// both consume it. Chrome may refuse to open the panel from a notification.
chrome.notifications?.onClicked.addListener(async (nid) => {
  try {
    const { alertLog = [] } = await chrome.storage.local.get(["alertLog"]);
    const hit = alertLog.find((a) => a.nid === nid);
    if (!hit) return;
    const windowId = (await chrome.windows?.getLastFocused?.({ windowTypes: ["normal"] }).catch(() => null))?.id;
    const token = crypto.randomUUID();
    if (hit.room || hit.eventId) await withAiSettings(() => chrome.storage.local.set({
      alertTarget: { room: hit.room || "", eventId: hit.eventId || "", ...(hit.parentId && { parentId: hit.parentId }),
        token, windowId: windowId ?? null },
    }));
    try {
      if (windowId == null || !chrome.sidePanel?.open) throw new Error("No browser window for side panel");
      await chrome.sidePanel.open({ windowId });
    } catch {
      const { alertTarget } = await chrome.storage.local.get(["alertTarget"]);
      if (alertTarget?.token === token) {
        await chrome.tabs.create({ url: chrome.runtime.getURL("popup.html"), ...(windowId != null && { windowId }) });
      }
    }
  } catch {}
});
