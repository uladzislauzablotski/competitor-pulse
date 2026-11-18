"""Live test matrix against the running stack (`make up`, then `make live-test`).

DESTRUCTIVE for local data: truncates the application tables in the compose database and resets the
bundled source simulator and mock LLM. Scenario ids match docs/testing/test-matrix.md.

The change scenarios (L-*) rely on the version sequence of the bundled fixtures in files/listing-source;
this is a test harness, not application code (the application never reads the fixtures).
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
API = "http://localhost:8000"
UI = "http://localhost:5173"
SOURCE = "http://localhost:4002"
LLM = "http://localhost:4001"
TABLES = "polls, summary_jobs, summary_cache, llm_usage, listing_versions, competitors"

http = httpx.Client(timeout=30)


# ---------------------------------------------------------------- plumbing


@dataclass
class Result:
    sid: str
    name: str
    ok: bool
    detail: str
    seconds: float


RESULTS: list[Result] = []


def scenario(sid: str, name: str) -> Callable[[Callable[[], str | None]], Callable[[], str | None]]:
    def wrap(fn: Callable[[], str | None]) -> Callable[[], str | None]:
        fn.sid, fn.title = sid, name  # type: ignore[attr-defined]
        return fn

    return wrap


def run(fn: Callable[[], str | None]) -> None:
    started = time.monotonic()
    sid, name = fn.sid, fn.title  # type: ignore[attr-defined]
    try:
        detail = fn() or ""
        RESULTS.append(Result(sid, name, True, detail, time.monotonic() - started))
        print(f"PASS {sid} {name} {detail}", flush=True)
    except Exception as exc:  # noqa: BLE001 — a test harness reports every failure and continues
        RESULTS.append(Result(sid, name, False, f"{type(exc).__name__}: {exc}", time.monotonic() - started))
        print(f"FAIL {sid} {name}: {exc}", flush=True)
        traceback.print_exc(limit=1)


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def compose(*args: str, check_rc: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", "compose", *args], cwd=ROOT, capture_output=True, text=True, check=check_rc)


def sql(statement: str) -> str:
    out = compose("exec", "-T", "postgres", "psql", "-U", "pulse", "-d", "pulse", "-tAc", statement)
    return out.stdout.strip()


def api(method: str, path: str, **kw: Any) -> httpx.Response:
    return http.request(method, f"{API}{path}", **kw)


def source(path: str, body: dict[str, Any] | None = None) -> Any:
    response = http.post(f"{SOURCE}{path}", json=body or {}) if body is not None else http.get(f"{SOURCE}{path}")
    return response.json()


def llm(path: str, body: dict[str, Any] | None = None) -> Any:
    response = http.post(f"{LLM}{path}", json=body) if body is not None else http.get(f"{LLM}{path}")
    return response.json()


def llm_calls() -> int:
    return int(llm("/control/stats")["callCount"])


def add(cid: str) -> httpx.Response:
    return api("POST", "/api/competitors", json={"id": cid})


def wait_until(predicate: Callable[[], bool], timeout: float, what: str, every: float = 0.5) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except httpx.HTTPError:  # service restarting — keep waiting
            pass
        time.sleep(every)
    raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what}")


def poll_count(cid: str) -> int:
    return int(sql(f"select count(*) from polls where competitor_id = '{cid}'") or 0)


def force_poll(*ids: str, timeout: float = 45) -> None:
    """Make competitors due now and wait until each has one more stored poll."""
    before = {cid: poll_count(cid) for cid in ids}
    id_list = ",".join(f"'{cid}'" for cid in ids)
    sql(f"update competitors set next_poll_at = now() where id in ({id_list})")
    wait_until(lambda: all(poll_count(cid) > n for cid, n in before.items()), timeout, f"poll of {ids}")


def snaps(cid: str, **params: Any) -> list[dict[str, Any]]:
    response = api("GET", f"/api/competitors/{cid}/snapshots", params=params)
    check(response.status_code == 200, f"snapshots {cid}: HTTP {response.status_code}")
    data: list[dict[str, Any]] = response.json()
    return data


def latest(cid: str) -> dict[str, Any]:
    return snaps(cid, limit=1)[0]


def advance(cid: str, steps: int = 1) -> None:
    source("/control/advance", {"id": cid, "steps": steps})


def speed_up_jobs() -> None:
    sql("update summary_jobs set next_attempt_at = now() where status in ('queued', 'deferred')")


def wait_summary(cid: str, statuses: set[str], timeout: float = 30) -> dict[str, Any]:
    holder: dict[str, Any] = {}

    def done() -> bool:
        holder["s"] = snaps(cid, changedOnly="true", limit=1)[0]
        return holder["s"]["summaryStatus"] in statuses

    wait_until(done, timeout, f"{cid} summary in {statuses}")
    return holder["s"]


# ---------------------------------------------------------------- setup


def setup() -> None:
    wait_until(lambda: http.get(f"{API}/api/health").status_code == 200, 60, "api health")
    sql(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
    source("/control/reset", {})
    source(
        "/control/configure",
        {"versionIntervalSeconds": 0, "errorRate": 0, "partialRate": 0, "slowRate": 0, "timeoutRate": 0},
    )  # deterministic: failures only when a scenario asks for them; noise + format variants stay ON
    llm("/control/reset", {})


# ---------------------------------------------------------------- A: API contract


@scenario("A-01", "add valid id → 201 pending, id trimmed")
def a01() -> str:
    r = add("  acme-crm ")
    check(r.status_code == 201, f"HTTP {r.status_code}")
    body = r.json()
    check(body["id"] == "acme-crm" and body["status"] == "pending", str(body))
    return "status=pending"


@scenario("A-02", "duplicate add → 409 already_tracked")
def a02() -> str:
    r = add("acme-crm")
    check(r.status_code == 409 and r.json()["error"]["code"] == "already_tracked", r.text)
    return ""


@scenario("A-03", "invalid ids → 422 invalid_id (boundaries)")
def a03() -> str:
    bad = ["", " ", "-acme", ".acme", "acme crm", "a/b", "ä-crm", "x" * 101, "acme%2Fcrm", "acme?x"]
    for cid in bad:
        r = add(cid)
        check(r.status_code == 422 and r.json()["error"]["code"] == "invalid_id", f"{cid!r}: {r.status_code} {r.text}")
    ok = add("A" * 100)
    check(ok.status_code == 201, f"100 chars must be accepted: {ok.status_code}")
    api("DELETE", f"/api/competitors/{'A' * 100}")
    return f"{len(bad)} rejected, 100-char id accepted"


@scenario("A-04", "malformed bodies → 422 validation_error envelope")
def a04() -> str:
    for body in ['{"id": 5}', "{}", "[]", '"acme"', "not json"]:
        r = http.post(f"{API}/api/competitors", content=body, headers={"content-type": "application/json"})
        check(r.status_code == 422 and r.json()["error"]["code"] == "validation_error", f"{body}: {r.text}")
    return ""


@scenario("A-05", "unknown id: GET / DELETE / snapshots → 404 not_found")
def a05() -> str:
    for method, path in [
        ("GET", "/api/competitors/nope"),
        ("DELETE", "/api/competitors/nope"),
        ("GET", "/api/competitors/nope/snapshots"),
    ]:
        r = api(method, path)
        check(r.status_code == 404 and r.json()["error"]["code"] == "not_found", f"{method} {path}: {r.text}")
    return ""


@scenario("A-06", "wrong method → error envelope (405)")
def a06() -> str:
    r = api("PUT", "/api/competitors/acme-crm")
    check(r.status_code == 405 and "error" in r.json(), f"{r.status_code} {r.text}")
    return ""


@scenario("A-07", "snapshot query validation: limit 0/501, bad cursor → 422")
def a07() -> str:
    for params in [{"limit": 0}, {"limit": 501}, {"before": "%%%"}, {"limit": "abc"}]:
        r = api("GET", "/api/competitors/acme-crm/snapshots", params=params)
        check(r.status_code == 422 and r.json()["error"]["code"] == "validation_error", f"{params}: {r.text}")
    return ""


@scenario("A-08", "UI proxy serves the API (nginx /api → api)")
def a08() -> str:
    r = http.get(f"{UI}/api/competitors")
    check(r.status_code == 200 and isinstance(r.json(), list), r.text)
    index = http.get(f"{UI}/competitors/acme-crm")
    check(index.status_code == 200 and "<div id=\"root\">" in index.text, "SPA fallback")
    return ""


# ---------------------------------------------------------------- L: lifecycle & change detection


@scenario("L-01", "first poll → baseline with canonical fields")
def l01() -> str:
    for cid in ["north-analytics", "ferry-pay", "orbit-hr", "lumen-docs"]:
        add(cid)
    ids = ("acme-crm", "north-analytics", "ferry-pay", "orbit-hr", "lumen-docs")
    force_poll(*ids)
    for cid in ids:
        first = snaps(cid, limit=500)[-1]  # oldest snapshot (acme-crm was already polled right after A-01)
        check(first["changeKind"] == "baseline" and first["summaryStatus"] == "baseline", f"{cid}: {first}")
    s = latest("acme-crm")
    check(s["price"] == "$39/mo" and s["description"] == "Track leads & deals in one place.", str(s))
    return "5 baselines; '&amp;' decoded, price canonical"


@scenario("L-02", "noise only (format variants, promoBanner, key order): 5 polls → no change, no LLM call")
def l02() -> str:
    calls = llm_calls()
    for _ in range(5):
        force_poll("acme-crm", "orbit-hr")
    changed = sql("select count(*) from polls where changed")
    check(changed == "0", f"{changed} false changes")
    check(llm_calls() == calls, "LLM was called")
    return "10 polls, 0 changes"


@scenario("L-03", "price drop → template summary, no LLM call")
def l03() -> str:
    calls = llm_calls()
    advance("acme-crm", 2)
    force_poll("acme-crm")
    s = latest("acme-crm")
    check(s["changeKind"] == "content" and s["summarySource"] == "template", str(s))
    check(s["summary"] == "Price dropped from $39/mo to $29/mo (−26%).", s["summary"])
    check(llm_calls() == calls, "LLM was called for a price change")
    return s["summary"]


@scenario("L-04", "tagline change → LLM summary, diff first in the prompt")
def l04() -> str:
    calls = llm_calls()
    advance("acme-crm", 1)
    force_poll("acme-crm")
    s = wait_summary("acme-crm", {"ready"})
    check(s["summarySource"] == "llm", str(s))
    check("tagline: Simple CRM for small teams -> The CRM small teams love" in s["summary"], s["summary"])
    check(llm_calls() == calls + 1, "expected exactly one LLM call")
    return "callCount +1"


@scenario("L-05", "description change → LLM summary")
def l05() -> str:
    advance("acme-crm", 2)
    force_poll("acme-crm")
    s = wait_summary("acme-crm", {"ready"})
    check(s["summarySource"] == "llm" and s["changes"][0]["field"] == "description", str(s))
    return ""


@scenario("L-06", "A/B tagline flips: A→B (LLM), B→A (LLM), A→B again → cache, no call")
def l06() -> str:
    calls = llm_calls()
    sources = []
    for _ in range(3):
        advance("north-analytics", 1)
        force_poll("north-analytics")
        sources.append(wait_summary("north-analytics", {"ready"})["summarySource"])
    check(sources == ["llm", "llm", "cache"], str(sources))
    check(llm_calls() == calls + 2, f"calls {calls} -> {llm_calls()}")
    return str(sources)


@scenario("L-07", "description (LLM), then price +25% and period change month→year → templates")
def l07() -> str:
    advance("orbit-hr", 2)  # v2: description only
    force_poll("orbit-hr")
    check(wait_summary("orbit-hr", {"ready"})["summarySource"] == "llm", "description must go to the LLM")
    advance("orbit-hr", 1)  # v3: price 8 → 10 per seat
    force_poll("orbit-hr")
    first = latest("orbit-hr")["summary"]
    check(first == "Price increased from €8/seat/mo to €10/seat/mo (+25%).", first)
    advance("orbit-hr", 1)
    force_poll("orbit-hr")
    second = latest("orbit-hr")["summary"]
    check(second == "Pricing changed from €10/seat/mo to €96/yr.", second)
    return f"{first} | {second}"


@scenario("L-08", "mixed change (tagline + description + became free) → one LLM job; diff has 3 fields")
def l08() -> str:
    advance("orbit-hr", 2)
    force_poll("orbit-hr")
    s = wait_summary("orbit-hr", {"ready"})
    fields = sorted(c["field"] for c in s["changes"])
    check(fields == ["description", "price", "tagline"], str(fields))
    check(s["summarySource"] == "llm" and s["price"] == "Free", str(s))
    return ""


@scenario("L-09", "delisted → template; still delisted → none 'Still not listed'")
def l09() -> str:
    advance("ferry-pay", 2)
    force_poll("ferry-pay")
    s = latest("ferry-pay")
    check(s["changeKind"] == "delisted" and s["summary"] == "FerryPay is no longer listed at the source.", str(s))
    force_poll("ferry-pay")
    s2 = latest("ferry-pay")
    check(s2["changeKind"] == "none" and s2["summaryReason"] == "Still not listed at the source.", str(s2))
    status = api("GET", "/api/competitors/ferry-pay").json()["status"]
    check(status == "delisted", status)
    return ""


@scenario("L-10", "relisted (same content) → template; then price +20% → template")
def l10() -> str:
    advance("ferry-pay", 2)
    force_poll("ferry-pay")
    s = latest("ferry-pay")
    check(s["changeKind"] == "relisted" and s["changes"] == [], str(s))
    check(s["summary"] == "FerryPay is listed at the source again.", s["summary"])
    advance("ferry-pay", 1)
    force_poll("ferry-pay")
    s2 = latest("ferry-pay")
    check(s2["summary"] == "Price increased from $49/mo to $59/mo (+20%).", str(s2))
    return ""


@scenario("L-11", "unknown id → not_found, reason, exponential back-off")
def l11() -> str:
    add("does-not-exist")
    force_poll("does-not-exist")
    force_poll("does-not-exist")
    s = latest("does-not-exist")
    check(s["outcome"] == "not_found" and s["summaryReason"] == "This competitor was not found at the source.", str(s))
    check(api("GET", "/api/competitors/does-not-exist").json()["status"] == "not_found", "status")
    gap = float(sql("select extract(epoch from next_poll_at - last_polled_at) from competitors where id='does-not-exist'"))
    check(100 < gap < 140, f"second back-off gap {gap:.0f}s, expected ≈120 s (2 × 60 s ±10 %)")
    return f"next poll in {gap:.0f}s"


@scenario("L-12", "changedInLast24h + timeline pagination without gaps/dupes + changedOnly")
def l12() -> str:
    listed = {c["id"]: c for c in api("GET", "/api/competitors").json()}
    check(listed["acme-crm"]["changedInLast24h"] and not listed["lumen-docs"]["changedInLast24h"], "24h flags")
    seen: list[str] = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": 3}
        if cursor:
            params["before"] = cursor
        r = api("GET", "/api/competitors/acme-crm/snapshots", params=params)
        seen += [s["fetchedAt"] for s in r.json()]
        cursor = r.headers.get("X-Next-Cursor")
        if not cursor:
            break
    total = poll_count("acme-crm")
    check(len(seen) == total == len(set(seen)) and seen == sorted(seen, reverse=True), f"{len(seen)} vs {total}")
    changed = snaps("acme-crm", changedOnly="true")
    check(changed and all(s["changed"] for s in changed), "changedOnly")
    return f"{total} snapshots paged by 3, {len(changed)} changes"


# ---------------------------------------------------------------- S: source failures (one tracked competitor: counters are global)


def isolate(keep: str) -> None:
    for c in api("GET", "/api/competitors").json():
        if c["id"] != keep:
            api("DELETE", f"/api/competitors/{c['id']}")


@scenario("S-01", "partial listing → outcome partial, carried forward, no change")
def s01() -> str:
    isolate("lumen-docs")
    source("/control/configure", {"partialNext": 1})
    force_poll("lumen-docs")
    s = latest("lumen-docs")
    check(s["outcome"] == "partial" and not s["changed"] and len(s["missingFields"]) == 1, str(s))
    field = s["missingFields"][0]
    check(s[field] is not None, f"{field} not carried forward")
    return f"missing {field}, carried forward"


@scenario("S-02", "2 × 5xx then success → one ok poll with attempts=3")
def s02() -> str:
    source("/control/configure", {"failNext": 2})
    force_poll("lumen-docs")
    attempts = sql("select attempts from polls where competitor_id='lumen-docs' order by fetched_at desc limit 1")
    check(latest("lumen-docs")["outcome"] == "ok" and attempts == "3", f"attempts={attempts}")
    return "recovered on attempt 3"


@scenario("S-03", "5 failed polls → unreachable; recovery → active, no false change")
def s03() -> str:
    source("/control/configure", {"failNext": 15})
    for _ in range(5):
        force_poll("lumen-docs")
    s = latest("lumen-docs")
    check(s["outcome"] == "failed" and s["summaryStatus"] == "poll_failed", str(s))
    check(s["summaryReason"] == "The listing could not be fetched (http_5xx after 3 attempts).", s["summaryReason"])
    c = api("GET", "/api/competitors/lumen-docs").json()
    check(c["status"] == "unreachable" and c["consecutiveFailures"] == 5, str(c))
    force_poll("lumen-docs")
    s2 = latest("lumen-docs")
    c2 = api("GET", "/api/competitors/lumen-docs").json()
    check(s2["outcome"] == "ok" and not s2["changed"] and c2["status"] == "active", f"{s2} {c2}")
    return ""


@scenario("S-04", "hanging request (60 s) → aborted at ~15 s, retried, poll ok")
def s04() -> str:
    source("/control/configure", {"timeoutNext": 1})
    started = time.monotonic()
    force_poll("lumen-docs", timeout=60)
    took = time.monotonic() - started
    attempts = sql("select attempts from polls where competitor_id='lumen-docs' order by fetched_at desc limit 1")
    check(latest("lumen-docs")["outcome"] == "ok" and attempts == "2", f"attempts={attempts}")
    check(14 <= took <= 30, f"took {took:.1f}s")
    return f"{took:.0f}s, attempts=2"


@scenario("S-05", "slow responses (8 s) succeed without timeouts")
def s05() -> str:
    source("/control/configure", {"slowRate": 1, "slowMs": 8000})
    try:
        started = time.monotonic()
        force_poll("lumen-docs", timeout=40)
        took = time.monotonic() - started
    finally:
        source("/control/configure", {"slowRate": 0})
    attempts = sql("select attempts from polls where competitor_id='lumen-docs' order by fetched_at desc limit 1")
    check(attempts == "1", f"attempts={attempts}")
    return f"{took:.0f}s, 1 attempt"


@scenario("S-06", "source at 1 rps: 429s → global pause + AIMD, never a failed poll")
def s06() -> str:
    for i in range(12):
        add(f"load-{i:02d}")
    failed_before = sql("select count(*) from polls where outcome = 'failed'")
    source("/control/configure", {"rateLimitPerSecond": 1})
    try:
        before429 = source("/control/stats")["byStatus"].get("429", 0)
        ids = ["lumen-docs", *[f"load-{i:02d}" for i in range(12)]]
        for _ in range(2):
            force_poll(*ids, timeout=90)
        after429 = source("/control/stats")["byStatus"].get("429", 0)
        stats = api("GET", "/api/stats").json()["worker"]
    finally:
        source("/control/configure", {"rateLimitPerSecond": 5})
    failed_after = sql("select count(*) from polls where outcome = 'failed'")
    check(failed_after == failed_before, f"failed polls {failed_before} -> {failed_after}")
    check(stats["currentRps"] < 1.5, f"rps {stats['currentRps']}")
    for i in range(12):
        api("DELETE", f"/api/competitors/load-{i:02d}")
    return f"429s: {after429 - before429}, currentRps={stats['currentRps']:.2f}, 26 polls, 0 failed"


@scenario("S-07", "source down (container stopped) → failed/network, worker survives, recovers")
def s07() -> str:
    compose("stop", "listing-source")
    try:
        force_poll("lumen-docs", timeout=60)
        s = latest("lumen-docs")
        check(s["outcome"] == "failed" and s["error"]["kind"] in ("network", "timeout"), str(s))
    finally:
        compose("start", "listing-source")
    wait_until(lambda: http.get(f"{SOURCE}/health").status_code == 200, 30, "source up")
    source("/control/configure", {"versionIntervalSeconds": 0, "errorRate": 0, "partialRate": 0, "slowRate": 0})
    force_poll("lumen-docs")
    check(latest("lumen-docs")["outcome"] == "ok", "no recovery")
    return f"error.kind={s['error']['kind']}"


# ---------------------------------------------------------------- M: LLM failures (re-add restores history)


@scenario("M-01", "re-add removed competitor → 201, history and last status restored")
def m01() -> str:
    before = poll_count("acme-crm")
    r = add("acme-crm")
    check(r.status_code == 201 and r.json()["status"] == "active", r.text)
    check(len(snaps("acme-crm", limit=500)) >= before, "history lost")
    return f"{before} snapshots back"


@scenario("M-02", "removed competitor: GET and snapshots → 404, not polled")
def m02() -> str:
    api("DELETE", "/api/competitors/north-analytics")
    check(api("GET", "/api/competitors/north-analytics").status_code == 404, "GET")
    check(api("GET", "/api/competitors/north-analytics/snapshots").status_code == 404, "snapshots")
    n = poll_count("north-analytics")
    sql("update competitors set next_poll_at = now() where id = 'north-analytics'")
    time.sleep(4)
    check(poll_count("north-analytics") == n, "removed competitor was polled")
    return ""


@scenario("M-03", "LLM 500s → pending 'Retrying…' → failed + fallbackSummary, change visible")
def m03() -> str:
    llm("/control/configure", {"failNext": 10})
    advance("acme-crm", 1)  # v6: description change → LLM
    force_poll("acme-crm")
    s = wait_summary("acme-crm", {"pending"})
    wait_until(lambda: "attempt 2 of 3" in (latest("acme-crm").get("summaryReason") or ""), 20, "retry reason")
    for _ in range(2):
        speed_up_jobs()
        time.sleep(3)
    s = wait_summary("acme-crm", {"failed"})
    check(s["summaryReason"] == "The AI summary failed after 3 attempts (http_5xx). The change is shown below.", str(s))
    check((s["fallbackSummary"] or "").startswith("Description changed"), str(s["fallbackSummary"]))
    check(s["changes"] and s["summary"] is None, str(s))
    llm("/control/reset", {})
    return "failed after 3 attempts, fallback shown"


@scenario("M-04", "LLM slower than its 20 s timeout → retry reason 'timeout', then recovers")
def m04() -> str:
    api("POST", "/api/competitors", json={"id": "north-analytics"})
    llm("/control/configure", {"latencyMs": 25000})
    advance("north-analytics", 3)  # v6: description change
    force_poll("north-analytics")
    wait_until(
        lambda: "after timeout" in (snaps("north-analytics", changedOnly="true", limit=1)[0].get("summaryReason") or ""),
        40,
        "timeout retry reason",
    )
    llm("/control/configure", {"latencyMs": 0})
    speed_up_jobs()
    s = wait_summary("north-analytics", {"ready"}, timeout=30)
    return f"ready after timeout retry ({s['summarySource']})"


@scenario("M-05", "stats: llm.callsToday ≥ mock callCount (attempts are counted)")
def m05() -> str:
    stats = api("GET", "/api/stats").json()
    ours, theirs = stats["llm"]["callsToday"], llm_calls()
    check(ours >= theirs, f"{ours} < {theirs}")
    return f"ours={ours} (incl. failed attempts)"


# ---------------------------------------------------------------- O: operations


@scenario("O-01", "worker restart → leader lock re-acquired, polling continues")
def o01() -> str:
    compose("restart", "worker")
    wait_until(lambda: "leader lock acquired" in compose("logs", "--since", "60s", "worker").stdout, 60, "leader")
    force_poll("lumen-docs", timeout=60)
    return ""


@scenario("O-02", "invalid configuration → worker refuses to start with a clear error")
def o02() -> str:
    out = compose(
        "run", "--rm", "--no-deps", "-e", "SOURCE_RATE_LIMIT_RPS=0", "worker", check_rc=False
    )
    text = out.stdout + out.stderr
    check(out.returncode != 0 and "source_rate_limit_rps" in text.lower(), text[-400:])
    return "exit code != 0, field named"


@scenario("O-03", "migrations are idempotent (alembic upgrade head twice)")
def o03() -> str:
    out = compose("exec", "-T", "api", "alembic", "upgrade", "head", check_rc=False)
    check(out.returncode == 0, out.stderr[-400:])
    return ""


SCENARIOS = [
    a01, a02, a03, a04, a05, a06, a07, a08,
    l01, l02, l03, l04, l05, l06, l07, l08, l09, l10, l11, l12,
    s01, s02, s03, s04, s05, s06,
    m01, m02, m03, m04, m05,
    s07,  # restarts the source, which resets its versions — keep it after the change scenarios
    o01, o02, o03,
]  # fmt: skip


def main() -> int:
    only = set(sys.argv[1:])
    setup()
    for fn in SCENARIOS:
        if not only or fn.sid in only:  # type: ignore[attr-defined]
            run(fn)
    passed = sum(r.ok for r in RESULTS)
    print("\n| ID | Scenario | Result | Detail | s |\n|---|---|---|---|---|")
    for r in RESULTS:
        detail = r.detail.replace("|", "/").replace("\n", " ")[:140]
        print(f"| {r.sid} | {r.name} | {'PASS' if r.ok else '**FAIL**'} | {detail} | {r.seconds:.0f} |")
    print(f"\n{passed}/{len(RESULTS)} passed")
    out = ROOT / "docs" / "testing" / "live-results.json"
    out.write_text(json.dumps([r.__dict__ for r in RESULTS], indent=2, ensure_ascii=False))
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
