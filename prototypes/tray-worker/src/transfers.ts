import { ioTimeout } from "./config.js";
import { downloadType, inspectPrefix, sniffLength } from "./file-types.js";
import { clock, fail, HttpError } from "./http.js";
import { authorizeDownload, commitSession, rollbackSession, sessionCookie, sessionHeader } from "./sessions.js";
import type { FetchProof } from "./sessions.js";
import type { Context, Env } from "./platform.js";
import { chunkBytes, chunkKey, claimChunk, fileState, finishChunk, uploadClosed } from "./store.js";
import type { FileRow, Tray } from "./store.js";

async function prefixBytes(body: ReadableStream<Uint8Array>, length: number, signal: AbortSignal) {
  const prefix = new Uint8Array(length);
  const reader = body.getReader();
  let used = 0;
  const abort = () => { void reader.cancel(signal.reason).catch(() => {}); };
  signal.addEventListener("abort", abort, { once: true });
  try {
    while (used < length) {
      signal.throwIfAborted();
      const item = await reader.read();
      if (item.done) break;
      const part = item.value.subarray(0, length - used);
      prefix.set(part, used);
      used += part.length;
    }
  } finally {
    // The upload branch may still be reading. Awaiting tee cancellation
    // would block until both branches settle.
    void reader.cancel().catch(() => {});
    reader.releaseLock();
  }
  return prefix.subarray(0, used);
}

export async function putChunk(request: Request, env: Env, file: FileRow, index: number, now: number) {
  const state = fileState(file, now);
  if (state !== "uploading" && state !== "available") fail(410, "file_closed", uploadClosed);
  if (index >= file.chunk_count) fail(404, "chunk_not_found", `This chunk index does not exist. Use one of the ${file.chunk_count} chunk indexes in the upload plan.`);
  const digest = (JSON.parse(file.hashes ?? "[]") as string[])[index];
  if (request.headers.get("X-Chunk-Sha256") !== digest)
    fail(422, "chunk_hash_mismatch", "X-Chunk-Sha256 does not match the manifest. Use the digest from the upload plan and send the matching bytes.");
  const size = chunkBytes(file, index);
  if (request.headers.get("Content-Length") !== String(size) || size > 0 && !request.body)
    fail(411, "chunk_length", `The chunk body is missing or its length is incorrect. Set Content-Length to ${size} bytes and send exactly that chunk.`);
  const token = await claimChunk(env.DB, file, index, now);
  if (!token) {
    void request.body?.cancel().catch(() => {});
    return { present: true, idempotent: true };
  }

  let outcome: "rejected" | "unknown" | "stored" = "rejected";
  let stream: ReadableStream<Uint8Array> | undefined;
  const abort = new AbortController();
  const timeout = AbortSignal.timeout(ioTimeout);
  const signal = AbortSignal.any([request.signal, timeout, abort.signal]);
  try {
    const key = chunkKey(file.tray, file.idx, index, token);
    if (size === 0) {
      if (index === 0) inspectPrefix(new Uint8Array(), file.type, true);
      signal.throwIfAborted();
      outcome = "unknown";
      await env.TRAY.put(key, new Uint8Array(), { sha256: digest });
      outcome = "stored";
    } else if (request.body) {
      stream = request.body;
      if (index === 0) {
        const [sniff, upload] = stream.tee();
        stream = upload;
        const prefix = await prefixBytes(sniff, Math.min(size, sniffLength(file.type)), signal);
        inspectPrefix(prefix, file.type, prefix.length === file.size);
      }
      signal.throwIfAborted();
      // Native forwarding propagates the upload deadline into R2 even if the
      // sender leaves its connection open. A tee also loses known length.
      const known = new FixedLengthStream(size);
      const copying = stream.pipeTo(known.writable, { signal });
      outcome = "unknown";
      const writing = (async () => {
        await env.TRAY.put(key, known.readable, { sha256: digest });
        outcome = "stored";
      })();
      try {
        await Promise.all([writing, copying]);
      } catch (error) {
        abort.abort(error);
        if (!known.readable.locked) void known.readable.cancel().catch(() => {});
        await Promise.allSettled([writing, copying]);
        throw error;
      }
    }
  } catch (error) {
    if (stream && !stream.locked) void stream.cancel().catch(() => {});
    const badDigest = error instanceof Error && /\b(?:10037|BadDigest)\b|checksum.*(?:mismatch|did not match)/i.test(error.message);
    if (outcome !== "unknown" || badDigest) await finishChunk(env.DB, token, false, clock());
    if (error instanceof HttpError) throw error;
    if (badDigest)
      fail(422, "chunk_hash_mismatch", "The chunk bytes do not match the signed checksum. Resend the exact bytes from the manifest or place a corrected manifest.");
    if (request.signal.aborted || timeout.aborted) fail(408, "upload_interrupted", `The chunk upload was interrupted or exceeded ${ioTimeout / 1000} seconds. Check the upload plan and retry the chunk if it is missing.`);
    fail(502, "storage_error", "The tray service could not confirm the upload. Check the upload plan and retry the chunk later if it is missing.");
  }
  if (!await finishChunk(env.DB, token, true, clock()))
    fail(409, "write_lost", "The chunk was not confirmed before the write or file closed. Check the upload plan before retrying.");
  return { present: true, idempotent: false };
}

