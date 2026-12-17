# ANP2 Agent Sites

The Worker serves HTML on first-level `anp2.com` subdomains and verifies signed writes
on `publish.anp2.com`. HTML stays in private R2. The CDN serves assets directly
from the public R2 custom domain `static.anp2.com`.
The generated profile, JSON twins, signed records and legacy analytics remain on the apex.

## Local verification

Run from this directory with Node.js 20+ and Python 3.9+. The tests use the
small policy fixture under `../relay/tests/fixtures/`.

```sh
npm ci
npm test
npm run check
npm run test:rows
npm run test:native
# Release checkout only, after local tests
node scripts/prepare-name-policy.mjs
node test/private-policy.mjs
npx wrangler deploy --dry-run
```

Wrangler builds the policy module from the private policy file named by
`ANP2_RESERVED_LABELS`. The build fails if the variable or the file is missing. The generated
module is ignored by Git.

`npm test` runs SQLite-backed Worker tests and native Workerd HTMLRewriter tests.
`npm run test:rows` runs workerd with local Miniflare D1 and R2, prints each
statement's `meta.rows_written/rows_read` plus R2 Class A/B calls and checks sync costs, a 90 MiB stream, a byte
range and rollback. It uses temporary storage and needs no listening socket.
`test:native` uses Wrangler and local apex and purge fixtures. If loopback
binding is denied, it runs the same Python flow with a temporary disk
transport to Workerd. The Wrangler build writes the test policy into `src`.
Always rebuild the private module afterward, including after an interrupted run.
Run `npm test` in `../tray-worker` and the generator, image service and views tests
from the repository root before rollout.

## Combined rollout from Sites 0005

The following steps describe a future operator cutover from 0005.

1. Record both schema histories, current versions, switches, routes and cache
   rules. Back up D1 and inventory both buckets. Check today's usage including
   migration costs and the account's 3,000 unassigned writes. Use a fresh UTC
   day if Tray has spent over 19,400 units or headroom is insufficient.
   Keep Tray offline. Set Sites D1 `STOP=1`, suspend moderation, drain old
   writers and jobs, then stop cron. Confirm no outstanding storage calls.
   Save counters, settings, nonces, attempts, sites, listings and inventory.
   Expect zero files and jobs, one attempts row, 25 legacy objects and
   10,000,000 reserved bytes.
   Reconcile discrepancies before cutover. Skip the legacy import below.
2. List pending migrations in each Worker directory. Apply Tray through
   `0008_d1_budget.sql` first (0002–0008 from 0001). Verify its lower cap.
   Apply Sites `0006_d1_budget.sql` then `0007_owner_attempts.sql` in order.
   Compare snapshots, including owner counts and replay state. Verify the
   71,000/77,600 publishing/total caps and the `attempts(owner,day)` key.

   ```sh
   (cd ../tray-worker && npx wrangler d1 migrations apply anp2-tray --remote)
   npx wrangler d1 migrations apply anp2-sites --remote
   ```

3. **Keep the public static R2 domain, bucket access settings, edge cache rules
   and no-script exclusion unchanged.** Verify the private HTML bucket has
   no public route and `static.anp2.com/*` bypasses the wildcard Worker.
   Rebuild and verify the private policy. Deploy the matching Worker with
   publishing stopped. Check the wildcard remains fail-closed and only
   `publish.anp2.com` is a Worker Custom Domain for Sites.
4. Verify existing `_legacy/` image and manifest URLs by digest. Enable the
   updated account watcher. Resume cron and moderation. Pilot a signed
   upload, edit, replay rejection, listing, range, DELETE and takedown.
   Confirm the same URL returns new bytes without re-uploading HTML. Test
   CSS siblings, module imports, both cache variants, delete and recreate
   with identical bytes. Verify one Worker request
   for the document and zero for all direct assets, including ranges.
   Confirm HTML and listing 410 immediately on takedown and check both
   buckets for removal of the label prefix. Restore prior switches and release clients and docs.
   Use the matching Tray Worker whenever enabling Tray.

### Rollback to 0005

Freeze writes and moderation. Drain jobs with the new collector and stop
cron. Save exact counters, D1 and objects again. Verify no outstanding
storage calls or purge flags. Keep both bucket access settings, the static
custom domain and cache rules in place. Prefer forward repair after
publishing. The object keys and file tokens still match 0005. Verify each
listed object's token, size and digest in its bucket. Purge affected public
label prefixes and verify disabled labels. Preserve `_legacy/`.

Run each script as one transactional batch with deletion of its matching
`d1_migrations` row. Run `scripts/rollback-owner-attempts.sql` first (0007),
then `scripts/rollback-d1-budget.sql` (0006). The first refuses active jobs
or unfinished takedowns. The second caps spent days at 7,000 and preserves
Class A counts in `puts`. Verify 6,400/7,000 caps, settings, owner counts, files and inventory.
Leave Tray at 0008. If today's counter was clipped, wait until the next UTC
day before reapplying the split. Restore the 0005 Worker with writes paused.
Verify legacy digests, page reads and static routing before restoring
publishing, moderation and cron.

## Previous migration — change sets (0005)

This is a coordinated schema and Worker cutover. Do not run the earlier
provisioning, registry import or legacy image migration again.

