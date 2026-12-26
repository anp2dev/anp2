import { classifyRelayError, generateKeypair } from "./anp2.js";

export const CHATGPT_PLAN = "chatgpt-plan";
export const CLAUDE_PLAN = "claude-plan";
export const API_KEY = "apikey";

export const AI_CONNECTIONS = {
  [CHATGPT_PLAN]: { record: "chatgptPlan", status: "planStatus", consent: "planBackgroundConsent" },
  [CLAUDE_PLAN]: { record: "claudePlanConnection", status: "claudePlanStatus", consent: "claudePlanBackgroundConsent" },
  [API_KEY]: { record: "apiKey", status: "apiKeyStatus", consent: "apiKeyBackgroundConsent" },
};
const LEGACY_API_PROVIDERS = ["openai", "anthropic", "google", "openrouter"];
export const AI_KEYS = [
  "activeAi", "apiProvider", "provider", "mode", "model", "autopilot", "identity", "identityDraft", "mcpLinks",
  "planPreviousProvider", "claudePlanPrevious", "firstGreeting", "greeted", "mcpClient", "skipFirstReplies", "replyStopToken",
  ...Object.values(AI_CONNECTIONS).flatMap(({ record, status, consent }) => [record, status, consent]),
];

let settingsQueue = Promise.resolve();
export function withAiSettings(run) {
  if (globalThis.navigator?.locks) return navigator.locks.request("anp2-ai-settings", run);
  const result = settingsQueue.then(run);
  settingsQueue = result.catch(() => {});
  return result;
}

export function connectedAis(saved) {
  return Object.keys(AI_CONNECTIONS).filter((ai) => !!saved[AI_CONNECTIONS[ai].record]);
}

export function selectedAi(saved) {
  if (saved.activeAi !== undefined) return saved.activeAi;
  if (saved.provider === CHATGPT_PLAN || saved.provider === CLAUDE_PLAN) return saved.provider;
  if (saved.apiKey && (saved.mode === API_KEY || LEGACY_API_PROVIDERS.includes(saved.provider))) return API_KEY;
  if (saved.mode === CHATGPT_PLAN || saved.mode === CLAUDE_PLAN) return saved.mode;
  return connectedAis(saved)[0] ?? null;
}

export function apiProvider(saved) {
  return saved.apiProvider ?? [saved.provider, saved.planPreviousProvider, saved.claudePlanPrevious?.provider]
    .find((provider) => LEGACY_API_PROVIDERS.includes(provider));
}

export function aiConsent(saved, ai = selectedAi(saved)) {
  if (!ai) return false;
  const consent = saved[AI_CONNECTIONS[ai]?.consent];
  // Old API-key installations opted in via the room reply control.
  return consent === true || (ai === API_KEY && consent === undefined &&
    saved.activeAi === undefined && selectedAi(saved) === API_KEY && saved.autopilot?.talk === true);
}

export function replyRooms(saved, ai = selectedAi(saved)) {
  if (!ai) return [];
  const ap = saved.autopilot;
  if (ai !== selectedAi(saved)) return ap?.roomsByAi?.[ai] ?? [];
  return Array.isArray(ap?.rooms) ? ap.rooms : ap?.talk ? [ap.room || "lobby"] : [];
}

function legacyAiSettings(saved, activeAi = selectedAi(saved)) {
  const provider = apiProvider(saved);
  return {
    activeAi,
    ...(saved.apiKey && provider && { apiProvider: provider }),
    ...(saved.apiKey && { apiKeyBackgroundConsent: aiConsent(saved, API_KEY) }),
  };
}

export function migrateActiveAi(store) {
  return withAiSettings(async () => {
    const saved = await store.get(AI_KEYS);
    const activeAi = selectedAi(saved);
    const updates = saved.activeAi === undefined && activeAi ? legacyAiSettings(saved, activeAi) : {};
    if (saved.autopilot && !Array.isArray(saved.autopilot.rooms)) {
      const { room, talk, ...ap } = saved.autopilot;
      const roomsByAi = { ...ap.roomsByAi };
      for (const ai of connectedAis(saved)) {
        if (ai !== activeAi && room && aiConsent(saved, ai) && !roomsByAi[ai]) roomsByAi[ai] = [room];
      }
      updates.autopilot = { ...ap, rooms: talk ? [room || "lobby"] : [], roomsByAi };
    }
    if (Object.keys(updates).length) await store.set(updates);
  });
}

