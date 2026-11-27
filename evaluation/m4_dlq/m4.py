"""M4: fault injection, failure capture and replay for the threshold Lambda.

Run in CloudShell with the lab session's credentials. Every action is appended to
results/m4_log.csv with a UTC timestamp so detection and recovery times can be computed.
"""

import argparse
import csv
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3

ENV = "dev"
BUS = f"noise-events-{ENV}"
FUNCTION = f"noise-threshold-{ENV}"
TOPIC = f"noise-alerts-{ENV}"
OPS_TOPIC = f"noise-ops-{ENV}"  # exists after CR-28
QUEUES = {"eventbridge_dlq": f"noise-threshold-dlq-{ENV}",
          "failure_queue": f"noise-threshold-failures-{ENV}"}  # second exists after CR-28
MAX_EVENTS = 10   # far below the 10-concurrent cap: one event per second, ~100 ms each
USER = "m4-test"  # synthetic user id; no settings row, so the 70 dB(A) default applies
OUT = Path("results")
SAVED_ENV = OUT / "threshold_env_backup.json"

events = boto3.client("events")
sqs = boto3.client("sqs")
lam = boto3.client("lambda")
cw = boto3.client("cloudwatch")


def now():
    return datetime.now(timezone.utc)


def log(action, detail=""):
    OUT.mkdir(exist_ok=True)
    new = not (OUT / "m4_log.csv").exists()
    with open(OUT / "m4_log.csv", "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["utc", "action", "detail"])
        w.writerow([now().isoformat(timespec="seconds"), action, detail])
    print(f"{now():%H:%M:%S} {action} {detail}", flush=True)


def queue_url(name):
    try:
        return sqs.get_queue_url(QueueName=name)["QueueUrl"]
    except sqs.exceptions.QueueDoesNotExist:
        return None


def depth(url):
    a = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=[
        "ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])["Attributes"]
    return int(a["ApproximateNumberOfMessages"]) + int(a["ApproximateNumberOfMessagesNotVisible"])


def inject(kind, count):
    if count > MAX_EVENTS:
        sys.exit(f"refusing: at most {MAX_EVENTS} events per run")
    base = now().replace(microsecond=0)
    for i in range(count):
        ts = (base + timedelta(seconds=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
        level = "not-a-number" if kind == "poison" else 95.0
        detail = {"userId": USER, "timestamp": ts, "dbA": level, "laeq": level}
        r = events.put_events(Entries=[{"Source": "noise.ingest", "DetailType": "MetricsReceived",
                                        "Detail": json.dumps(detail), "EventBusName": BUS}])
        status = "rejected" if r["FailedEntryCount"] else r["Entries"][0]["EventId"]
        log(f"inject_{kind}", f"{ts} {status}")
        time.sleep(1)


def watch(minutes):
    urls = {k: queue_url(v) for k, v in QUEUES.items()}
    end = time.time() + minutes * 60
    while time.time() < end:
        log("depth", " ".join(f"{k}={depth(u) if u else 'absent'}" for k, u in urls.items()))
        time.sleep(30)


def break_alerts():
    cfg = lam.get_function_configuration(FunctionName=FUNCTION)["Environment"]["Variables"]
    if SAVED_ENV.exists():
        sys.exit(f"{SAVED_ENV} already exists; run restore-alerts first")
    OUT.mkdir(exist_ok=True)
    SAVED_ENV.write_text(json.dumps(cfg, indent=2))
    broken = dict(cfg, ALERT_TOPIC_ARN=cfg["ALERT_TOPIC_ARN"] + "-does-not-exist")
    lam.update_function_configuration(FunctionName=FUNCTION, Environment={"Variables": broken})
    lam.get_waiter("function_updated").wait(FunctionName=FUNCTION)
    log("outage_start", broken["ALERT_TOPIC_ARN"])


def restore_alerts():
    cfg = json.loads(SAVED_ENV.read_text())
    lam.update_function_configuration(FunctionName=FUNCTION, Environment={"Variables": cfg})
    lam.get_waiter("function_updated").wait(FunctionName=FUNCTION)
    SAVED_ENV.unlink()
    log("outage_end", cfg["ALERT_TOPIC_ARN"])


def original_event(body):
    """The event as EventBridge delivered it, from either queue's record format."""
    return body.get("requestPayload", body)


def replay(discard_invalid):
    url = queue_url(QUEUES["failure_queue"])
    if not url:
        sys.exit("failure queue not found; deploy CR-28 first")
    replayed = discarded = kept = 0
    while True:
        msgs = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10, WaitTimeSeconds=2,
                                   VisibilityTimeout=60).get("Messages", [])
        if not msgs:
            break
        for m in msgs:
            body = json.loads(m["Body"])
            ev = original_event(body)
            detail = ev.get("detail", {})
            error = body.get("responsePayload", {}).get("errorMessage", "")
            if not isinstance(detail.get("laeq"), (int, float)):
                if discard_invalid:
                    sqs.delete_message(QueueUrl=url, ReceiptHandle=m["ReceiptHandle"])
                    discarded += 1
                    log("discard_poison", f"{detail.get('timestamp')} error={error!r}")
                else:
                    kept += 1
                continue
            r = events.put_events(Entries=[{"Source": ev["source"], "DetailType": ev["detail-type"],
                                            "Detail": json.dumps(detail), "EventBusName": BUS}])
            if r["FailedEntryCount"]:
                kept += 1
                log("replay_failed", detail.get("timestamp"))
                continue
            sqs.delete_message(QueueUrl=url, ReceiptHandle=m["ReceiptHandle"])
            replayed += 1
            log("replayed", f"{detail.get('timestamp')} attempts="
                f"{body.get('requestContext', {}).get('approximateInvokeCount')} error={error!r}")
        if kept and not discard_invalid:
            break  # invalid messages stay visible again after 60 s; stop rather than loop
    log("replay_done", f"replayed={replayed} discarded={discarded} left_in_queue={kept}")


def metrics(minutes):
    end = now()
    start = end - timedelta(minutes=minutes)

    def series(ns, name, dims):
        pts = cw.get_metric_statistics(Namespace=ns, MetricName=name, Dimensions=dims,
                                       StartTime=start, EndTime=end, Period=60,
                                       Statistics=["Sum"])["Datapoints"]
        return {p["Timestamp"]: p["Sum"] for p in pts}

    fn = [{"Name": "FunctionName", "Value": FUNCTION}]
    cols = {"invocations": series("AWS/Lambda", "Invocations", fn),
            "errors": series("AWS/Lambda", "Errors", fn),
            "user_alerts": series("AWS/SNS", "NumberOfMessagesPublished",
                                  [{"Name": "TopicName", "Value": TOPIC}]),
            "ops_alarms": series("AWS/SNS", "NumberOfMessagesPublished",
                                 [{"Name": "TopicName", "Value": OPS_TOPIC}])}
    OUT.mkdir(exist_ok=True)
    path = OUT / f"m4_metrics_{end:%Y%m%dT%H%M}.csv"
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["minute_utc", *cols])
        for t in sorted(set().union(*cols.values())):
            w.writerow([t.isoformat(), *(int(c.get(t, 0)) for c in cols.values())])
    print(f"wrote {path}; totals: " + ", ".join(f"{k}={int(sum(v.values()))}" for k, v in cols.items()))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("inject")
    p.add_argument("kind", choices=["poison", "loud"])
    p.add_argument("--count", type=int, default=5)
    sub.add_parser("watch").add_argument("--minutes", type=int, default=6)
    sub.add_parser("break-alerts")
    sub.add_parser("restore-alerts")
    sub.add_parser("replay").add_argument("--discard-invalid", action="store_true")
    sub.add_parser("metrics").add_argument("--minutes", type=int, default=30)
    a = ap.parse_args()
    {"inject": lambda: inject(a.kind, a.count), "watch": lambda: watch(a.minutes),
     "break-alerts": break_alerts, "restore-alerts": restore_alerts,
     "replay": lambda: replay(a.discard_invalid), "metrics": lambda: metrics(a.minutes)}[a.cmd]()


if __name__ == "__main__":
    main()
