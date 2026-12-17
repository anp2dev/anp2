import { decodeBase64urlBytes, isId, sha256 } from "../../tray-worker/src/crypto.js";
import { fail, object, parse } from "../../tray-worker/src/http.js";
import { emptyHash, fileTooLarge, maxFile, writablePath } from "./protocol.js";
import type { Proof } from "./protocol.js";
import type { Change } from "./store.js";

// Keep room for the profile, D1 and up to three cache calls per 15 assets.
const maxChanges = 32;
const headerLimit = 24 * 1024;
export async function manifest(request: Request, proof: Proof): Promise<Change[]> {
  const header = request.headers.get("X-ANP2-Manifest") ?? "";
  if (!header || header.length > headerLimit)
    fail(422, "invalid_manifest", `Send X-ANP2-Manifest as unpadded base64url within ${headerLimit} characters.`);
  const bytes = decodeBase64urlBytes(header);
  if (await sha256(bytes) !== proof.sha256)
    fail(401, "invalid_authorization", "The signed digest does not match the batch manifest. Sign its exact UTF-8 bytes.");
  let text: string;
  try { text = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes); }
  catch { return fail(422, "invalid_manifest", "Encode the manifest as UTF-8 JSON."); }
  if (text.startsWith("\uFEFF")) fail(422, "invalid_manifest", "Send UTF-8 JSON without a byte-order mark.");
  const entries = parse(text);
  if (!Array.isArray(entries) || !entries.length || entries.length > maxChanges)
    fail(422, "invalid_manifest", `Send an ordered array of 1 to ${maxChanges} file changes.`);
  const paths = new Set<string>();
  let total = 0;
  const items = entries.map(entry => {
    const item = object(entry);
    const { method, path, size, sha256, expect_sha256: expect } = item;
    if (typeof path !== "string" || !writablePath(path) || paths.has(path))
      fail(422, "invalid_path", "Each batch path must be unique and use a writable relative path and supported extension.");
    paths.add(path);
    if (Object.keys(item).some(k => !["method", "path", "sha256", "size", "expect_sha256"].includes(k)) ||
        (method !== "PUT" && method !== "DELETE") || !isId(sha256) ||
        typeof size !== "number" || !Number.isSafeInteger(size) || size < 0 ||
        (method === "DELETE" && (size !== 0 || sha256 !== emptyHash)) ||
        (expect !== undefined && expect !== null && !isId(expect)))
      fail(422, "invalid_manifest", "Check each method, byte count, SHA-256 and optional precondition. A DELETE must describe empty bytes.");
    if (size > maxFile) fail(413, "file_too_large", fileTooLarge);
    total += size;
    return { path, size, sha256: method === "PUT" ? sha256 : null, expect };
  });
  if (total !== proof.size)
    fail(411, "file_length", `The manifest describes ${total} bytes. Sign and send that exact total.`);
  return items;
}

// Only retain the unread tail of the current transport chunk. Each slice
// feeds the same length-checked R2 pipe used for a standalone PUT.
export function splitBody(body: ReadableStream<Uint8Array> | null, signal: AbortSignal) {
  const reader = body?.getReader();
  const cancel = () => { void reader?.cancel().catch(() => {}); };
  signal.addEventListener("abort", cancel, { once: true });
  let tail: Uint8Array | undefined;
  return {
    part(remaining: number) {
      if (!remaining) return null;
      return new ReadableStream<Uint8Array>({
        async pull(controller) {
          while (!tail?.length) {
            const chunk = await reader!.read();
            if (chunk.done) throw new Error("Incomplete batch body");
            tail = chunk.value;
          }
          const length = Math.min(tail.length, remaining);
          const bytes = tail.subarray(0, length);
          tail = tail.subarray(length);
          controller.enqueue(bytes);
          remaining -= length;
          if (!remaining) controller.close();
        },
        cancel,
      });
    },
    close() {
      signal.removeEventListener("abort", cancel);
      cancel();
    },
  };
}
