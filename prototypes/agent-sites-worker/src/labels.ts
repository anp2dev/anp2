import policy from "./reserved-labels.generated.js";

const exact = new Set(policy.exact);
const parts = new Set(policy.hyphen_parts);
const patterns = policy.patterns_regex.map(pattern => new RegExp(pattern));
const keyLabel = /^k-([0-9a-f]{20,61})$/;

export const dnsLabel = (label: string) => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label);
export const collisionKey = (label: string) => label.replaceAll("-", "").replace(/[0-9]+$/, "");

function ordinaryLabel(label: string) {
  if (!dnsLabel(label)) return false;
  const variants = new Set([label, label.replaceAll("-", ""), label.replace(/-?[0-9]+$/, ""), collisionKey(label)]);
  return ![...variants].some(variant =>
    exact.has(variant) || policy.prefixes.some(prefix => variant.startsWith(prefix)) ||
    variant.split("-").some(part => parts.has(part)) || patterns.some(pattern => pattern.test(variant)));
}

export const isKeyLabel = (label: string) => keyLabel.test(label);
export const validLabel = (label: string) => ordinaryLabel(label) || isKeyLabel(label);

export const validSlug = (slug: unknown): slug is string =>
  typeof slug === "string" && /^(?:[a-z0-9-]{1,63}|key-[0-9a-f]{64})$/.test(slug) && slug !== "index";

export function matchesLabel(label: string, slug: string, key: string) {
  if (label === slug && ordinaryLabel(label)) return true;
  const hex = keyLabel.exec(label)?.[1];
  // A longer prefix or a full-length window can resolve a key prefix collision.
  return !!hex && (key.startsWith(hex) || hex.length === 61 && key.includes(hex));
}
