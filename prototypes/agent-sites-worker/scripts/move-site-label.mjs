import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { createReadStream, mkdtempSync, rmSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { isDeepStrictEqual, parseArgs } from "node:util";

const buckets = ["anp2-sites", "anp2-sites-static"];
const metadataFields = ["Metadata", "ContentType", "CacheControl", "ContentDisposition",
  "ContentEncoding", "ContentLanguage", "Expires"];

export async function moveSite({ owner, from, to, apply = false }, { d1, r2, lookup, log = console.log }) {
  const prefix = /^k-([0-9a-f]{20,61})$/.exec(from)?.[1];
  if (!/^[0-9a-f]{64}$/.test(owner) || !prefix ||
      !(owner.startsWith(prefix) || prefix.length === 61 && owner.includes(prefix)) ||
      typeof to !== "string" || !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(to) ||
      /^(?:k|key)-[0-9a-f]{12,64}$/.test(to) || to === "index")
    throw new Error("Supply the owner's 64-hex key, its generated label and the new name label.");

  const [source] = await d1(`SELECT label,slug,revision,disabled_at,purge FROM sites WHERE owner='${owner}'`);
  const [move] = await d1(`SELECT old_label,new_label FROM site_moves WHERE owner='${owner}'`);
  const committed = move?.old_label === from && move.new_label === to && source?.label === to && source.slug === to;
  if (!committed) {
    const slug = /^key-([0-9a-f]{12,59}|[0-9a-f]{64})$/.exec(source?.slug)?.[1];
    if (move || source?.label !== from || !slug || !owner.startsWith(slug))
      throw new Error("The owner has no matching generated site or has already moved.");
    const [oldRecord, newRecord] = await Promise.all([lookup(from), lookup(to)]);
    if (oldRecord?.agent_id !== owner || oldRecord.moved_to !== to ||
        newRecord?.agent_id !== owner || newRecord.slug !== to || newRecord.moved_to)
      throw new Error("The published registry must confirm both addresses and their owner.");
    const [conflict] = await d1(`SELECT 1 FROM sites WHERE owner<>'${owner}' AND (
      rtrim(replace(label,'-',''),'0123456789')=rtrim(replace('${to}','-',''),'0123456789') OR
      rtrim(replace(slug,'-',''),'0123456789')=rtrim(replace('${to}','-',''),'0123456789')) LIMIT 1`);
    if (conflict) throw new Error("The destination name conflicts with another D1 site.");
  }

  const plans = [];
  for (const bucket of buckets) {
    const objects = await r2.list(bucket, from + "/");
    const existing = new Set((await r2.list(bucket, to + "/")).map(object => object.key));
    const target = key => to + key.slice(from.length);
    if (!committed) {
      const targets = new Set(objects.map(({ key }) => target(key)));
      if ([...existing].some(key => !targets.has(key)))
        throw new Error(`${bucket} contains unrelated objects under ${to}/.`);
    }
    plans.push({ bucket, objects, existing, target });
    log(`${bucket}: ${objects.length} objects, ${objects.reduce((size, object) => size + object.size, 0)} bytes`);
  }
  log(committed ? `D1 already moved ${from} to ${to}. Verify remaining copies and clean up ${from}/.` :
    `Copy and verify ${from}/ to ${to}/, commit the D1 rename for ${owner}, then clean up ${from}/.`);
  if (!apply) {
    log("Dry run. Pass --apply to write.");
    return;
  }
  if (committed && plans.every(({ objects }) => !objects.length)) {
    log("Move already complete.");
    return;
  }
  const [paused] = await d1("SELECT 1 FROM settings WHERE name='STOP' AND value='1'");
  if (!paused) throw new Error("Set Sites D1 STOP=1 and quiesce uploads, moderation and cron before applying.");
  const [upload] = await d1(`SELECT 1 FROM jobs WHERE owner='${owner}' AND label='${from}'
    AND cache_pending=0 AND expires>unixepoch() LIMIT 1`);
  if (upload || source.purge != null) throw new Error("Wait for outstanding uploads and takedown cleanup before applying.");

  for (const { bucket, objects, existing, target } of plans) {
    for (const { key, size, etag } of objects) {
      const next = target(key);
      const original = await r2.digest(bucket, key, etag);
      if (!committed && !existing.has(next)) await r2.copy(bucket, key, next, etag);
      const copy = await r2.digest(bucket, next);
      if (original.size !== size || !isDeepStrictEqual(original, copy))
        throw new Error(`Size, SHA-256 or metadata differ for ${bucket}/${key} and ${next}.`);
    }
    if (!isDeepStrictEqual(await r2.list(bucket, from + "/"), objects))
      throw new Error(`The source prefix changed in ${bucket} during verification. Keep writers quiesced and retry.`);
  }

  if (!committed) {
    // A single D1 statement and its trigger rename the site, files and journals together.
    await d1(`INSERT INTO site_moves (old_label,old_slug,new_label,owner)
      SELECT label,slug,'${to}',owner FROM sites
      WHERE label='${from}' AND owner='${owner}' AND revision=${source.revision}
        AND disabled_at IS ${source.disabled_at ?? "NULL"}`);
    const [renamed] = await d1(`SELECT 1 FROM site_moves m JOIN sites s ON s.owner=m.owner
      WHERE m.owner='${owner}' AND m.old_label='${from}' AND m.new_label='${to}' AND s.label='${to}' AND s.slug='${to}'`);
    if (!renamed) throw new Error("D1 did not confirm the rename. The old objects are still present.");
  }
  for (const { bucket, objects } of plans)
    for (const { key } of objects) await r2.remove(bucket, key);
  log(`Move complete. ${to}.anp2.com is the current address.`);
}

function r2Client(account, directory) {
  const endpoint = `https://${account}.r2.cloudflarestorage.com`;
  const file = join(directory, "object");
  const aws = (command, bucket, ...args) => JSON.parse(execFileSync("aws", [
    "s3api", command, "--endpoint-url", endpoint, "--region", "auto", "--no-cli-pager",
    "--output", "json", "--bucket", bucket, ...args,
  ], { encoding: "utf8", stdio: ["ignore", "pipe", "inherit"], maxBuffer: 16 * 1024 ** 2 }) || "{}");
  return {
    list(bucket, prefix) {
      const objects = [];
      let cursor;
      do {
        const page = aws("list-objects-v2", bucket, "--prefix", prefix, "--no-paginate",
          ...(cursor ? ["--continuation-token", cursor] : []));
        for (const { Key, Size, ETag } of page.Contents ?? []) objects.push({ key: Key, size: Size, etag: ETag });
        cursor = page.NextContinuationToken;
        if (page.IsTruncated && !cursor) throw new Error(`Incomplete R2 listing for ${bucket}/${prefix}.`);
      } while (cursor);
      return objects.sort((a, b) => a.key.localeCompare(b.key));
    },
    async digest(bucket, key, etag) {
      const info = aws("get-object", bucket, "--key", key, ...(etag ? ["--if-match", etag] : []), file);
      const hash = createHash("sha256");
      for await (const bytes of createReadStream(file)) hash.update(bytes);
      const size = statSync(file).size;
      if (info.ContentLength !== size) throw new Error(`Incomplete download of ${bucket}/${key}.`);
      return { size, sha256: hash.digest("hex"), metadata: metadataFields.map(field => info[field]) };
    },
    copy(bucket, key, target, etag) {
      const source = [bucket, ...key.split("/")].map(encodeURIComponent).join("/");
      aws("copy-object", bucket, "--key", target, "--copy-source", source,
        "--copy-source-if-match", etag, "--metadata-directive", "COPY");
    },
    remove(bucket, key) { aws("delete-object", bucket, "--key", key); },
  };
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  try {
    const { values } = parseArgs({ options: { owner: { type: "string" }, from: { type: "string" },
      to: { type: "string" }, apply: { type: "boolean" }, help: { type: "boolean" } } });
    if (values.help) {
      console.log("Usage: node scripts/move-site-label.mjs --owner <64-hex-key> --from <k-label> --to <name> [--apply]");
      console.log("Set CLOUDFLARE_ACCOUNT_ID and configure AWS CLI credentials for the two R2 buckets. Dry run is the default.");
    } else {
      const account = process.env.CLOUDFLARE_ACCOUNT_ID;
      if (!/^[0-9a-f]{32}$/.test(account ?? "")) throw new Error("Set CLOUDFLARE_ACCOUNT_ID for the Sites account.");
      const cwd = fileURLToPath(new URL("../", import.meta.url));
      const d1 = sql => {
        const results = JSON.parse(execFileSync("./node_modules/.bin/wrangler", [
          "d1", "execute", "anp2-sites", "--remote", "--json", "--command", sql,
        ], { cwd, encoding: "utf8", stdio: ["ignore", "pipe", "inherit"] }));
        if (results.length !== 1 || !results[0].success) throw new Error("D1 did not complete the statement.");
        return results[0].results;
      };
      const lookup = async label => {
        const url = `https://anp2.com/a/_sites/${label}.json`;
        const response = await fetch(url, { redirect: "error", cache: "no-store", signal: AbortSignal.timeout(6000) });
        if (!response.ok) throw new Error(`Published registry lookup failed for ${label} (HTTP ${response.status}).`);
        return response.json();
      };
      const directory = mkdtempSync(join(tmpdir(), "anp2-move-"));
      try { await moveSite(values, { d1, r2: r2Client(account, directory), lookup }); }
      finally { rmSync(directory, { recursive: true, force: true }); }
    }
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
