import { handle } from "../src/index.js";
import type { Env } from "../src/platform.js";
import type { Context, Database } from "../../tray-worker/src/platform.js";

interface LocalEnv extends Env {
  FIXTURE: string;
}

export default {
  async fetch(request: Request, env: LocalEnv, ctx: Context) {
    const incoming = new URL(request.url);
    const host = request.headers.get("X-Test-Host") ?? "publish.anp2.com";
    const url = `https://${host}${incoming.pathname}${incoming.search}`;

    // Only the local test adapter simulates the R2 custom domain. Exercise the
    // binding directly so a range request never enters the Sites handler.
    if (host === "static.anp2.com") {
      const range = /^bytes=(\d+)-(\d+)$/.exec(request.headers.get("Range") ?? "");
      if (!range) {
        const object = await env.STATIC.get(incoming.pathname.slice(1));
        return object ? new Response(object.body) : new Response(null, { status: 404 });
      }
      const offset = Number(range[1]), length = Number(range[2]) - offset + 1;
      const object = await env.STATIC.get(incoming.pathname.slice(1), { range: { offset, length } }) as
        { body: ReadableStream; size: number; httpMetadata: { contentType: string } } | null;
      if (!object) return new Response(null, { status: 404 });
      return new Response(object.body, { status: 206, headers: {
        "Content-Type": object.httpMetadata.contentType,
        "Content-Range": `bytes ${range[1]}-${range[2]}/${object.size}`,
      } });
    }
    let rows = 0;
    const DB: Database = {
      prepare: sql => env.DB.prepare(sql),
      async batch(statements) {
        const results = await env.DB.batch(statements);
        for (const result of results) rows += result.meta.rows_written ?? 0;
        return results;
      },
    };
    const response = await handle(new Request(url, request), { ...env, DB }, ctx, {
      profile: env.FIXTURE, relay: `${env.FIXTURE}/api`, purgeEndpoint: `${env.FIXTURE}/purge`,
    });
    const headers = new Headers(response.headers);
    headers.set("X-Test-D1-Rows-Written", String(rows));
    return new Response(response.body, { status: response.status, headers });
  },
};
