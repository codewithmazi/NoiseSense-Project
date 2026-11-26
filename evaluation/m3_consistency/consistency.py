"""M3a: how often does GET /history miss a reading just written by POST /metrics?"""

import argparse
import csv
import json
import os
import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

MAX_RPS = 5.0          # hard cap on request rate (aws-lab-constraints.md)
MAX_REQUESTS = 2400    # abort if this many requests have been sent
POLL_MS, POLLS = 200, 10
LEVEL = 40.0           # below the 70 dB(A) default, so no alert emails
_BASE = datetime(2030, 1, 1, tzinfo=timezone.utc)  # sorts above real readings


def access_token(region, client_id, email, password):
    r = requests.post(
        f"https://cognito-idp.{region}.amazonaws.com/",
        headers={
            "X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth",
            "Content-Type": "application/x-amz-json-1.1",
        },
        data=json.dumps({
            "AuthFlow": "USER_PASSWORD_AUTH",
            "ClientId": client_id,
            "AuthParameters": {"USERNAME": email, "PASSWORD": password},
        }),
        timeout=15,
    )
    r.raise_for_status()
    return r.json()["AuthenticationResult"]["AccessToken"]


class Paced:
    """A session that never sends faster than MAX_RPS or more than MAX_REQUESTS."""

    def __init__(self, token):
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}",
                               "Content-Type": "application/json"})
        self.sent, self._next = 0, 0.0

    def call(self, method, url, **kw):
        if self.sent >= MAX_REQUESTS:
            raise SystemExit(f"stopped: request cap of {MAX_REQUESTS} reached")
        wait = self._next - time.perf_counter()
        if wait > 0:
            time.sleep(wait)
        self._next = time.perf_counter() + 1 / MAX_RPS
        self.sent += 1
        t0 = time.perf_counter()
        r = self.s.request(method, url, timeout=15, **kw)
        return r, (time.perf_counter() - t0) * 1000, t0


def visible(resp, ts):
    return resp.ok and any(i.get("timestamp") == ts for i in resp.json().get("items", []))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--iterations", type=int, default=200)
    ap.add_argument("--out", default="results")
    a = ap.parse_args()

    env = os.environ
    base = env["API_BASE_URL"].rstrip("/")
    token = access_token(env.get("REGION", "us-east-1"), env["CLIENT_ID"],
                         env["LOADTEST_EMAIL"], env["LOADTEST_PASSWORD"])
    client = Paced(token)
    run_offset = (int(time.time()) % 100_000) * 1000  # runs never reuse timestamps
    started = datetime.now(timezone.utc)
    rows = []

    for i in range(a.iterations):
        ts = (_BASE + timedelta(seconds=run_offset + i)).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = json.dumps({"timestamp": ts, "dbA": LEVEL, "laeq": LEVEL})
        post, post_ms, post_t0 = client.call("POST", base + "/metrics", data=body)
        if post.status_code != 201:
            rows.append((i, ts, post.status_code, round(post_ms, 1), "", "", "", "post failed"))
            continue
        written_at = post_t0 + post_ms / 1000
        get, get_ms, _ = client.call("GET", base + "/history")
        first_ok = visible(get, ts)
        polls, seen_at = 0, (time.perf_counter() if first_ok else None)
        while seen_at is None and polls < POLLS:
            time.sleep(POLL_MS / 1000)
            polls += 1
            get, _, _ = client.call("GET", base + "/history")
            if visible(get, ts):
                seen_at = time.perf_counter()
        window = round((seen_at - written_at) * 1000, 1) if seen_at else ""
        note = "" if seen_at else f"not visible after {POLLS} polls"
        rows.append((i, ts, post.status_code, round(post_ms, 1), round(get_ms, 1),
                     int(first_ok), window, note))
        if (i + 1) % 20 == 0:
            print(f"{i + 1}/{a.iterations} done, {client.sent} requests sent", flush=True)

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "m3a_reads.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["i", "timestamp", "post_status", "post_ms", "first_get_ms",
                    "fresh_on_first_read", "visible_after_ms", "note"])
        w.writerows(rows)

    done = [r for r in rows if r[2] == 201]
    stale = [r for r in done if r[5] == 0]
    lost = [r for r in stale if r[6] == ""]
    windows = [r[6] for r in stale if r[6] != ""]
    n = len(done)
    bound = (f"95% upper bound {3 / n:.1%} (rule of three)" if n and not stale
             else "see count above")
    text = "\n".join([
        f"M3a write-then-read, run {started:%Y-%m-%d %H:%M} UTC, {client.sent} requests "
        f"at <= {MAX_RPS:.0f} req/s",
        f"Pairs completed: {n} of {a.iterations}",
        f"Stale on first read: {len(stale)} ({len(stale) / n:.1%})" if n else "No pairs completed",
        f"  {bound}",
        f"Staleness window (stale reads only): "
        + (f"max {max(windows):.0f} ms, median {statistics.median(windows):.0f} ms"
           if windows else "none observed"),
        f"Never visible within {POLLS * POLL_MS} ms: {len(lost)}",
        f"POST p50 {statistics.median([r[3] for r in done]):.0f} ms, "
        f"first GET p50 {statistics.median([r[4] for r in done]):.0f} ms" if n else "",
    ])
    print("\n" + text)
    (out / "m3a_summary.txt").write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
