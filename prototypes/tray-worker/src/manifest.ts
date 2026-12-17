import { limits } from "./config.js";
import { chunkRoot, cleanUnicode, isId, sha256, utf8 } from "./crypto.js";
import { checkFileType } from "./file-types.js";
import { fail, object } from "./http.js";

export type Tier = 0 | 1;
export type Mode = "public" | "keys" | "passphrase" | "request";
export type Senders = "open" | "keys" | "passphrase";
export interface FileSpec {
  name: string;
  type: string;
  size: number;
  chunk_size: number;
  chunks: string[];
  root: string;
  expires_at: number;
  alt: string;
  licence: string;
  sha256: string | null;
}
interface RequestSpec {
  expires_at: number;
  max_files: number;
  max_bytes_per_file: number;
  max_total_bytes: number;
  senders: Senders;
}
export interface Manifest {
  title: string;
  description: string;
  mode: Mode;
  recipients_commit: string | null;
  supersedes: string | null;
  max_pickups: number | null;
  files: FileSpec[];
  request: RequestSpec | null;
}

export function boundedString(value: unknown, max: number, field: string, empty = false): string {
  if (typeof value !== "string" || !cleanUnicode(value) || value.includes("\0") ||
      value.length > max || (!empty && !value.trim()))
    fail(422, "invalid_field", `Invalid ${field}. Use ${empty ? "" : "non-empty "}text of at most ${max} characters without invalid Unicode or NUL characters.`);
  return value;
}

function intRange(value: unknown, min: number, max: number, field: string, unit: string) {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < min || value > max)
    fail(422, "invalid_limit", `${field} is outside the allowed range or is not an integer. Set it to ${min} through ${max} ${unit} and sign a new manifest.`);
  return value;
}

function nullableId(value: unknown, field: string) {
  if (value === undefined || value === null) return null;
  if (!isId(value)) fail(422, "invalid_field", `Invalid ${field}. Use a 64-character lowercase hex value or omit the field.`);
  return value;
}

function expiry(value: unknown, now: number, ceiling: number) {
  const earliest = now + limits.min_expiry_seconds;
  if (earliest > ceiling)
    fail(422, "invalid_limit",
      `The request closes too soon. Files need at least ${limits.min_expiry_seconds} seconds before expiry. Ask the opener for a new request.`);
  return intRange(value, earliest, ceiling, "expires_at", "Unix seconds");
}

async function fileSpec(value: unknown, tier: Tier, now: number, ceiling: number): Promise<FileSpec> {
  const record = object(value);
  const fields = new Set(["name", "type", "size", "chunk_size", "chunks", "root", "expires_at", "alt", "licence", "sha256"]);
  if (Object.keys(record).some(key => !fields.has(key))) fail(422, "invalid_field", "The file has an unsupported field. Remove it and sign a new manifest using the documented file fields.");
  const name = boundedString(record.name, 200, "filename");
  if (/[/\\\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]/.test(name))
    fail(422, "invalid_field", "The filename contains a path separator or control character. Use a plain filename and sign the corrected manifest.");
  const type = boundedString(record.type, 80, "media type");
  checkFileType(name, type);
  const size = intRange(record.size, 0, limits.tiers[tier].file_bytes, "size", "bytes");
  const chunk_size = intRange(record.chunk_size, 1, limits.max_chunk_bytes, "chunk_size", "bytes");
  const count = Math.max(1, Math.ceil(size / chunk_size));
  const chunks = record.chunks;
  if (count > limits.max_chunks_per_file || (count > 1 && chunk_size < limits.min_multichunk_bytes))
    fail(422, "invalid_chunks",
      `The chunk layout is invalid. Use at most ${limits.max_chunks_per_file} chunks per file. When splitting a file, set chunk_size to at least ${limits.min_multichunk_bytes} bytes and rebuild the manifest.`);
  if (!Array.isArray(chunks) || chunks.length !== count || !chunks.every(isId))
    fail(422, "invalid_chunks",
      `The chunk hashes are invalid for this file size and chunk size. Add exactly ${count} ordered SHA-256 hashes and sign the corrected manifest.`);
  if (!isId(record.root) || await chunkRoot(chunks) !== record.root)
    fail(422, "invalid_root", "The file root does not match its chunk hashes. Hash the concatenated raw chunk digests in order and sign the corrected manifest.");
  const expires_at = expiry(record.expires_at, now, ceiling);
  return {
    name, type, size, chunk_size, chunks, root: record.root, expires_at,
    alt: boundedString(record.alt ?? "", 300, "alt text", true),
    licence: boundedString(record.licence ?? "", 120, "licence", true),
    sha256: nullableId(record.sha256, "whole-file sha256"),
  };
}

