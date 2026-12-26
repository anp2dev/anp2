import { isPlanLimit, planRetryTime } from "./plan-retry.js";
import { AI_KEYS, CHATGPT_PLAN, aiConsent, connectionSettings, forgetAi, selectedAi, withAiSettings } from "./ai-connections.js";

const ISSUER = "https://auth.openai.com";
const RESOURCE = "https://api.openai.com/v1";
const REDIRECT = "http://127.0.0.1:1455/auth/callback";
const DYNAMIC_CLIENT = "dynamic_agent_client";
const DIRECT_SCOPE = "chatgpt.tokens.use.direct";
const SCOPES = `openid profile email offline_access resource.invoke ${DIRECT_SCOPE}`;
const ATTEMPT_KEY = "chatgptPlanAttempt";
const HOST_KEY = "chatgptPlanHostId";
const ATTEMPT_MS = 10 * 60_000;
const REFRESH_MS = 5 * 60_000;
const TEMPORARY_PAUSE_MS = 60_000;
const issuedClient = (id) => /^oaiapp_[A-Za-z0-9_-]+$/.test(id);
const isText = (value) => typeof value === "string" && value.length > 0;
const terminalRefreshErrors = new Set([
  "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
  "refresh_token_invalidated", "refresh_token_reused",
]);

export class PlanError extends Error {
  constructor(code, { status, requestId, body, apiCode, param, until, retryAfter, resetAt } = {}) {
    super(`ChatGPT plan: ${code}`);
    this.name = "PlanError";
    Object.assign(this, { code, status, requestId, apiCode, param, until, retryAfter, resetAt });
    // Keep upstream diagnostics out of messages, activity logs, and UI responses.
    Object.defineProperty(this, "body", { value: body });
  }
}

export function planEnabled(record) {
  return !!(record?.access_token && record?.refresh_token && Array.isArray(record.scopes) && record.scopes.includes(DIRECT_SCOPE));
}

function apiError(body, status, requestId, retryAfter) {
  const apiCode = body?.error?.code ?? (typeof body?.error === "string" ? body.error : body?.code);
  let code = "request_failed";
  if (apiCode === "subscription_sharing_usage_limit_exceeded" && (status === 429 || status === 200)) code = "plan_limit";
  else if (apiCode === "subscription_sharing_user_not_eligible") code = "plan_ineligible";
  else if (status === 429 || ["rate_limit_exceeded", "rate_limit_error"].includes(apiCode)) code = "rate_limit";
  else if (status === 503 || ["subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable"].includes(apiCode)) code = "plan_unavailable";
  else if (status === 401) code = "reauth_required";
  else if (status === 403) code = "permission_denied";
  return new PlanError(code, { status, requestId, apiCode, param: body?.error?.param ?? body?.param, body,
    retryAfter: retryAfter ?? body?.error?.resets_in_seconds ?? body?.resets_in_seconds,
    resetAt: body?.error?.resets_at ?? body?.resets_at });
}

const encoder = new TextEncoder();
const toBase64Url = (bytes) => btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
const fromBase64Url = (value) => Uint8Array.from(atob(value.replaceAll("-", "+").replaceAll("_", "/")), (ch) => ch.charCodeAt(0));

export async function pkceChallenge(verifier, cryptoImpl = globalThis.crypto) {
  return toBase64Url(new Uint8Array(await cryptoImpl.subtle.digest("SHA-256", encoder.encode(verifier))));
}

export function authorizeUrl({ clientId, idTokenHint, hostId, state, nonce, challenge, reconsent }) {
  const url = new URL(`${ISSUER}/api/accounts/authorize`);
  url.search = new URLSearchParams({
    client_id: clientId || DYNAMIC_CLIENT,
    ext_agent_host_id: hostId,
    response_type: "code",
    redirect_uri: REDIRECT,
    scope: SCOPES,
    resource: RESOURCE,
    state,
    nonce,
    code_challenge_method: "S256",
    code_challenge: challenge,
  });
  if (!clientId) url.searchParams.set("agent_name_hint", "ANP2");
  if (clientId && idTokenHint) url.searchParams.set("id_token_hint", idTokenHint);
  if (clientId && reconsent) url.searchParams.set("prompt", "consent");
  return url.href;
}

