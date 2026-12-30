# TrueNAS config as code

Ansible for the TrueNAS boxes, using the
[`arensb.truenas`](https://arensb.github.io/truenas/) collection. Its modules
run on the box and drive the TrueNAS middleware through `midclt` over SSH, not
the REST API, which TrueNAS has deprecated.

## Layout

| Path | Contents |
| -- | -- |
| `inventory/hosts.yml` | Host names only |
| `inventory/group_vars/truenas_servers.yml` | Shared policy: snapshot tiers (schedule, lifetime, naming-schema prefix) |
| `inventory/group_vars/truenas_servers.sops.yml` | **Fully sops-encrypted.** Shared connection settings (SSH user, port) |
| `inventory/host_vars/<host>.sops.yml` | **Fully sops-encrypted.** Per-host address, dataset list and paths |
| `snapshot-tasks.yml` | Periodic snapshot tasks: one per dataset × tier |
| `fan-curve.yml` | PR4100 fan curve: script plus its cron job, on hosts that set `truenas_fan_curve_dir` |
| `files/pr4100-fan-curve.py` | The fan curve script |
| `files/pr4100-fan-steps.py` | Manual fan sweep: rpm and temperatures per duty step |
| `front-panel.yml` | PR4100 front panel: LCD status screens and buttons, plus the cron job that keeps it running |
| `files/pr4100-panel.py` | The front panel daemon |
| `backup-health.yml` | Backup-box monitoring: metrics script plus its cron jobs, and scheduled SMART self-tests |
| `files/backup-health.py` | Replica freshness, replication task state and SMART health, as node-exporter textfile metrics |
| `node-exporter.yml` | The node-exporter custom app (compose) with TLS and basic auth on `/metrics` |

Addresses, ports, users and dataset names never appear in plaintext in this repo.

Only `*.sops.yml` files are allowed in `inventory/host_vars/`; anything else
there is gitignored.

## Setup

```sh
cd ansible/truenas
ansible-galaxy collection install -r collections/requirements.yml
```

Decryption uses your sops age key (or the PGP key) through the
`community.sops` vars plugin, so nothing is decrypted to disk.

Edit a host's dataset list with `sops inventory/host_vars/<host>.sops.yml`.

## Snapshot tasks

One dataset at a time, dry run first:

```sh
ansible-playbook snapshot-tasks.yml -l truenas -e dataset=<pool/dataset> --check --diff
ansible-playbook snapshot-tasks.yml -l truenas -e dataset=<pool/dataset>
```

- Existing tasks are matched by dataset plus naming-schema prefix (for example
  `^auto-daily-`). Tasks created by hand with the same prefix are adopted and
  updated in place, not duplicated.
- Tasks with any other schema are ignored. The playbook never deletes a task.
- Don't rename a tier prefix once replication uses it: pull replication selects
  snapshots by schema, and a rename breaks the incremental chain.
- **Known limitation:** when the module *updates* an existing task's schedule,
  it sends only the changed schedule fields. Review the `--check` output and
  confirm the task in the UI after any schedule change.
- **Pull replication needs a manual step.** The backup box pulls as a non-root
  user, which needs send permission on each new source dataset. The playbook
  doesn't grant it (it needs root). Run this once per dataset on the source, or
  the first pull fails with `permission denied`:
  `sudo zfs allow -u <pull-user> send <pool/dataset>`

## PR4100 fan curve

The PR4100's case fan is driven by a microcontroller on an internal serial
port, which TrueNAS doesn't know about. Left alone it holds the fan at 80%.
`files/pr4100-fan-curve.py` runs every minute as root from a TrueNAS cron job.
It reads the disk temperatures from the kernel's `drivetemp` sensors and sets
the fan from a step table with hysteresis:

| Hottest disk | Fan |
| -- | -- |
| ≤ 42°C | 20% |
| ≤ 44°C | 35% |
| ≤ 47°C | 60% |
| above | 100% |

It steps down only once the hottest disk is 2°C below the previous step.
`files/pr4100-fan-steps.py` is a manual tool for choosing these numbers: run it
with sudo (pause the fan curve's cron job first) to step the fan through a list
of duty percents and print rpm and temperatures at each.

It falls back to 100% if a disk temperature is missing, the board or CPU runs
hot, the fan stalls, or the controller rejects the command. It needs no network,
so the fan keeps working wherever the box is. With `TEXTFILE_DIR` set, it also
writes metrics (disk temperatures, fan duty and rpm, board and CPU temperature)
for node-exporter's textfile collector.

The script is root-owned and lives on a pool dataset (`truenas_fan_curve_dir`,
encrypted host var) so TrueNAS updates don't remove it. Copying it needs sudo:

```sh
ansible-playbook fan-curve.yml -l truenas_bak --check --diff -K
ansible-playbook fan-curve.yml -l truenas_bak -K
```

`--tags cron` limits a run to the cron job, which needs no sudo. The job is
matched by its description, so a hand-made job with the same description is
adopted rather than duplicated.

## PR4100 front panel

Under WD OS the two buttons beside the LCD cycled through status screens. TrueNAS
doesn't drive the panel, so it shows the controller's "Welcome" text.
`files/pr4100-panel.py` brings it back. Up and down cycle through:

| Screen | Line 1 | Line 2 |
| -- | -- | -- |
| Backups | pull tasks enabled and `FINISHED` (e.g. `Backups 7/7 OK`) | age of the stalest replica's newest snapshot, `STALE` past 36h |
| Host | hostname | IPv4 address |
| Pool | `Local data 1.30TB`: data that lives on this box (the datasets in `truenas_panel_local_datasets`), not replicas. Replaced by `!Pool DEGRADED` or `!Pool 82% full` when the pool is unhealthy or 80%+ full | everything used out of usable space, e.g. `6.93 of 23.1TB` |
| Cooling | hottest disk | fan duty and rpm |
| Uptime | uptime | load average |

A screen with a problem starts with `!`, and after two minutes without a press the
panel returns to the first problem screen (or Backups if all is well). The backlight
comes on with a press and dims after a minute. On shutdown it shows "Shutting down".

It reads the files the fan curve and backup-health already write, plus `zpool`/`zfs
list`; it makes no network calls and doesn't use the middleware. The panel and the
fan share one controller on one serial port, so both take the lock
`/run/pr4100-pmc.lock` around each exchange. If the lock is ever stuck, the fan curve
waits 10 seconds and then goes ahead anyway.

The panel runs as the transient systemd service `pr4100-panel` (restarted on
failure, logs in `journalctl -u pr4100-panel`). A root cron job creates it every
minute if it isn't active, which covers boots. It can't simply fork from cron: TrueNAS
runs cron commands inside its job runner, which doesn't leave background processes
alive. The controller powers up with button interrupts masked (`IMR=00`), so the panel
sets `IMR=FF` at start.

The button codes (`ISR` replies `20…` for up and `40…` for down) come from community
scripts. Check them once with `--probe`, which prints raw replies for 30 seconds while
you press the buttons. Stop the service first (`sudo systemctl stop pr4100-panel`);
cron starts it again within a minute. `--once` prints every screen to stdout without
touching the serial port.

Deploy the fan curve first (it gained the lock), then the panel:

```sh
ansible-playbook fan-curve.yml -l truenas_bak --check --diff -K
ansible-playbook fan-curve.yml -l truenas_bak -K
ansible-playbook front-panel.yml -l truenas_bak --check --diff -K
ansible-playbook front-panel.yml -l truenas_bak -K
```

## Backup health

`files/backup-health.py` runs every 15 minutes as root on the backup box and writes
`backup-health.prom` into the same textfile directory the fan curve uses:

- **Replica freshness:** for each dataset holding pulled snapshots
  (`auto-daily/weekly/monthly-*`), the newest snapshot's creation time and the
  snapshot count.
- **Replication tasks:** each task's state (`FINISHED`, `RUNNING`, `ERROR`…),
  whether it is enabled and scheduled, and when it last ran.
- **SMART** for every SATA disk: the overall verdict, the sector counters that
  predict failure, and the latest self-test's result and age.

Each collector reports `backup_health_collector_ok`, so one failing doesn't hide
the others. The alert rules are in
`fluxcd/clusters/pi/prometheus/prometheusrule-backup-health.yaml`. The main one is
`BackupReplicaStale`: no new snapshot for 36h on any replica, which catches every
way a nightly pull can stop.

TrueNAS 25.10 has no SMART test scheduler, so the same playbook adds cron jobs
that run `backup-health.py --start-test short` (weekly) and `--start-test long`
(monthly).

```sh
ansible-playbook backup-health.yml -l truenas_bak --check --diff -K
ansible-playbook backup-health.yml -l truenas_bak -K
```

Run the script by hand with `--stdout` to print the metrics instead of writing
them (as non-root, the SMART collector reports failure).

## Access

The modules connect as the admin user from the encrypted group vars, without
`become`, which is enough for `midclt` middleware calls. If a call is refused, re-run with
`--become --ask-become-pass`.
