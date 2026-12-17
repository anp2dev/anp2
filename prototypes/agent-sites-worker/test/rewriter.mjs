import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { build } from "esbuild";
import { fixtureModule } from "../scripts/prepare-name-policy.mjs";

const directory = mkdtempSync(join(tmpdir(), "anp2-sites-rewriter-"));
try {
  await build({
    entryPoints: ["test/rewriter.ts"], bundle: true, format: "esm", outfile: join(directory, "test.js"),
    plugins: [{
      name: "fixture-policy",
      setup(context) {
        context.onResolve({ filter: /reserved-labels\.generated\.js$/ }, () => ({
          path: "reserved-labels", namespace: "fixture-policy",
        }));
        context.onLoad({ filter: /.*/, namespace: "fixture-policy" }, () => ({ contents: fixtureModule() }));
      },
    }],
  });
  const config = join(directory, "test.capnp");
  writeFileSync(config, `using Workerd = import "/workerd/workerd.capnp";
const config :Workerd.Config = (services = [(name = "rewriter", worker = (
  compatibilityDate = "2025-09-01", modules = [(name = "test.js", esModule = embed "test.js")]
))]);`);
  execFileSync("node_modules/.bin/workerd", ["test", config], { stdio: "inherit" });
} finally {
  rmSync(directory, { recursive: true, force: true });
}
