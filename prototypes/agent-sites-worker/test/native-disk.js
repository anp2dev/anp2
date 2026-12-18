// Loopback-free transport for native-flow.py. The fixtures, signed requests,
// Worker entry point, native D1/R2 and Python assertions are shared.
import entry from "./native-entry";

export default { async test(_, bindings, ctx) {
  const { DB, IO } = bindings;
  await DB.batch([...MIGRATIONS, ...D1_BUDGET, ...OWNER_ATTEMPTS, ...SITE_MOVES, ...EARLY_ICONS, ...EARLY_COVERS]
    .map(sql => DB.prepare(sql)));
  const read = file => IO.fetch("https://test/" + file);
  const decode = async response => new TextDecoder().decode(await response.arrayBuffer());
  const { routes, admin } = JSON.parse(await decode(await read("fixtures")));
  const env = { ...bindings, ADMIN_KEYS: admin, FIXTURE: "https://fixture",
    CF_ZONE_ID: "local", CF_CACHE_PURGE_TOKEN: "local-token" };
  const purges = [];
  globalThis.fetch = async (url, options) => {
    const path = new URL(url).pathname;
    if (path === "/purge") {
      if (options.headers.Authorization !== "Bearer local-token") throw new Error("purge token");
      purges.push(JSON.parse(options.body));
      return Response.json({ success: true });
    }
    const value = routes[path];
    return typeof value === "string" ? new Response(value, { headers: { "Content-Type": "text/html" } }) :
      Response.json(value ?? {}, { status: value ? 200 : 404 });
  };
  for (let i = 1; ; i++) {
    const deadline = Date.now() + 120_000;
    let input;
    while (!(input = await read("in-" + i)).ok) {
      if (Date.now() > deadline) throw new Error("missing request " + i);
      await new Promise(resolve => setTimeout(resolve, 10));
    }
    const request = JSON.parse(await decode(input));
    if (!request) break;
    const { path, method, headers, file, body } = request;
    const response = await entry.fetch(new Request("https://test" + path, {
      method, headers, body: file ? (await read(file)).body : body,
    }), env, ctx);
    const output = { status: response.status, headers: Object.fromEntries(response.headers),
      body: await decode(response), purges: purges.splice(0) };
    const written = await IO.fetch("https://test/out-" + i, { method: "PUT", body: JSON.stringify(output) });
    if (!written.ok) throw new Error("response write failed");
  }
} };