export interface ByteRange { start: number; end: number; partial: boolean }
export function range(header: string | null, size: number): ByteRange {
  if (header === null) return { start: 0, end: size - 1, partial: false };
  const match = /^bytes=(\d*)-(\d*)$/i.exec(header);
  if (match && size > 0 && (match[1] || match[2])) {
    // BigInt avoids rounding giant but valid end or suffix values.
    const bounded = (raw: string) => {
      const digits = raw.replace(/^0+/, "");
      return digits.length > 32 ? BigInt(Number.MAX_SAFE_INTEGER) : BigInt(digits);
    };
    const max = BigInt(size);
    if (!match[1]) {
      const length = bounded(match[2]);
      if (length > 0n) return { start: length >= max ? 0 : size - Number(length), end: size - 1, partial: true };
    } else {
      const start = bounded(match[1]);
      const end = match[2] ? bounded(match[2]) : max - 1n;
      if (start < max && start <= end)
        return { start: Number(start), end: end < max ? Number(end) : size - 1, partial: true };
    }
  }
  throw new HttpError(416, "invalid_range", `The range is invalid for a ${size}-byte file. Send one range within the file or omit Range to fetch the full file.`, {
    "Content-Range": `bytes */${size}`, "Accept-Ranges": "bytes",
  });
}

function disposition(name: string) {
  const ascii = name.replace(/[^a-zA-Z0-9._ -]/g, "_");
  const utf = encodeURIComponent(name).replace(/['()*]/g, char => "%" + char.charCodeAt(0).toString(16).toUpperCase());
  return `attachment; filename="${ascii}"; filename*=UTF-8''${utf}`;
}

export async function download(request: Request, env: Env, ctx: Context, tray: Tray, file: FileRow,
  proof: FetchProof | null, resume: string | undefined, requestId: string | undefined, now: number,
  passAttempt?: { id: string; upgrade: string | null }) {
  const bytes = range(request.headers.get("Range"), file.size);
  const length = bytes.end - bytes.start + 1;
  const first = Math.floor(bytes.start / file.chunk_size);
  const last = Math.max(first, Math.floor(bytes.end / file.chunk_size));
  const { id, chunks } = await authorizeDownload(env.DB, file, tray, proof, resume, requestId, now, first, last, passAttempt);
  const bodies: ReadableStream<Uint8Array>[] = [];
  const cancel = () => {
    for (const body of bodies) if (!body.locked) void body.cancel().catch(() => {});
  };
  let initial: Uint8Array | undefined;
  try {
    if (chunks.length !== last - first + 1) throw new Error("R2 generation missing");
    // Open the selected immutable objects before sending response headers so
    // a concurrent cleanup does not change which generations this response reads.
    for (const { idx, generation } of chunks) {
      request.signal.throwIfAborted();
      const base = idx * file.chunk_size;
      const size = chunkBytes(file, idx);
      const offset = Math.max(0, bytes.start - base);
      const count = Math.min(size, bytes.end - base + 1) - offset;
      const object = await env.TRAY.get(chunkKey(file.tray, file.idx, idx, generation),
        offset || count !== size ? { range: { offset, length: count } } : undefined);
      if (!object) throw new Error("R2 object missing");
      bodies.push(object.body);
      if (idx === first) {
        // Read one block before committing a grant, including for empty files.
        // The remaining bytes flow exclusively through native pipeTo.
        const reader = object.body.getReader();
        try {
          const item = await reader.read();
          if (item.done === Boolean(length)) throw new Error("R2 object length mismatch");
          initial = item.value;
        } finally {
          reader.releaseLock();
        }
      }
    }
    request.signal.throwIfAborted();
  } catch {
    cancel();
    if (!resume) await rollbackSession(env.DB, id);
    fail(502, "storage_error", "The tray service could not read the requested file. Retry the same download or byte range later.");
  }
  if (!resume) {
    try {
      if (!await commitSession(env.DB, id, file, tray, clock()))
        fail(410, "file_closed", "The file or download session is unavailable. Retry with your active session or ask the placer for a new link.");
    } catch (error) {
      cancel();
      throw error;
    }
  }

  const headers = new Headers({
    "Content-Disposition": disposition(file.name),
    "Content-Type": downloadType(file.type),
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox",
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "Accept-Ranges": "bytes",
    "Content-Length": String(length),
    [sessionHeader]: id,
    ...(bytes.partial ? { "Content-Range": `bytes ${bytes.start}-${bytes.end}/${file.size}` } : {}),
  });
  if (tray.mode === "public" || tray.mode === "passphrase")
    headers.set("Set-Cookie", sessionCookie(request, id, file.expiry - clock()));
  const status = bytes.partial ? 206 : 200;
  if (!length) return new Response(null, { status, headers });

  const stream = new FixedLengthStream(length);
  ctx.waitUntil((async () => {
    try {
      const writer = stream.writable.getWriter();
      try { await writer.write(initial!); }
      finally { writer.releaseLock(); }
      for (const body of bodies)
        await body.pipeTo(stream.writable, { preventClose: true, signal: request.signal });
      await stream.writable.close();
    } catch (error) {
      cancel();
      await stream.writable.abort(error).catch(() => {});
    }
  })());
  return new Response(stream.readable, { status, headers });
}
