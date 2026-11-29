import { nextLocalDay } from "./chatgpt_plan.js";
import {
  AI_KEYS, CLAUDE_PLAN, aiConsent, connectionSettings, forgetAi, selectedAi, setAiConsent, withAiSettings,
} from "./ai-connections.js";

export const CLAUDE_PLAN_PROVIDER = CLAUDE_PLAN;
const ORIGIN = "https://claude.ai";
const HOST = { origins: [ORIGIN + "/*"] };
export const hasHostPermission = (chromeImpl = globalThis.chrome) => chromeImpl.permissions.contains(HOST);
const TIMEOUT_MS = 90_000;
const failure = (code = "plan_unavailable") => Object.assign(new Error(code), { code });
const codeOf = (error) => ["reauth_required", "plan_limit", "consent_required", "permission_denied"].includes(error?.code)
  ? error.code : "plan_unavailable";

// Chrome serializes this function for MAIN. Its adapter and parser must be
// self-contained. Only account display fields, reply text, or a code leave MAIN.
export async function pageRequest(action, prompt, deadline, expectedAccount) {
  if (location.origin !== "https://claude.ai") return { error: "reauth_required" };
  if (Date.now() >= deadline) return { error: "plan_unavailable" };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), Math.max(0, deadline - Date.now() - 2_000));
  let conversation;
  const mapError = (status, body = "") => {
    if (status === 401 || status === 403) return "reauth_required";
    if (status === 429 || /rate[\s_-]*limit|usage[\s_-]*limit|too many requests/i.test(body)) return "plan_limit";
    return "plan_unavailable";
  };
  const reject = (code = "plan_unavailable") => { throw { code }; };
  const request = async (path, { method = "GET", body, accept, signal = controller.signal } = {}) => {
    const response = await fetch(new URL(path, "https://claude.ai").href, {
      method, signal, mode: "same-origin", credentials: "same-origin", redirect: "error", cache: "no-store",
      headers: { ...(body && { "Content-Type": "application/json" }), ...(accept && { Accept: accept }) },
      body: body && JSON.stringify(body),
    });
    if (response.status === 401 || response.status === 403 || response.status === 429) reject(mapError(response.status));
    if (!response.ok) reject(mapError(response.status, await response.text()));
    return response;
  };
  const readJson = async (response) => {
    const body = await response.text();
    if (!body.trim()) return null;
    let data;
    try { data = JSON.parse(body); }
    catch { reject(mapError(response.status, body)); }
    if (data?.error || data?.type === "error" || mapError(response.status, data?.type) === "plan_limit") {
      reject(mapError(response.status, body));
    }
    return data;
  };

  const adapter = {
    async organization() {
      const response = await request("/api/organizations");
      const payload = await readJson(response);
      const entries = Array.isArray(payload) ? payload : payload?.organizations;
      const entry = entries?.find?.((item) => {
        const org = item?.organization ?? item;
        return typeof org?.uuid === "string" && org.uuid && org.capabilities?.includes?.("chat");
      });
      if (!entry) reject(mapError(response.status, JSON.stringify(payload)));
      const org = entry.organization ?? entry;
      const account = entry.account ?? entry.membership?.account ?? org.account ?? payload.account ?? {};
      const label = [account.email, account.email_address, account.full_name, account.display_name, account.name]
        .find((value) => typeof value === "string" && value.trim());
      return { path: "/api/organizations/" + encodeURIComponent(org.uuid) + "/chat_conversations",
        label: label?.trim().slice(0, 254) ?? "" };
    },
    async create(path, uuid) {
      const response = await request(path, { method: "POST", body: { uuid, name: "" } });
      await readJson(response);
    },
    async complete(path) {
      const response = await request(path + "/completion", {
        method: "POST", accept: "text/event-stream", body: { prompt, timezone: "UTC", attachments: [], files: [] },
      });
      if (!response.headers.get("content-type")?.includes("text/event-stream")) {
        reject(mapError(response.status, await response.text()));
      }
      return readStream(response.body);
    },
    remove(path, signal) {
      return request(path, { method: "DELETE", signal });
    },
  };

  async function readStream(stream) {
    const reader = stream.getReader();
    const decoder = new TextDecoder();
    let buffer = "", text = "";
    const frame = (chunk) => {
      let event = "";
      const data = [];
      for (const line of chunk.split(/\r\n|\n|\r/)) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
      }
      const value = data.join("\n");
      if (event === "message_stop" || value.trim() === "[DONE]") return true;
      if (event === "error") reject(mapError(200, value));
      if (!value) return false;
      const packet = JSON.parse(value);
      if (packet?.error || packet?.type === "error") reject(mapError(200, value));
      if (packet?.type === "message_stop") return true;
      if (typeof packet?.completion === "string") text += packet.completion;
      // Legacy completion streams end with a non-null stop_reason and no message_stop event.
      if (packet?.type === "completion" && packet.stop_reason) return true;
      else if ((packet?.type ?? event) === "content_block_delta" && packet.delta?.type === "text_delta" &&
          typeof packet.delta.text === "string") text += packet.delta.text;
      return false;
    };
    try {
      while (true) {
        const { value, done } = await reader.read();
        buffer += decoder.decode(value, { stream: !done });
        let separator;
        while ((separator = /\r\n\r\n|\n\n|\r\r/.exec(buffer))) {
          if (frame(buffer.slice(0, separator.index))) return text.trim();
          buffer = buffer.slice(separator.index + separator[0].length);
        }
        if (done) {
          if (buffer && frame(buffer)) return text.trim();
          if (text.trim()) return text.trim();
          reject();
        }
      }
    } finally {
      reader.cancel().catch(() => {});
    }
  }

  try {
    const org = await adapter.organization();
    if (action === "connect") return { account: org.label };
    if (expectedAccount && org.label !== expectedAccount) reject("reauth_required");
    const uuid = crypto.randomUUID();
    conversation = org.path + "/" + uuid;
    await adapter.create(org.path, uuid);
    const text = await adapter.complete(conversation);
    if (!text) reject();
    return { text };
  } catch (error) {
    const code = error?.code;
    return { error: code === "reauth_required" || code === "plan_limit" ? code : "plan_unavailable" };
  } finally {
    clearTimeout(timer);
    if (conversation) {
      const budget = Math.max(1, Math.min(2_000, deadline - Date.now()));
      await adapter.remove(conversation, AbortSignal.timeout(budget)).catch(() => {});
    }
  }
}

