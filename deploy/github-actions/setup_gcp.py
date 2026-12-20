"""One-time setup so GitHub Actions can deploy Larry without a key file.

Run once from a machine where gcloud is signed in as the project owner
(works on Windows, macOS and Linux; only needs Python 3 and gcloud).
It creates a deploy-only service account and lets ONLY this repository's
`larry-deploy` environment, on main, borrow it through Workload Identity
Federation. No JSON key is created or stored anywhere.

    python deploy/github-actions/setup_gcp.py           # dry run: prints, changes nothing
    python deploy/github-actions/setup_gcp.py --apply   # makes the changes

Safe to rerun: steps whose resource already exists are skipped.
"""
import os
import shutil
import subprocess
import sys

PROJECT = "btc-bot-v1-live"
REPO_ID = "1157989039"   # numeric ids survive a rename, names do not
OWNER_ID = "125475358"
ENVIRONMENT = "larry-deploy"
VM, VM_ZONE = "larry-paper", "us-west1-b"
RUN_SERVICE, RUN_REGION = "perp-bot-dashboard", "us-east1"
AR_REPO = "cloud-run-source-deploy"
SA_NAME, POOL, PROVIDER = "larry-deployer", "github", "btc-bot-live"
FIREWALL, NET_TAG = "allow-iap-ssh-larry-paper", "larry-paper-iap"
SA = f"{SA_NAME}@{PROJECT}.iam.gserviceaccount.com"

APPLY = "--apply" in sys.argv
GCLOUD = os.environ.get("GCLOUD") or shutil.which("gcloud") or shutil.which("gcloud.cmd")
if not GCLOUD:
    sys.exit("gcloud not found; set GCLOUD to its full path")


def read(*args):
    """Read-only gcloud call; returns stdout or '' on failure."""
    r = subprocess.run([GCLOUD, *args, "--project", PROJECT], capture_output=True, text=True, check=False)
    return r.stdout.strip() if r.returncode == 0 else ""


def change(*args):
    cmd = [GCLOUD, *args, "--project", PROJECT, "--quiet"]
    print("  CHANGE: gcloud " + " ".join(args))
    if APPLY:
        subprocess.run(cmd, check=True)


def skip(what):
    print(f"  ok (already there): {what}")


project_number = read("projects", "describe", PROJECT, "--format=value(projectNumber)")
if not project_number:
    sys.exit(f"Cannot read project {PROJECT}; is gcloud signed in as its owner?")
vm_sa = read("compute", "instances", "describe", VM, "--zone", VM_ZONE,
             "--format=value(serviceAccounts[0].email)")
run_sa = read("run", "services", "describe", RUN_SERVICE, "--region", RUN_REGION,
              "--format=value(spec.template.spec.serviceAccountName)") \
    or f"{project_number}-compute@developer.gserviceaccount.com"
oslogin = read("compute", "instances", "describe", VM, "--zone", VM_ZONE,
               "--format=value(metadata.items.enable-oslogin)")
tags = read("compute", "instances", "describe", VM, "--zone", VM_ZONE, "--format=value(tags.items)")
print(f"Project {PROJECT} ({project_number})")
print(f"VM service account: {vm_sa or 'none'} | dashboard runtime SA: {run_sa} | "
      f"enable-oslogin: {oslogin or 'unset'} | VM tags: {tags or 'none'}")
print("DRY RUN, nothing will change.\n" if not APPLY else "APPLYING.\n")

print("0. APIs and OS Login on the paper VM")
change("services", "enable", "iamcredentials.googleapis.com", "sts.googleapis.com", "iap.googleapis.com")
if oslogin.lower() != "true":
    # Needed so the runner can SSH as its service account. The owner's own
    # `gcloud compute ssh` keeps working: gcloud switches to OS Login itself.
    change("compute", "instances", "add-metadata", VM, "--zone", VM_ZONE, "--metadata", "enable-oslogin=TRUE")
else:
    skip("OS Login on")

print("1. Deploy service account")
if read("iam", "service-accounts", "describe", SA):
    skip(SA)
else:
    change("iam", "service-accounts", "create", SA_NAME, "--display-name", "Larry deploys from GitHub Actions")

