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

## PR4100 fan curve

The PR4100's case fan is driven by a microcontroller on an internal serial
port, which TrueNAS doesn't know about. Left alone it holds the fan at 80%.
`files/pr4100-fan-curve.py` runs every minute as root from a TrueNAS cron job.
It reads the disk temperatures from the kernel's `drivetemp` sensors and sets
the fan from a step table with hysteresis:

| Hottest disk | Fan |
| -- | -- |
| ≤ 40°C | 40% |
| ≤ 43°C | 55% |
| ≤ 46°C | 75% |
| above | 100% |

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

## Access

The modules connect as the admin user from the encrypted group vars, without
`become`, which is enough for `midclt` middleware calls. If a call is refused, re-run with
`--become --ask-become-pass`.
