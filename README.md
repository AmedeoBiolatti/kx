# kx

The ledger and Kaggle interface of a competition: runs, scores, tasks, findings and submissions, shared by you, the
agent you talk to in your terminal, background workers, your other machines and the people you work with. kx
records, checks and talks to Kaggle; it never decides what to work on and never runs anything on its own.

```bash
kx             # what happened since you last looked, and what needs you: on a terminal, settle it there
kx status      # what is running, what needs you (with the command that fixes it), results, submissions, budgets
kx context     # what an agent reads first: its task, the reference protocol, best runs, findings, rules
kx dashboard   # the same on a local web page (http://localhost:8765), where you also settle what needs you
```

You do not need to learn the rest: the agent you talk to runs kx for you, and what needs you comes to you
([Working together](#working-together)).

Every command takes `--json`. Exit codes: `0` ok · `1` error (with a `fix:` line) · `2` usage · `3` needs
confirmation · `4` over a budget or Kaggle limit · `5` not comparable · `6` what `kx wait` waited for can no longer
happen.

## Setup

You need git, [uv](https://docs.astral.sh/uv/), the Kaggle CLI logged in (`uv tool install kaggle`, then
`kaggle auth login`). For shared files, use a mounted directory or install rclone on each workspace.

```bash
git clone https://github.com/AmedeoBiolatti/kx && uv tool install --editable kx    # the kx command
mkdir <competition-slug> && cd $_       # one repo per competition
kx init                 # git repo, comp.yaml, docs, code skeleton, pyproject.toml, the ledger, data
uv sync && git add -A && git commit -m init
kx doctor               # Kaggle CLI and login, git, data, docs, the workers' harnesses
```

For work across machines, choose a distinct `name` such as `laptop` in `~/.config/kx/machine.yaml` on each
machine. The default is its hostname. See [Another machine](#another-machine) for Git and optional file storage.
New projects use the ignored `.kx/kx` folder to link the installed kx package. Each clone can keep its own
installation path and share the same `pyproject.toml` and `uv.lock`.
After updating kx with `git pull` in the kx folder, run `kx init --no-data` in each competition repo to refresh
`docs/kx.md` and the skills.

A competition repo then looks like this:

```
<competition-slug>/
├── README.md  AGENTS.md  CLAUDE.md  comp.yaml  pyproject.toml
├── docs/competition.md     the Kaggle pages (kx meta)
├── docs/kx.md              the rules for whoever works here
├── .agents/skills/         kx's skills: explain, catch up, video (.claude/skills/ links to them)
├── src/comp/evaluate.py    the evaluation protocol: the one place a score is defined
├── scripts/                entry points, run with kx exec
├── notebooks/
├── kernel/  or  agent/     what Kaggle runs (code competitions / simulations)
├── data -> .kx/store/data
└── .kx/                    git-ignored: store/ (log/, its cache, runs, artifacts, data) and worktrees/
```

The default store lives under the competition folder. Never run `git clean -x` there. It would delete `.kx/`.
To use another disk on one machine, copy the complete store first, then run `kx init --store /path/to/store --no-data`.
This saves the override in the clone's ignored `.kx/store.json`. Existing `store` paths in `comp.yaml` still work.

On a new clone use `kx init --no-data`. If a ledger unexpectedly goes missing, check the mount and backups
before running `init` again. See [upgrading and recovery](docs/collab.md#upgrading-and-recovery).

## Runs and scores

```python
import kx
PROTOCOL = kx.Protocol("cv5", metric="auc", data=kx.data_version(), folds="v1", noise="cv")

with kx.run("neutral-loss features", config=cfg, seed=0, tags=["algorithm"]) as r:
    r.progress(epoch, total=epochs, loss=loss)
    r.score(mean(fold_scores.values()), PROTOCOL, breakdown=fold_scores)
    r.artifact("submission.csv", src="submission.csv")
```

A run also has `r.step(i, **metrics)` (training curves), `r.log(**metrics)` (summary values), `r.note(text)` and
`r.log_table(name, rows)`; `kx.score(R, value, PROTOCOL)` scores an earlier run, `kx.run_dir(R)` finds its files.

Any other command: `kx exec -H "hypothesis" [--probe] [--gpus 1] -- ./train.sh` (it writes `scores.json` in
`$KX_RUN_DIR`; a tqdm bar becomes its progress). `--detach` returns once the run has started and leaves it running
in its own session (stop it with `kill PID`: it is recorded as failed); then `kx wait R`.

- Scores compare only under the same protocol id (`name@fingerprint`). One protocol is the **reference**
  (`kx protocol use NAME`); `board`, `status` and `context` rank under it.
- Experiments need committed code; `--probe` runs on uncommitted code and saves the patch.
- `kx runs` · `show R` · `board` · `compare A B` · `search WORDS` · `note` · `tag` · `path` · `fetch` · `reap` · `gc`
- Runs are `r0012-fluent-sun`: a number and a name, like wandb's (tasks `T7-quiet-otter`, findings `F3-…`,
  submissions `S5-…`). `r12`, `12` or `fluent-sun` find it.
- Several runs side by side, with what you want of each, instead of code that reads their files:

  ```bash
  kx runs r1133..r1150 --cols score,cv5.se,config.lr,val_auc,summary.json:by_opponent.tusk
  kx compare r1133 r1135 r1137 group:sweep      # each against r1133, one table
  ```

  A column is a score (`score` for the reference protocol, a protocol's name, `cv5.se`, `cv5.breakdown.f0`), the
  config (`config.lr`), a logged metric's latest value, or a path into a JSON file the run wrote (`FILE:PATH`; a
  `.jsonl` file's last record). A run that lacks it shows `–`; a column no run has comes back with the names that
  are there.
- `kx task start T7` links the runs you start to T7 until it is done.
- To compare runs well, put every setting in `config=` and the seed in `seed=`, and log curves with a counter
  beside them (`r.step(i, loss=..., samples=n)`).

### Repeat a result or promote a probe

```bash
kx check r42                       # check this checkout offline
kx check r42 --shared              # check the last fetched Git refs and published files
kx rerun r42                       # preview the command and dependencies
kx rerun r42 --yes                 # new run, linked to r42
kx rerun laptop/r42 --on gpu --detach --yes
kx promote r42                     # preview the branch and untracked files
kx promote r42 --branch features-v2 --yes
```

Rerun restores the original Git commit, probe files and working directory in a disposable worktree. Promotion
commits the restored probe on a new local branch (default `kx/promote/<run>`) and runs it as a clean experiment.
Your checkout and the original run stay in place. The child records its own scores. Review the branch before
pushing or merging it. Normal host restrictions, storage limits and budgets apply.

Review commands and code from other machines before using `--yes`. A worktree isolates Git edits, but a local
command still runs with your permissions. Both commands preview by default (exit 3). Use `--dry-run` for a
preview that exits 0 when feasible. Both support `--json`, `--on HOST`, `--timeout SECONDS` and `--detach`.

For a portable experiment, run a script from the repository, commit `uv.lock`, record the seed and config, and
declare files with `kx exec --needs`. Local calls to `kx.output` during a tracked run also record their inputs.
Ordinary file reads, external services and environment variables are outside this check. Readiness tells you
what can be restored. Compare the new scores to test whether the result holds.
See [moving a run between machines](docs/collab.md#moving-a-run-between-machines).

### Trace evidence

```bash
kx evidence F12                        # the finding, its runs, inputs, scores and submissions
kx evidence laptop/r42 --depth 2       # parents, source models and runs that used this one
kx evidence S5 --json                  # submission and artifact digest back to the model
kx evidence T4                         # the task's runs and findings
```

Each link includes a local name and a permanent reference. An input stays linked to its producer by UID
when another clone assigns it a different number. A run used twice in the same graph appears once, with
both links preserved. The graph shows up to three levels of sources by default. It flags incomplete runs,
probes, missing inputs and findings without a shared validation protocol. The file indicators use size and
the last fetched manifests. Use `kx check R` to verify recorded inputs and `kx predictions R --verify`
to verify its prediction files.

### Out-of-fold predictions and ensembles

Save each model's predictions once. For **out-of-fold** (OOF) predictions, each example must come from a
fold that the model held out during training.
The OOF input needs an ID, fold, target and prediction per row. Optional test data needs an ID and prediction.
Use UTF-8 CSVs, pandas or Polars DataFrames, or iterables of dictionaries. Only the selected columns are saved.

```python
import kx

with kx.run("trees", config={"depth": 7}) as r:
    r.predictions("oof.csv", test="test.csv", metric="auc", protocol="grouped-v2",
                  id_col="customer_id", target_col="churn", prediction_col="probability")
```

You can also attach files to an existing completed run. The defaults are `id,fold,target,prediction`
for OOF and `id,prediction` for test. Pass `--id-col`, `--fold-col`, `--target-col`, `--prediction-col`
and `--test-prediction-col` to map other headers.

```bash
kx predictions r7 --oof trees.csv --test trees_test.csv --metric auc --protocol grouped-v2
kx predictions r8 --oof linear.csv --test linear_test.csv --metric auc --protocol grouped-v2
kx predictions                         # scores, validation versions and file availability
kx ensemble r7 r8 --weights 3 2         # preview 60% trees and 40% linear
kx ensemble r7 r8 --weights 3 2 --yes   # create a new tracked run
```

The preview reports the pooled score, gain against the best single model, per-fold gains and pairwise
Pearson correlations of predictions and residuals. Positive gain means improvement for either metric
direction. A constant series has no defined correlation. Weights must be finite and positive. kx normalizes
them and defaults to equal weights. The default preview returns exit 3. Use `--dry-run` for exit 0.
Trying many blends on the same folds can overfit validation. Confirm the choice on fresh data.

kx aligns rows by ID and checks exact target and fold assignments, the data version, metric and optional
validation scheme. CSV IDs are strings, so `001` stays distinct from `1`. Two runs with test predictions
also need the same test IDs and submission headers. Use `--oof-only` for a validation-only blend.

The computed score gets a separate `oof-<metric>@…` protocol so existing training scores are preserved.
Supported single-output metrics are `rmse`, `mse`, `mae`, `r2`, binary `auc`, `logloss`, `brier` and
`accuracy`. AUC averages ties. Accuracy uses a 0.5 threshold. Log loss clips probabilities at 1e-15
and 1 − 1e-15. A fold with an undefined metric is shown as missing. The overall metric must be defined.
Pooled AUC can differ from every fold's AUC. kx keeps the fold scores in `kx predictions R` for diagnosis
and leaves uncertainty on the pooled score unspecified.

With test data the new run writes `submission.csv` in the first member's original test order, using the
ID and target column names. Override the latter at registration with `--submission-col`. Nothing is
submitted. Use `kx evidence R` to see the members and weights, `kx check R` to verify inputs and
`kx rerun R` to repeat the blend. Saving supports `--on HOST`, `--timeout`, `--detach` and `--publish`.
See [sharing predictions](docs/collab.md#sharing-predictions) before publishing any labels.

## Dashboard

`kx dashboard` serves a local page (Status, Training, Runs, Tasks, Findings, Submissions) over the same data as
`--json`, for every competition on this machine: a picker at the top switches between them. It starts anywhere, and
finds them by itself, best effort: the ones kx has been used in here (it notes each one it opens, in
`~/.cache/kx/projects.json`), the competition folders next to those and next to kx's own checkout, and a quick look
around the current folder and the home folder. `kx dashboard DIR ...` looks in other folders too. A competition that
cannot be opened is listed with why.

In [NextCode](https://github.com/AmedeoBiolatti/nextcode), the dashboard is one native editor tab with the same pages
(Overview, Runs, Training as a wandb-like workspace, Tasks, Findings, Submissions): [nextcode/](nextcode/README.md).

- **Status** shows recent changes, live runs, decisions and sharing. Open **Sharing** to filter files by
  availability, copy commands for missing files and check which pins still need a push. Run links use portable
  references so teammates can open the same evidence even when local numbers differ.
- **Trace evidence** in the run, finding, task and submission drawers opens the linked records. In
  **Training**, select at least two completed models with predictions. Set weights and click **Preview blend**
  to check local files and compare scores. Copy the command to save the blend in the CLI.
- **Training** works like wandb: the runs that log curves on the left (state, when, how long, host, score; filter,
  or order by the curves they share), and the curves of up to 8 shown runs overlaid on the right, grouped by prefix
  (`train/`, `val_`), then their scores with `kx compare`'s verdict against a baseline, metrics, and what differs in
  config and code. x is the step, the time since start, or a counter the runs log (samples, epochs), which lines up
  runs that count steps differently; drag across a chart to zoom (double-click goes back). "Mean of repeats" draws
  runs with the same code, command and config but for the seed as one line with their range shaded ("+N repeats"
  on a run adds them). `#training/compare=r12,r15` links to it; ticking runs in the Runs tab or "Show in Training" on a run
  opens it with them. Different patches and recorded inputs stay separate. **Check replay** in a finished
  run's drawer verifies its files on demand and shows commands for missing pieces.
  Every page and drawer has its own link (`#runs/run=r12`, `#tasks/task=T7`, `#subs/sub=S3`)
  and Back returns to the one before; `1`-`6` switch tabs, `/` filters the page.
- **Runs** works like mlflow: every run with columns of its config keys and reported metrics (pick them under
  Columns), sorted by any column, and any two numbers plotted against each other (a setting against the score).
- Curves come from the whole of `metrics.jsonl`, cut for drawing to the first, last, lowest and highest point of
  each stretch of the run and both sides of every restart (`kx show R --curves` gives the same); a running run's
  chart fetches only what is new, every 5 seconds.

## Explaining the work

kx keeps the facts; explaining them is the agent's job, with three skills `kx init` puts in the repo
(`.agents/skills/` for Codex, linked from `.claude/skills/` for Claude Code). They add no kx commands: they say
which ones to run and how to put the answer together, so what the agent tells you can be checked.

- **kx-explain**: the current solution (or a run, a task, a finding): how it works, how it got there, how sure we
  are, with Mermaid diagrams (lineage, pipeline, what we learned). "Explain our solution", "why is r15 better than
  r12".
- **kx-catch-up**: what happened since a time, and what needs you: "catch me up since Friday".
- **kx-video**: a short narrated explainer in the style of 3Blue1Brown (Manim, an offline Kokoro voice), every
  number from kx: storyboard first, silent drafts whose frames the agent looks at, then voice and a 1080p render.
  It ships a template (a run lineage, scores with error bars, training curves) and needs its own environment
  (Manim with Cairo and Pango; the skill says how, with or without sudo).

Explanations follow the links runs record: a run that builds on another should name it (`parent=`).

## wandb and MLflow

Code that already logs to wandb or MLflow needs no change: under `kx exec` (here or `--on` a host) and inside
`kx.run`, what it logs is recorded in its kx run too.

| the code calls | kx records |
|---|---|
| `wandb.init(config=..., tags=..., notes=...)`, `wandb.config.update` | the run's config (a `seed` in it becomes the run's seed), tags as `wandb_tags`, notes as a note |
| `wandb.log({...})`, `run.log(..., step=)` | curve points: nested dicts as `a/b`, numbers only; without `step`, wandb's own counter (`commit=False` stays on the step) |
| `mlflow.log_param(s)`, autolog's params | the run's config, `"4"` back to `4` |
| `mlflow.log_metric(s)`, autolog's metrics | curve points; MLflow logs a metric without a step at 0, so kx counts that metric's points instead |
| the run's end (`wandb.finish`, `mlflow.end_run`, or the process exiting) | the last value of each metric (and wandb's summary) as the run's metrics; a metric logged once is a metric, not a curve |

wandb is switched off while it is captured (`mode="disabled"`: no service, nothing sent), unless `KX_WANDB=also`.
MLflow keeps its own copy where `MLFLOW_TRACKING_URI` points, and without one in the run's dir (`mlflow.db`, or
`mlruns/` without SQLAlchemy), never in the repo. Images, tables and artifacts stay with the library. `KX_CAPTURE=off`
turns capture off. Each library is an adapter in `kx/capture/` speaking the same four things (config, step, summary,
note): another library is another adapter.

## Remote runs

Run on another machine over SSH. Each clone keeps its own ledger, and the executor can keep working
while your laptop is offline.

```yaml
# ~/.config/kx/hosts.yaml (or comp.yaml hosts:)
lambda: {ssh: ubuntu@203.0.113.7, gpus: 1, usd_per_hour: 1.29}
laptop: {ssh: me@laptop.local}
```

```bash
kx remote check lambda                          # ssh (key auth), rsync, git, uv, bubblewrap, disk, GPU
kx exec --on lambda -H "bigger model" -- python scripts/train.py
kx exec --on lambda --detach -- ...             # returns at once: kx remote follow R · sync · kill R
```

kx sends the run as a job folder (its `run.sh`, the commit's code, a probe's patch), with the kx sources and the data
when the host lacks that version; `run.sh` builds the environment from `uv.lock` (once per lock) and the command runs
in its own session, so a dropped connection does not stop it. The run dir comes back every few seconds (logs,
progress, metrics, files up to 32 MB) and the run is recorded when it ends. Bigger files (checkpoints) stay on the
host: `kx show` and the dashboard list them, and `kx fetch R [PATH ...]` copies them here. On the host there is no
ledger: `kx.run`/`r.score` write files that kx records here.

A host gets the competition's own files, once per data version, and nothing else of the data folder: a run that reads
a derived cache asks for it, `kx exec --on HOST --needs derived/fp-v1 -- ...`, which sends it when missing or
changed. On the host the run is confined with bubblewrap when it has it (`kx remote check` says): everything
read-only, the home hidden, writable only the run's dir, the data's `derived/`, `~/.cache` and a private /tmp
(`confine: false` on a host turns that off).
Ctrl-C stops following, not the run. A paid host charges wall time × `usd_per_hour` to the `cloud_usd` budget.
`kx status` lists remote runs this machine hasn't synced for 30 minutes.

### Start here, finish elsewhere

```bash
# On the laptop
kx exec --on lambda --detach --publish -- python scripts/train.py

# In a second clone with access to the same executor
kx pull
kx jobs --active                      # use the permanent name from the suggested command
kx remote attach laptop/r42 --on lambda
kx remote sync laptop/r42             # one update, or use kx remote follow laptop/r42
kx logs laptop/r42 -n 25
kx push                               # share the result once it finishes
```

`--publish` pushes all pending ledger records as with `kx push --no-files`. If publication fails, retry
that push. The job is already running. A pull alone never connects to an executor. The second clone
uses the host you choose and verifies a receipt before connecting the run to it. `kx jobs`, `kx show`
and the dashboard display the last known state, local logs and the next command. Use `kx remote kill R`
to stop a running job on a connected host. See [job handoff](docs/collab.md#job-handoff) for details.
Older jobs and Colab sessions still need the launching machine.

Your own machines are easiest over Tailscale: on the other one, install Tailscale, log in with your account and run
`sudo tailscale up --ssh`; then here `kx remote add NAME` finds it, checks it, counts its GPUs, adds it to
hosts.yaml and sets it up. It needs neither kx nor a Kaggle login (kx ships what it needs). Set the Tailscale ssh rule
for your own devices to `accept`: in the default
`check` mode it asks for a browser login every 12 h, which kx cannot answer. A Windows machine runs kx inside WSL2:
Tailscale in WSL (`--hostname NAME-wsl`), then `kx remote add NAME-wsl`.

A host's environment has every extra of the project. `torch: cu126` on a host replaces the lock's torch with the
same version from that PyTorch index, in its own environment: for a GPU the lock's build does not cover (Maxwell to
Volta need cu126, whose last release is torch 2.14).

### Colab

A Colab host uses the authenticated Jupyter connection to its runtime. Configure it in
`~/.config/kx/hosts.yaml`. The control machine needs a Google OAuth desktop client with the Colab API enabled.
Put the client JSON in `~/.config/kx/colab-client.json`, set `KX_COLAB_CLIENT_ID` and `KX_COLAB_CLIENT_SECRET`,
or add `oauth: gdrive` to reuse a named rclone profile's own client ID and secret locally.

```yaml
colab: {kind: colab, accelerator: T4, gpus: 1, torch: cu126}
```

```bash
kx remote login colab
kx remote check colab
kx exec --on colab --detach -- python scripts/train.py
kx remote follow r12            # or kx remote sync r12 later
```

kx sends the job and files directly to the runtime. No notebook, Drive token or queue service is needed there.
Keep the launching machine online to maintain the connection. For detached jobs, follow or sync to collect the
result. kx tries to bring **all** files home before releasing the last job's runtime. If space runs out, free
space and retry `kx remote sync R` promptly. Files left on an expiring runtime may be lost.
`kx remote release colab` explicitly deletes the runtime, including any running jobs.

## Another machine

Use one **private Git repo per competition**. Code, configuration and reports travel on your usual branches.
kx publishes the ledger's shared records on a separate `kx/log` branch in the same repo. SQLite, worktrees,
credentials and process controls stay local. Keep `.kx/` and `data/` ignored.

```bash
# Laptop, after committing your code and configuring origin
git push -u origin main
kx push                         # import first, then append this machine's unpublished records

# Desktop, after installing the same kx version
git clone <private-repo-url> competition
cd competition
kx init --no-data               # indexes the fetched history
uv sync                         # install the project's locked dependencies
kx status
kx data                         # original competition files from Kaggle, when needed

# Later on either machine
git pull                        # the next kx command imports newly fetched history
kx                              # what arrived and what needs you
kx status                       # unpublished records, conflicts, pending pins and missing files
git push && kx push             # publish code and evidence
```

A normal `git fetch` that updates `origin/kx/log` is enough too. For a single-branch clone or a history-only
refresh, use `kx pull`. Opening the ledger only reads local Git objects. No hooks are installed.
`git push` by itself publishes code. Run `kx push` to share new records.
`kx sync` still checks Kaggle and `kx remote sync` still collects remote jobs.

`kx brief` includes results that reached this checkout since you last looked, even if they finished days
earlier. `kx brief --mark` acknowledges them here. Use `kx brief --hours 24` to filter by the original event times.

### References across clones

Your v3 IDs such as `r0042-fluent-sun` and their folders stay in place. Both machines can create `r42`
offline. Your `r42` keeps its number and files. If the other run needs a different
local number, kx assigns one and reconnects its evidence, parents, tasks, approvals, scores and submissions by UID.
Use a qualified name to point to a particular original run. Set `name: laptop` in `~/.config/kx/machine.yaml`
or `KX_MACHINE=laptop` before first opening a ledger. The default is the hostname. Each ledger gets a unique suffix.

```bash
kx show laptop/r42
kx finding add "improves fold 3" --evidence laptop/r42 desktop/r42
kx ref r42                      # e.g. laptop~04bd917e58c2/r42, safe to paste into a shared report
kx ref desktop/F7 --json        # local label, short name, permanent name and UID
```

The same syntax works for tasks (`T7`), findings (`F3`) and submissions (`S12`). Ambiguous short names list the
full choices. The dashboard uses permanent links. kx keeps prose exactly as written. Use `--evidence` to link a
finding to runs, and paste the output of `kx ref` into text when you need an unambiguous reference.

In a shared repo, new task branches include the task UID. Push the task branch with Git and publish the task
with `kx push`. After `git fetch` on another machine, `kx spawn` can start from that fetched branch and
`kx task merge laptop/T7` can merge it, even if the task has a different local number.

Independent edits merge automatically. If two people change the same field differently, both versions are
available for review and publishing pauses.

```bash
kx history conflicts
kx history resolve 1 --ours      # or --theirs, after reviewing both versions
kx push
kx history verify                # replay the fetched log in a temporary empty ledger
```

### Sharing large files

Git history works on its own. For models, derived data, training records and submitted files, configure the same
rclone destination on each machine (Google Drive is one option) or point both at a shared directory. Each machine
uses its own credentials. For example, after `rclone config`, add this to `~/.config/kx/machine.yaml`.

```yaml
name: laptop
storage: gdrive:kx
```

```bash
# On the machine with the files
kx pin r42 ckpt/best.pt          # a file or directory relative to the run
kx pin data derived/features     # relative to the competition data folder
kx storage list --pending        # review your explicit selections
kx push                          # upload the files, then publish their manifests in Git

# On the other machine
kx pull
kx status
kx storage list data --missing   # see available paths before downloading
kx storage list laptop/r42
kx fetch laptop/r42 --records    # logs, curves and logged tables
kx fetch laptop/r42 ckpt/best.pt
kx fetch data derived/features
```

`kx pin` hashes local files offline. Keep the originals in place until the push succeeds. If the contents change,
review and pin again. Cancel a pending selection with `kx pin --remove r42 ckpt/best.pt`. This leaves the files intact.

With storage configured, `kx push` also preserves finished runs' logs, curves, tables and exact submitted files.
Review their contents before sharing. `kx push --no-files` publishes records and already uploaded manifests.
Pending pins stay local for a later push. `kx pull` transfers metadata only. kx verifies shared files by SHA-256
and refuses to overwrite different bytes at the destination.

```python
import kx
weights = kx.output("laptop/r42", "ckpt/best.pt")  # local Path, fetched on first use
features = kx.output("data", "derived/features/part-0.parquet")
```

For a remote job, declare inputs up front. The workspace fetches them before starting the runtime and
`kx.output` reads the staged files on the host. After `kx init --no-data`, a job can use pinned features
alone. In that case `kx.data_version()` on the host identifies the selected files by content.

```bash
kx exec --on HOST --needs derived/features --needs laptop/r42:ckpt/best.pt -- python scripts/train.py
```

### Existing projects

On v3, keep the same store. kx rebuilds the SQLite cache from the existing logs on first open. There is no
reimport step. Run `kx backup` before moving anything. Finish jobs queued through a mailbox with the version
that launched them. New jobs use SSH or direct Colab. For a v3 project already using `share`, see the
[upgrade sequence](docs/collab.md#upgrading-and-recovery) before publishing.

`kx export [FILE]` writes a portable archive of logs and local run records. `kx import FILE` reads it.
To upgrade from v2, stop old writers, keep a copy of the full store and run `kx import` on the machine with the
most complete `ledger.sqlite`. The original database stays intact. Runs retain their numbers and gain names.
Review `kx status`, run `kx init --no-data`, commit the refreshed project files and publish from that machine
first. Use `kx pull` on the others.

## Tasks and findings

```bash
kx task add "try dart boosting" --body "..." -p 2 [--depends T3]
kx task start T7                       # yours and current: the runs you start are linked to it
kx exec --task T7 -- ...               # one run for another task (or start its hypothesis with "T7 ...")
kx task relink [--yes]                 # link runs with no task to the task their hypothesis starts with
kx task note T7 "fold 3 still worse"
kx task wait T7 --on run:r12           # parked on run:rN, submission:SN, T3, a command for the person, or text
kx task done T7 --result negative --outcome "dart did not help: -0.002"
kx task merge T7                       # a worker's task: merge its branch into main, remove the worktree

kx finding add "fold 3 leaks through user_id" --evidence r12 r15 --tag data
kx finding withdraw F3 · kx finding supersede F3 --by F7
```

A run is linked to the task it is for: a worker's, the one its branch is for, the one its hypothesis starts with
("T7 ..."), or else the one you started last that is still active (a run linked to none while several are active
says so). Evidence must be runs that have ended: a running one is refused (`kx wait rN` first, or `--partial`,
which the finding then says), a failed one is accepted with a note. `kx status` lists, one line each kind: tasks
active for over 3 days with nothing new, findings whose evidence failed after they were written, and protocols that
got 3 or more versions in 7 days (run settings put in the spec split scores into groups that do not compare; a run
scored under a version other than its name's most-scored one gets a note saying so, and so does its result line).

## Working together

The person's part is to steer, to decide, and to judge results; the agents do the rest, kx included. So what needs
the person comes to them in a form they can answer without commands, wherever they are:

- **A brief.** `kx brief` (and `kx` alone) says what happened since you last looked: the runs that ended and what
  they came to, a new best, tasks finished with their outcome, findings, submissions sent and scored, workers that
  ended, what was spent. Then what needs you. `kx init` adds a Claude Code SessionStart hook (`kx brief --hook` in
  `.claude/settings.json`), so each session with your agent starts from it; "last looked" (kept per machine) moves
  when you see it there, run `kx` on a terminal, or press Got it on the dashboard.
- **Decisions, chores and advice.** Each item of "needs you" says whose it is (`who` in `--json`): a *decision* is
  yours (send what a worker asked for, answer its question, merge its branch, retry it), a *chore* is bookkeeping
  anyone may do, your agent included (`kx reap`, `kx remote sync`, `kx sync`), *advice* is worth knowing. Each
  comes with the actions that settle it.
- **One step per decision.** A worker that may not send parks its task on the command
  (`kx task wait T7 --on "kx submit r41 ... --yes"`), or on a question (`--on "person: 5 or 10 folds?"`).
  `kx approve T7` shows the command's own preview; `kx approve T7 --yes` runs it as you; `kx answer T7 "..."`
  replies (to a command: it is not run, and why). `--resume` then starts the worker that asked again. Running the
  command yourself settles the task too. Afterwards the task can go on (a submission leaves it waiting on its
  score), and `kx status` offers to resume it with that worker.
- **Anywhere.** The dashboard's Status tab and the NextCode panel show each decision with its buttons: Send…
  (the preview, then Send, "then resume it with sonnet-1"), Decline… or Answer… (a field), Merge, Resume with,
  Do them for the chores. On a terminal, `kx` walks you through them one by one. Or tell your agent ("send it").
  The page runs only these actions (`kx.views.actions.allowed`), with the token it was served.
- **Notices.** kx tells you when something needs you, when it records it: a worker's request or failure, a task
  it finished, a new best, a submission scored. Each thing once, several in one notice, never on a timer. On by
  default as a desktop notification where one can be shown; for a phone, [ntfy](https://ntfy.sh):

  ```yaml
  # ~/.config/kx/machine.yaml
  notify:
    ntfy: https://ntfy.sh/a-long-random-topic   # the ntfy app subscribed to it; or your own ntfy server
    desktop: true                               # notify-send / macOS
    command: [my-notifier]                      # anything else: gets the title and the text
  ```

  `kx notify --test` tries each; `notify: false` or `KX_NOTIFY=off` turns them off.
- **Steering.** A note on a run or a task (the dashboard's note box, or `kx note R` / `kx task note T`) reaches the
  next agent: `kx context` lists the person's latest notes. New tasks and "give it to a worker" are on the
  dashboard too.

## Kaggle

`kx submit R -m "..." --why "..." --expect "..."` builds an immutable artifact, smoke-tests it, checks slots,
duplicates and (rl) the ladder, and shows a preview; `--yes` sends it. `kx kernel push R` and `kx dataset push R PATH`
work the same way. `kx sync` fetches results and a leaderboard snapshot
(only what changed goes into the log); `kx subs` lists submissions with today's slots, counted from everyone's (and the
ladder, simulations); `kx subs S12` shows one with its games.

A dataset kx uploads carries `kx-dataset.json` (its run). `kx kernel push` refuses while an attached dataset kx uploaded
is still processing on Kaggle (the kernel would get its previous version), and fills `"__KX_PUSH__"` in the kernel
code with `{"run", "git_sha", "datasets": {ref: run}}`, so the kernel can check it got the right data.

A worker (`KX_AGENT` set) does not send: with `--yes` kx refuses (exit 3) and prints the command. The worker records
it with `kx task wait T7 --on "kx submit ... --yes"`; you get a notice and approve it in one step
(`kx approve T7 --yes`, Send on the dashboard), or say why not.

## Waiting

`kx wait TARGET ...` blocks until what it names has happened, and also when it can no longer happen; an agent runs it
in the background and is woken when it exits, instead of polling.

```bash
kx exec --detach -H "bigger model" -- python scripts/train.py      # r12 started in the background
kx wait r12                                  # it ended: exit 0 done, 6 failed
kx wait r12 --until 'val_auc>=0.91'          # a metric it logs reached a value (or a score: cv5>=0.9, score>=0.9)
kx wait r12 --until 'val_auc>=0.91' --until 'loss>5'      # any one of them
kx submit r12 -m "..." --yes && kx wait S4   # scored on Kaggle: exit 0, with the public score; 6 if it errored
kx kernel push r12 --yes && kx wait kernel:r12            # the pushed kernel version completed
kx wait r12 S4                               # the first of them
kx wait --all group:sweep                    # every run of kx exec --group sweep (or --all r12 r13 ...)
```

A run that ended says what it came to, so there is nothing to ask afterwards: its score, its rank under the reference
protocol, and `kx compare`'s verdict against its parent (`--parent`) or else the best other run:

```
r0042 done
  cv5@3fa1 0.8134 ±0.0021 · #2 of 41 · vs r0012 (best): -0.0031, z=-1.20 ≈ within noise
```

`kx exec` ends with the same line.

Exit 0 when it happened (with `--all`: all of them). Exit 6 when it can no longer happen: the run failed, ended without reaching `--until`
(kx says the last values, or which metrics it does log), lost its process, or went `--stall` minutes (default 30)
without progress, metrics or output; or the submission or kernel errored. Exit 1 after `--timeout` minutes
(default 120), with where each target is (a run's progress and ETA, its latest metrics, the last line it printed)
and the same command to wait again: a look at a long run is `kx wait R --timeout 20`, not reading its files. Each
check reads the state afresh, so a wait keeps nothing: rerun
it after a timeout or a lost session and it answers at once if it has already happened. Remote runs are copied back
on each check (`kx remote sync`). Kaggle is asked at most once a minute, backing off to every 5 minutes, and not when
anyone (another wait, `kx sync`) has just asked. A harness that cannot run a command in the background and wake
the agent when it exits (Codex) runs the wait in the foreground with a long `--timeout`: kx returns as soon as the
run ends, fails or stalls, so there is nothing to gain from short sleeps between looks. With no target, `kx wait` blocks until a worker ends or something new
needs you.

## Workers

```yaml
# comp.yaml
workers:
  codex-1: {harness: codex, model: gpt-6-luna, effort: medium, memory: 5G, cpus: 8}
  sonnet-1: {harness: claude, model: sonnet, memory: 5G}
max_workers: 2
```

`kx spawn T7 -w codex-1` creates the task's worktree, writes `.kx/context.md` and starts the harness in the background
with `KX_AGENT=codex-1`, inside a systemd scope when `memory`/`cpus` are set (an out-of-memory program is killed, not
the agent). Tokens are charged to the budget as they stream and the worker is stopped at its cap. When it ends, kx
commits what it left uncommitted and reopens the task if it was not finished. Nothing is retried automatically.

`kx workers [--all] [--show ID]` · `kx stop ID` · `kx wait` (block until a worker ends or something needs you).
Workers start inside bubblewrap: they, and anything they run, may write only the competition (its repo,
worktrees and store), their own state (`~/.claude`, `~/.codex`), caches and a private /tmp; logins they never need
(rclone, gh, cloud CLIs) are hidden. `confine: false` in a worker's entry opts out (not on a workspace). Codex's own
sandbox hides the GPU: give GPU work to Claude workers. A worker entry's `argv:` replaces its harness's command
line.

A machine's role, in `~/.config/kx/machine.yaml`: `role: both` (the default), `workspace` (people and agents
think here; no project code runs: `kx exec` and `kx.run` go to an executor, `default_host: NAME` picks it; the
submission smoke test runs sandboxed), or `executor`. See [docs/collab.md](docs/collab.md) for where this is going.

## Budgets

```yaml
budgets:
  submissions_per_day: 3
  kaggle_gpu_hours_per_week: 25     # kernel pushes with a GPU (submission.kernel_gpu_hours each, default 1)
  gpu_hours_per_day: 12             # local: kx exec --gpus N, wall time × N
  cloud_usd_per_week: 50            # kx exec --on a host with usd_per_hour
  tokens_per_day: 30000000          # all workers together
  workers:
    codex-1: {tokens_per_day: 10000000}
```

Caps are checked before the action; over one, the action is refused with when it frees up (exit 4): wait, or raise
the cap. `kx budget` shows usage.

comp.yaml is shared by everyone, so each cap counts what its metric is paid from: submissions the team's (Kaggle's
team slots), `kaggle_gpu_hours`, `tokens` and `cloud_usd` a person's (all their machines with the same `user:` in
machine.yaml), `gpu_hours` this machine's GPUs. `budgets: {scope: {tokens: team}}` changes one. A worker's own cap
(`budgets.workers`) counts that worker on this machine. Other machines' usage counts once their records arrive.

## Where runs happen, where files live

Rules of the project, in comp.yaml (so they hold on every machine that works on it):

```yaml
runs:
  on: [colab, lambda]     # only these hosts: kx exec without --on uses the first, other hosts and this machine refuse
storage:
  keep: here              # remote runs leave nothing on their host
  max_gb: 200             # the store here: runs, artifacts, data, backups
```

`runs.on` refuses (exit 4) a run anywhere else: `kx exec --on` another host, a local `kx exec`, a script calling
`kx.run(...)` here. `storage.keep: here` changes how a remote run ends: every file comes back, files over 32 MB
too. Once kx has checked that all of them are here whole, it deletes the host's copy.
If the host is unreachable or the local store is full, `kx show` lists the files left on the host.
The next `kx remote sync R` tries again.
`storage.max_gb` refuses (exit 4) a new run, `kx fetch` and `kx data` once the store would go over it, naming the
largest runs. `kx budget` shows `store: 143 / 200 GB`; `kx status` says when it is nearly full.

`kx gc` previews which run outputs it can delete locally and on the execution host. By default it selects runs
tagged `discarded` and failed runs older than seven days. Use `--failed-days` to change the cutoff or name the
runs explicitly. Pass `--yes` to delete the outputs. Workers cannot confirm deletion.

kx keeps the ledger, scores, notes, curves, logged tables and the end of each log. It protects the best run,
runs with pending pins, and runs used for submissions, kernel pushes or dataset pushes.

Like the rest of kx these rules guard against mistakes: a command run without kx is not stopped.

## Develop

```bash
uv run pytest
```

```
src/kx/
  __init__.py   the Python API competition code imports (kx.run, kx.Protocol, ...)
  ledger/       config, logs and SQLite cache, portable IDs, Git history, file storage and imports
  runs/         kx.run, kx exec, protocols, compare, progress and curves, run objects
  capture/      what code logs to wandb / MLflow, recorded in its run (one adapter per library, an import hook)
  remote/       SSH and direct Colab hosts, run.sh, kx exec --on, copy-back and recording
  board/        tasks and findings; decide: what waits on the person (kx approve, kx answer)
  kaggle/       the Kaggle CLI client, competition pages, data, submissions, kernels, ladder
  guard/        actors, budgets, the project's rules (runs.on, storage), the gate on actions that leave the machine
  workers/      spawn (launch, stop, liveness), runner (the run loop), streams (harness output)
  sandbox.py    machine roles (workspace, executor) and the bubblewrap sandbox workers run in
  wait.py       what kx wait waits for: runs (ended, --until, stalled), submissions, kernel versions
  views/        kx status / kx context / kx brief, the actions on what needs the person, the dashboard and its
                NextCode panel, text rendering
  notify.py     notices to the person (desktop, ntfy, a command) when kx records something that needs them
  setup/        kx init (scaffold, docs/kx.md template)
  cli/          main.py (parser, dispatch) and one module of commands per area above
tests/          one file per area
nextcode/       the NextCode extension: kx.wasm starts `kx nextcode panel`, which draws the panel (views/nextcode/)
```

[Sharing a competition](docs/collab.md) describes the log format, storage and recovery.
[The original design](docs/v2.md) describes the move from the v1 autopilot to a ledger.

## Privacy

Use a private competition repo. Everyone who can read it can also read the published history, including
commands, configuration and notes. Review files before uploading them. [PRIVACY.md](PRIVACY.md) describes
what kx sends to Git, storage, execution hosts, Kaggle and other configured services.
