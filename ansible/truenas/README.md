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
| `inventory/host_vars/<host>.sops.yml` | **Fully sops-encrypted.** Per-host address and dataset list |

Addresses, ports, users and dataset names never appear in plaintext in this repo.
| `snapshot-tasks.yml` | Periodic snapshot tasks: one per dataset × tier |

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

## Access

The modules connect as the admin user from the encrypted group vars, without
`become`, which is enough for `midclt` middleware calls. If a call is refused, re-run with
`--become --ask-become-pass`.
