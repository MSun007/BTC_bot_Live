"""One-time setup so the `Larry monitor` workflow can READ the paper bucket.

Run once from a machine where gcloud is signed in as the project owner:

    python deploy/github-actions/setup_monitor_gcp.py           # dry run: prints, changes nothing
    python deploy/github-actions/setup_monitor_gcp.py --apply   # makes the changes

It creates a service account that can only read objects in the paper bucket,
and a SEPARATE Workload Identity pool that trusts only
.github/workflows/larry-monitor.yml on main of this repository. A separate pool
matters: the deploy account trusts every token from the `github` pool with this
repository's id, so a monitor provider there would let the monitor deploy.
No key is created. Safe to rerun.

Undo:
    gcloud iam workload-identity-pools delete github-monitor --location global --project btc-bot-v1-live
    gcloud storage buckets remove-iam-policy-binding gs://larry-paper-10k-20260926-btc-bot-v1-live \
        --member serviceAccount:larry-monitor@btc-bot-v1-live.iam.gserviceaccount.com --role roles/storage.objectViewer
    gcloud iam service-accounts delete larry-monitor@btc-bot-v1-live.iam.gserviceaccount.com --project btc-bot-v1-live
"""
import os
import shutil
import subprocess
import sys

PROJECT = "btc-bot-v1-live"
REPO_ID = "1157989039"
OWNER_ID = "125475358"
WORKFLOW = "MSun007/BTC_bot_Live/.github/workflows/larry-monitor.yml@refs/heads/main"
BUCKET = "larry-paper-10k-20260926-btc-bot-v1-live"
SA_NAME, POOL, PROVIDER = "larry-monitor", "github-monitor", "larry-monitor"
SA = f"{SA_NAME}@{PROJECT}.iam.gserviceaccount.com"

APPLY = "--apply" in sys.argv
GCLOUD = os.environ.get("GCLOUD") or shutil.which("gcloud") or shutil.which("gcloud.cmd")
if not GCLOUD:
    sys.exit("gcloud not found; set GCLOUD to its full path")


def read(*args):
    r = subprocess.run([GCLOUD, *args, "--project", PROJECT], capture_output=True, text=True, check=False)
    return r.stdout.strip() if r.returncode == 0 else ""


def change(*args):
    print("  CHANGE: gcloud " + " ".join(args))
    if APPLY:
        subprocess.run([GCLOUD, *args, "--project", PROJECT, "--quiet"], check=True)


def skip(what):
    print(f"  ok (already there): {what}")


project_number = read("projects", "describe", PROJECT, "--format=value(projectNumber)")
if not project_number:
    sys.exit(f"Cannot read project {PROJECT}; is gcloud signed in as its owner?")
print(f"Project {PROJECT} ({project_number})")
print("DRY RUN, nothing will change.\n" if not APPLY else "APPLYING.\n")

print("1. Read-only monitor service account")
if read("iam", "service-accounts", "describe", SA):
    skip(SA)
else:
    change("iam", "service-accounts", "create", SA_NAME, "--display-name", "Larry monitor (read-only, GitHub Actions)")

print("2. Its own Workload Identity pool, trusting only larry-monitor.yml on main")
if read("iam", "workload-identity-pools", "describe", POOL, "--location", "global"):
    skip(f"pool {POOL}")
else:
    change("iam", "workload-identity-pools", "create", POOL, "--location", "global",
           "--display-name", "GitHub Actions monitor")
if read("iam", "workload-identity-pools", "providers", "describe", PROVIDER, "--location", "global",
        "--workload-identity-pool", POOL):
    skip(f"provider {PROVIDER}")
else:
    change("iam", "workload-identity-pools", "providers", "create-oidc", PROVIDER, "--location", "global",
           "--workload-identity-pool", POOL, "--issuer-uri", "https://token.actions.githubusercontent.com",
           "--attribute-mapping", "google.subject=assertion.sub,attribute.repository_id=assertion.repository_id",
           "--attribute-condition", f"assertion.repository_id=='{REPO_ID}' && assertion.repository_owner_id=='{OWNER_ID}'"
           f" && assertion.ref=='refs/heads/main' && assertion.job_workflow_ref=='{WORKFLOW}'")
principal = (f"principalSet://iam.googleapis.com/projects/{project_number}/locations/global/"
             f"workloadIdentityPools/{POOL}/attribute.repository_id/{REPO_ID}")
change("iam", "service-accounts", "add-iam-policy-binding", SA, "--role", "roles/iam.workloadIdentityUser",
       "--member", principal)

print("3. Read objects in the paper bucket, nothing else")
change("storage", "buckets", "add-iam-policy-binding", f"gs://{BUCKET}",
       "--member", f"serviceAccount:{SA}", "--role", "roles/storage.objectViewer")

print(f"\nThe workflow expects provider projects/{project_number}/locations/global/"
      f"workloadIdentityPools/{POOL}/providers/{PROVIDER} and account {SA}.")
if not APPLY:
    print("\n(dry run: nothing changed; rerun with --apply)")