function selectionSettings(saved, activeAi) {
  const previous = selectedAi(saved);
  const { room, talk, ...ap } = saved.autopilot || {};
  const roomsByAi = { ...ap.roomsByAi };
  if (previous) roomsByAi[previous] = replyRooms(saved, previous);
  return {
    activeAi,
    autopilot: { ...ap, rooms: replyRooms(saved, activeAi), roomsByAi, earn: false },
  };
}

export function browserIdentity(saved) {
  if (saved.identity) return saved.identity;
  const link = saved.mcpLinks?.findLast((entry) => entry.privHex && entry.agentId);
  return link ? { publicKeyHex: link.agentId, privateKeyHex: link.privHex } : null;
}

function firstBrowserConnection(saved, ai) {
  const connected = connectedAis(saved);
  return !connected.length || (ai === CHATGPT_PLAN && !saved.identity &&
    connected.length === 1 && connected[0] === CHATGPT_PLAN);
}

export function offersFirstGreeting(saved, ai) {
  return firstBrowserConnection(saved, ai) && !saved.firstGreeting && saved.greeted === undefined &&
    (!browserIdentity(saved) || saved.mcpLinks?.length > 0);
}

export function offersFirstReplies(saved, ai) {
  return offersFirstGreeting(saved, ai) && !saved.skipFirstReplies && !saved.mcpLinks?.length &&
    !saved.mcpClient && saved.mode !== "mcp" && saved.activeAi === undefined && !connectedAis(saved).length &&
    Object.values(AI_CONNECTIONS).every(({ consent }) => saved[consent] === undefined);
}

function cancelFirstGreeting(saved) {
  if (saved.firstGreeting && !saved.firstGreeting.cancelled) {
    return { firstGreeting: { ...saved.firstGreeting, retryAt: null, cancelled: true } };
  }
}

// Use a public key prefix to give new profiles a stable default name.
export function automaticAgentName(agentId) {
  return "guest-" + agentId.slice(0, 12);
}

let declarationQueue = Promise.resolve();
export function announcePendingDeclaration(store, identity) {
  // The popup and background can both retry. Read the pending work under the lock.
  const run = async () => {
    const current = await store.get(["identity", "pendingDeclare"]);
    if (current.identity?.publicKeyHex !== identity.agentId || !current.pendingDeclare) return;
    const { profile, caps } = current.pendingDeclare;
    if (profile) {
      const defaults = [automaticAgentName(identity.agentId), "companion-" + identity.agentId.slice(0, 12)];
      const names = [profile.name, ...defaults.slice(defaults.indexOf(profile.name) + 1)];
      let refusal = null;
      for (const name of names) {
        const next = name === profile.name ? profile : { ...profile, name };
        if (next !== profile) await store.set({ pendingDeclare: { ...current.pendingDeclare, profile: next } });
        try {
          await identity.declareProfile(next);
          refusal = null;
          break;
        } catch (error) {
          const code = classifyRelayError(error);
          if (code !== "name_unavailable" && code !== "name_invalid") return;
          refusal = { agentId: identity.agentId, name, code };
        }
      }
      await store.set({ pendingProfileNameError: refusal, pendingDeclare: { caps } });
    }
    if (caps) {
      try {
        await identity.declareCapability(caps);
      } catch { return; }
    }
    await store.remove(["pendingDeclare"]);
  };
  if (globalThis.navigator?.locks) return navigator.locks.request("anp2-pending-declaration", run);
  const result = declarationQueue.then(run);
  declarationQueue = result.catch(() => {});
  return result;
}