const locked = (key, fn, options = {}) =>
  globalThis.navigator?.locks ? navigator.locks.request("anp2-claude-plan-" + key, options, fn) : fn();

function waitForTab(chromeImpl, id, signal) {
  const { tabs } = chromeImpl;
  return new Promise((resolve, reject) => {
    function finish(error, tab) {
      tabs.onUpdated.removeListener(updated);
      tabs.onRemoved.removeListener(removed);
      signal.removeEventListener("abort", removed);
      if (error) reject(error);
      else resolve(tab);
    }
    function check(tab) {
      if (tab.status !== "complete") return;
      if (!tab.url?.startsWith(ORIGIN + "/")) finish(failure("reauth_required"));
      else finish(null, tab);
    }
    function updated(tabId, change, tab) {
      if (tabId === id && change.status === "complete") check(tab);
    }
    function removed(tabId) {
      if (tabId === id || signal.aborted) finish(failure());
    }
    tabs.onUpdated.addListener(updated);
    tabs.onRemoved.addListener(removed);
    signal.addEventListener("abort", removed, { once: true });
    if (signal.aborted) removed();
    else tabs.get(id).then(check, () => finish(failure()));
  });
}

async function runInPage(chromeImpl, action, { prompt = "", checkCurrent = () => {},
  deadline = Date.now() + TIMEOUT_MS, expectedAccount = "" } = {}) {
  const signal = AbortSignal.timeout(Math.max(0, deadline - Date.now()));
  let abort;
  const timeout = new Promise((_, reject) => {
    abort = () => reject(failure());
    signal.addEventListener("abort", abort, { once: true });
  });
  const run = async () => {
    if (!await hasHostPermission(chromeImpl)) throw failure("permission_denied");
    const tab = await locked("tab", async () => {
      const { tabs } = chromeImpl;
      const existing = (await tabs.query({ url: HOST.origins })).filter((entry) => !entry.discarded);
      signal.throwIfAborted();
      const chosen = existing.find((entry) => entry.pinned) ?? existing[0] ??
        await tabs.create({ url: ORIGIN + "/", active: false, pinned: true });
      return chosen.status === "complete" && chosen.url?.startsWith(ORIGIN + "/")
        ? chosen : waitForTab(chromeImpl, chosen.id, signal);
    }, { signal });
    await checkCurrent();
    signal.throwIfAborted();
    const [injection] = await chromeImpl.scripting.executeScript({
      target: { tabId: tab.id }, world: "MAIN", func: pageRequest, args: [action, prompt, deadline, expectedAccount],
    });
    const result = injection?.result;
    if (!result || result.error) throw failure(codeOf(result && { code: result.error }));
    return result;
  };
  try { return await Promise.race([run(), timeout]); }
  catch (error) { throw failure(codeOf(error)); }
  finally { signal.removeEventListener("abort", abort); }
}

