// Opt-in local check. Keep the private list in memory and out of test output.
import { readFileSync } from "node:fs";
import { build } from "esbuild";
import generated from "../src/reserved-labels.generated.js";

if (!process.env.ANP2_RESERVED_LABELS) throw new Error("Set ANP2_RESERVED_LABELS to the private reserved-label policy file.");
const policy = JSON.parse(readFileSync(process.env.ANP2_RESERVED_LABELS, "utf8"));
for (const field of ["exact", "prefixes", "hyphen_parts", "patterns_regex"]) {
  if (JSON.stringify(policy[field]) !== JSON.stringify(generated[field]))
    throw new Error("Rebuild the private policy before running this check.");
}
const { outputFiles } = await build({ entryPoints: ["src/labels.ts"], format: "esm", bundle: true, write: false });
const { validLabel, dnsLabel } = await import("data:text/javascript;base64," + Buffer.from(outputFiles[0].contents).toString("base64"));
const names = policy.exact.filter(name => dnsLabel(name) && !/^k-[0-9a-f]{20,61}$/.test(name));
if (!names.length || names.some(validLabel)) throw new Error("Private reserved label check failed.");
console.log("Private name policy verified.");
