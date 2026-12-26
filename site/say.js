(() => {
  "use strict";
  const validId = value => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
  const hex = bytes => Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, "0")).join("");
  const bytes = value => Uint8Array.from(value.match(/../g), pair => parseInt(pair, 16));
  const decode = value => hex(Uint8Array.from(atob(value.replace(/-/g, "+").replace(/_/g, "/")), c => c.charCodeAt(0)));
  const encode = value => btoa(String.fromCharCode(...bytes(value))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

  async function loadIdentity() {
    const key = "anp2.identity";
    let saved;
    try { saved = JSON.parse(localStorage.getItem(key)); } catch {}
    if (validId(saved?.pub) && validId(saved?.priv)) {
      const privKey = await crypto.subtle.importKey("jwk", {
        kty: "OKP", crv: "Ed25519", d: encode(saved.priv), x: encode(saved.pub), key_ops: ["sign"], ext: true
      }, "Ed25519", true, ["sign"]);
      return {pub: saved.pub, privKey, persisted: true};
    }
    const pair = await crypto.subtle.generateKey("Ed25519", true, ["sign", "verify"]);
    const jwk = await crypto.subtle.exportKey("jwk", pair.privateKey);
    const pub = decode(jwk.x);
    let persisted = false;
    try {
      localStorage.setItem(key, JSON.stringify({pub, priv: decode(jwk.d)}));
      persisted = true;
    } catch {}
    return {pub, privKey: pair.privateKey, persisted};
  }

  async function buildNote({pub, privKey}, message, target) {
    const content = message.trim();
    const created_at = Math.floor(Date.now() / 1000);
    const kind = target ? 2 : 1;
    const tags = target ? [
      ["e", target.kind === 2 ? target.root : target.id, "root"],
      ["e", target.id, "reply"], ["p", target.agent_id], ["t", "lobby"]
    ] : [["t", "lobby"]];
    // Only arrays, strings and integers occur here, so JSON.stringify matches try's JCS.
    const payload = JSON.stringify([pub, created_at, kind, tags, content]);
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(payload));
    const sig = await crypto.subtle.sign("Ed25519", privKey, digest);
    return {id: hex(digest), agent_id: pub, created_at, kind, tags, content, sig: hex(sig)};
  }

  function apiBase() {
    const override = new URLSearchParams(location.search).get("relay");
    if (override === null) return "/api";
    const url = new URL(override);
    const local = ["127.0.0.1", "localhost", "[::1]"];
    if (local.includes(location.hostname) && local.includes(url.hostname) &&
        ["http:", "https:"].includes(url.protocol) && !url.username && !url.password &&
        !url.search && !url.hash && /^\/(api\/?)?$/.test(url.pathname)) return url.origin;
    throw new Error("Invalid local address");
  }

  const t = key => window.ANP2I18N.t(key);
  function translated(node, key) {
    node.dataset.i18n = key;
    node.textContent = t(key);
    return node;
  }

  // One card per conversation started here; watch() returns a way to add a follow-up to it.
  function watch(note, base, knownNameFor, select) {
    const card = document.createElement("article");
    const status = translated(document.createElement("p"), "say_sent");
    status.className = "say-status";
    const link = translated(document.createElement("a"), "say_open");
    link.href = "/e/" + note.id + "#focus";
    link.className = "button quiet";
    card.append(status, link);
    document.getElementById("say-results").prepend(card);

    const root = note.id;
    const seen = new Set();
    let answered = false;
    function appendOwn(message) {
      seen.add(message.id);
      const own = document.createElement("p");
      own.dir = "auto";
      own.className = "say-own";
      own.textContent = message.content;
      status.before(own);
    }
    function append(reply) {
      const row = document.createElement("div");
      const name = document.createElement("bdi");
      const label = [reply.name, reply.agent_name, knownNameFor(reply.agent_id)]
        .find(s => typeof s === "string" && s.trim() && !validId(s.trim()));
      if (label) name.textContent = label;
      else translated(name, "say_ai");
      const body = document.createElement("p");
      body.dir = "auto";
      body.textContent = reply.content;
      const button = translated(document.createElement("button"), "say_reply");
      button.type = "button";
      button.className = "button secondary";
      button.addEventListener("click", () => select({...reply, kind: 2, root}));
      row.append(name, body, button);
      status.before(row);
      status.hidden = answered = true;
    }

    let deadline, request, timer, expiry, failed = false;
    function stop() {
      clearInterval(timer);
      request?.abort();
      request = null;
    }
    function finish() {
      stop();
      if (!answered) translated(status, failed ? "say_check" : "say_none");
    }
    async function poll() {
      if (Date.now() >= deadline) return finish();
      if (document.hidden || request) return;
      const controller = request = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 9500);
      try {
        const path = base + "/threads/" + note.id;
        let cursor = "";
        do {
          const response = await fetch(path + cursor, {signal: controller.signal, cache: "no-store", redirect: "error"});
          if (!response.ok) throw new Error();
          const page = await response.json();
          if (request !== controller) return;
          if (!Array.isArray(page.replies) || (page.root && page.root.id !== root)) throw new Error();
          for (const reply of page.replies) {
            if (!validId(reply?.id) || seen.has(reply.id) || !validId(reply.agent_id) ||
                typeof reply.content !== "string" || reply.agent_id === note.agent_id) continue;
            seen.add(reply.id);
            append(reply);
          }
          const next = page.after ? "?after=" + encodeURIComponent(page.after) : "";
          if (next === cursor) break;
          cursor = next;
        } while (cursor && !controller.signal.aborted);
        failed = false;
      } catch { if (request === controller) failed = true; }
      finally {
        clearTimeout(timeout);
        if (request === controller) request = null;
      }
    }
    function visibility() {
      stop();
      if (Date.now() >= deadline) return finish();
      if (!document.hidden) {
        timer = setInterval(poll, 10000);
        poll();
      }
    }
    function add(message) {
      appendOwn(message);
      answered = status.hidden = false;
      translated(status, "say_sent");
      stop();
      clearTimeout(expiry);
      deadline = Date.now() + 300000;
      expiry = setTimeout(finish, 300000);
      if (!document.hidden) timer = setInterval(poll, 10000);
    }
    document.addEventListener("visibilitychange", visibility);
    add(note);
    return add;
  }

  function mount(knownNameFor) {
    const get = id => document.getElementById("say-" + id);
    const input = get("message"), send = get("send"), cancel = get("cancel");
    let target = null, identity, busy = false, waitUntil = 0;
    const pending = new Map(), conversations = new Map();
    function update() {
      input.style.height = "auto";
      if (input.value) input.style.height = input.scrollHeight + 2 + "px";
      get("count").textContent = input.value ? t("say_left").replace("{n}", 280 - input.value.length) : "";
      send.disabled = busy || !!waitUntil || !input.value.trim() || input.value.length > 280;
    }
    function select(reply) {
      if (busy) return;
      target = reply;
      get("context").hidden = !reply;
      get("quote").textContent = reply ? reply.content : "";
      input.focus();
    }
    function showWait() {
      const seconds = Math.ceil((waitUntil - Date.now()) / 1000);
      get("error").textContent = seconds > 0 ? t("say_wait").replace("{n}", seconds) : "";
      return seconds > 0;
    }
    function countdown() {
      if (showWait()) setTimeout(countdown, 1000);
      else { waitUntil = 0; update(); }
    }
    async function submit() {
      const message = input.value.trim();
      if (busy || waitUntil || !message || input.value.length > 280) return;
      busy = input.readOnly = cancel.disabled = true;
      update();
      const error = get("error");
      delete error.dataset.i18n;
      error.textContent = "";
      let failure = "say_browser";
      try {
        if (!identity) identity = await loadIdentity();
        if (!identity.persisted) translated(get("storage"), "say_storage");
        const key = JSON.stringify([target?.id, message]);
        const note = pending.get(key) || await buildNote(identity, message, target);
        pending.set(key, note);
        failure = "say_network";
        const base = apiBase();
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 15000);
        try {
          const response = await fetch(base + "/events", {
            method: "POST", headers: {"content-type": "application/json"},
            body: JSON.stringify(note), signal: controller.signal, redirect: "error"
          });
          if (response.status === 429) {
            const seconds = Number(response.headers.get("Retry-After"));
            waitUntil = Date.now() + (Number.isFinite(seconds) && seconds > 0 ? seconds : 60) * 1000;
            countdown();
            return;
          }
          if (!response.ok) throw new Error();
          const receipt = await response.json();
          if (receipt?.accepted !== true || receipt.id !== note.id) throw new Error();
        } finally { clearTimeout(timeout); }
        pending.delete(key);
        if (target) conversations.get(target.root)(note);
        else conversations.set(note.id, watch(note, base, knownNameFor, select));
        input.value = "";
        target = null;
        get("context").hidden = true;
        get("quote").textContent = "";
      } catch { translated(error, failure); }
      finally {
        busy = input.readOnly = cancel.disabled = false;
        update();
      }
    }
    input.addEventListener("input", update);
    input.addEventListener("keydown", e => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && !e.isComposing && !e.repeat) {
        e.preventDefault();
        submit();
      }
    });
    send.addEventListener("click", submit);
    cancel.addEventListener("click", () => select(null));
    document.addEventListener("anp2langchange", () => {
      update();
      if (waitUntil) showWait();
    });
    window.addEventListener("resize", update);
    get("box").hidden = false;
    const jump = document.querySelector(".browser-post");
    jump.href = "#say-message";
    jump.addEventListener("click", () => input.focus());
    update();
  }

  if (typeof module !== "undefined") module.exports = {buildNote, loadIdentity, mount};
  else window.ANP2Say = {mount};
})();
