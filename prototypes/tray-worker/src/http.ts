import { DAY } from "./config.js";

export class HttpError extends Error {
  constructor(readonly status: number, readonly code: string, message: string, readonly headers?: HeadersInit) {
    super(message);
  }
}

export function fail(status: number, code: string, detail: string, headers?: HeadersInit): never {
  throw new HttpError(status, code, detail, headers);
}

export function problem(status: number, code: string, detail: string, headers?: HeadersInit) {
  return json({ error: code, message: detail, detail }, status, headers);
}

export const retryHeaders = (seconds: number) => ({ "Retry-After": String(seconds) });
export const utcResetIn = (now: number) => DAY - now % DAY;

export function json(body: unknown, status = 200, extra?: HeadersInit) {
  const headers = new Headers(extra);
  headers.set("Cache-Control", "private, no-store");
  headers.set("X-Content-Type-Options", "nosniff");
  return Response.json(body, { status, headers });
}

export function object(value: unknown): Record<string, unknown> {
  if (value === null || typeof value !== "object" || Array.isArray(value))
    fail(400, "invalid_json", "The JSON value must be an object. Send a JSON object with the required fields.");
  return value as Record<string, unknown>;
}

export class BodyReadError extends Error {
  constructor(cause: unknown) { super("The metadata stream ended unexpectedly.", { cause }); }
}

export async function smallText(body: ReadableStream<Uint8Array> | null, limit: number, signal = AbortSignal.timeout(6000)) {
  if (!body) return "";
  const decoder = new TextDecoder("utf-8", { fatal: true });
  const reader = body.getReader();
  const abort = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener("abort", abort, { once: true });
  let size = 0;
  let result = "";
  let done = false;
  try {
    while (true) {
      if (signal.aborted) fail(408, "body_timeout", `The metadata body read was interrupted or timed out. Resend the body within ${metadataTimeoutMs / 1000} seconds.`);
      const part = await reader.read().catch(error => { throw new BodyReadError(error); });
      if (signal.aborted) fail(408, "body_timeout", `The metadata body read was interrupted or timed out. Resend the body within ${metadataTimeoutMs / 1000} seconds.`);
      if (part.done) {
        done = true;
        return result + decoder.decode();
      }
      size += part.value.length;
      if (size > limit) fail(413, "body_limit", `The metadata body exceeds ${limit} bytes. Shorten the body and resend it.`);
      result += decoder.decode(part.value, { stream: true });
    }
  } finally {
    signal.removeEventListener("abort", abort);
    if (!done) void reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export function parse(text: string): unknown {
  try { return JSON.parse(text); }
  catch { return fail(400, "invalid_json", "The JSON is malformed. Encode the data as valid JSON and resend it."); }
}

export async function requestJson(request: Request) {
  let text: string;
  try { text = await smallText(request.body, 24 * 1024, metadataDeadline(request)); }
  catch (error) {
    if (error instanceof HttpError) throw error;
    return fail(400, "invalid_json", "The JSON body could not be read as UTF-8. Resend the complete body encoded as UTF-8.");
  }
  return object(parse(text));
}

const metadataTimeoutMs = 5000;
export const metadataDeadline = (request: Request) =>
  AbortSignal.any([request.signal, AbortSignal.timeout(metadataTimeoutMs)]);

export const clock = () => Math.floor(Date.now() / 1000);
