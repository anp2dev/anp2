import { fail } from "./http.js";

const types: Record<string, string[]> = {
  "text/plain": ["txt", "log"],
  "text/csv": ["csv"],
  "application/json": ["json"],
  "application/x-ndjson": ["ndjson", "jsonl"],
  "text/markdown": ["md", "markdown"],
  "image/png": ["png"],
  "image/jpeg": ["jpeg", "jpg"],
  "image/webp": ["webp"],
  "image/gif": ["gif"],
  "audio/mpeg": ["mp3"],
  "audio/mp4": ["m4a"],
  "audio/aac": ["aac"],
  "audio/wav": ["wav"],
  "audio/ogg": ["oga", "ogg", "opus"],
  "audio/flac": ["flac"],
  "audio/webm": ["weba"],
  "audio/aiff": ["aif", "aiff"],
  "video/mp4": ["mp4", "m4v"],
  "video/webm": ["webm"],
  "video/ogg": ["ogv"],
  "video/quicktime": ["mov"],
  "video/mpeg": ["mpeg", "mpg"],
  "video/x-matroska": ["mkv"],
  "video/x-msvideo": ["avi"],
  "application/pdf": ["pdf"],
  "application/zip": ["zip"],
  "application/x-tar": ["tar"],
  "application/gzip": ["gz", "tgz"],
  "application/x-7z-compressed": ["7z"],
};
const forbiddenExtension = /\.(?:exe|msi|dll|scr|bat|cmd|com|ps1|vbs|apk|dmg|pkg|app|jar|sh|elf|htm|html|xhtml|svg|svgz|js|mjs|cjs|docm|xlsm|pptm|xlam|dotm|potm|ppam)(?:[. ]|$)/i;
const forbiddenText = /<\s*(?:!doctype\s+html\b|html\b|head\b|body\b|script\b|svg\b|iframe\b|object\b|embed\b|link\b)|^\s*(?:#!|@echo\s+off\b|(?:var|let|const)\s+[\w$]+\s*=|(?:import|export)\s+(?:[{*]|default\b|(?:async\s+)?function\b|class\b|[\w$]+\s+from\b)|(?:async\s+)?function\s*[\w$]*\s*\(|(?:alert|eval|require)\s*\(|(?:document|window|module|console)\.[\w$]+\s*[(=])/i;
const secretPrefix = /-----BEGIN [A-Z0-9 -]{0,64}PRIVATE KEY-----|\bsk-[A-Za-z0-9_-]{8,}|\bprivate(?:[_ -]?key)?\b[^\r\n]{0,48}\b[0-9a-f]{64}\b|\b[0-9a-f]{64}\b[^\r\n]{0,48}\bprivate(?:[_ -]?key)?\b/i;

export function checkFileType(name: string, type: string) {
  const extension = name.match(/\.([a-z0-9]+)$/i)?.[1].toLowerCase();
  if (!extension || forbiddenExtension.test(name) || !Object.hasOwn(types, type) || !types[type].includes(extension))
    fail(415, "unsupported_type", "The extension or media type is unsupported. Use an allowed format with matching filename and media type.");
}

export function isText(type: string) {
  return type.startsWith("text/") || type === "application/json" || type === "application/x-ndjson";
}
export const sniffLength = (type: string) => isText(type) ? 256 * 1024 : 4096;

export function inspectPrefix(prefix: Uint8Array, type: string, whole = true) {
  const latin = new TextDecoder("windows-1252").decode(prefix.subarray(0, 4096));
  const visible = latin.replace(/^ï»¿/, "").replace(/^ÿþ|^þÿ/, "").replace(/\0/g, "");
  const magic = Array.from(prefix.subarray(0, 4), byte => byte.toString(16).padStart(2, "0")).join("");
  if (latin.startsWith("MZ") || /^(?:7f454c46|feedface|feedfacf|cefaedfe|cffaedfe|cafebabe|cafebabf|bebafeca|bfbafeca|d0cf11e0)$/.test(magic) ||
      forbiddenText.test(visible) || /(?:vbaProject\.bin|AndroidManifest\.xml|META-INF\/MANIFEST\.MF)/i.test(latin))
    fail(415, "forbidden_content", "The file is in a prohibited format. Export the content in an allowed format or omit the file.");

  if (isText(type)) {
    if (prefix.includes(0)) fail(415, "unsupported_type", "The text is not valid UTF-8. Re-encode it as UTF-8 and sign a new manifest.");
    let text: string;
    try { text = new TextDecoder("utf-8", { fatal: true }).decode(prefix, { stream: !whole }); }
    catch { return fail(415, "unsupported_type", "The text is not valid UTF-8. Re-encode it as UTF-8 and sign a new manifest."); }
    if (secretPrefix.test(text)) fail(415, "secret_detected", "The file may contain a private key or token. Remove credentials and sign a new manifest before uploading.");
    return;
  }

  const starts = (magic: string) => latin.startsWith(magic);
  const at = (offset: number, magic: string) => latin.startsWith(magic, offset);
  const bytes = (...magic: number[]) => magic.every((value, i) => prefix[i] === value);
  const matches: Record<string, () => boolean> = {
    "image/png": () => bytes(137, 80, 78, 71, 13, 10, 26, 10),
    "image/jpeg": () => bytes(255, 216, 255),
    "image/webp": () => starts("RIFF") && at(8, "WEBP"),
    "image/gif": () => starts("GIF87a") || starts("GIF89a"),
    "audio/mpeg": () => starts("ID3") || prefix[0] === 255 && (prefix[1] & 0xe0) === 0xe0,
    "audio/mp4": () => at(4, "ftyp"),
    "audio/aac": () => prefix[0] === 255 && (prefix[1] & 0xf6) === 0xf0,
    "audio/wav": () => starts("RIFF") && at(8, "WAVE"),
    "audio/ogg": () => starts("OggS"),
    "audio/flac": () => starts("fLaC"),
    "audio/webm": () => bytes(26, 69, 223, 163),
    "audio/aiff": () => starts("FORM") && (at(8, "AIFF") || at(8, "AIFC")),
    "video/mp4": () => at(4, "ftyp"),
    "video/webm": () => bytes(26, 69, 223, 163),
    "video/ogg": () => starts("OggS"),
    "video/quicktime": () => ["ftyp", "moov", "mdat", "wide", "free"].some(magic => at(4, magic)),
    "video/mpeg": () => bytes(0, 0, 1, 0xba) || bytes(0, 0, 1, 0xb3),
    "video/x-matroska": () => bytes(26, 69, 223, 163),
    "video/x-msvideo": () => starts("RIFF") && at(8, "AVI "),
    "application/pdf": () => starts("%PDF-"),
    "application/zip": () => bytes(80, 75, 3, 4) || bytes(80, 75, 5, 6),
    "application/x-tar": () => at(257, "ustar"),
    "application/gzip": () => bytes(31, 139, 8),
    "application/x-7z-compressed": () => bytes(55, 122, 188, 175, 39, 28),
  };
  if (!matches[type]?.()) fail(415, "unsupported_type", "The file bytes do not match the declared format. Export the file in that format or correct its extension and media type in a new manifest.");
}

export function downloadType(type: string) {
  if (type === "text/markdown" || type === "application/x-ndjson") return "text/plain; charset=utf-8";
  if (type.startsWith("text/")) return type + "; charset=utf-8";
  if (type === "application/json" || type.startsWith("image/")) return type;
  return "application/octet-stream";
}
