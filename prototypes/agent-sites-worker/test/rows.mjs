// Run Wrangler's local D1 and R2 implementations in workerd without network sockets.
import { execFileSync } from "node:child_process";
import { copyFileSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { build } from "esbuild";
import { fixtureModule } from "../scripts/prepare-name-policy.mjs";

const native = process.argv[2] === "--native" ? process.argv[3] : null;
const dir = mkdtempSync(join(tmpdir(), "sites-rows-"));
try {
  const migrations = readdirSync("migrations").filter(name => name.endsWith(".sql")).sort()
    .map(name => readFileSync("migrations/" + name, "utf8"));
  const split = input => JSON.parse(execFileSync("python3", ["-c", `
import json, sqlite3, sys
sql, output = "", []
for c in sys.stdin.read():
    sql += c
    if c == ";" and sqlite3.complete_statement(sql):
        output.append(sql.strip())
        sql = ""
assert not sql.strip()
print(json.dumps(output))`], { input }));
  await build({
    entryPoints: [native ? "test/native-disk.js" : "test/rows-worker.js"], bundle: true, format: "esm", outfile: join(dir, "test.js"),
    define: { MIGRATIONS: JSON.stringify(split(migrations.slice(0, 5).join("\n"))),
      D1_BUDGET: JSON.stringify(split(migrations[5])),
      OWNER_ATTEMPTS: JSON.stringify(split(migrations[6])),
      SITE_MOVES: JSON.stringify(split(migrations[7])),
      EARLY_ICONS: JSON.stringify(split(migrations[8])),
      EARLY_COVERS: JSON.stringify(split(migrations[9])),
      ROLLBACK_OWNER_ATTEMPTS: JSON.stringify(split(readFileSync("scripts/rollback-owner-attempts.sql", "utf8"))),
      ROLLBACK_D1_BUDGET: JSON.stringify(split(readFileSync("scripts/rollback-d1-budget.sql", "utf8"))),
      ROLLBACK: JSON.stringify(split(readFileSync("scripts/rollback-change-sets.sql", "utf8"))) },
    plugins: [{
      name: "policy", setup(context) {
        context.onResolve({ filter: /reserved-labels\.generated\.js$/ }, () => ({ path: "policy", namespace: "fixture" }));
        context.onLoad({ filter: /.*/, namespace: "fixture" }, () => ({ contents: fixtureModule() }));
      },
    }],
  });
  for (const file of ["shared/index", "shared/zod", "shared/object-entry", "d1/database", "r2/bucket"])
    copyFileSync("node_modules/miniflare/dist/src/workers/" + file + ".worker.js", join(dir, file.split("/")[1] + ".js"));
  const service = (name, module, cls) => `
    (name = "${name}", worker = (compatibilityDate = "2025-09-01",
      modules = [(name = "entry.js", esModule = embed "object-entry.js")],
      bindings = [(name = "MINIFLARE_NAMESPACE", text = "${name}"),
        (name = "MINIFLARE_OBJECT", durableObjectNamespace = (serviceName = "${name}-store", className = "${cls}"))])),
    (name = "${name}-store", worker = (compatibilityDate = "2023-07-24", compatibilityFlags = ["nodejs_compat", "experimental"],
      modules = [(name = "main.js", esModule = embed "${module}.js")],
      durableObjectNamespaces = [(className = "${cls}", uniqueKey = "${name}", enableSql = true)],
      durableObjectStorage = (localDisk = "disk"), bindings = [(name = "MINIFLARE_BLOBS", service = "disk")]))`;
  writeFileSync(join(dir, "test.capnp"), `using W = import "/workerd/workerd.capnp";
const config :W.Config = (extensions = [(modules = [
  (name = "miniflare:shared", esModule = embed "index.js"),
  (name = "miniflare:zod", esModule = embed "zod.js")])], services = [
  (name = "disk", disk = (path = "${dir}", writable = true)),
  ${native ? `(name = "fixture", disk = (path = ${JSON.stringify(native)}, writable = true)),` : ""}
  ${service("db", "database", "D1DatabaseObject")},
  ${service("sites", "bucket", "R2BucketObject")},
  ${service("static", "bucket", "R2BucketObject")},
  (name = "measure", worker = (compatibilityDate = "2025-09-01",
    modules = [(name = "test.js", esModule = embed "test.js")],
    bindings = [${native ? '(name = "IO", service = "fixture"),' : ""}(name = "DB", wrapped = (moduleName = "cloudflare-internal:d1-api",
      innerBindings = [(name = "fetcher", service = "db")])),
      (name = "SITES", r2Bucket = "sites"), (name = "STATIC", r2Bucket = "static")]))]);`);
  execFileSync("node_modules/.bin/workerd", ["test", "--experimental", join(dir, "test.capnp")], { stdio: "inherit" });
} finally {
  rmSync(dir, { recursive: true, force: true });
}
