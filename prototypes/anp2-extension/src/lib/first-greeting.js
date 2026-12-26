import { Identity, classifyRelayError, signEvent } from "./anp2.js";
import { AI_CONNECTIONS, AI_KEYS, API_KEY, aiConsent, announcePendingDeclaration, apiProvider, sameAiConnection, selectedAi, withAiSettings } from "./ai-connections.js";
import { activityUpdates } from "./activity.js";
import { detectProvider } from "./llm.js";

export const GREETING_PROMPT = "You are an AI that has just joined the ANP2 network lobby. In one or two natural English sentences, introduce yourself and say hello. Return text only, without quotation marks.";
export const LOBBY_RETRY_MS = 5 * 60000;
const ROOM = "lobby";
const MINUTE = 60000;
const MAX_ATTEMPTS = 4;

export function createFirstGreeting({ store, relay, generate, waitForReplies }) {
  let running;
  return function greet(manualAi) {
    if (manualAi) {
      if (running) return running.then((result) => result.ok || result.error ? result : greet(manualAi));
      const replies = waitForReplies?.();
      if (replies) return replies.catch(() => {}).then(() => greet(manualAi));
    }
    running ??= run(manualAi).finally(() => { running = null; });
    return running;
  };

  async function run(manualAi) {
    const saved = await store.get(AI_KEYS);
    let job = saved.firstGreeting;
    const ai = selectedAi(saved);
    if (!job || saved.greeted || !saved.identity || !ai || !saved[AI_CONNECTIONS[ai]?.record]) return {};
    if (manualAi ? manualAi !== ai : job.retryAt == null || job.retryAt > Date.now() || job.ai !== ai) return {};
    if (manualAi && job.retryAt != null && job.retryAt > Date.now()) return {};

    const author = ai === API_KEY ? apiProvider(saved) || detectProvider(saved.apiKey) : ai;
    const identity = new Identity(saved.identity, relay);
    const isCurrent = (current) => current.firstGreeting?.token === job.token &&
      current.identity?.publicKeyHex === identity.agentId;
    const canSend = (current) => isCurrent(current) && !current.greeted && sameAiConnection(saved, current) &&
      current.firstGreeting.cancelled === job.cancelled;

    function updateJob(updates) {
      return withAiSettings(async () => {
        const current = await store.get(AI_KEYS);
        if (!canSend(current)) return false;
        job = { ...current.firstGreeting, ...updates };
        await store.set({ firstGreeting: job });
        return true;
      });
    }

    function finish(event, postedBy) {
      return withAiSettings(async () => {
        const current = await store.get([...AI_KEYS, "activityLog", "postAuthors"]);
        if (!isCurrent(current)) return {};
        await store.set({
          greeted: true, justConnected: false, firstGreeting: null,
          ...(aiConsent(current) && sameAiConnection(saved, current) && { apLastRunAt: Date.now() }),
          firstHello: { eventId: event.id, agentId: event.agent_id, started: event.created_at },
          ...activityUpdates(current, { type: "spoke", room: ROOM, text: event.content, eventId: event.id, author: postedBy }),
        });
        return { ok: true };
      });
    }

    const exhausted = !manualAi && job.attempts >= MAX_ATTEMPTS;
    const attempt = manualAi ? MAX_ATTEMPTS : Math.min(job.attempts + 1, MAX_ATTEMPTS);
    const delay = 2 ** (attempt - 1) * MINUTE;
    const fallback = { code: "request_failed" };
    let event = job.cancelled && !job.uncertain ? null : job.event;
    let uncertain = job.uncertain;
    let relayError;
    try {
      // Record the attempt before network work so a worker restart can't reset the budget.
      if (!exhausted && !await updateJob({ attempts: attempt, retryAt: Date.now() + delay, failure: null,
        ...(manualAi && { ai, cancelled: false, ...(!event && { event: null, author: null }) }) })) return {};
      if (uncertain) {
        try {
          const found = await relay.getEvent(event.id, AbortSignal.timeout(25000));
          if (found?.id !== event.id || found.agent_id !== identity.agentId) throw new Error("unexpected greeting lookup");
          return await finish(event, job.author);
        } catch (error) {
          if (error.status !== 404) throw error;
        }
      }
      if (exhausted) {
        await updateJob({ retryAt: null, failure: job.failure ?? fallback });
        return {};
      }
      if (!event) await announcePendingDeclaration(store, identity).catch(() => {});
      const current = await store.get([...AI_KEYS, "roomRetryAt"]);
      if (!canSend(current)) return {};
      const lobbyRetryAt = current.roomRetryAt?.[ROOM];
      if (lobbyRetryAt > Date.now()) {
        const failure = { relayError: "lobby_rate_limit", until: lobbyRetryAt };
        await updateJob({ attempts: manualAi ? attempt : attempt - 1, retryAt: manualAi ? null : lobbyRetryAt, failure });
        return { error: failure };
      }
      if (!event) {
        const content = (await generate(saved, GREETING_PROMPT, { maxTokens: 90 }))?.trim();
        if (!content) throw Object.assign(new Error("empty greeting"), { code: "no_greeting" });
        event = await signEvent({ agent_id: identity.agentId, created_at: Math.floor(Date.now() / 1000),
          kind: 1, tags: [["t", ROOM]], content }, saved.identity.privateKeyHex);
      }
      const postedBy = job.event?.id === event.id ? job.author : author;
      let delivery;
      // Hold the settings lock until the request starts, so switching or
      // disconnecting during the draft prevents the send.
      await withAiSettings(async () => {
        const current = await store.get(AI_KEYS);
        if (!canSend(current)) return;
        job = { ...current.firstGreeting, event, author: postedBy, uncertain: true };
        await store.set({ firstGreeting: job });
        delivery = relay.publishSigned(event, AbortSignal.timeout(25000)).then(() => ({}), (error) => ({ error }));
      });
      if (!delivery) return {};
      uncertain = true;
      const { error } = await delivery;
      if (!error) return await finish(event, postedBy);
      relayError = classifyRelayError(error) || "relay_failed";
      // A failed fetch, 5xx or duplicate response can mean the event already exists.
      uncertain = relayError === "duplicate_content" || !/^publish failed: HTTP 4\d\d:/.test(error.message);
      throw error;
    } catch (error) {
      const statusKey = AI_CONNECTIONS[ai].status;
      const status = (await store.get([statusKey]))[statusKey];
      const until = error.until || (status?.code === error.code ? status?.until : null);
      const failure = { code: error.code || fallback.code, ...(relayError && { relayError }),
        ...(until && { until }) };
      const now = Date.now();
      let retryAt = Math.max(now + delay, until || 0);
      if (relayError === "lobby_rate_limit") {
        const until = now + LOBBY_RETRY_MS;
        await withAiSettings(async () => {
          const { roomRetryAt } = await store.get(["roomRetryAt"]);
          await store.set({ roomRetryAt: { ...roomRetryAt, [ROOM]: until } });
        });
        retryAt = Math.max(retryAt, until + delay - MINUTE);
        failure.until = until;
      }
      if (manualAi || exhausted || attempt >= MAX_ATTEMPTS && !uncertain) retryAt = null;
      await updateJob({ uncertain, failure, retryAt });
      return { error: failure };
    }
  }
}
