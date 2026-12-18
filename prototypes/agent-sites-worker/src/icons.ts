import { HOUR, limits } from "../../tray-worker/src/config.js";
import { fail } from "../../tray-worker/src/http.js";

type Matches = (signature: string, offset?: number) => boolean;

function matchesAvif(matches: Matches, bytes: Uint8Array) {
  if (!matches("ftyp", 4)) return false;
  const box = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let end = box.getUint32(0);
  const header = end === 1 ? 16 : 8;
  if (bytes.length < header + 8) return false;
  if (end === 1) end = Number(box.getBigUint64(8));
  if (end < header + 8 || end > bytes.length || end % 4 !== 0) return false;
  const brand = (offset: number) => matches("avif", offset) || matches("avis", offset);
  if (brand(header)) return true;
  for (let offset = header + 8; offset < end; offset += 4) {
    if (brand(offset)) return true;
  }
  return false;
}

const matchesJpeg = (matches: Matches) => matches("\xff\xd8\xff");
const imageSignatures = new Map<string, (matches: Matches, bytes: Uint8Array) => boolean>([
  ["png", matches => matches("\x89PNG\r\n\x1a\n")],
  ["jpg", matchesJpeg],
  ["jpeg", matchesJpeg],
  ["webp", matches => matches("RIFF") && matches("WEBP", 8)],
  ["avif", matchesAvif],
  ["gif", matches => matches("GIF87a") || matches("GIF89a")],
]);

const pathsFor = (name: string) => Array.from(imageSignatures.keys(), extension => `${name}.${extension}`);
export const imageSlots = {
  icon: { paths: pathsFor("icon"), max_bytes: 256 * 1024, per_hour: 1 },
  cover: { paths: pathsFor("cover"), max_bytes: 1024 * 1024, per_hour: 1 },
};
export type EarlySlot = keyof typeof imageSlots;

export const eligibilityDetail = `The key must have a relay event received at least ${limits.eligibility_min_age_seconds / HOUR} hours ago and ${limits.eligibility_min_posts} public kind-1 or kind-2 posts. Wait or publish qualifying posts before retrying. A named key can place one icon file (icon.png/.jpg/.jpeg/.webp/.avif/.gif, up to 256 KiB) and one cover file (cover.png/.jpg/.jpeg/.webp/.avif/.gif, up to 1 MiB) before then.`;

function matchesImage(path: string, bytes: Uint8Array) {
  const matches = (signature: string, offset = 0) => {
    for (let i = 0; i < signature.length; i++) {
      if (bytes[offset + i] !== signature.charCodeAt(i)) return false;
    }
    return true;
  };
  const extension = path.slice(path.lastIndexOf(".") + 1);
  return imageSignatures.get(extension)?.(matches, bytes) ?? false;
}

export async function readSlotImage(slot: EarlySlot, path: string, body: ReadableStream<Uint8Array> | null,
  size: number, signal: AbortSignal) {
  const bytes = new Uint8Array(size);
  if (body) {
    const reader = body.getReader();
    const cancel = () => { void reader.cancel().catch(() => {}); };
    signal.addEventListener("abort", cancel, { once: true });
    const timeout = `The ${slot} upload was interrupted or timed out. Sign a fresh request and resend the image.`;
    const length = `The body length does not match the signed size. Resend the ${size} bytes covered by the signature.`;
    let offset = 0;
    let done = false;
    try {
      while (!done) {
        if (signal.aborted) fail(408, "upload_interrupted", timeout);
        const part = await reader.read().catch(() => fail(408, "upload_interrupted", timeout));
        if (signal.aborted) fail(408, "upload_interrupted", timeout);
        if (part.done) {
          done = true;
        } else {
          if (part.value.length > size - offset) fail(411, "file_length", length);
          bytes.set(part.value, offset);
          offset += part.value.length;
        }
      }
      if (offset !== size) fail(411, "file_length", length);
    } finally {
      signal.removeEventListener("abort", cancel);
      if (!done) cancel();
      reader.releaseLock();
    }
  }
  if (!matchesImage(path, bytes))
    fail(422, `${slot}_not_image`, `Send a raster image whose format matches the ${slot} filename.`);
  return bytes;
}
