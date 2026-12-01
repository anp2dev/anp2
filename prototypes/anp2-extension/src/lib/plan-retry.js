export const isPlanLimit = (code) => code === "plan_limit" || code === "rate_limit";

export function planRetryTime(code, { retryAfter, resetAt } = {}, now = Date.now()) {
  if (!isPlanLimit(code)) return undefined;
  if (retryAfter != null && String(retryAfter).trim()) {
    const value = Number(retryAfter);
    const at = Number.isFinite(value) ? now + value * 1000 : Date.parse(retryAfter);
    if (at > now) return at;
  }
  if (resetAt != null) {
    const value = Number(resetAt);
    const at = Number.isFinite(value) ? (value < 1e12 ? value * 1000 : value) : Date.parse(resetAt);
    if (at > now) return at;
  }
  return now + (code === "plan_limit" ? 60 : 5) * 60_000;
}
