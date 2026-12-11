#!/usr/bin/env python3
"""Backup-health metrics for the TrueNAS backup box, for node-exporter's textfile collector.

Run as root from a TrueNAS cron job (every 15 minutes). Writes one .prom file with:

  * Replica freshness: for every dataset holding pulled snapshots (names matching the
    replication naming schemas), the creation time of its newest snapshot and how many
    it holds. Alerting on "newest snapshot too old" catches every way a nightly pull can
    stop: a failed task, a disabled task, a dead network path, a dead primary.
  * Replication task state from the middleware (midclt): the current state of each
    task and when it last ran, so a failure alerts the same morning.
  * SMART health per SATA disk (smartctl -j): overall verdict, the sector counters that
    predict failure, and the most recent self-test (result and age).

With --start-test short|long it instead starts that SMART self-test on every SATA disk
and exits. TrueNAS 25.10 dropped scheduled SMART tests, so cron jobs call this.

Every collector is independent: one failing (say smartctl missing) still writes the
others, and backup_health_collector_ok{collector} reports which ones worked.
Python stdlib only; no network access.
"""
import argparse, json, os, re, subprocess, sys, time

TEXTFILE_DIR = os.environ.get("TEXTFILE_DIR", "")
OUT_NAME = "backup-health.prom"
# Snapshots that pull replication brings in. Anything else (hourly, manual) is ignored.
REPLICA_SNAPSHOT = re.compile(r"@auto-(daily|weekly|monthly)-")
# SMART attributes worth alerting on (ATA IDs). Raw values.
SMART_ATTRS = {
    5: "Reallocated_Sector_Ct",
    187: "Reported_Uncorrect",
    197: "Current_Pending_Sector",
    198: "Offline_Uncorrectable",
    199: "UDMA_CRC_Error_Count",
}


def run(argv, timeout=120):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def esc(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


class Metrics:
    def __init__(self):
        self.types = {}
        self.lines = []

    def add(self, name, value, labels=None, mtype="gauge"):
        if value is None:
            return
        self.types.setdefault(name, mtype)
        lab = ",".join(f'{k}="{esc(v)}"' for k, v in (labels or {}).items())
        self.lines.append((name, f"{name}{{{lab}}} {value}" if lab else f"{name} {value}"))

    def render(self):
        out = []
        for name, mtype in self.types.items():
            out.append(f"# TYPE {name} {mtype}")
            out += [line for n, line in self.lines if n == name]
        return "\n".join(out) + "\n"


def collect_replicas(m):
    res = run(["zfs", "list", "-H", "-p", "-t", "snapshot", "-o", "name,creation"])
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip())
    newest, count = {}, {}
    for line in res.stdout.splitlines():
        name, created = line.split("\t")
        if not REPLICA_SNAPSHOT.search(name):
            continue
        ds = name.split("@", 1)[0]
        newest[ds] = max(newest.get(ds, 0), int(created))
        count[ds] = count.get(ds, 0) + 1
    for ds in sorted(newest):
        m.add("zfs_replica_newest_snapshot_timestamp_seconds", newest[ds], {"dataset": ds})
        m.add("zfs_replica_snapshots", count[ds], {"dataset": ds})


def collect_replication_tasks(m):
    res = run(["midclt", "call", "replication.query"])
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip())
    for task in json.loads(res.stdout):
        labels = {"task": task.get("name", task.get("id"))}
        state = task.get("state") or {}
        m.add("truenas_replication_task_info", 1,
              dict(labels, state=state.get("state", "UNKNOWN"),
                   enabled=str(bool(task.get("enabled"))).lower(),
                   auto=str(bool(task.get("auto"))).lower()))
        when = (state.get("datetime") or {}).get("$date")
        if when:
            m.add("truenas_replication_task_last_run_timestamp_seconds", when // 1000, labels)


def sata_disks():
    res = run(["lsblk", "-J", "-d", "-o", "NAME,TYPE,TRAN,SERIAL"])
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip())
    return [d for d in json.loads(res.stdout)["blockdevices"]
            if d.get("type") == "disk" and d.get("tran") == "sata"]


