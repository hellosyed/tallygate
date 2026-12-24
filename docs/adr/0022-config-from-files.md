# 0022. Config from a directory of files

- Status: accepted
- Date: 2026-12-25

## Context

Some teams keep their config in git and deploy it with tools such as Argo CD. For them the gateway should read the same [config documents](../reference/config-documents.md) from a mounted directory, and the console should not let anyone change what the files say.

A snapshot cannot be built from the files alone ([ADR 0021](0021-config-snapshots.md)). The documents have no gateway keys, which are secrets made by the admin API and shown once, and every key belongs to a project that is a row in the store. Keys also refer to the projects of other keys through rotation, and limits and budgets apply to keys by prefix. Two sources for one snapshot would need two sets of rules for every reference between them.

## Decision

The control plane loads the directory into the store, and builds snapshots from the store as always.

### What is read

- `TALLYGATE_CONTROLPLANE_CONFIG_DIR` turns file mode on. Every `.yaml` and `.yml` file under it is read, in order of path. Names that start with a dot are skipped, because Kubernetes mounts a ConfigMap through hidden `..data` directories.
- A directory that is missing, or has no documents, is refused rather than loaded. A wrong path or a volume mounted late would otherwise delete the whole config.
- Links to files and directories are followed. A name ending in `.yaml` that is not a readable file, or a directory that cannot be read, stops the read: a document left out would be deleted.
- The whole set of files is read twice, and the read is refused if the two differ, so files that are being replaced cannot be half seen. The next check tries again. The fingerprint and the documents come from the same bytes.
- Each document is checked as the admin API checks it. A key twice in one mapping, or a kind and name twice in the directory, is refused, and the error names both places.
- A Credential names where its secret is, `valueFrom: {env: ...}` or `{file: ...}`. The control plane reads it there when it loads the files. A trailing line break is dropped.
- `AlertSink` documents are read and checked, and then skipped with a warning: nothing uses alert sinks yet.

### How it is loaded

- One load is one transaction: everything in the directory is applied, or nothing is.
- A load starts by locking the organisation's row with `FOR NO KEY UPDATE`, so two loads never run at once. The lock still lets other changes add rows that refer to the organisation, such as a revoked key's audit event, while a load runs.
- Each change goes through the same code as the admin API. A provider's URL is checked against the gateway's address rules, a deployment needs its provider, and so on. Every change writes the same audit event, with `system` as the actor.
- What is the same in the store and in the files is left alone: no new version, and no audit event. Only what differs is checked again, so a reload does not repeat the address lookups of providers that did not change. A credential's secret is compared with the stored one, which is decrypted to compare. It is encrypted again only when it differs, so a reload with the same secret changes no snapshot. A stored secret that cannot be decrypted, because its key-encryption key is gone, is encrypted again from the file.
- Creates and updates go in the order that references need: teams, projects, credentials, providers, deployments, routes, policies, rate limits, budgets. Deletes go in the reverse order.
- After the commit, gateways are told, as after any change.

### Deleting

- What the directory no longer has is deleted from the store, kind by kind, as the admin API would delete it. Something that still refers to it stops the load.
- Gateway keys are not in the files. A project that is gone from the files but still has keys stops the load. Revoked keys count, because they stay in the store for the record, so a project that ever had a key can only go with prune. The error names the project, its active and revoked keys, and the prune setting.
- `TALLYGATE_CONTROLPLANE_CONFIG_PRUNE=true` deletes those keys first, each with its own audit event, and then the project. A key that a limit or budget still names stops the load. It is off by default, because a deleted key cannot be brought back.

### When

- **At start**, the control plane loads the directory, then checks it every 10 seconds, or `TALLYGATE_CONTROLPLANE_CONFIG_POLL_SECONDS`. It loads it again when the files, or the secret files they name, have changed since the last load that worked.
- **A load that fails** is logged as an error, and tried again at every check until it works, because what stopped it may clear without a change to the files, such as a database outage or a key that blocked a deletion. The store keeps what it had, and gateways keep serving their snapshot.
- **The control plane serves even when no load has worked yet**, including at start. The nine kinds stay read-only all the same. So a bad commit and a restart never leave nobody able to revoke a key through the admin API.
- **Before bootstrap** there is no organisation to load into. The control plane waits, and loads at the first check after bootstrap.

### The admin API in file mode

- Creating, changing or deleting the nine kinds the documents have is refused with `409 managed_by_files`. Those kinds are teams, projects, credentials, providers, deployments, routes, policies, rate limits and budgets.
- Reading them works as before.
- Gateway keys, team members, users, admin tokens and the organisation are not in the files, so they are managed through the admin API in both modes.

## Consequences

- Snapshots, their signatures and their versions do not depend on where the config came from. A gateway cannot tell the two modes apart.
- The audit log shows every change the files made, as changes by `system`.
- The files must name only secrets the control plane can read. Gateways never see the files.
- Removing a project from the files is safe by default: keys are only deleted when prune is on.
- Going from file mode back to the admin API needs no migration: the store already has everything. Going the other way, the first load deletes whatever the files do not have.
- A team that is removed from the files takes its members and admin tokens with it, as deleting it through the admin API does, though neither is in the files.
- Whoever can write to the directory has an admin's power: the files choose which secrets the control plane reads and where providers send them. Protect the directory, and the repository it comes from, as you would an admin account.
