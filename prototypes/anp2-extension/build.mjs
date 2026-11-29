import { build } from "esbuild";
import { cpSync, mkdirSync, rmSync } from "node:fs";
import { execFileSync } from "node:child_process";

const outdir = "dist";
const entryPoints = {
  popup: "src/ui/popup.js",
  background: "src/background.js",
  "plan-runner": "src/plan-runner.js",
};
const staticAssets = {
  "popup.html": "src/ui/popup.html",
  "popup.css": "src/ui/popup.css",
  "plan-runner.html": "src/plan-runner.html",
  "manifest.json": "manifest.json",
  icons: "icons",
};

mkdirSync(outdir, { recursive: true });
await build({
  entryPoints,
  bundle: true,
  format: "esm",
  target: "es2022",
  charset: "utf8",
  outdir,
  sourcemap: false,
  legalComments: "none",
  minify: false,
});
for (const [name, source] of Object.entries(staticAssets)) {
  cpSync(source, `${outdir}/${name}`, { recursive: true });
}
console.log(`build OK -> ${outdir}/`);

const archive = "anp2-extension.zip";
rmSync(archive, { force: true });
const assets = [...Object.keys(entryPoints).map((name) => name + ".js"), ...Object.keys(staticAssets)];
execFileSync("zip", ["-qr", `../${archive}`, ...assets, "-x", ".*"], { cwd: outdir });
console.log(`store archive -> ${archive}`);