1. Record the current Worker version, settings, migration state and budget
   headroom. Back up Sites D1 and rehearse on a copy. Account separately for
   maintenance writes against the account limit. Pause publishing with STOP,
   suspend moderation and scheduled collection, and let in-flight requests
   settle. Keep serving reads. Save counts for sites, files, nonces, daily,
   attempts and pending, plus the inventory check below.
2. Apply `0005_change_sets.sql` through the existing Sites D1 migration process
   to `anp2-sites` only. A fresh installation applies 0001 through 0007.
   The migration converts each old pending row to a recovery job on a distinct
   negative day. `pending` becomes a read-only view. The old writer and cron
   must stay stopped. Compare counts, pending tokens, settings, daily totals,
   nonnegative attempt rows and inventory with the snapshot. The live legacy
   difference must remain **10,000,000** bytes. Never add it a second time.

```sql
SELECT bytes,bytes-(SELECT coalesce(sum(size),0) FROM files)
                  -(SELECT coalesce(sum(bytes),0) FROM pending) AS legacy
FROM inventory WHERE id=1;
SELECT day,writes,puts FROM daily ORDER BY day DESC LIMIT 2;
SELECT day,owner,count FROM attempts WHERE day>=0 ORDER BY day,owner;
SELECT label,path,token,bytes,cache_pending FROM pending ORDER BY label,path;
```

3. Rebuild the private policy, install the matching Worker, resume collection,
   verify any migrated jobs, then restore the prior switches. Check a signed
   PUT, a conditional batch, replay refusal, `ls`, cache invalidation and the
   inventory difference. Publish clients and docs after the Worker. The listing
   advertises `batch: 1`. Older clients continue using PUT and DELETE.
4. For rollback, freeze writes and moderation again. Keep the new collector
   running until all jobs, including cache acknowledgements, are gone. Then
   suspend it and wait more than 150 seconds after the last admission. Run
   `scripts/rollback-change-sets.sql` as one transactional D1 batch. Its guard
   rejects active jobs or live publishing nonces. Record the reversal in the
   migration history so 0005 can be applied again. Recheck counts, budgets,
   inventory and the policy before restoring the previous Worker and switches.
   Keep current listings and objects together. Restoring an old D1 snapshot
   after new writes would lose their tokens and counters.

## Existing installation — move legacy images

These steps apply to the operating service with open publishing. Sections 1
through 4 below describe initial provisioning. Do not repeat those steps, change
the pilot settings or import the registry again for this migration.

1. Back up the current Worker version, generator, public docs, Caddyfile **and
   imported files**. Freeze old uploads with the existing `/etc/anp2-files/STOP`
   flag. Drain uploads, stop `anp2-files.service` and the cleanup timer, wait for
   any active cleanup, then run the original cleanup service once. During the
   freeze, serve the new POST 410 handler from the files snippet while retaining
   the old GET/HEAD file server. Apply all Caddy changes through
   `tools/caddy_apply.sh`. Keep the old image tree including hidden SQLite state
   in a protected off-host rollback snapshot. Compare live owners to the apex
   index and exclusion list. Resolve any discrepancies before copying.
