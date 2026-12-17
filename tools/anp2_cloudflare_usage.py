#!/usr/bin/env python3
"""Run one account-wide Cloudflare usage check for ANP2 Sites and Tray."""

from datetime import date, datetime, timedelta, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import NamedTemporaryFile
from urllib.request import Request, urlopen

API = "https://api.cloudflare.com/client/v4"
METRICS = {
    "r2_a": ("R2 Class A operations", 1_000_000, "%Y-%m"),
    "r2_b": ("R2 Class B operations", 10_000_000, "%Y-%m"),
    "r2_bytes": ("R2 stored bytes", 10_000_000_000, "%Y-%m"),
    "d1_reads": ("D1 rows read", 5_000_000, "%Y-%m-%d"),
    "d1_rows": ("D1 rows written", 100_000, "%Y-%m-%d"),
    "workers": ("Worker requests", 100_000, "%Y-%m-%d"),
}
SWITCHES = {
    "Sites": ("ANP2_SITES_D1_ID", "CF_SITES_D1_TOKEN", "anp2-agent-sites"),
    "Tray": ("ANP2_TRAY_D1_ID", "CF_TRAY_D1_TOKEN", "anp2-tray"),
}
CLASS_A = frozenset("""
ListBuckets PutBucket ListObjects ListObjectsV2 PutObject CopyObject CompleteMultipartUpload
CreateMultipartUpload LifecycleStorageTierTransition ListMultipartUploads UploadPart UploadPartCopy
ListParts PutBucketEncryption PutBucketCors PutBucketLifecycleConfiguration
""".lower().split())
CLASS_B = frozenset("""
HeadBucket HeadObject GetObject UsageSummary GetBucketEncryption GetBucketLocation
GetBucketCors GetBucketLifecycleConfiguration
""".lower().split())
FREE_OPERATIONS = frozenset("DeleteObject DeleteObjects DeleteBucket AbortMultipartUpload".lower().split())
GRAPHQL = """query Usage($account: string!, $start: Time!, $end: Time!) {
  viewer { accounts(filter: {accountTag: $account}) { %s } }
}"""
DATASETS = {
    "r2OperationsAdaptiveGroups": "dimensions { actionType } sum { requests }",
    "r2StorageAdaptiveGroups": "dimensions { bucketName storageClass datetime } max { payloadSize metadataSize }",
    "d1AnalyticsAdaptiveGroups": "sum { rowsWritten rowsRead }",
    "workersInvocationsAdaptive": "sum { requests }",
}
ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)
ANALYTICS_DELAY = timedelta(hours=2)


def request_json(url, payload, token, method="POST"):
    request = Request(url, data=json.dumps(payload).encode(), method=method, headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
        "User-Agent": "anp2-cloudflare-usage",
    })
    with urlopen(request, timeout=30) as result:
        return json.loads(result.read(8 * 1024 * 1024))


def analytics(account, token, dataset, start, end):
    def timestamp(value):
        return value.isoformat(timespec="seconds").replace("+00:00", "Z")

    limit = 10000 if dataset == "r2StorageAdaptiveGroups" else 1000
    filters = "datetime_geq: $start, datetime_lt: $end"
    if dataset == "workersInvocationsAdaptive":
        filters += ", isPreview: 0"
    query = GRAPHQL % f"{dataset}(limit: {limit}, filter: {{{filters}}}) {{ {DATASETS[dataset]} }}"
    response = request_json(API + "/graphql", {"query": query, "variables": {
        "account": account, "start": timestamp(start), "end": timestamp(end),
    }}, token)
    if response.get("errors"):
        raise ValueError("Cloudflare returned GraphQL errors")
    accounts = response["data"]["viewer"]["accounts"]
    if len(accounts) != 1:
        raise ValueError("Expected exactly one Cloudflare account")
    groups = accounts[0][dataset]
    if not isinstance(groups, list) or len(groups) >= limit:
        raise ValueError("Cloudflare returned invalid or truncated analytics")
    return groups