print("2. Workload Identity: trust only this repo id, owner, main, and the larry-deploy environment")
if read("iam", "workload-identity-pools", "describe", POOL, "--location", "global"):
    skip(f"pool {POOL}")
else:
    change("iam", "workload-identity-pools", "create", POOL, "--location", "global", "--display-name", "GitHub Actions")
if read("iam", "workload-identity-pools", "providers", "describe", PROVIDER, "--location", "global",
        "--workload-identity-pool", POOL):
    skip(f"provider {PROVIDER}")
else:
    change("iam", "workload-identity-pools", "providers", "create-oidc", PROVIDER, "--location", "global",
           "--workload-identity-pool", POOL, "--issuer-uri", "https://token.actions.githubusercontent.com",
           "--attribute-mapping", "google.subject=assertion.sub,attribute.repository_id=assertion.repository_id,"
           "attribute.environment=assertion.environment,attribute.ref=assertion.ref",
           "--attribute-condition", f"assertion.repository_id=='{REPO_ID}' && assertion.repository_owner_id=='{OWNER_ID}'"
           f" && assertion.environment=='{ENVIRONMENT}' && assertion.ref=='refs/heads/main'")
principal = (f"principalSet://iam.googleapis.com/projects/{project_number}/locations/global/"
             f"workloadIdentityPools/{POOL}/attribute.repository_id/{REPO_ID}")
change("iam", "service-accounts", "add-iam-policy-binding", SA, "--role", "roles/iam.workloadIdentityUser",
       "--member", principal)

member = f"serviceAccount:{SA}"
print("3. Paper VM: SSH with sudo on larry-paper only, through IAP")
change("projects", "add-iam-policy-binding", PROJECT, "--member", member, "--role", "roles/compute.viewer",
       "--condition", "None")
change("compute", "instances", "add-iam-policy-binding", VM, "--zone", VM_ZONE, "--member", member,
       "--role", "roles/compute.osAdminLogin")
# gcloud cannot grant the IAP tunnel role per VM, so grant it on the project for
# port 22 only. That alone opens no VM: logging in still needs osAdminLogin,
# which the deployer has on larry-paper only.
change("projects", "add-iam-policy-binding", PROJECT, "--member", member,
       "--role", "roles/iap.tunnelResourceAccessor",
       "--condition", "expression=destination.port == 22,title=iap-ssh-only")
if vm_sa:
    change("iam", "service-accounts", "add-iam-policy-binding", vm_sa, "--member", member,
           "--role", "roles/iam.serviceAccountUser")
if read("compute", "firewall-rules", "describe", FIREWALL):
    skip(f"firewall {FIREWALL}")
else:
    # IAP reaches the VM from Google's 35.235.240.0/20 range on port 22 only.
    change("compute", "firewall-rules", "create", FIREWALL, "--direction", "INGRESS", "--allow", "tcp:22",
           "--source-ranges", "35.235.240.0/20", "--target-tags", NET_TAG)
if NET_TAG in tags.split(";"):
    skip(f"VM tag {NET_TAG}")
else:
    change("compute", "instances", "add-tags", VM, "--zone", VM_ZONE, "--tags", NET_TAG)

print("4. Dashboard: push to the one registry, deploy the one Cloud Run service")
change("artifacts", "repositories", "add-iam-policy-binding", AR_REPO, "--location", RUN_REGION,
       "--member", member, "--role", "roles/artifactregistry.writer")
change("run", "services", "add-iam-policy-binding", RUN_SERVICE, "--region", RUN_REGION,
       "--member", member, "--role", "roles/run.developer")
change("iam", "service-accounts", "add-iam-policy-binding", run_sa, "--member", member,
       "--role", "roles/iam.serviceAccountUser")

print("\nGitHub repository VARIABLES to add (not secrets, they are not sensitive):")
print(f"  GCP_WIF_PROVIDER = projects/{project_number}/locations/global/workloadIdentityPools/{POOL}/providers/{PROVIDER}")
print(f"  GCP_DEPLOY_SA    = {SA}")
print(f"Then create the GitHub environment '{ENVIRONMENT}' with yourself as required reviewer, main branch only.")
if not APPLY:
    print("\n(dry run: nothing changed; rerun with --apply)")