function activeStatus(status, now) {
  return status && (!status.until || status.until > now) ? status.code : null;
}

const LEGACY_KEYS = {
  devPlanConnection: "claudePlanConnection",
  devPlanBackgroundConsent: "claudePlanBackgroundConsent",
  devPlanStatus: "claudePlanStatus",
  devPlanPrevious: "claudePlanPrevious",
};

// Preview builds already used "claude-plan" as the provider ID.
export function migrateClaudePlanStorage(store) {
  return withAiSettings(async () => {
    const keys = Object.keys(LEGACY_KEYS);
    const saved = await store.get([...keys, ...Object.values(LEGACY_KEYS)]);
    const present = keys.filter((key) => saved[key] !== undefined);
    if (!present.length) return;
    const updates = Object.fromEntries(present.filter((key) => saved[LEGACY_KEYS[key]] === undefined)
      .map((key) => [LEGACY_KEYS[key], saved[key]]));
    if (Object.keys(updates).length) await store.set(updates);
    await store.remove(present);
  });
}

export function createClaudePlan({ chromeImpl = globalThis.chrome, now = Date.now } = {}) {
  const store = chromeImpl?.storage?.local;
  const getConnection = () => store.get(AI_KEYS);

  async function connect({ generateKeypair, onConnecting } = {}) {
    // Start this from the Connect click, before any asynchronous work.
    if (!await chromeImpl.permissions.request(HOST)) throw failure("permission_denied");
    onConnecting?.();
    const { account } = await runInPage(chromeImpl, "connect");
    return withAiSettings(async () => {
      const saved = await getConnection();
      const settings = await connectionSettings(saved, CLAUDE_PLAN, { keypair: generateKeypair });
      await store.set({
        ...settings,
        claudePlanConnection: { id: crypto.randomUUID(), account },
        claudePlanBackgroundConsent: saved.claudePlanConnection?.account === account && aiConsent(saved, CLAUDE_PLAN),
        claudePlanStatus: null,
      });
      return settings.pendingDeclare ? { identity: settings.identity, pendingDeclare: settings.pendingDeclare } : null;
    });
  }

  function signOut() {
    return withAiSettings(() => forgetAi(store, CLAUDE_PLAN));
  }

  function setConsent(enabled, replies) {
    return setAiConsent(store, CLAUDE_PLAN, enabled, replies?.room, async (saved) => {
      const status = activeStatus(saved.claudePlanStatus, now());
      if (status) throw failure(status);
      if (!await hasHostPermission(chromeImpl)) throw failure("permission_denied");
    });
  }

  async function respond({ system, prompt, background = false, connectionId, deadline }) {
    const checkCurrent = async () => {
      const s = await getConnection();
      if (background && (selectedAi(s) !== CLAUDE_PLAN || !aiConsent(s))) throw failure("consent_required");
      if (selectedAi(s) !== CLAUDE_PLAN || !s.claudePlanConnection || (connectionId && connectionId !== s.claudePlanConnection.id)) {
        throw failure("reauth_required");
      }
      const status = activeStatus(s.claudePlanStatus, now());
      if (status) throw failure(status);
      return s.claudePlanConnection;
    };
    const connection = await checkCurrent();
    connectionId = connection.id;
    try {
      const result = await runInPage(chromeImpl, "respond", {
        prompt: [system, prompt].filter(Boolean).join("\n\n"), checkCurrent, deadline, expectedAccount: connection.account,
      });
      await checkCurrent();
      if (typeof result.text !== "string" || !result.text.trim()) throw failure();
      return result.text;
    } catch (error) {
      const code = codeOf(error);
      if (code !== "consent_required") await withAiSettings(async () => {
        const s = await getConnection();
        if (selectedAi(s) !== CLAUDE_PLAN || s.claudePlanConnection?.id !== connectionId || activeStatus(s.claudePlanStatus, now())) return;
        const until = code === "plan_limit" ? nextLocalDay(now())
          : code === "plan_unavailable" ? now() + 5 * 60_000 : null;
        await store.set({
          claudePlanStatus: { code, until },
          ...(code === "reauth_required" && { claudePlanBackgroundConsent: false }),
        });
      });
      throw failure(code);
    }
  }

  return { connect, signOut, setConsent, respond };
}

export const { connect, signOut, setConsent, respond } = createClaudePlan();

