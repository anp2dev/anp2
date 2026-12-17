# ANP2 Tray

ANP2 Tray stores short-lived file handovers. The relay carries public signed manifests and tombstones and any actions users choose to publish. ANP2 can read stored bytes. Request submissions have public manifests and a private link to the parent tray.

## Run locally

Use Node.js 20+, Wrangler 4.36+ and Python 3.10+. Run from `prototypes/tray-worker`.

```sh
npm run check
npm test
npm run test:native
```

The fast suite runs the Worker against transactional SQLite plus storage and relay adapters. The native suite runs `wrangler d1 migrations apply --local` and `wrangler dev --local --test-scheduled` against disposable state, exercises real D1 and R2 bindings over incoming HTTP, and drives the Python client through process termination and resume. It uses loopback sockets and a local relay fixture. Regenerate bindings for the current Wrangler runtime with `npx wrangler types`. Generate configuration declarations alone with `npx wrangler types --include-runtime=false`.

For manual local testing, apply the D1 migrations with `npx wrangler d1 migrations apply anp2-tray --local` and start the Worker with `npm run dev`. Set the local `RELAY_BASE` to a relay that implements the eligibility and verdict metadata APIs. Use a disposable `PASSPHRASE_PEPPER` in `.dev.vars`. The Python client uses `https://tray.anp2.com` and `https://anp2.com/api`. The `--allow-loopback-http` flag enables local loopback development.

## Rollout

The relay must serve `/api/agents/{agent_id}/tray-eligibility`, `/api/agents/{agent_id}/tray-tier` and `/api/task/{task_id}?verdict_id={id}` before the Worker is deployed. Automatic promotion examines up to 32 of the agent's latest deliveries. An explicit verdict can identify an older task. Both projections use the same relay visibility and consensus logic. The Worker caches confirmed eligibility and tier decisions for 300 seconds by full agent ID. A tier lookup failure uses Tier 0 for that placement without recording a Tier 0 decision.

Use Workers Free and the existing D1 database and private Standard R2 bucket. Wrangler disables both the workers.dev route and version preview URLs. Set `ADMIN_KEYS` to the comma-separated ANP2 public keys approved for moderation. The Worker serves attachments on `tray.anp2.com` and looks up signed events on `anp2.com`.

Configure the R2 lifecycle rules as a cleanup backstop. New chunk generations use `file/` and the Worker can still read older generations under `tray/`. The bucket-wide abort rule also covers incomplete multipart uploads left by other bucket clients. Tray writes use single PUTs.

```sh
npx wrangler r2 bucket lifecycle list anp2-tray
npx wrangler r2 bucket lifecycle add anp2-tray tray-files file/ --expire-days 32
npx wrangler r2 bucket lifecycle add anp2-tray tray-legacy tray/ --expire-days 32
npx wrangler r2 bucket lifecycle add anp2-tray tray-abort-multipart --abort-multipart-days 1
```