def collect_smart(m):
    disks = sata_disks()
    if not disks:
        raise RuntimeError("no SATA disks found")
    failures = 0
    for d in disks:
        dev = f"/dev/{d['name']}"
        # smartctl's exit code is a bitmask that is non-zero for "disk has logged
        # errors" too, so judge by whether the JSON parses, not by the exit code.
        res = run(["smartctl", "-a", "-j", dev])
        try:
            data = json.loads(res.stdout)
        except ValueError:
            data = {}
        if "smart_status" not in data:  # e.g. not root, or the device refused
            failures += 1
            continue
        labels = {"device": d["name"], "serial": d.get("serial") or data.get("serial_number", "")}
        passed = (data.get("smart_status") or {}).get("passed")
        if passed is not None:
            m.add("smart_health_passed", int(bool(passed)), labels)
        for attr in (data.get("ata_smart_attributes") or {}).get("table", []):
            if attr.get("id") in SMART_ATTRS:
                m.add("smart_attribute_raw", (attr.get("raw") or {}).get("value"),
                      dict(labels, attribute=SMART_ATTRS[attr["id"]]))
        power_on = (data.get("power_on_time") or {}).get("hours")
        m.add("smart_power_on_hours", power_on, labels)
        tests = ((data.get("ata_smart_self_test_log") or {}).get("standard") or {}).get("table") or []
        if tests:
            last = tests[0]  # newest first
            m.add("smart_selftest_last_passed", int(bool((last.get("status") or {}).get("passed"))),
                  dict(labels, type=(last.get("type") or {}).get("string", "unknown")))
            if power_on is not None and last.get("lifetime_hours") is not None:
                m.add("smart_selftest_last_age_hours", max(0, power_on - last["lifetime_hours"]), labels)
        running = (data.get("ata_smart_data") or {}).get("self_test", {}).get("status", {})
        m.add("smart_selftest_in_progress", int("remaining_percent" in running), labels)
    if failures == len(disks):
        raise RuntimeError("smartctl returned no data for any disk")


def start_tests(kind):
    rc = 0
    for d in sata_disks():
        res = run(["smartctl", "-t", kind, f"/dev/{d['name']}"])
        ok = "Testing has begun" in res.stdout or "has begun" in res.stdout
        print(f"{d['name']}: {'started' if ok else 'FAILED'} {kind} self-test",
              file=sys.stdout if ok else sys.stderr)
        rc |= 0 if ok else 1
    return rc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start-test", choices=["short", "long"])
    ap.add_argument("--stdout", action="store_true", help="print metrics instead of writing the file")
    args = ap.parse_args()
    if os.geteuid() != 0 and not args.stdout:
        sys.exit("run as root")
    if args.start_test:
        sys.exit(start_tests(args.start_test))

    m = Metrics()
    for name, fn in (("replicas", collect_replicas), ("replication_tasks", collect_replication_tasks),
                     ("smart", collect_smart)):
        try:
            fn(m)
            ok = 1
        except Exception as exc:  # one broken collector must not hide the others
            print(f"{name}: {exc}", file=sys.stderr)
            ok = 0
        m.add("backup_health_collector_ok", ok, {"collector": name})
    m.add("backup_health_last_run_timestamp_seconds", int(time.time()))

    text = m.render()
    if args.stdout or not TEXTFILE_DIR:
        sys.stdout.write(text)
        return
    path = os.path.join(TEXTFILE_DIR, OUT_NAME)
    with open(path + ".tmp", "w") as fh:
        fh.write(text)
    os.chmod(path + ".tmp", 0o644)
    os.replace(path + ".tmp", path)


if __name__ == "__main__":
    main()
