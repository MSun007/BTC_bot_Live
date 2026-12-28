# Deploy Larry from GitHub Actions (no PC, no key file)

`.github/workflows/deploy-larry.yml` runs the same steps as the release
READMEs (`deploy/paper-*/README.md`, `deploy/dashboard-*/README.md`), but on a
GitHub runner instead of the owner's PC.

## Why this is safe

- **No stored key.** GitHub hands the run a short-lived OIDC token; Google
  swaps it for a ~1 hour credential for `larry-deployer`. Nothing to leak.
- **Only this repo, only main, only the `larry-deploy` environment.** The
  Workload Identity provider checks the numeric repo id, owner id, ref and
  environment, so forks and pull requests get nothing (this repo is public).
- **Owner approves every run.** The environment has a required reviewer, so a
  run pauses until the owner taps *Approve* in the GitHub app. That includes
  runs Claude starts.
- **Narrow permissions.** `larry-deployer` can: SSH with sudo into
  `larry-paper` only (through IAP), push to the `cloud-run-source-deploy`
  registry, deploy `perp-bot-dashboard` only, and read compute metadata. It
  cannot touch billing, IAM, other VMs or services, or the live exchange keys.

## One-time setup (about 10 minutes, owner)

1. From a machine with `gcloud` signed in as the project owner:
   `python deploy/github-actions/setup_gcp.py` (dry run, prints every change),
   then `python deploy/github-actions/setup_gcp.py --apply`.
2. GitHub > Settings > Environments > New environment `larry-deploy`:
   required reviewer = yourself, "Prevent self-review" off, deployment
   branches = `main` only.
3. GitHub > Settings > Secrets and variables > Actions > **Variables**: add
   `GCP_WIF_PROVIDER` and `GCP_DEPLOY_SA` with the values the script printed.

## Deploying from the phone

In the GitHub app open the repo > Actions > Deploy Larry > Run workflow, pick
the target and folder, then approve the pending deployment (the run pauses
until you do). Claude can prepare the release folder and tell you what to
enter; the cloud workspace cannot start the workflow itself.

| target | inputs | does |
|---|---|---|
| `paper` | `release_dir` (+ `allow_open`) | builds the package, copies it to the VM, runs that release's `deploy.py` |
| `dashboard` | `release_dir` | layers that Dockerfile on the serving image, deploys with no traffic at the `preview` tag |
| `promote-dashboard` | `revision` | sends 100% of traffic to that revision (also the rollback) |

## Undo everything

```sh
gcloud iam workload-identity-pools delete github --location global --project btc-bot-v1-live
gcloud iam service-accounts delete larry-deployer@btc-bot-v1-live.iam.gserviceaccount.com --project btc-bot-v1-live
gcloud compute firewall-rules delete allow-iap-ssh-larry-paper --project btc-bot-v1-live
```
Then delete the `larry-deploy` environment in GitHub.

## Read-only monitor (`Larry monitor` workflow)

`.github/workflows/larry-monitor.yml` runs `monitoring/larry_monitor.py`
daily at about 6:35 PM New York time, again Mondays at about 7:50 AM, and on
demand. It uses its own identity, `larry-monitor@`, which can only read objects
in the paper bucket, through a separate Workload Identity pool,
`github-monitor`, that trusts only that workflow file on main. A fired alert
fails the run, so GitHub emails you. One-time setup:
`python deploy/github-actions/setup_monitor_gcp.py --apply`. The undo steps are
in that script's docstring. The repository is public, so the run logs and
summaries (paper equity, trades, alerts) are public too.