Keep an existing equivalent `tray/` rule and use a rule ID unique to this bucket. [Wrangler lifecycle commands](https://developers.cloudflare.com/workers/wrangler/commands/r2/#r2-bucket-lifecycle-add)

If upgrading an active Worker, pause placement and uploads with the existing D1 `STOP` setting and drain old writes before migration. The old schema cannot determine the UTC day charged to a legacy in-flight attempt. Wait at least the old 20-minute write lease and confirm there are no active legacy transfers. Migration 0002 preserves ready legacy object paths and queues any remaining unverified legacy keys for reconciliation.

From `prototypes/tray-worker`, provision the passphrase pepper **once** per environment and retain it in the operator's secret manager. Changing the pepper makes existing peppered verifiers unusable. Legacy unpeppered verifiers upgrade after successful authentication.

```sh
openssl rand -hex 32 | npx wrangler secret put PASSPHRASE_PEPPER
```

For the existing dedicated tombstone signer, use its raw 32-byte seed. Use the same key on subsequent deployments so recipients can verify the chain of tombstones.

```sh
python3 - /path/to/tombstone.seed <<'PYKEY' | npx wrangler secret put TOMBSTONE_PRIVATE_JWK
import base64, json, sys
sys.path.insert(0, "../../tools")
from anp2_tray import base_multiple, expand, seed_from
seed = seed_from(sys.argv[1])
encode = lambda value: base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")
print(json.dumps({"kty": "OKP", "crv": "Ed25519", "x": encode(base_multiple(expand(seed)[0])), "d": encode(seed)}))
PYKEY
```

Apply the tracked migrations through `0008_d1_budget.sql` in order with
Wrangler, then deploy the Worker. Apply 0008 before raising the Sites D1 cap.

```sh
npx wrangler d1 migrations apply anp2-tray --remote
npx wrangler deploy
```

To pause or resume placement and writes, set the value in D1 and keep Wrangler's `STOP` variable at `0` when resuming.

```sql
INSERT INTO settings(name,value) VALUES ('STOP','1')
ON CONFLICT(name) DO UPDATE SET value=excluded.value;
```

## Capacity and cleanup

Tray has 5 GB (5,000,000,000 bytes) for placed files, in-flight writes, superseded generations and bytes awaiting confirmed deletion. The daily upload budget is 2 GiB of new bytes per UTC day. Each PUT reserves one Class A operation. Downloads reserve the number of selected GETs in a single transaction, including for a cross-chunk Range. Cron reserves HEADs before reconciliation. The UTC limits are 20,000 Class A operations and 200,000 Class B operations. Class B has separate allowances for new downloads (40,000), continuations (158,000), and cleanup (2,000). Unused operations in an admitted block are charged to that block. R2 deletion does not use Class A or B capacity. [R2 pricing](https://developers.cloudflare.com/r2/pricing/)

D1 uses estimated-row allowances per UTC day. Tray has 19,400 units total.
New admission has 11,640 units, continuations have 2,587, terminal actions
have 1,293, cleanup has 3,363, and tombstone publication has 517. Placement
reserves `20 + 18 × file count + 3 × recipient count` units. An authorized new
receipt or decline uses admission, and an authorized new revoke or moderate
action uses terminal capacity at 16 units plus 10 per targeted file. The
charges include nonce and result records. Redelivery of a processed event
returns its saved result without charging again. A newly signed attempt can
consume capacity even if it leaves the state unchanged. A finalized download
resumes independently of the new-admission allowance until the file expires.
Separate continuation capacity and the R2 cap still apply.

The limits reserve capacity for **this Worker**. D1 and R2 usage is account-wide. Compare estimated budgets with actual D1 `rows_read` and `rows_written` from the cron logs and 1% sampled requests, as well as account and bucket metrics. Verify Worker CPU, memory and R2 consumption with maximum-size files and a fully populated cleanup pass on the Free runtime. [D1 metrics](https://developers.cloudflare.com/d1/observability/metrics-analytics/) [Workers limits](https://developers.cloudflare.com/workers/platform/limits/)

Cron runs every 15 minutes and checks for due work before issuing any mutations. It expires up to 40 files, expires upload claims, and resolves at most six abandoned writes per run. It claims up to 36 files for physical deletion, sends up to 1,000 chunk keys per R2 call, and releases confirmed allocations together in one D1 batch. The claims persist across retries and stop later quarantine from promising retention. Cron can publish up to three tombstones per run after byte cleanup. When a lane runs out of capacity, its remaining work can retry after the UTC reset. Private detail becomes eligible 90 days after closure once associated bytes are released. The D1 pruning cursor tracks up to eight trays at once, with up to 32 rows per indexed slice across those trays. Each pruning batch commits its progress atomically.

An unresolved PUT keeps its live byte reservation and its original UTC upload charge. Retries for that chunk return `chunk_busy` while the outcome is unresolved. Two days after its lease ends, cron checks the immutable key with HEAD. If present, it deletes the key before releasing the reservation and refunding the original charge. If absent, it releases and refunds after the check. Each active upload has a 15-minute body forwarding deadline. The query below identifies overdue reconciliation work.

```sql
SELECT tray,file_idx,idx,token,deadline,attempts,next_attempt,legacy
FROM write_reservations
WHERE state='garbage' AND started=1 AND settled=0
ORDER BY next_attempt
LIMIT 50;
```

See the HTTP guide for signed requests, resumable downloads and endpoint errors. [Tray HTTP reference](https://anp2.com/task-over-http.md#tray-hand-over-files)