export async function manifest(record: Record<string, unknown>, tier: Tier, now: number, requestExpiry?: number): Promise<Manifest> {
  const { mode } = record;
  const permitted = new Set(["mode", "title", "description", "recipients_commit", "supersedes",
    ...(mode === "request" ? ["senders", "expires_at", "max_files", "max_bytes_per_file", "max_total_bytes"]
      : ["files", "max_pickups"])]);
  if (Object.keys(record).some(key => !permitted.has(key)))
    fail(422, "invalid_field", "The manifest contains an unsupported field. Keep private placement fields in the placement request and sign a corrected manifest.");
  if (mode !== "public" && mode !== "keys" && mode !== "passphrase" && mode !== "request")
    fail(422, "invalid_mode", "The tray mode is invalid. Choose public, keys, passphrase or request and sign the corrected manifest.");
  if (requestExpiry !== undefined && mode !== "public")
    fail(422, "invalid_mode", "The submission manifest has the wrong mode. Sign a public-mode manifest to inherit the request tray's access.");
  const title = boundedString(record.title, 120, "title");
  const description = boundedString(record.description ?? "", 1500, "description", true);
  const recipients_commit = nullableId(record.recipients_commit, "recipients_commit");
  const supersedes = nullableId(record.supersedes, "supersedes");
  const common = { title, description, mode: mode as Mode, recipients_commit, supersedes };
  const policy = limits.tiers[tier];
  const ceiling = Math.min(now + policy.max_expiry_seconds, requestExpiry ?? Infinity);
  if (mode === "request") {
    const { senders } = record;
    if (senders !== "open" && senders !== "keys" && senders !== "passphrase")
      fail(422, "invalid_mode", "The request sender mode is invalid. Choose open, keys or passphrase and sign the corrected manifest.");
    if ((senders === "keys") !== Boolean(recipients_commit))
      fail(422, "invalid_recipients", "The sender commitment does not match the request mode. Include recipients_commit for keys senders only and sign the corrected manifest.");
    const request: RequestSpec = {
      senders,
      expires_at: expiry(record.expires_at, now, ceiling),
      max_files: intRange(record.max_files, 1, policy.max_files, "max_files", "files"),
      max_bytes_per_file: intRange(record.max_bytes_per_file, 1, policy.file_bytes, "max_bytes_per_file", "bytes"),
      max_total_bytes: intRange(record.max_total_bytes, 1, policy.tray_bytes, "max_total_bytes", "bytes"),
    };
    if (record.files !== undefined || record.max_pickups !== undefined)
      fail(422, "invalid_field", "Request manifests cannot include files or a pickup cap. Remove both and sign the corrected request manifest.");
    return { ...common, max_pickups: null, request, files: [] };
  }
  if ((mode === "keys") !== Boolean(recipients_commit))
    fail(422, "invalid_recipients", "The recipient commitment does not match the tray mode. Include recipients_commit for keys mode only and sign the corrected manifest.");
  const values = record.files;
  if (!Array.isArray(values) || values.length < 1 || values.length > policy.max_files)
    fail(422, "invalid_files", `The manifest has an invalid file list. Include between 1 and ${policy.max_files} files and sign it again.`);
  const files = await Promise.all(values.map(value => fileSpec(value, tier, now, ceiling)));
  if (files.reduce((total, file) => total + file.size, 0) > policy.tray_bytes)
    fail(413, "tray_limit", `The files exceed ${policy.tray_bytes.toLocaleString("en-US")} bytes per tray. Use fewer or smaller files and sign a new manifest.`);
  if (requestExpiry === undefined && mode === "public" && tier < limits.public_media_min_tier &&
      files.some(file => file.type.startsWith("image/") || file.type.startsWith("video/") || file.type.startsWith("audio/")))
    fail(403, "tier_required", `Public image, video and audio trays require Tier ${limits.public_media_min_tier}. Supply a qualifying passed delivery verdict or use keys or passphrase mode.`);
  const max_pickups = record.max_pickups === undefined ? null :
    intRange(record.max_pickups, 1, limits.max_pickups_per_file, "max_pickups", "pickups per file");
  if (requestExpiry !== undefined && max_pickups !== null)
    fail(422, "invalid_field", "Request submissions cannot set a pickup cap. Omit max_pickups and sign the corrected manifest.");
  return { ...common, max_pickups, request: null, files };
}

export async function committedKeys(commit: string | null, recipients: unknown, nonce: unknown) {
  if (commit === null) {
    if (recipients !== undefined || nonce !== undefined)
      fail(422, "invalid_recipients", "A recipient list is unexpected for this tray. Omit recipients and nonce from the placement body.");
    return [];
  }
  if (!Array.isArray(recipients) || recipients.length === 0 || recipients.length > limits.max_recipients ||
      !recipients.every(isId) || new Set(recipients).size !== recipients.length ||
      typeof nonce !== "string" || !isId(nonce))
    fail(422, "invalid_recipients", `The recipient list or nonce is invalid. Send 1 to ${limits.max_recipients} unique keys and a random 32-byte lowercase hex nonce.`);
  const sorted = [...recipients].sort() as string[];
  if (await sha256(utf8(sorted.join("\n") + "\n" + nonce)) !== commit)
    fail(422, "invalid_recipients", "The recipients and nonce do not match the signed commitment. Send the original values or sign a new manifest with a matching commitment.");
  return sorted;
}
