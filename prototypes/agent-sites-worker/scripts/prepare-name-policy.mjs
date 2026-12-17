import { existsSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";

const syntheticFixture = new URL("../../relay/tests/fixtures/reserved-labels.json", import.meta.url);

function policyModule(source) {
  const policy = JSON.parse(readFileSync(source, "utf8"));
  for (const field of ["exact", "prefixes", "hyphen_parts", "patterns_regex"]) {
    if (!Array.isArray(policy?.[field]) || policy[field].some(value => typeof value !== "string"))
      throw new Error(`Invalid reserved-label policy field: ${field}`);
  }
  policy.patterns_regex.forEach(pattern => new RegExp(pattern));
  const { exact, prefixes, hyphen_parts, patterns_regex } = policy;
  return `export default ${JSON.stringify({ exact, prefixes, hyphen_parts, patterns_regex })};\n`;
}

export const fixtureModule = () => policyModule(syntheticFixture);

if (process.argv[1] && realpathSync(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const mode = process.argv[2];
  if (mode && mode !== "--test" && mode !== "--native-test") throw new Error("Unknown policy build option.");
  const privatePath = process.env.ANP2_RESERVED_LABELS;
  if (!mode && !privatePath) throw new Error("Set ANP2_RESERVED_LABELS to the private reserved-label policy file.");
  const source = mode ? syntheticFixture : pathToFileURL(privatePath);
  const output = new URL(mode === "--test" ? "../dist/agent-sites-worker/src/" : "../src/", import.meta.url);
  try {
    const contents = policyModule(source);
    mkdirSync(output, { recursive: true });
    const target = new URL("reserved-labels.generated.js", output);
    if (!existsSync(target) || readFileSync(target, "utf8") !== contents)
      writeFileSync(target, contents, { mode: 0o600 });
  } catch (error) {
    console.error(`Could not build the reserved-label policy from ${fileURLToPath(source)} (${error.code ?? error.name}).`);
    process.exitCode = 1;
  }
}