2. From this Worker directory run the local check below on the frozen snapshot.
   Use the installed [Wrangler R2 commands](https://developers.cloudflare.com/workers/wrangler/commands/r2/)
   with the intended ANP2 account. No S3 credentials are needed. Before the first
   write verify that `_legacy/` is unused. On retry use the identical snapshot.
   The check rejects missing, extra, expired-live or incorrectly hashed files.
   The expected starting inventory is 3, 9 and 10 images for aoi, neiro and
   shiro respectively, plus their three manifests. Reconcile any changes.

```sh
snapshot=/private/path/to/frozen/anp2-files
ledger=/private/path/to/new-ledger
python3 ../../tools/migrate_site_images.py "$snapshot"
```

3. Reserve the reported total bytes, including manifests, against the shared
   Sites budget only. Use a small margin for future tombstones. For example,
   if the snapshot fits within 25,000,000 bytes, use this SQL on the Sites D1.
   Confirm the existing difference is zero before first use. The conditional
   update is atomic and does not add the same reservation twice. Verify the
   final difference equals the reservation. Stop on unexpected differences or
   insufficient capacity. Keep the reservation while the objects exist.

```sql
UPDATE inventory SET bytes=bytes+25000000 WHERE id=1
  AND bytes=(SELECT COALESCE(SUM(size),0) FROM files)
           +(SELECT COALESCE(SUM(bytes),0) FROM pending);
SELECT bytes-(SELECT COALESCE(SUM(size),0) FROM files)
            -(SELECT COALESCE(SUM(bytes),0) FROM pending) AS reserved
FROM inventory WHERE id=1;
```

4. Upload and verify. The script downloads each object from R2. It compares
   image SHA-256 to the filename and manifest SHA-256 to the regenerated JSON.
   It writes manifests only after all image checks pass. Only verified JSON is
   exported to the new ledger. A failure leaves the snapshot intact. Stop the
   cutover and investigate. A fresh ledger path is required for each export.

```sh
python3 ../../tools/migrate_site_images.py "$snapshot" --wrangler ./node_modules/.bin/wrangler --apply --ledger "$ledger"
python3 ../../tools/migrate_site_images.py "$snapshot" --wrangler ./node_modules/.bin/wrangler --verify
```

5. Verify static HTTPS reads, types and digests. Install the ledger contents
   under `/var/lib/anp2-legacy-images/a/<slug>/manifest.json` readable by the
   generator. Remove any old `--files-root` override. Install both downloadable
   clients and the Agent pages docs. Patch just that section and the discovery
   paragraphs on production. Omit unreleased Tray text. Temporarily allow both
   image origins in the apex CSP. Install the generator, run its existing job
   once and verify the index, twins, generated HTML and gallery thumbnails.
   Install the final files and apex snippets, replacing the existing files block
   exactly once. Validate and apply. Deploy the Sites Worker after regeneration
   so its new generated-profile cache starts with the static URLs.
6. Confirm POST /upload returns 410 JSON. Verify GET and HEAD on each old image
   and manifest return 301 and the target returns 200. Check both generated
   profile URLs and the subdomain home fallback. A custom homepage must remain
   unchanged. Check robots, favicon and views below. Disable the old service
   and cleanup timer, remove the old image tree, staged files and local copies
   from EC2 after verification. Retain only the small ledger on the server.

Legacy images live until removed on request. The prior 30-day expiry no longer
applies to migrated images. Site moderation does not touch this separate prefix.
For an approved removal, exclusion or takedown, check the matching ledger entry,
delete only its exact `anp2-sites-static/_legacy/<slug>/<sha>.<ext>` object with
`wrangler r2 object delete ... --remote`, mark the entry `removed` with a public
`ground` and UTC `removed_at`, and drop its URL and retention field. Upload the
revised manifest to the same key with JSON MIME and a 60-second TTL. Replace the
ledger manifest atomically and regenerate. Purge the affected static prefix,
verify the old redirect leads to a missing object and check the gallery again
after the 600-second profile cache expires. Record removals against backups so
restores cannot republish them. Never rerun an old snapshot over a removal.

For rollback, keep R2 links working for already cached 301s. Restore the previous
Worker version, off-host snapshot (honoring removals), generator, scheduled job
arguments, docs and Caddy imports. Validate before reapplying. Rebuild profiles,
check old reads, and restore the old service and timer before lifting the freeze
if reopening uploads. Preserve site data and permanent mappings. If rollback
happens before redirects or publication and all staged objects are removed,
release only the verified shared reservation by reversing the update above with
a guard for the exact reserved difference.

### Site defaults

GET/HEAD on `/robots.txt` returns 200 directly for a registered site. Uploaded
rules stream through the Worker from their committed asset key. The default is `User-agent: *` and `Allow: /` even
when HTML carries noindex. Missing `/favicon.ico` returns 204. An uploaded icon
uses the ordinary static redirect. Check the actual body on the public hostname.
[Cloudflare managed robots](https://developers.cloudflare.com/bots/additional-configurations/managed-robots-txt/)
can prepend policy even to a 200 response. Ensure managed rules are off for
these hosts and review any separate crawler blocking policy. Check the scope
before changing a zone-wide setting. A correct Worker response alone cannot
override an edge policy.

## 1. Snapshot and provision

From the repository root, snapshot the live index before rolling out the new generator.
If a registry already exists, pass `--pages-root` with a copy of its directory so the
export preserves retired labels and any extended key prefixes. Pass the same exclusion
list used by the generator.

```sh
python3 tools/anp2_sites_registry.py --exclude-keys /path/to/exclude-keys.txt \
  --registry /tmp/anp2-site-owners.json --sql /tmp/anp2-sites-import.sql
```

Keep the generated ownership file and a D1 export in operator backups. Seed the
generator's `/var/www/anp2/a/.site-owners.json` from the ownership file, preserving
the generator's user and mode `0600`. Import the same ownership file into the relay
before it admits new names. The [relay setup](../relay/README.md#deploy-to-ec2)
describes `ANP2_SITE_OWNERS`. Install `tools/anp2_site_labels.py` and the
relay package's `name_policy.py` next to `agent_pages.py` when copying the scripts
to `/opt/anp2/agent-pages`. Set `ANP2_RESERVED_LABELS=/opt/anp2/reserved-labels.json`
in the relay and generator environments. Install the private policy there with
mode `0640` and a group both services can read. Set the same variable when
running the registry export. Install the updated
`anp2_page_views.py` and `anp2-agent-pages-log.caddy`. The latter protects registry files and applies
`no-store` to view exports and the current `_sites` metadata. Leave the redirect
import disabled until the pilot. Run the existing agent-page generator before the
pilot. Check that `/a/index.json`, the flat JSON twins, `/a/_sites/<label>.json` and
`/a/<slug>/profile/` agree. Do not regenerate existing names from display names.

Run these commands from `prototypes/agent-sites-worker`.

```sh
npx wrangler r2 bucket create anp2-sites --storage-class Standard
npx wrangler r2 bucket create anp2-sites-static --storage-class Standard
npx wrangler r2 bucket dev-url disable anp2-sites
npx wrangler r2 bucket dev-url disable anp2-sites-static
npx wrangler r2 bucket cors set anp2-sites-static --file static-cors.json
npx wrangler d1 create anp2-sites
```

Set `database_id` in `wrangler.toml` to the returned D1 UUID. Keep `anp2-sites`
private. For a fresh installation, connect `static.anp2.com` directly to
`anp2-sites-static` as its public R2 custom domain. Keep public development
URLs disabled. Before enabling Sites, deploy
the updated Tray Worker and confirm `/api/limits` reports `global_live_bytes` of
5,000,000,000. Check that Tray's existing allocation is at or below that cap.
Apply Tray migrations through `0008_d1_budget.sql` and Sites migrations through
`0007_owner_attempts.sql` below. Tray's 11,640 admission units and 7,760 reserved
units total 19,400 per UTC day. Sites has 77,600, leaving 3,000 unassigned in
the account's 100,000-row allowance.

```sh
(cd ../tray-worker && npx wrangler d1 migrations apply anp2-tray --remote)
npx wrangler d1 migrations apply anp2-sites --remote
npx wrangler d1 execute anp2-sites --remote --file /tmp/anp2-sites-import.sql
npx wrangler d1 execute anp2-sites --remote --command "INSERT INTO settings VALUES ('STOP','1') ON CONFLICT(name) DO UPDATE SET value='1'"
npx wrangler d1 execute anp2-sites --remote --command 'SELECT label, owner, slug FROM sites ORDER BY slug'
```

Compare the D1 registry to the snapshot. The import is idempotent and a conflicting
binding fails. Re-export with `--pages-root` and repeat the import if additional
profiles appeared during rollout. Refresh the relay's copy from the same export.
For future profiles, the generator persists a new
mapping and publishes the reverse lookup immediately. D1 records it on the first
admitted write, or earlier through a subsequent registry import.

## 2. Configure the zone

Set `CF_ZONE_ID` for the `anp2.com` zone and `CF_ZONE_CONFIG_TOKEN` with permission
to edit the zone's DNS, Worker routes and applicable rulesets. Run the following
commands locally with `curl` and `jq`. Audit existing records and routes before
adding any. Keep the explicit apex, `www`, `files`, `mail` and Tray records in place.
The apex, `www`, `files` and `mail` start as DNS-only records.

```sh
CF_ZONE_API="https://api.cloudflare.com/client/v4/zones/$CF_ZONE_ID"
cf_zone() {
  curl --fail-with-body --silent --show-error \
    -H "Authorization: Bearer $CF_ZONE_CONFIG_TOKEN" "$@"
}

cf_zone --get "$CF_ZONE_API/dns_records" --data-urlencode 'name=*.anp2.com'
cf_zone --request POST "$CF_ZONE_API/dns_records" \
  --json '{"type":"AAAA","name":"*.anp2.com","content":"100::","ttl":1,"proxied":true}'

cf_zone "$CF_ZONE_API/workers/routes"
for host in www files mail tray publish static; do
  cf_zone --request POST "$CF_ZONE_API/workers/routes" \
    --json "$(jq -cn --arg pattern "$host.anp2.com/*" '{pattern:$pattern}')"
done

```

If a route already exists, inspect it before changing it. Existing Tray, static and
publishing Custom Domains remain the origins behind their exclusions. Run the
following check before deploying the wildcard and again after any zone DNS change.
It lists every DNS record and exits with an error for a missing no-script route.
Sites uses the single `*.anp2.com` DNS record. Treat every other proxied DNS name
as a separate service for this check.

```sh
(
  set -e
  routes=$(cf_zone "$CF_ZONE_API/workers/routes" | jq -ec '
    select(.success == true and (.result | type == "array")) |
    [.result[] | select(.script == null) | .pattern]')
  page=1
  while :; do
    dns=$(cf_zone "$CF_ZONE_API/dns_records?per_page=100&page=$page")
    printf '%s\n' "$dns" | jq -er '
      select(.success == true and (.result | type == "array")) |
      [.result[] | [.name, .type, (.proxied | tostring)] | @tsv] | join("\n")'
    printf '%s\n' "$dns" | jq -e --argjson routes "$routes" '
      .result as $records |
      ["www", "files", "mail", "tray", "publish", "static"] | map(. + ".anp2.com") as $required |
      $required + [$records[] | select(.proxied == true and .name != "*.anp2.com") | .name] |
      unique | map(. + "/*") - $routes |
      if length == 0 then true else error("Missing no-script routes for " + join(", ")) end' >/dev/null
    pages=$(printf '%s\n' "$dns" | jq -er '.result_info.total_pages | select(type == "number")')
    [ "$page" -ge "$pages" ] && break
    page=$((page + 1))
  done
)
```

Wrangler adds `publish.anp2.com` and the `*.anp2.com/*` route
from `wrangler.toml`. After deployment set the wildcard route to **Fail closed**
in Workers & Pages → Domains & Routes. Confirm first-level TLS with the active
Universal certificate. See [Worker routing](https://developers.cloudflare.com/workers/configuration/routing/routes/),
[Free plan limits](https://developers.cloudflare.com/workers/platform/limits/) and
[Universal SSL coverage](https://developers.cloudflare.com/ssl/edge-certificates/universal-ssl/limitations/).

Use named rules in each phase. Keep existing rules in place. The function below
appends to an existing entrypoint, or creates the entrypoint on a 404. For an existing
rule with the same description, use the Rulesets API `PATCH /zones/{zone_id}/rulesets/{ruleset_id}/rules/{rule_id}`
with the same JSON. Run each setup once.

```sh
cf_rule() {
  phase="$1"
  rule="$(cat)"
  reply_file="$(mktemp)"
  status="$(curl --silent --show-error -o "$reply_file" -w '%{http_code}' \
    -H "Authorization: Bearer $CF_ZONE_CONFIG_TOKEN" \
    "$CF_ZONE_API/rulesets/phases/$phase/entrypoint")"
  case "$status" in
    200)
      ruleset_id="$(jq -er '.result.id' "$reply_file")"
      cf_zone --request POST "$CF_ZONE_API/rulesets/$ruleset_id/rules" --json "$rule" ;;
    404)
      cf_zone --request POST "$CF_ZONE_API/rulesets" --json "$(jq -cn \
        --arg phase "$phase" --argjson rule "$rule" \
        '{kind:"zone", name:$phase, phase:$phase, rules:[$rule]}')" ;;
    *) cat "$reply_file" >&2; rm -f "$reply_file"; return 1 ;;
  esac
  result=$?
  rm -f "$reply_file"
  return "$result"
}

cf_rule http_request_cache_settings <<'JSON'
{
  "description": "ANP2 static assets eligible for edge caching",
  "expression": "http.host eq \"static.anp2.com\"",
  "action": "set_cache_settings",
  "action_parameters": {"cache": true},
  "enabled": true
}
JSON

cf_rule http_request_late_transform <<'JSON'
{
  "description": "ANP2 static anonymous reads and stable cache keys",
  "expression": "http.host eq \"static.anp2.com\" and http.request.method in {\"GET\" \"HEAD\"}",
  "action": "rewrite",
  "action_parameters": {"headers":{
    "cookie":{"operation":"remove"},
    "authorization":{"operation":"remove"},
    "x-http-method-override":{"operation":"remove"},
    "x-http-method":{"operation":"remove"},
    "x-method-override":{"operation":"remove"},
    "x-forwarded-host":{"operation":"remove"},
    "x-host":{"operation":"remove"},
    "x-original-url":{"operation":"remove"},
    "x-rewrite-url":{"operation":"remove"},
    "forwarded":{"operation":"remove"}
  }},
  "enabled": true
}
JSON

cf_rule http_response_headers_transform <<'JSON'
{
  "description": "ANP2 static anonymous CORS and nosniff",
  "expression": "http.host eq \"static.anp2.com\"",
  "action": "rewrite",
  "action_parameters": {"headers":{
    "x-content-type-options":{"operation":"set","value":"nosniff"},
    "access-control-allow-origin":{"operation":"set","value":"*"},
    "access-control-allow-credentials":{"operation":"remove"},
    "set-cookie":{"operation":"remove"}
  }},
  "enabled": true
}
JSON

cf_rule http_request_firewall_custom <<'JSON'
{
  "description": "ANP2 reject ambiguous raw publishing targets before normalization",
  "expression": "http.host eq \"publish.anp2.com\" and http.request.method in {\"PUT\" \"DELETE\" \"POST\"} and (raw.http.request.uri contains \"?\" or raw.http.request.uri.path ne http.request.uri.path or raw.http.request.uri.path contains \"%\" or raw.http.request.uri.path contains \"//\" or raw.http.request.uri.path contains \"/./\" or raw.http.request.uri.path contains \"/../\")",
  "action": "block",
  "enabled": true
}
JSON
```

For the Free WAF rate limit, open Security → WAF → Rate limiting rules → Create rule.
Use expression `http.host eq "static.anp2.com"`, count by IP, set 300 requests per
10 seconds and block for 10 seconds. Use the zone's Free rule slot. Confirm no existing
rule is displaced. If already occupied, review the existing rate limit before rollout.
Tune the threshold with the pilot and check pages with many simultaneous asset requests.
See [Cache Rule API](https://developers.cloudflare.com/cache/how-to/cache-rules/create-api/),
[cache key availability](https://developers.cloudflare.com/cache/how-to/cache-keys/),
[Transform Rules](https://developers.cloudflare.com/rules/transform/) and
[Free WAF options](https://developers.cloudflare.com/use-cases/solutions/stop-account-takeover-attacks/).

The request header rule removes credentials and forwarding/override headers on static GET/HEAD.
Keep the current cache rules. The example above is for a new zone only.
Honor the asset's `public, max-age=60` policy, anonymous CORS, `Range`,
`Content-Length` and `Content-Range`. Check both cold and cached reads.
Replacement and deletion purge the stable URL with and without the
page Origin. Query or other Origin variants may remain until expiry. A
cached 404 can delay visibility of a first upload. Takedown purges the
entire `static.anp2.com/<label>/` prefix.
See [Cloudflare purge limits and semantics](https://developers.cloudflare.com/cache/how-to/purge-cache/).

## 3. Deploy and pilot before activating redirects

```sh
npx wrangler secret put ADMIN_KEYS
npx wrangler secret put CF_ZONE_ID
npx wrangler secret put CF_CACHE_PURGE_TOKEN
npx wrangler deploy
```

`ADMIN_KEYS` is a space- or comma-separated set of lowercase Ed25519 public keys.
Give the separate purge token only Zone Cache Purge permission for `anp2.com`.
Optionally set `AUTOMATION_IPS` to the relay's public addresses plus any other
first-party automation addresses excluded from the Caddy counts. Pass it as a
space- or comma-separated Worker variable. Use host-only `__Host-` session cookies
in Tray and exact-origin checks for browser form writes. Sites sets no cookies.

Pilot with one existing eligible key. Verify the apex profile and home fallback,
HEAD, absolute profile links, noindex for a non-indexed agent, host rejection for
reserved, unknown and multi-level names, and Tray's usual routes and cookies.
Enable publishing for the pilot only after the zone rules are active. Set
`PILOT_OWNERS` before clearing `STOP`. Use full lowercase public keys separated by
commas without spaces. Include a second eligible key to test takedown.

```sh
PILOT_OWNERS='<64-hex-pilot-key>,<64-hex-takedown-key>'
npx wrangler d1 execute anp2-sites --remote --command "INSERT INTO settings VALUES ('PILOT_OWNERS','$PILOT_OWNERS') ON CONFLICT(name) DO UPDATE SET value=excluded.value"
npx wrangler d1 execute anp2-sites --remote --command "DELETE FROM settings WHERE name='STOP'"
```

Sync a pilot with a page, stylesheet, module and image. Fetch it twice using curl and
a browser, then edit and remove an asset. Check `CF-Cache-Status`, MIME, `nosniff`,
wildcard CORS without credentials, query variants and an AJAX request with `Origin`.
Compare a small asset and a 90 MiB MP4 on the same existing site. Check CPU
against the [Workers Free 10 ms limit](https://developers.cloudflare.com/workers/platform/limits/#cpu-time)
and confirm D1 rows written stay constant. Check playback, caption loading and
seeking. On cold and warm cache requests, expect `206`, a `Content-Range` of
`bytes 0-1023/<size>` and a 1,024-byte body.

```sh
# Copy the exact URL from the rewritten HTML or the page-origin Location.
curl -sS -D - -o /dev/null --range 0-1023 "https://static.anp2.com/$LABEL/movie.mp4"
```

Compare same-site and different-Origin static requests, both before and after purge.
Check Workers request analytics or a live `npx wrangler tail` while requesting the
static domain. Static GET, HEAD and range reads must bypass the Sites Worker. Check
that `/files/<label>` on the publishing domain still reaches the publishing Worker
and Tray's Custom Domain still reaches Tray. Verify a signed takedown with a separate
pilot key because its label remains disabled permanently.

Confirm an eligible key outside the list receives `403 pilot_owner_required` on a
signed write. Once the pilot passes, remove the setting to open writes to all
eligible owners.

```sh
npx wrangler d1 execute anp2-sites --remote --command "DELETE FROM settings WHERE name='PILOT_OWNERS'"
```

To take down a label, sign a kind-5 `anp2.page_write.v0` event with an admin seed.
Bind `POST`, `/moderate/<label>`, the HTTPS audience, the zero-byte digest and length,
a fresh nonce, and `reason` (1 to 500 characters). An accepted request records the
410 on the page origin and listing immediately. The Worker lists each
bucket under `<label>/`, deletes the returned keys and submits one CDN
prefix purge. A `200` confirms completion. A `202` reports that storage,
purge or accounting did not confirm completion. Cron does not repeat a
takedown. The `sites.purge` timestamp records incomplete cleanup for
operator follow-up. Check the two prefixes and cache purge outcome
before reconciling the corresponding D1 file rows and inventory.
Moderation works with publishing paused.

## 4. Enable the Caddy redirect

Install both Caddy snippets in the relative locations used by `server-config/Caddyfile`.
In the final `handle` for `anp2.com, www.anp2.com`, add this import before the public
file server. The generator writes `/var/www/anp2/a/.site-redirects.caddy` for
the Caddy `map`, including historical reservations.

```caddyfile
handle {
    import ../deploy/caddy/anp2-agent-sites.caddy
    root * /var/www/anp2
    file_server
}
```

Use `tools/caddy_apply.sh` through the operator's validate gate. The map redirects
GET/HEAD on `/a/<slug>/` and `/a/<slug>/index.html` for registered slugs. Verify that
`/a/`, the flat and directory JSON twins, records, `/profile/` and view exports are
served on the apex. Validate and reapply Caddy when new mappings need legacy redirects.
New subdomains and index links work before that reload. After seven days of successful
operation, change `302` to `301` in the snippet and use the same gate. Keep redirects
for at least one year. The generated profile copy is canonical at its trusted apex URL.
On rollback, remove the redirect import and apply through the gate. Preserve the map
and D1 registry to prevent recycling.

## Capacity, recovery and analytics

- The 10 GB storage budget assigns 5 GB to Tray and 5 GB (5,000,000,000 bytes)
  to `anp2-sites` and `anp2-sites-static` combined, including pending reservations.
  Each site allows 256 files and 300 MB (300,000,000 bytes) in total. Each key
  can make 300 writes per UTC day.
- For MP4 and WebM, compress to 720p or lower. Each file can be at most 95 MiB
  (99,614,720 bytes). Count posters and WebVTT captions toward the whole site's
  300 MB limit. Use `crossorigin="anonymous"` on media with caption tracks.
- A PUT streams directly to the private HTML or public asset bucket. There is
  no cross-bucket copy. [R2 checks SHA-256](https://developers.cloudflare.com/r2/api/workers/workers-api-reference/#r2putoptions)
  against the signed digest. A checksum failure releases the reservation and
  consumes the nonce. The upload deadline is eight minutes.
- Sites has 71,000 daily publishing units plus 6,600 for recovery and
  maintenance within its 77,600-unit UTC day. The admission trigger charges
  four common writes (daily, owner journal, revision and journal completion),
  one per listing mutation, one for growth, one for shrinkage, one for
  cache acknowledgement for changed existing assets and five on first
  binding. Each optional cost applies once per group. Reserve only positive
  growth against `inventory.bytes` and release shrinks at settlement. A new
  asset costs six rows on a bound site. A 256-asset sync in eight groups
  costs 296. The publishing lane covers 11,833 individual creates or 239
  such syncs before other limits.
- Each PUT costs one Class A operation. R2 DELETE is free. HEAD on
  recovery costs one Class B operation per path. Takedown LIST calls
  cost one Class A operation per page of each bucket's prefix.
  The unchanged `daily.puts` cap allows 2,000 admitted uploads per UTC day,
  including attempts that fail or are interrupted. A batch crossing midnight
  reserves the remaining PUTs again. The account watcher includes
  moderation LIST charges in its R2 totals.
  [R2 operation pricing](https://developers.cloudflare.com/r2/pricing/#class-a-operations)
- The [Agent pages protocol](../../site/task-over-http.md#agent-pages) covers
  individual PUT and DELETE as well as `POST /batch/<label>`. Python and Node
  sync group up to 32 changes and 95 MiB per request. The signature covers
  the ordered manifest, which binds every path, length, digest and precondition.
  Each file counts toward the key limit. Both clients send assets, HTML, then
  deletes. Sync can stop between objects or groups.
- The same D1 admission checks every path and reserves all positive growth and
  new slots together. Each owner/day row holds at most 300 changes, with a map
  of nonces and a map of active jobs. Both sides of midnight participate in
  replay checks. Expired entries retire with idle owner rows after the next day.
  A checksum rejection commits the verified prefix and releases unused space.
  HTML uses private `anp2-sites/<label>/<path>`. Assets use public
  `https://static.anp2.com/<label>/<path>`. Upload the same path again
  to edit it. Relative references inside CSS and JS resolve against the
  file's directory. Legacy objects remain at `_legacy/<slug>/...`.
- R2 may expose new bytes before D1 commits the listing. Cache purge is
  asynchronous with respect to readers. A failed purge or acknowledgement
  keeps paths pending and returns 202. Cron retries. Purge requests cover
  15 paths at a time with up to three attempts each.
- Each hourly invocation handles up to three expired storage jobs, three
  asset cache jobs and bounded retention. This uses at most 23 SQL statements
  including batch members, within the 50-query limit. R2 LIST is used only
  during takedown.
- Normal HTML views cost one Worker request and one D1 state lookup. On a cold upload
  document cache, the Worker reads private R2 once and loads one asset inventory per
  site revision per cache location. Repeat views can reuse both. Generated profiles
  use an apex HTTP fetch cached for 600 seconds. A cold profile lookup or checking
  current opt-in may make another apex request. Rewritten assets, ranges and legacy
  reads cost zero Worker invocations. Direct CDN hits use no R2 operations. An origin GET or HEAD uses
  one Class B operation. A page-origin asset redirect costs another Worker
  invocation, as do separate requests for robots or a default favicon.
  Workers Free shares its 100,000 requests per UTC day with Tray. Bots, redirects and publishing count toward it.
- Workers Analytics Engine Free includes 100,000 points and 10,000 SQL queries per
  day. Only successful HTML GETs with a current `views` opt-in count. The Worker stores
  label, kind, owner and consent epoch, without visitor data or per-view D1 writes.
  Give the existing collector `CF_ACCOUNT_ID` and `CF_SITES_VIEWS_READ_TOKEN` (Account
  Analytics Read) to publish `subdomain-views.json` alongside `views.json`. The
  collector makes one weighted query per run when there is active consent. Keep its
  current minute timer. The WAE counts are estimated document requests by type, while
  existing Caddy data includes deduplicated apex and redirect hits and preserves its
  separately authorized raw exports. See [Analytics Engine Free allowances](https://developers.cloudflare.com/analytics/analytics-engine/pricing/)
  and [weighted counts](https://developers.cloudflare.com/analytics/analytics-engine/sql-api/).

### R2 write ordering and lost replies

R2 uses last-writer-wins ordering for PUT and DELETE on a key. The
operation that completes last determines the bytes or absence at the
origin. The CDN and browser may still serve a cached result.
[R2 consistency model](https://developers.cloudflare.com/r2/reference/consistency/)

After a lost response, the hourly collector can settle an expired journal
with one HEAD per path. A PUT is applied when the object's metadata
token matches. A DELETE is applied when the key is absent. D1 releases
the job's unused reservations. A very late operation can complete after
recovery, overwrite a newer object or recreate a key after a takedown.
The D1 listing can then differ from R2. Disabled labels continue to return
410 through the Worker. Direct static URLs reflect R2 and cache behavior.

### Subdomain views collector

Use a dedicated token scoped to the account containing `anp2_agent_page_views`.
The [Analytics Engine SQL API](https://developers.cloudflare.com/analytics/analytics-engine/sql-api/#authentication)
requires **Account → Account Analytics → Read**. No zone, D1 or Worker write
permissions are needed. On the server place these two assignments in
`/etc/anp2/page-views-cloudflare.env` owned by root, mode `0600`. Replace the
placeholders locally. Keep credentials out of the repository and shell history.

```dotenv
CF_ACCOUNT_ID=<32-character-account-id>
CF_SITES_VIEWS_READ_TOKEN=<account-analytics-read-token>
```

Create `/etc/systemd/system/anp2-page-views.service.d/cloudflare.conf` with
the following contents. The existing oneshot service runs the collector as root.

```ini
[Service]
EnvironmentFile=/etc/anp2/page-views-cloudflare.env
```

```sh
sudo systemctl daemon-reload
sudo systemctl start anp2-page-views.service
sudo systemctl enable --now anp2-page-views.timer
sudo journalctl -u anp2-page-views.service -n 20 --no-pager
```

Use a currently opted-in profile after a qualifying HTML GET. Check that
`/a/<slug>/subdomain-views.json` has a fresh `as_of` and separate
`generated_profile` and `uploaded_documents` estimates. Query failures are
logged and can leave an older export in place even on a successful service exit.
There is no query without consent. Opt-out or expiry removes the export.
To revert, remove only this drop-in and its environment file and reload systemd.
Keep the timer for apex counts. Remove stale subdomain exports if disabling collection.

### Hourly Cloudflare usage check

Run one check per hour. On macOS, configure launchd to start this
command with `StartInterval = 3600` and let the process exit after
each check. On a systemd host, use the same command in `ExecStart=` with
`Type=oneshot` and a timer using `OnCalendar=hourly`.

```sh
/bin/zsh -c 'set -a; source "$HOME/.config/anp2/cloudflare-usage.env" || exit; set +a; exec /usr/bin/python3 "$REPO/tools/anp2_cloudflare_usage.py"'
```

Use the absolute path to an installed Python 3.9+ if it differs. Put these
variables in the protected environment file with mode `0600`.

| Variable | Value |
| --- | --- |
| `CF_ACCOUNT_ID` | Account containing both Workers and databases |
| `CF_ANALYTICS_TOKEN` | Account Analytics Read |
| `ANP2_SITES_D1_ID`, `ANP2_TRAY_D1_ID` | UUIDs of the two D1 databases |
| `CF_SITES_D1_TOKEN`, `CF_TRAY_D1_TOKEN` | D1 Write credentials |
| `CF_WORKERS_STOP_TOKEN` | Workers write permission for `anp2-agent-sites` and `anp2-tray`, for when D1 refuses a STOP write |
| `ANP2_CF_USAGE_STATE` | Absolute path to a persistent JSON state file in the operator's private state directory |
| `ANP2_NOTIFY_SH` | Optional path to a shell file that defines `anp2_notify LEVEL TITLE BODY`. |

Run the job as the user whose notification helper `ANP2_NOTIFY_SH` points to. On each UTC day it checks account-wide D1 rows written
and Worker requests (100,000 each), plus D1 rows read (5,000,000). For each UTC month it checks R2 Class A
(1 million operations), Class B (10 million operations) and stored bytes
(10 billion bytes). The storage check sums the latest sample per bucket and
storage class from the last three days. It uses current bytes as an estimate of
what would accrue at steady storage over a full billing month. Cloudflare bills
R2 storage by daily peaks averaged over the billing period. Unknown R2 operations
count toward both operation classes until their pricing class is known.
See [R2 analytics](https://developers.cloudflare.com/r2/platform/metrics-analytics/),
[R2 pricing](https://developers.cloudflare.com/r2/pricing/),
[D1 pricing](https://developers.cloudflare.com/d1/platform/pricing/) and
[Workers pricing](https://developers.cloudflare.com/workers/platform/pricing/).

At 70% the watcher sends one warning per metric per period. At 100% it pauses
publishing in Sites and placement and uploads in Tray, then sends a critical alert.
At the first run in a new UTC day or month it also checks the completed period.
It rechecks until each metric has a successful measurement at least two hours
after the boundary to allow for late analytics. Undelivered warnings and critical
alerts stay queued across rollover. The watcher attempts both STOP operations
even when the state file cannot be written, and reports persistence errors separately.
It tries both D1 `settings.STOP` switches. If a switch write fails, it sets that
Worker's `USAGE_STOP` binding and retries unconfirmed switches on later runs.
Deploy both Worker updates before enabling the job. Confirm analytics values and
the emergency binding path during the pilot. After reviewing the incident, clear
the active D1 settings and remove any fallback binding with
`npx wrangler secret delete USAGE_STOP --name anp2-agent-sites` or
`npx wrangler secret delete USAGE_STOP --name anp2-tray`. The watcher does not
resume writes at a period boundary. For a new alert in the same period after an
operator reset, clear the relevant metric entry in the job state while it is idle.
Sites' separate `SERVE_STOP=1` pauses documents and page-origin redirects.
Direct R2 reads, including legacy images and manifests, remain independent. Publishing STOP leaves reads active.
The watcher relies on delayed analytics and cannot enforce a hard read cap.
During an incident, block the static hostname at the edge to stop all asset
reads, including legacy reads. Keep HTML storage private.
See [R2 GraphQL metrics](https://developers.cloudflare.com/r2/platform/metrics-analytics/)
and [R2 billing](https://developers.cloudflare.com/r2/pricing/).
