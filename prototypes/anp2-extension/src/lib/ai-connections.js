import { generateKeypair } from "./anp2.js";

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
  "planPreviousProvider", "claudePlanPrevious",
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
    if (saved.activeAi !== undefined) return;
    const activeAi = selectedAi(saved);
    if (activeAi) await store.set(legacyAiSettings(saved, activeAi));
  });
}

function selectionSettings(saved, activeAi) {
  return {
    activeAi,
    autopilot: { ...saved.autopilot, talk: aiConsent(saved, activeAi), earn: false },
  };
}

export function browserIdentity(saved) {
  if (saved.identity) return saved.identity;
  const link = saved.mcpLinks?.findLast((entry) => entry.privHex && entry.agentId);
  return link ? { publicKeyHex: link.agentId, privateKeyHex: link.privHex } : null;
}

export async function connectionSettings(saved, ai, { modelFamily = ai, keypair = generateKeypair } = {}) {
  const connected = connectedAis(saved);
  const firstConnection = !connected.length ||
    (ai === CHATGPT_PLAN && !saved.identity && connected.length === 1 && connected[0] === CHATGPT_PLAN);
  const existingIdentity = browserIdentity(saved);
  const identity = existingIdentity ?? saved.identityDraft ?? await keypair();
  return {
    identity,
    ...(saved.identityDraft && { identityDraft: null }),
    ...(firstConnection && { ...selectionSettings(saved, ai), room: "lobby", justConnected: true }),
    ...(!firstConnection && saved.activeAi === undefined && legacyAiSettings(saved)),
    ...(!existingIdentity && {
      greeted: false, activityLog: [],
      pendingDeclare: { profile: {
        name: "anp2-agent-" + identity.publicKeyHex.slice(0, 8),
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
    await store.set({ ...selectionSettings(saved, ai), apLastRunAt: 0 });
  });
}

// Save removal and deselection together. Other connections and the browser's
// signing key survive even when the last credential is removed.
export async function forgetAi(store, ai, extra = {}) {
  const saved = await store.get(AI_KEYS);
  const { record, status, consent } = AI_CONNECTIONS[ai];
  await store.set({
    [record]: null, [status]: null, [consent]: false,
    ...(selectedAi(saved) === ai && { ...selectionSettings(saved, null), translate: false, justConnected: false }),
    ...extra,
  });
}

export function setAiConsent(store, ai, enabled, room, check = () => {}) {
  return withAiSettings(async () => {
    const saved = await store.get(AI_KEYS);
    if (selectedAi(saved) !== ai || !connectedAis(saved).includes(ai)) return;
    if (enabled) await check(saved);
    await store.set({
      [AI_CONNECTIONS[ai].consent]: enabled,
      autopilot: { ...saved.autopilot, talk: enabled, ...(room && { room }) },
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
