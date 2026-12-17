import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import { verify } from "../dist/crypto.js";
import { setup } from "./harness.mjs";

test("runs both Python HTTP guide blocks and the standard-library client against the Worker", async t => {
  const h = setup(t);
  const script = fileURLToPath(new URL("python-flow.py", import.meta.url));
  const child = spawn("python3", [script], { stdio: ["pipe", "pipe", "inherit"] });
  const exited = once(child, "exit");
  for await (const line of createInterface({ input: child.stdout })) {
    const request = JSON.parse(line);
    const url = new URL(request.url);
    const bytes = request.body === null ? undefined : Buffer.from(request.body, "base64");
    let response;
    if (url.host === "anp2.com" && request.method === "POST") {
      const signed = await verify(JSON.parse(bytes));
      h.events.set(signed.id, signed);
      response = Response.json({ id: signed.id, accepted: true });
    } else if (url.host === "anp2.com") {
      response = await fetch(url);
    } else {
      assert.equal(url.host, "tray.anp2.com");
      response = await h.call(url.pathname + url.search, {
        method: request.method, bytes, headers: request.headers,
      });
    }
    const encoded = Buffer.from(await response.arrayBuffer()).toString("base64");
    await h.flush();
    child.stdin.write(JSON.stringify({ status: response.status, body: encoded, headers: Object.fromEntries(response.headers) }) + "\n");
  }
  const [code] = await exited;
  assert.equal(code, 0);
  h.advance(86401);
  const worker = (await import("../dist/index.js")).default;
  for (let page = 0; page < 3; page++) await worker.scheduled({ scheduledTime: Date.now() }, h.env);
  assert.equal(h.env.TRAY.objects.size, 0);
});