function callbackUrl(value) {
  if (!value?.startsWith(REDIRECT)) return null;
  const url = new URL(value);
  return `${url.origin}${url.pathname}` === REDIRECT && !url.hash ? url : null;
}

export function parseCallback(value, { state, clientId } = {}) {
  const query = callbackUrl(value)?.searchParams;
  if (!query || !state || query.getAll("state").length !== 1 || query.get("state") !== state) {
    throw new PlanError("invalid_callback");
  }
  if (query.get("error") === "access_denied") throw new PlanError("access_denied");
  const code = query.get("code");
  const returnedClient = query.get("client_id");
  if (query.has("error") || !code || query.getAll("code").length !== 1 ||
      query.getAll("client_id").length > 1 || (clientId && query.has("client_id") && returnedClient !== clientId) ||
      !issuedClient(clientId || returnedClient)) {
    throw new PlanError("invalid_callback");
  }
  return { code, clientId: clientId || returnedClient };
}

export async function readResponsesStream(body, requestId, retryAfter) {
  const reader = body?.getReader();
  if (!reader) throw new PlanError("stream_interrupted", { requestId });
  const decoder = new TextDecoder();
  let buffer = "";
  let data = [];
  const chunks = [];
  function readLine(line) {
    if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
    if (line || !data.length) return false;
    const payload = data.join("\n");
    data = [];
    if (payload === "[DONE]") return false;
    let event;
    try { event = JSON.parse(payload); }
    catch { throw new PlanError("stream_interrupted", { requestId }); }

    if (event.type === "response.output_text.delta" && typeof event.delta === "string") chunks.push(event.delta);
    if (event.type === "response.failed") throw apiError(event.response, 200, requestId, retryAfter);
    if (event.type === "error") throw apiError(event, 200, requestId, retryAfter);
    if (event.type === "response.incomplete") throw new PlanError("response_incomplete", { status: 200, requestId, body: event.response });
    if (event.type !== "response.completed") return false;
    // The completion also carries the assembled output, for streams without deltas.
    if (!chunks.length) {
      for (const item of event.response?.output || []) {
        for (const content of item.content || []) {
          if (content.type === "output_text") chunks.push(content.text);
        }
      }
    }
    return true;
  }

  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      // At EOF, process the last event even if the final separator is omitted.
      if (done) buffer += "\n\n";
      let end;
      while ((end = buffer.search(/[\r\n]/)) !== -1) {
        if (!done && buffer[end] === "\r" && end === buffer.length - 1) break;
        const line = buffer.slice(0, end);
        buffer = buffer.slice(end + (buffer.slice(end, end + 2) === "\r\n" ? 2 : 1));
        if (readLine(line)) return chunks.join("").trim();
      }
      if (done) throw new PlanError("stream_interrupted", { requestId });
    }
  } catch (error) {
    if (error instanceof PlanError) throw error;
    throw new PlanError("stream_interrupted", { requestId });
  } finally {
    reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export function pickDefaultModel(models) {
  return models.find(({ slug, display_name }) => /(terra|luna|mini|nano|small|fast)/i.test(`${slug} ${display_name}`))
    ?? models[0];
}

export function activePlanStatus(status, now = Date.now()) {
  return status && (!status.until || status.until > now) ? status.code : null;
}

export function createChatGPTPlan({
  chromeImpl = globalThis.chrome, fetchImpl = globalThis.fetch, cryptoImpl = globalThis.crypto,
  now = Date.now,
} = {}) {
  let queue = Promise.resolve();
  let jwksCache;
  let catalog;
  let catalogRequest;
  let sessionVersion = 0;
  const local = () => chromeImpl.storage["local"];
  const session = () => chromeImpl.storage.session;
  const randomValue = () => toBase64Url(cryptoImpl.getRandomValues(new Uint8Array(32)));
  function serialized(run) {
    const result = queue.then(run);
    queue = result.catch(() => {});
    return result;
  }

  async function request(url, init) {
    let response;
    try {
      response = await fetchImpl(url, { ...init, cache: "no-store", redirect: "error", credentials: "omit" });
    } catch {
      throw new PlanError("plan_unavailable");
    }
    if (response.ok) return response;
    const raw = await response.text().catch(() => "");
    let body = raw;
    try { body = JSON.parse(raw); } catch {}
    throw apiError(body, response.status, response.headers?.get("x-request-id"), response.headers?.get("retry-after"));
  }

  async function requestJson(url, init) {
    const response = await request(url, init);
    return response.json().catch(() => { throw new PlanError("request_failed", { status: response.status }); });
  }

  const tokenGrant = (fields) => requestJson(`${ISSUER}/api/accounts/oauth/token`, {
    method: "POST",
    headers: { "content-type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ ...fields, resource: RESOURCE }),
  });

  async function verifyIdentity(token, { clientId, nonce, subject }) {
    const invalid = () => new PlanError("invalid_identity");
    if (!isText(token)) throw invalid();
    const pieces = token.split(".");
    if (pieces.length !== 3) throw invalid();
    const [header, payload, signature] = pieces;
    let claims, keyId, signatureBytes;
    try {
      const decoder = new TextDecoder();
      const { alg, kid } = JSON.parse(decoder.decode(fromBase64Url(header)));
      if (alg !== "RS256" || !isText(kid)) throw invalid();
      keyId = kid;
      claims = JSON.parse(decoder.decode(fromBase64Url(payload)));
      signatureBytes = fromBase64Url(signature);
    } catch { throw invalid(); }
    const keyMatches = (key) => key.kid === keyId && key.kty === "RSA" &&
      (!key.use || key.use === "sig") && (!key.alg || key.alg === "RS256");
    let jwk = jwksCache?.until > now() ? jwksCache.keys.find(keyMatches) : undefined;
    if (!jwk) {
      const jwks = await requestJson(`${ISSUER}/.well-known/jwks.json`);
      const keys = Array.isArray(jwks?.keys) ? jwks.keys : [];
      jwksCache = { keys, until: now() + 60 * 60_000 };
      jwk = keys.find(keyMatches);
    }
    if (!jwk) throw invalid();
    const algorithm = "RSASSA-PKCS1-v1_5";
    try {
      const key = await cryptoImpl.subtle.importKey("jwk", jwk, { name: algorithm, hash: "SHA-256" }, false, ["verify"]);
      if (!await cryptoImpl.subtle.verify(algorithm, key, signatureBytes, encoder.encode(`${header}.${payload}`))) throw invalid();
    } catch { throw invalid(); }
    const { iss, aud, azp, exp, iat, sub, email } = claims ?? {};
    const audience = Array.isArray(aud) ? aud : [aud];
    if (iss !== ISSUER || !audience.includes(clientId) || ((audience.length > 1 || azp != null) && azp !== clientId) ||
        !Number.isFinite(exp) || exp * 1000 <= now() || !Number.isFinite(iat) || iat * 1000 > now() + 5000 ||
        !isText(sub) || (subject && sub !== subject) || (nonce != null && nonce !== claims.nonce)) {
      throw invalid();
    }
    return { subject: sub, email: typeof email === "string" ? email : undefined };
  }

  function credential(tokens, registration) {
    const scopes = typeof tokens?.scope === "string" ? tokens.scope.split(/\s+/).filter(Boolean) : registration.scopes ?? [];
    if (!isText(tokens?.access_token) || (scopes.includes(DIRECT_SCOPE) && !isText(tokens.refresh_token)) ||
        !Number.isFinite(tokens.expires_in) || tokens.expires_in <= 0) {
      throw new PlanError("invalid_credentials");
    }
    const { client_id, ext_agent_host_id, subject, email, id_token, connectionId } = registration;
    return {
      client_id, ext_agent_host_id, subject, email: email ?? "", id_token,
      ...(connectionId && { connectionId }),
      access_token: tokens.access_token, refresh_token: tokens.refresh_token ?? "",
      expires_at: now() + tokens.expires_in * 1000, scopes,
    };
  }

  async function openAuthorization({ hostId, clientId, idTokenHint, subject, reconsent, retried = false, firstReplies }) {
    const verifier = randomValue();
    const state = randomValue();
    const nonce = randomValue();
    const challenge = await pkceChallenge(verifier, cryptoImpl);
    const authorization = authorizeUrl({ hostId, clientId, idTokenHint, state, nonce, challenge, reconsent });
    // Bind the tab before navigation, including reauthorizations that skip the account screen.
    const { id: tabId } = await chromeImpl.tabs.create({ url: "about:blank", active: true });
    const expiresAt = now() + ATTEMPT_MS;
    try {
      await session().set({ [ATTEMPT_KEY]: {
        tabId, state, nonce, verifier, hostId, clientId: clientId ?? null, subject: subject ?? null, expiresAt,
        reconsent: !!reconsent, retried, firstReplies: firstReplies === true,
      } });
      await local().set({ planSignIn: { pending: true, expiresAt } });
      await chromeImpl.tabs.update(tabId, { url: authorization });
    } catch {
      await session().remove(ATTEMPT_KEY);
      await chromeImpl.tabs.remove(tabId).catch(() => {});
      await local().set({ planSignIn: { code: "sign_in_failed" } });
      throw new PlanError("sign_in_failed");
    }
  }

  function signIn({ firstReplies } = {}) {
    return serialized(async () => {
      const { [ATTEMPT_KEY]: attempt } = await session().get(ATTEMPT_KEY);
      if (attempt?.expiresAt > now()) {
        await chromeImpl.tabs.update(attempt.tabId, { active: true });
        return;
      }
      if (attempt) await chromeImpl.tabs.remove(attempt.tabId).catch(() => {});
      const { [HOST_KEY]: savedHost, chatgptPlan } = await local().get([HOST_KEY, "chatgptPlan"]);
      const hostId = savedHost || `urn:uuid:${cryptoImpl.randomUUID()}`;
      if (!savedHost) await local().set({ [HOST_KEY]: hostId });
      await openAuthorization({
        hostId, clientId: chatgptPlan?.client_id, idTokenHint: chatgptPlan?.id_token,
        subject: chatgptPlan?.subject, reconsent: chatgptPlan?.scopes && !chatgptPlan.scopes.includes(DIRECT_SCOPE), firstReplies,
      });
    });
  }

  function handleCallback({ tabId, frameId, url }) {
    if (frameId !== 0 || !callbackUrl(url)) return;
    return serialized(async () => {
      const { [ATTEMPT_KEY]: attempt } = await session().get(ATTEMPT_KEY);
      if (attempt?.tabId !== tabId) return;
      await session().remove(ATTEMPT_KEY);
      await chromeImpl.tabs.remove(tabId).catch(() => {});
      try {
        if (now() >= attempt.expiresAt) throw new PlanError("sign_in_expired");
        const { code, clientId } = parseCallback(url, attempt);
        let tokens;
        try {
          tokens = await tokenGrant({ grant_type: "authorization_code", client_id: clientId,
            code, code_verifier: attempt.verifier, redirect_uri: REDIRECT });
        } catch (error) {
          if (error.apiCode !== "invalid_grant" || attempt.retried) throw error;
          const { chatgptPlan } = await local().get("chatgptPlan");
          await openAuthorization({ hostId: attempt.hostId, clientId, subject: attempt.subject,
            idTokenHint: chatgptPlan?.id_token, reconsent: attempt.reconsent, retried: true, firstReplies: attempt.firstReplies });
          return;
        }
        const identity = await verifyIdentity(tokens?.id_token, { clientId, nonce: attempt.nonce, subject: attempt.subject });
        const record = credential(tokens, { ...identity, client_id: clientId, ext_agent_host_id: attempt.hostId, id_token: tokens.id_token });
        const enabled = planEnabled(record);
        await withAiSettings(async () => {
          const saved = await local().get([...AI_KEYS, "connectPending"]);
          const settings = enabled ? await connectionSettings(saved, CHATGPT_PLAN, { firstReplies: attempt.firstReplies }) : {};
          await local().set({
            chatgptPlan: { ...record, connectionId: cryptoImpl.randomUUID() },
            planBackgroundConsent: aiConsent(saved, CHATGPT_PLAN),
            ...settings,
            planStatus: enabled ? null : { code: "plan_disabled" },
            planSignIn: enabled ? null : { code: "plan_disabled" },
            ...(enabled && saved.connectPending?.client === "chatgpt" && !saved.connectPending?.plugin && {
              connectPending: null, connectResult: { client: "chatgpt" },
            }),
          });
        });
        sessionVersion++;
        catalog = undefined;
        return enabled;
      } catch (error) {
        const code = error instanceof PlanError ? error.code : "sign_in_failed";
        await local().set({ planSignIn: { code, ...(isPlanLimit(code) && { until: planRetryTime(code, error, now()) }) } });
      }
    });
  }

  function tabClosed(tabId) {
    return serialized(async () => {
      const { [ATTEMPT_KEY]: attempt } = await session().get(ATTEMPT_KEY);
      if (attempt?.tabId !== tabId) return;
      await session().remove(ATTEMPT_KEY);
      await local().set({ planSignIn: { code: "access_denied" } });
    });
  }

  async function access({ background = false, checkStatus = false } = {}) {
    return serialized(async () => {
      const saved = await local().get(AI_KEYS);
      const { chatgptPlan: record, planStatus } = saved;
      if (checkStatus) checkSelection(saved, background);
      if (!planEnabled(record)) {
        throw new PlanError(record?.scopes && !record.scopes.includes(DIRECT_SCOPE) ? "plan_disabled" : "reauth_required");
      }
      const status = checkStatus && activePlanStatus(planStatus, now());
      if (status) throw new PlanError(status, { until: planStatus?.until });
      if (record.expires_at - now() >= REFRESH_MS) return { record, version: sessionVersion };
      let tokens;
      try {
        tokens = await tokenGrant({ grant_type: "refresh_token", client_id: record.client_id, refresh_token: record.refresh_token });
      } catch (error) {
        if (!terminalRefreshErrors.has(error.apiCode)) throw error;
        const { client_id, ext_agent_host_id, subject, email, scopes, connectionId } = record;
        await local().set({ chatgptPlan: { client_id, ext_agent_host_id, subject, email, scopes, connectionId },
          planStatus: { code: "reauth_required" }, planBackgroundConsent: false });
        sessionVersion++;
        catalog = undefined;
        throw new PlanError("reauth_required", error);
      }
      let identity = {};
      if (tokens?.id_token) identity = await verifyIdentity(tokens.id_token, { clientId: record.client_id, subject: record.subject });
      const replacement = credential(tokens, {
        ...record, ...identity, email: identity.email ?? record.email, id_token: tokens?.id_token || record.id_token,
      });
      await local().set({ chatgptPlan: replacement });
      if (!planEnabled(replacement)) {
        await local().set({ planStatus: { code: "plan_disabled" }, planBackgroundConsent: false });
        sessionVersion++;
        catalog = undefined;
        throw new PlanError("plan_disabled");
      }
      return { record: replacement, version: sessionVersion };
    });
  }

  const getAccessToken = async () => (await access()).record.access_token;
  const bearer = (token) => ({ authorization: `Bearer ${token}` });

  async function modelCatalog({ record, version }, force = false) {
    if (!force && catalog?.version === version) return catalog.models;
    if (catalogRequest?.version === version) return catalogRequest.promise;
    const promise = (async () => {
      const data = await requestJson(`${RESOURCE}/models`, { headers: bearer(record.access_token) });
      const models = (Array.isArray(data?.models) ? data.models : [])
        .filter((model) => model?.visibility === "list" && isText(model.slug))
        .map(({ slug, display_name }) => ({ slug, display_name: display_name || slug }));
      if (version === sessionVersion) catalog = { version, models };
      return models;
    })();
    catalogRequest = { version, promise };
    try { return await promise; }
    finally { if (catalogRequest?.promise === promise) catalogRequest = undefined; }
  }

  async function listModels() {
    return modelCatalog(await access(), true);
  }

  async function checkEligibility() {
    const connection = await access();
    const models = await modelCatalog(connection, true);
    const selected = pickDefaultModel(models);
    if (!selected) throw new PlanError("no_models");
    await generate(connection.record, selected.slug, undefined, "Reply with only: OK");
    await serialized(async () => {
      if (connection.version !== sessionVersion) throw new PlanError("reauth_required");
      const { planStatus } = await local().get(["planStatus"]);
      if (planStatus?.code === "plan_ineligible") await local().set({ planStatus: null });
    });
  }

  async function recordInferenceError(error, version) {
    if (!["plan_limit", "rate_limit", "plan_ineligible", "plan_unavailable", "no_models", "permission_denied", "reauth_required"].includes(error.code)) return;
    await serialized(async () => {
      if (version !== sessionVersion) return;
      const { planStatus, chatgptPlan } = await local().get(["planStatus", "chatgptPlan"]);
      if (!planEnabled(chatgptPlan) || activePlanStatus(planStatus, now())) return;
      const until = error.until ?? (["plan_unavailable", "no_models"].includes(error.code) ? now() + TEMPORARY_PAUSE_MS : null);
      await local().set({ planStatus: { code: error.code, until } });
    });
  }

  function checkSelection(saved, background) {
    if (background && (selectedAi(saved) !== CHATGPT_PLAN || !aiConsent(saved))) throw new PlanError("consent_required");
    if (selectedAi(saved) !== CHATGPT_PLAN) throw new PlanError("ai_changed");
  }

  async function checkCurrent(version, background) {
    const saved = await local().get(AI_KEYS);
    if (version !== sessionVersion) throw new PlanError("reauth_required");
    checkSelection(saved, background);
  }

  async function generate(record, model, system, prompt) {
    const response = await request(`${RESOURCE}/responses`, {
      method: "POST",
      headers: { ...bearer(record.access_token), "content-type": "application/json", accept: "text/event-stream" },
      body: JSON.stringify({
        model, store: false, stream: true, instructions: system,
        input: [{ role: "user", content: prompt }],
      }),
    });
    const output = await readResponsesStream(response.body, response.headers?.get("x-request-id"), response.headers?.get("retry-after"));
    if (!output) throw new PlanError("response_incomplete");
    return output;
  }

  async function respond({ system, prompt, model, background = false }) {
    let version = sessionVersion;
    try {
      const connection = await access({ background, checkStatus: true });
      version = connection.version;
      const { record } = connection;
      const { planModel } = await local().get("planModel");
      await checkCurrent(connection.version, background);
      const models = await modelCatalog(connection);
      const selected = models.find(({ slug }) => slug === (model || planModel)) ?? pickDefaultModel(models);
      if (!selected) throw new PlanError("no_models");
      await checkCurrent(connection.version, background);
      const output = await generate(record, selected.slug, system, prompt);
      await checkCurrent(connection.version, background);
      return output;
    } catch (error) {
      if (isPlanLimit(error.code)) error.until ??= planRetryTime(error.code, error, now());
      await recordInferenceError(error, version);
      throw error;
    }
  }

  async function closeSignIn() {
    const { [ATTEMPT_KEY]: attempt } = await session().get(ATTEMPT_KEY);
    await session().remove(ATTEMPT_KEY);
    if (attempt) await chromeImpl.tabs.remove(attempt.tabId).catch(() => {});
  }

  function cancelSignIn() {
    return serialized(async () => {
      await closeSignIn();
      await local().remove(["planSignIn"]);
    });
  }

  function signOut() {
    return serialized(async () => {
      await closeSignIn();
      await withAiSettings(() => forgetAi(local(), CHATGPT_PLAN, { planModel: null, planSignIn: null }));
      sessionVersion++;
      catalog = undefined;
    });
  }

  return { signIn, cancelSignIn, handleCallback, tabClosed, getAccessToken, listModels, checkEligibility, respond, signOut };
}

export const { signIn, getAccessToken, listModels, respond, signOut } = createChatGPTPlan();