def quantity(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("Invalid Cloudflare usage value")
    return value


def r2_operations(groups):
    totals = {"r2_a": 0, "r2_b": 0}
    unknown = set()
    for group in groups:
        name = group["dimensions"]["actionType"].lower().replace("_", "").replace("-", "")
        requests = quantity(group["sum"]["requests"])
        if name in CLASS_A:
            totals["r2_a"] += requests
        elif name in CLASS_B:
            totals["r2_b"] += requests
        elif name not in FREE_OPERATIONS and requests:
            unknown.add(name)
            for metric in totals:
                totals[metric] += requests
    return totals, sorted(unknown)


def stored_bytes(groups):
    latest = {}
    for group in groups:
        bucket, tier, when = (group["dimensions"][field] for field in ("bucketName", "storageClass", "datetime"))
        size = sum(quantity(group["max"][field]) for field in ("payloadSize", "metadataSize"))
        key = (bucket, tier)
        latest[key] = max(latest.get(key, (when, 0)), (when, size))
    return sum(size for _, size in latest.values())


def measure(account, token, now, *, window=None, include=METRICS):
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = window[1] if window else now
    queries = (
        ("r2OperationsAdaptiveGroups", day.replace(day=1), ("r2_a", "r2_b")),
        ("r2StorageAdaptiveGroups", end - timedelta(days=3), ("r2_bytes",)),
        ("d1AnalyticsAdaptiveGroups", day, ("d1_rows", "d1_reads")),
        ("workersInvocationsAdaptive", day, ("workers",)),
    )
    totals, errors = {}, []
    for dataset, start, metrics in queries:
        if not any(metric in include for metric in metrics):
            continue
        if window and dataset != "r2StorageAdaptiveGroups":
            start = window[0]
        try:
            groups = analytics(account, token, dataset, start, end) if start < end else []
            if metrics[0] == "r2_a":
                counts, unknown = r2_operations(groups)
                totals.update(counts)
                if unknown:
                    print("Unclassified R2 operations counted in both classes: " + ", ".join(unknown))
            elif metrics[0] == "r2_bytes":
                totals["r2_bytes"] = stored_bytes(groups)
            else:
                fields = {"d1_rows": "rowsWritten", "d1_reads": "rowsRead", "workers": "requests"}
                for metric in metrics:
                    if metric in include:
                        totals[metric] = sum(quantity(group["sum"][fields[metric]]) for group in groups)
        except ERRORS as error:
            errors.append(f"{dataset} ({type(error).__name__})")
    return totals, errors


def pause(account, system):
    database, d1_token, worker = SWITCHES[system]
    try:
        url = f"{API}/accounts/{account}/d1/database/{os.environ[database]}/query"
        sql = """INSERT INTO settings(name,value) VALUES ('STOP','1')
                 ON CONFLICT(name) DO UPDATE SET value='1' WHERE value<>'1'"""
        response = request_json(url, {"sql": sql}, os.environ[d1_token])
        results = response.get("result")
        if response.get("success") and results and all(row.get("success") for row in results):
            return "D1 STOP"
    except ERRORS:
        pass
    # Workers Free can deny the SQL write once the account's D1 allowance is
    # exhausted. Use the independent Worker binding in that case.
    url = f"{API}/accounts/{account}/workers/scripts/{worker}/secrets"
    payload = {"name": "USAGE_STOP", "text": "1", "type": "secret_text"}
    response = request_json(url, payload, os.environ["CF_WORKERS_STOP_TOKEN"], method="PUT")
    if not response.get("success") or response.get("result", {}).get("name") != payload["name"]:
        raise ValueError("Cloudflare did not confirm the Worker STOP binding")
    return "Worker USAGE_STOP"


def notify(level, title, message):
    default = Path(__file__).resolve().parents[2] / "ops/tools/anp2_notify.sh"
    helper = os.environ.get("ANP2_NOTIFY_SH", str(default))
    subprocess.run(["/bin/bash", "-c", 'source "$1" && anp2_notify "$2" "$3" "$4"',
                    "anp2-cloudflare-usage", helper, level, title, message], check=True, timeout=60)


def save_state(path, state):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(state, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def measure_completed(state, now, measure_closed):
    """Revisit completed UTC periods until delayed analytics have had time to arrive."""
    periods = state.setdefault("periods", {})
    closing = state.setdefault("closing", {})
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for metric, (_, _, fmt) in METRICS.items():
        entry = periods.get(metric, {})
        if entry.get("period") != now.strftime(fmt):
            boundary = midnight if fmt == "%Y-%m-%d" else midnight.replace(day=1)
            previous = (boundary - timedelta(days=1)).strftime(fmt)
            closing.setdefault(previous, {})[metric] = entry.copy() if entry.get("period") == previous else {}

    for period, entries in sorted(closing.items()):
        month = len(period) == 7
        start_date = date.fromisoformat(period + "-01" if month else period)
        start = midnight.replace(year=start_date.year, month=start_date.month, day=start_date.day)
        end = (start + timedelta(days=31)).replace(day=1) if month else start + timedelta(days=1)
        totals, errors = measure_closed((start, end), entries.keys())
        yield period, entries, totals, errors
        if now >= end + ANALYTICS_DELAY:
            for metric in totals.keys() & entries.keys():
                del entries[metric]
            if not entries:
                del closing[period]


def check(state, totals, now, stop, alert, save, measure_closed=None):
    periods = state.setdefault("periods", {})
    pending = state.setdefault("pending", [])
    stopped = state.setdefault("stopped", {})
    notices = state.setdefault("notices", [])
    errors = []

    def persist():
        try:
            save(state)
        except ERRORS as error:
            failure = f"state persistence ({type(error).__name__})"
            if failure not in errors:
                errors.append(failure)

    def reconcile(metric, period, entry, used):
        name, limit, _ = METRICS[metric]
        threshold = 100 if used >= limit else 70 if used * 10 >= limit * 7 else 0
        print(f"{period} UTC | {name} {used:,.2f}/{limit:,}")
        if threshold <= entry.get("threshold", 0):
            return
        entry["threshold"] = threshold
        notices.append({"threshold": threshold, "message": f"{name} reached {threshold}% of its free allowance "
                        f"for {period} UTC ({used:,.2f}/{limit:,})."})
        if threshold == 100 and not pending:
            stopped.clear()
            pending.extend(SWITCHES)

    # Upgrade an outstanding notification from the previous state format.
    for entry in periods.values():
        if "notice" in entry:
            notices.append({"threshold": entry["threshold"], "message": entry.pop("notice")})

    if measure_closed is not None:
        for period, entries, closed_totals, failures in measure_completed(state, now, measure_closed):
            errors.extend(f"{period} UTC {failure}" for failure in failures)
            for metric, entry in entries.items():
                if metric in closed_totals:
                    reconcile(metric, period, entry, closed_totals[metric])

    for metric, (_, _, fmt) in METRICS.items():
        period = now.strftime(fmt)
        entry = periods.setdefault(metric, {})
        if entry.get("period") != period:
            entry = periods[metric] = {"period": period}
        if metric in totals:
            reconcile(metric, period, entry, totals[metric])
    persist()

    for system in pending[:]:
        try:
            stopped[system] = stop(system)
        except ERRORS as error:
            errors.append(f"{system} STOP ({type(error).__name__})")
        else:
            pending.remove(system)
            persist()

    for notice in notices[:]:
        critical = notice["threshold"] == 100
        message = notice["message"]
        if critical:
            for system in SWITCHES:
                result = stopped.get(system, "pending confirmation and will be retried")
                message += f" {system} STOP: {result}."
        try:
            alert("critical" if critical else "warning", "ANP2 Cloudflare usage", message)
        except ERRORS as error:
            errors.append(f"threshold notification ({type(error).__name__})")
        else:
            notices.remove(notice)
            persist()
    return errors


def main():
    try:
        state_path = Path(os.environ["ANP2_CF_USAGE_STATE"]).expanduser()
        state_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with state_path.with_suffix(state_path.suffix + ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
            now = datetime.now(timezone.utc)
            account = os.environ["CF_ACCOUNT_ID"]
            token = os.environ["CF_ANALYTICS_TOKEN"]
            totals, errors = measure(account, token, now)
            errors += check(state, totals, now, lambda system: pause(account, system), notify,
                            lambda data: save_state(state_path, data),
                            lambda window, include: measure(account, token, now, window=window, include=include))
    except ERRORS as error:
        # HTTP and subprocess exception messages can include protected settings.
        errors = [type(error).__name__]
    if not errors:
        return 0
    message = "ANP2 Cloudflare usage check incomplete: " + ", ".join(errors)
    print(message, file=sys.stderr)
    try:
        notify("warning", "ANP2 Cloudflare usage check incomplete", message)
    except ERRORS:
        print("Usage check failure notification could not be delivered.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
