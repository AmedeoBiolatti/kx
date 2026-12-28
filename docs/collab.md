# Sharing a competition across machines

Use the [setup and command examples](../README.md#another-machine) to get started. Each machine has a separate
clone and store. Worktrees of a single clone keep using the same store. Never point two machines at a live SQLite
file in a synced folder. If the clone needs a different disk, pass `--store /local/project/path` to `kx init`.
The override stays in the clone's ignored `.kx/store.json`. It also works for repos with an older `store:` path
in `comp.yaml`. Copy the complete store first if you are moving an existing installation.

New projects use `kx = { path = ".kx/kx", editable = true }` under `[tool.uv.sources]`. `kx init --no-data`
creates the ignored links to the local package. Task worktrees and executors set these up too. Older projects
keep their existing configuration. To replace a machine-specific source path, change just that entry, rerun
`kx init --no-data` and `uv lock`, and commit `pyproject.toml` and `uv.lock` together.

```mermaid
flowchart LR
    A["Laptop · v3 logs and local cache"]
    B["Desktop · v3 logs and local cache"]
    G[("Private Git repo<br/>code branches and kx/log")]
    F[("Shared files<br/>Drive, bucket or directory")]
    E["SSH or Colab runtime"]
    A <-->|code and records| G
    B <-->|code and records| G
    A <-->|selected files| F
    B <-->|selected files| F
    A <-->|job and results| E
```

## What moves

| Source | Contents | How it gets there |
|---|---|---|
| Code branches | Code, reports, `comp.yaml`, lockfile | Ordinary Git commits and pushes |
| `kx/log` | Runs, scores, protocols, selected reference, tags, notes, findings, tasks, submissions, receipts, budgets, file manifests | `kx push` |
| File storage | Explicitly pinned files, plus logs, progress, curves, tables and exact submissions when configured | `kx push` |
| Kaggle | Competition files and live results | `kx data` and `kx sync` |
| Each machine | Unpublished changes, local numbers, backups, job controls, process state, worktrees, worker transcripts and credentials | Remain in the local setup |

Push the code used by an experiment too. A Git commit ID in a record cannot recreate unpushed code. A probe's
uncommitted patch stays local unless explicitly pinned. Avoid credentials in commands, configuration, logs or notes.
Use a trusted private remote. Anyone who can read the repo can read the history branch.

## How a merge works

- Each checkout chooses a Git identity once, such as `laptop~04bd917e58c2`. Set `KX_MACHINE` or `name` in
  `~/.config/kx/machine.yaml` beforehand for a memorable prefix. Copying the store also copies this identity. Start fresh with `kx init` on a second machine.
- A local number is a label. A run, task, finding or submission has a UID and its original writer and number.
  The existing v3 ID and directory stay local. Bare `r42` is local. `laptop/r42` names the laptop's original run if unambiguous. `kx ref r42`
  gives the full, portable spelling. The Python run object exposes `r.name`, `r.uid` and `r.permanent`.
- On import, kx assigns numbers to all new objects first. It reuses original numbers when available and reserves
  existing labels and run directories. Then it reconnects the links by UID in a single SQLite transaction.
  `kx pull --json` returns the permanent name and local label for each reassignment in `assigned`.
  A finding can refer to any number of runs from any machines. A submission discovered independently on Kaggle
  can be matched with its provenance. A process started by another writer is never reaped locally.
- kx translates typed waits and supported approval targets, including the run in `kx submit -m "try 2" r42`.
  An approval it cannot safely bind becomes a request for manual review. Notes, finding text, command messages
  and filenames stay exactly as written. Link findings with `--evidence` and use full names from `kx ref` in prose.
- A publish appends immutable batches at `events/<writer>/<sequence>-<sha256>.jsonl` on an orphan branch.
  Each batch records changed values and tag removals. kx uses a temporary Git index and a normal fast-forward
  push. If another workspace publishes first, kx imports the new tip and retries. No force pushes, hook installs,
  code branch switches or rebases. `KX_GIT_REMOTE` defaults to `origin`.
- New task branches in shared projects end in `-kx-<uid>`. Fetch code branches with ordinary Git. When
  starting a worktree kx looks up an existing local branch first, then a fetched one for that UID. A renamed
  task or a different number on the receiving machine still resolves to the same branch.
- Each store remembers its last shared values. A three-way merge combines independent edits, including concurrent
  notes. Incompatible edits to a field or lifecycle state appear in `kx history conflicts` with both versions.
  Use `kx history resolve ID --ours` or `--theirs` for the whole record, then edit if needed and run `kx push`.
  Locally unresolved task conflicts block `kx approve`. A history push never sends an approval to Kaggle.
- After `git fetch` or `git pull` updates the tracking ref, the next kx command imports it offline. `kx pull`
  explicitly fetches only the log. Single-branch clones should use it. If you have shallow history, fetch the
  missing ancestry before importing newer batches. Avoid editing, deleting or rebasing `kx/log`.
- Each checkout remembers when imported events arrived. `kx brief` includes those arrivals since the current
  person last looked, even if a different command imported them. `kx brief --hours N` uses event times.
  Arrival times and read positions stay local.

## Files

`kx pin` records a file's name, size and digest locally. For directories it selects the files present at that moment.
Fetch files left on an executor before pinning them. Keep the selected files in place until the push succeeds.
`kx gc` protects runs with pending pins. Check the selection with `kx storage list --pending` and cancel a pending
selection with `kx pin --remove R PATH`. Canceling leaves published copies and local files intact.
The pending list covers your explicit selections. With storage configured, the next ordinary push also
includes finished run records and submitted files, even if you canceled an explicit pin for one of them.

`kx push` checks the selected bytes and uploads them before publishing their manifests. If local contents or the
shared version changed, review both versions before pinning again. Use `kx push --no-files` for a metadata-only
push. Already uploaded manifests still travel with the records. Pending selections stay private until a later push.

Choose a storage root that every participating machine can read and write. kx checks `KX_STORAGE`, the local
`machine.yaml` key `storage` (legacy `share` is accepted), then `storage.remote` in `comp.yaml`.
Use an absolute directory such as `/mnt/shared/kx` or an rclone destination such as `gdrive:kx`. Different local
names may point to the same storage. Keep credentials outside the repo. Configure Drive with the same app and
account on each machine when using app-restricted access. Changing the destination does not move existing blobs.

Objects live under `<root>/<slug>/blobs/sha256/<first two digits>/<digest>`. One digest can back several paths.
The log contains relative names, sizes, digests and run UIDs. It contains no file contents. A fetch can reuse
a verified local file with the same digest, even offline. kx checks downloaded bytes before installing them and
refuses to overwrite a different file or follow a symlink. An entire directory can be pinned or fetched at once.
To replace a changed derived file, move the old local copy aside before fetching the new version.

`kx status` summarizes unpublished changes, conflicts, pending pins and files missing here. Its JSON response
includes history details in `sharing` and estimates of availability by path and size in `sharing.storage`.
`kx storage list [R|data] [--missing]` lists paths, sizes and permanent names offline. `kx fetch`, `kx.output`,
remote job inputs and submission builds use the same file lookup. kx checks local bytes first, then looks for
a verified duplicate, shared storage, or a copy on the original executor. A digest mismatch stops the fetch.
`kx fetch R --records` retrieves just the run records. With multiple submissions of the same filename, select
the desired snapshot by its `<sha256>/<name>` path from `kx show R`. The workspace can stage pinned data
for an executor with `--needs derived/features` or `--needs laptop/r42:ckpt/best.pt`. The workspace records
the named model's digest. Remote jobs use `kx.data_dir()` or `kx.output` for the staged files. Credentials stay on the
workspace. `kx gc` does not delete shared objects.

## Job handoff

An SSH job started with kx 3.4 or newer gets a receipt in the run record and a matching file on the
executor. The permanent run name works even when both machines have an `r42`. Use the full name printed by
`kx jobs` when two writers have the same nickname.

1. Launch with `kx exec --on gpu --detach --publish -- ...`. The same options work for
   `kx rerun R --yes` and `kx promote R --yes`. You can also publish later with `kx push --no-files`.
   Push your code branch separately if another machine will need it for a rerun.
2. On another machine, run `kx pull` and `kx jobs --active`. An **elsewhere** job has no local connection.
   Run `kx remote attach R --on HOST` with a trusted SSH host configured here. The alias may differ, but
   it must point at the same executor and job directory. kx checks the original ID, project and receipt.
3. Use `kx remote sync R` for one update, or `kx remote follow R` to wait. Ctrl-C leaves the job running.
   `kx logs R --stream stderr -n 50` reads only the local copy. A stale or unreachable job may still be
   working. Retry the sync before deciding to launch a replacement. If the original launch was uncertain,
   do this on the first machine before retrying.
4. Once collected, run `kx push` to share results. The launch rate determines the charge. Two machines
   collecting the same completed execution record its cost and notes once. Only the launching clone applies
   automatic host cleanup for `storage.keep: here`. Use `kx remote sync R` there to finish cleanup.

The receipt holds the host nickname, project and run identity, code and data versions, start time, rate
and timeout. Connection details stay in the local host configuration and ignored run directory. Anyone
with the receipt **and** access to that SSH account can collect or stop the job. Restrict both accordingly.
Colab sessions and jobs launched before 3.4 can only be collected by their original controller.

## Sharing predictions

`kx push` shares summaries in Git. Prediction rows live in the run's `predictions/` directory.
The OOF CSV includes **IDs and target labels**. Check competition rules and file permissions first.
Each member's directory includes the canonical data and a small manifest used during replay.

```bash
# Original clone, after recording two models with r.predictions(...)
git push
kx predictions r7 --verify
kx predictions r8 --verify
kx pin r7 predictions
kx pin r8 predictions
kx push

# Other clone
git fetch
kx pull
kx predictions
kx fetch laptop/r7 predictions
kx fetch laptop/r8 predictions
kx ensemble laptop/r7 laptop/r8 --weights 2 1 --dry-run
kx ensemble laptop/r7 laptop/r8 --weights 2 1 --yes
```

A preview reads local files only. Saving a blend can fetch missing inputs and checks their recorded
hashes. The new run has its own ID, a replay recipe and a prediction set. To share the resulting rows,
pin its `predictions` directory too. Pin `submission.csv` separately to share an unsubmitted candidate.
For OOF-only work, you can pin just `predictions/kx-v1.json` and `predictions/oof.csv` and use
`--oof-only`. When a large output is still on an executor, fetch it there through the connected clone
before pinning. Never treat a missing copy in a fresh clone as permission to replace a recorded input.

Use `kx evidence F12` to trace a finding to the blend and its members. The record includes checksums
and exact validation versions. The preview checks IDs and fold assignments, but cannot tell whether
the training code actually held out those examples.

## Moving a run between machines

Suppose a probe on the laptop used another run's model and a directory of derived features.

```bash
kx exec --probe --needs r7:model.pt --needs derived/features -- python scripts/train.py  # r42
kx check r42
git push                         # publish the branch containing the base commit
kx pin r7 model.pt
kx pin data derived/features
kx pin r42 code                  # review the patch and untracked files before sharing
kx storage list --pending
kx push
kx check r42 --shared
```

On the other machine, get the code, log and matching Kaggle data. Review the recorded command and any probe
files before running them. Use `kx fetch laptop/r42 code` to inspect the probe locally.

```bash
git fetch
kx pull
kx check laptop/r42
kx rerun laptop/r42 --dry-run
kx rerun laptop/r42 --yes
```

`kx check` hashes local probe files and recorded inputs without downloading anything. It checks the Kaggle
manifest and file sizes. Use `--needs` for an exact byte check of a specific data file. In JSON, `ready`
means the recorded dependencies are present here. `fetchable` also accepts missing files with matching
published manifests. `shared` checks the run record, remote code branches and file manifests against the last
fetched Git state. It cannot confirm live storage access. `--shared` uses that result for the exit status.
Refresh refs with `git fetch` before relying on it. Run `kx history verify` separately to verify the whole log.

With `--yes`, kx fetches missing published inputs and verifies them before launching the command. An input
read as `kx.output("r7", "model.pt")` still uses the original run's UID even if the second machine has its own
`r7`. Keep using permanent names in new scripts and prose. A changed input blocks the run. Recover the exact
file from the original machine or a backup. Pin outputs you want to inspect or reuse separately.

Local replay builds an isolated environment with `uv sync --frozen` when the restored project contains
both `uv.lock` and `pyproject.toml`. Without a lock, it uses the usual project Python. Executors use their normal
Python or uv setup. The current kx installation, accelerator, drivers, host settings and external data can
affect the result. A recorded seed documents how the script ran. Your training code controls the random generators.
Commands launched from stdin or a notebook may have no reusable entry point. Prefer a repository script.

Earlier v3 runs keep their existing IDs and files. kx can check their commit and saved patch ID. It warns
when the working directory or input list is unknown and assumes the repo root and no declared inputs.
Recover missing patches from the original store. A patch ID alone cannot reconstruct uncommitted code.

## Upgrading and recovery

### Existing v3 projects

1. Finish any queued mailbox jobs and collect results with the kx version that launched them. For future jobs,
   use an independent clone, SSH or direct Colab. Change old Colab hosts with `launch: colab` to `kind: colab`.
2. Pause writers and back up each complete store, including `log/`, `runs/`, `artifacts/` and `data/`. The
   smaller `kx backup` archive protects the log. It does not contain all your models and datasets.
3. If you already share v3 logs through `share`, run `kx sync --ledger` on each machine and once more on the
   publishing machine **before** the first Git exchange. Keep a distinct machine name on each. Skip this step
   for projects that have only local logs.
4. For projects predating Git sharing, upgrade all writers to kx 3.2 or newer together.
   Keep the same project folder. On first open, kx rebuilds `cache.sqlite` from
   `log/<user>@<machine>.jsonl`. Old log lines stay intact. The same legacy entries get the same UIDs on
   each machine. Existing v3 names, run folders, notes, tasks and findings remain valid.
   Older kx versions will refuse the newer cache format.
5. Check `kx status`, push the code to a trusted private remote and run `kx push` there. On existing peers run
   `kx pull`, check `kx history conflicts` and publish any remaining local records and files with `kx push`.
   For a new clone use `kx init --no-data` and `kx pull`.
6. Once a checkout has a Git history tip, `kx sync` checks Kaggle and stops exchanging v3 logs through rclone.
   The old `share` key still supplies file storage. Change it to `storage` when all projects using it have
   switched. Keep your original backups until you have verified the shared history and files.

### Checking and restoring history

- `kx history verify` replays the fetched branch into a temporary empty ledger and checks every portable
  record and link. Fetch a model on another machine to check its bytes too.
- Keep the entire store together. `sharing.sqlite` tracks the Git merge base, conflicts, arrivals, writer ID
  and pending pins. `labels.json` remembers local numbers at the last successful import or publish.
  `cache.sqlite` can be rebuilt from the logs. Worker state and other cache-only details need a local backup.
- To recover published history, initialize a separate fresh clone. Preserve the old store until you have
  recovered any unpublished work. `kx export` and `kx import FILE` transfer v3 archives offline.
  `kx history import FILE` is an alias for the same importer. For a v2 store, use `kx import` before publishing.
- If the remote history needs repair, `kx backup` still runs. `KX_AUTO_IMPORT=0 kx status` lets you inspect
  local state while the fetched branch is repaired.

## Limits

Git reconciles records after the fact. Two offline machines can both claim a task or use the last budget
or submission slot. Check for conflicts before acting on shared decisions. Keep runtime access on the
launching machine so it can collect and publish results. Each clone needs its own store.
