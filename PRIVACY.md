# Privacy policy

kx is a command-line tool for Kaggle work. It has no hosted collection service, analytics or tracking.
The local store holds the ledger and files. Actions you choose can send information to other services.

- **Git.** `kx push` publishes competition records to `kx/log` on your Git remote. They include commands,
  run configuration, author and machine names, scores, notes, tasks, findings, submissions, budget use
  and file manifests. The environment summary includes the Python executable path, hostname and GPU
  details when available. Anyone with repository access may read the history.
  Corrections append new records. Prior versions remain in Git. Use a private repo and keep secrets out of
  recorded fields.
- **File storage.** `kx pin` records your selection locally. With shared storage configured, `kx push` uploads
  selected files, finished runs' logs, progress, curves, logged tables and copies of submitted files.
  Use `kx push --no-files` to skip all file uploads and leave new pins local. Check file contents, permissions and competition
  rules before sharing. The destination controls access. Deleting a local copy leaves the shared copy in place.
- **Google Drive.** You can configure rclone with your own Google app, including the app shown as
  “kx rclone” on Google's sign-in page. Its intended scope is `drive.file`. The app uses the files it creates
  for sharing between your machines. rclone keeps its sign-in token in your local configuration.
  Your own remote may have a different scope. kx uses the configured remote to copy files in both directions.
- **Existing v3 shares.** Until a project's first Git history exchange, `kx sync` can still transfer logs and
  run records through the `share` folder configured on that machine.
- **Job handoff.** The run record contains the executor nickname, project and run identity, code and data
  versions, launch time, rate, timeout and result. `--publish` sends all pending ledger records to Git with
  file uploads disabled. SSH addresses, options and credentials are excluded from the receipt. An explicit
  `kx remote attach` uses that machine's own SSH configuration to verify the receipt on the executor.
- **Execution hosts.** SSH and Colab receive the job, code, any probe patch, environment instructions, data
  and selected inputs. kx brings results back to the workspace. A Colab connection uses a separate Google OAuth
  login for the Colab API. The refresh token stays in the local kx configuration. The runtime receives no
  rclone configuration from kx. Treat any variables you add to a host's `env` as visible to that host.
- **Replay.** Run records include the relative working directory and the names, identities and checksums of
  recorded inputs. Full package inventories and probe archives stay in the local store unless explicitly
  shared. A probe can include untracked files. Review them before pinning or promoting. Only replay trusted
  code. A local replay can access your files and credentials just like a local `kx exec`.
- **Predictions.** Git records metric and protocol names, aggregate and per-fold scores, fold names, output
  column names, row counts, digests and blend membership. Prediction CSVs contain row IDs, targets, folds
  and model outputs. Review these before pinning `predictions/`. A remote ensemble receives the selected
  CSVs and manifests. The dashboard reads local files for previews. A saved blend can create a submission
  candidate locally. Actual submission and sharing of submitted files follow the existing Kaggle workflow.
- **Other services.** Kaggle actions use your Kaggle credentials. Configured workers use their harness providers.
  If enabled, ntfy receives notice text, which can include task, run or submission names and pending requests.

You can revoke a Google app in [Google account permissions](https://myaccount.google.com/permissions).
Existing files in your Drive remain under your control. Manage access to the repo and other destinations separately.

For questions, [open an issue](https://github.com/AmedeoBiolatti/kx/issues).
