// This entry point is used only by native-flow.py's temporary local config.
import worker from "../src/index.js";
import type { Context, Env } from "../src/platform.js";

export default {
  ...worker,
  async fetch(request: Request, env: Env, ctx: Context) {
    const path = new URL(request.url).pathname;
    if (request.method === "PUT" && path.endsWith("/chunks/1")) {
      const gate = await fetch(env.RELAY_BASE + "/test/upload-gate");
      if (gate.status === 409) return new Response(null, { status: 408 });
    }
    if (request.headers.get("X-Tray-Native-Test") === "read-failure") {
      const bucket = env.TRAY;
      return worker.fetch(request, {
        ...env,
        TRAY: {
          head: bucket.head.bind(bucket), delete: bucket.delete.bind(bucket), put: bucket.put.bind(bucket),
          async get() { throw new Error("Injected first R2 read failure"); },
        },
      }, ctx);
    }
    return worker.fetch(request, env, ctx);
  },
};