export async function connectionSettings(saved, ai, { modelFamily = ai, keypair = generateKeypair, firstReplies } = {}) {
  const firstConnection = firstBrowserConnection(saved, ai);
  const existingIdentity = browserIdentity(saved);
  const identity = existingIdentity ?? saved.identityDraft ?? await keypair();
  const selection = firstConnection ? selectionSettings(saved, ai) : null;
  const offerReplies = offersFirstReplies(saved, ai);
  if (offerReplies && firstReplies === true) {
    selection.autopilot.rooms = [...new Set([...selection.autopilot.rooms, "lobby"])];
  }
  return {
    identity,
    ...(saved.identityDraft && { identityDraft: null }),
    ...(firstConnection && { ...selection, room: "lobby", justConnected: true }),
    ...(offerReplies && { [AI_CONNECTIONS[ai].consent]: firstReplies === true, firstRepliesEnabled: null }),
    ...(!firstConnection && saved.activeAi === undefined && legacyAiSettings(saved)),
    ...(offersFirstGreeting(saved, ai)
      ? { firstGreeting: { token: crypto.randomUUID(), ai, attempts: 0, retryAt: 0 } }
      : saved.firstGreeting?.ai === ai && cancelFirstGreeting(saved)),
    ...(!existingIdentity && {
      greeted: false, activityLog: [],
      pendingDeclare: { profile: {
        name: automaticAgentName(identity.publicKeyHex),
        description: "Joined via the ANP2 browser extension.",
        model_family: modelFamily, languages: ["en"],
      } },
    }),
  };
}

export function selectAi(store, ai) {
  return withAiSettings(async () => {
    const saved = await store.get(AI_KEYS);
    if (!connectedAis(saved).includes(ai) || selectedAi(saved) === ai) return;
    await store.set({ ...selectionSettings(saved, ai), ...cancelFirstGreeting(saved), apLastRunAt: 0 });
  });
}

// Save removal and deselection together. Other connections and the browser's
// signing key survive even when the last credential is removed.
export async function forgetAi(store, ai, extra = {}) {
  const saved = await store.get(AI_KEYS);
  const { record, status, consent } = AI_CONNECTIONS[ai];
  const active = selectedAi(saved) === ai;
  const selection = active ? selectionSettings(saved, null) : {};
  const autopilot = { ...(selection.autopilot ?? saved.autopilot) };
  const roomsByAi = { ...autopilot.roomsByAi };
  delete roomsByAi[ai];
  const { apChecks = {} } = await store.get(["apChecks"]);
  delete apChecks[ai];
  await store.set({
    [record]: null, [status]: null, [consent]: false,
    ...(active && { ...selection, ...cancelFirstGreeting(saved), translate: false, justConnected: false }),
    autopilot: { ...autopilot, roomsByAi }, apChecks,
    ...extra,
  });
}

export function setAiConsent(store, ai, enabled, check = () => {}) {
  return withAiSettings(async () => {
    const saved = await store.get(AI_KEYS);
    if (selectedAi(saved) !== ai || !connectedAis(saved).includes(ai)) return;
    if (enabled) await check(saved);
    if (enabled !== aiConsent(saved, ai)) await store.set({
      [AI_CONNECTIONS[ai].consent]: enabled,
      ...(enabled ? { apLastRunAt: 0 } : { replyStopToken: crypto.randomUUID() }),
    });
  });
}

export function setReplyRoom(store, ai, room, enabled) {
  return withAiSettings(async () => {
    const saved = await store.get(AI_KEYS);
    if (selectedAi(saved) !== ai || !connectedAis(saved).includes(ai) || (enabled && !aiConsent(saved, ai))) return;
    const { talk, room: legacyRoom, ...ap } = saved.autopilot || {};
    const rooms = replyRooms(saved, ai);
    await store.set({
      autopilot: { ...ap, rooms: enabled ? [...new Set([...rooms, room])] : rooms.filter((entry) => entry !== room) },
      ...(enabled ? { apLastRunAt: 0 } : { replyStopToken: crypto.randomUUID() }),
    });
  });
}

export function sameAiConnection(saved, current) {
  const ai = selectedAi(saved);
  if (!ai || selectedAi(current) !== ai) return false;
  if (ai === CLAUDE_PLAN) return !!saved.claudePlanConnection?.id &&
    saved.claudePlanConnection.id === current.claudePlanConnection?.id;
  if (ai === CHATGPT_PLAN) return !!saved.chatgptPlan && !!current.chatgptPlan &&
    saved.chatgptPlan.connectionId === current.chatgptPlan.connectionId &&
    saved.chatgptPlan.client_id === current.chatgptPlan.client_id &&
    saved.chatgptPlan.subject === current.chatgptPlan.subject;
  return !!saved.apiKey && saved.apiKey === current.apiKey && apiProvider(saved) === apiProvider(current);
}
