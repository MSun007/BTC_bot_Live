#!/usr/bin/env bash
# One-time setup so GitHub Actions can deploy Larry without a key file.
# Run it once from a machine where gcloud is signed in as the project owner.
# It creates a deploy-only service account and lets ONLY this repository's
# `larry-deploy` environment (on main) borrow it, through Workload Identity
# Federation. No JSON key is created or stored anywhere.
#
# Usage: bash deploy/github-actions/setup_gcp.sh            (prints, changes nothing)
#        bash deploy/github-actions/setup_gcp.sh --apply    (makes the changes)
set -euo pipefail

PROJECT=btc-bot-v1-live
REPO=MSun007/BTC_bot_Live
REPO_ID=1157989039            # numeric ids survive a rename, names do not
OWNER_ID=125475358
ENVIRONMENT=larry-deploy
VM=larry-paper
VM_ZONE=us-west1-b
RUN_SERVICE=perp-bot-dashboard
RUN_REGION=us-east1
AR_REPO=cloud-run-source-deploy
SA_NAME=larry-deployer
POOL=github
PROVIDER=btc-bot-live

SA="$SA_NAME@$PROJECT.iam.gserviceaccount.com"
APPLY=false; [[ "${1:-}" == "--apply" ]] && APPLY=true
run() { echo "+ $*"; if $APPLY; then "$@"; fi; }

PROJECT_NUMBER=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')
VM_SA=$(gcloud compute instances describe "$VM" --zone "$VM_ZONE" --project "$PROJECT" \
  --format='value(serviceAccounts[0].email)')
RUN_SA=$(gcloud run services describe "$RUN_SERVICE" --region "$RUN_REGION" --project "$PROJECT" \
  --format='value(spec.template.spec.serviceAccountName)')
[[ -z "$RUN_SA" ]] && RUN_SA="$PROJECT_NUMBER-compute@developer.gserviceaccount.com"
OSLOGIN=$(gcloud compute instances describe "$VM" --zone "$VM_ZONE" --project "$PROJECT" \
  --format='value(metadata.items[enable-oslogin])')
echo "VM service account: ${VM_SA:-none}   dashboard runtime SA: $RUN_SA   enable-oslogin: ${OSLOGIN:-unset}"
if [[ "${OSLOGIN,,}" != "true" ]]; then
  echo "NOTE: OS Login is off on $VM. The workflow needs it, so this script turns it on for that VM only."
  echo "      Your own 'gcloud compute ssh' keeps working (gcloud switches to OS Login automatically)."
  run gcloud compute instances add-metadata "$VM" --zone "$VM_ZONE" --project "$PROJECT" \
    --metadata enable-oslogin=TRUE
fi

run gcloud services enable iamcredentials.googleapis.com sts.googleapis.com iap.googleapis.com --project "$PROJECT"

# 1. The deploy service account. It gets nothing at project level except read-only compute.
run gcloud iam service-accounts create "$SA_NAME" --project "$PROJECT" \
  --display-name "Larry deploys from GitHub Actions"

# 2. Workload Identity pool + provider that trusts only this repo, this environment, main.
run gcloud iam workload-identity-pools create "$POOL" --project "$PROJECT" --location global \
  --display-name "GitHub Actions"
run gcloud iam workload-identity-pools providers create-oidc "$PROVIDER" --project "$PROJECT" \
  --location global --workload-identity-pool "$POOL" \
  --issuer-uri "https://token.actions.githubusercontent.com" \
  --attribute-mapping "google.subject=assertion.sub,attribute.repository_id=assertion.repository_id,attribute.environment=assertion.environment,attribute.ref=assertion.ref" \
  --attribute-condition "assertion.repository_id=='$REPO_ID' && assertion.repository_owner_id=='$OWNER_ID' && assertion.environment=='$ENVIRONMENT' && assertion.ref=='refs/heads/main'"
run gcloud iam service-accounts add-iam-policy-binding "$SA" --project "$PROJECT" \
  --role roles/iam.workloadIdentityUser \
  --member "principalSet://iam.googleapis.com/projects/$PROJECT_NUMBER/locations/global/workloadIdentityPools/$POOL/attribute.repository_id/$REPO_ID"

# 3. Paper VM: SSH with sudo on this one VM only, through IAP.
run gcloud projects add-iam-policy-binding "$PROJECT" --member "serviceAccount:$SA" \
  --role roles/compute.viewer --condition None
run gcloud compute instances add-iam-policy-binding "$VM" --zone "$VM_ZONE" --project "$PROJECT" \
  --member "serviceAccount:$SA" --role roles/compute.osAdminLogin
run gcloud compute instances add-iam-policy-binding "$VM" --zone "$VM_ZONE" --project "$PROJECT" \
  --member "serviceAccount:$SA" --role roles/iap.tunnelResourceAccessor
if [[ -n "$VM_SA" ]]; then
  run gcloud iam service-accounts add-iam-policy-binding "$VM_SA" --project "$PROJECT" \
    --member "serviceAccount:$SA" --role roles/iam.serviceAccountUser
fi
# IAP reaches the VM from Google's 35.235.240.0/20 range on port 22.
run gcloud compute firewall-rules create allow-iap-ssh-larry-paper --project "$PROJECT" \
  --direction INGRESS --allow tcp:22 --source-ranges 35.235.240.0/20 --target-tags larry-paper-iap
run gcloud compute instances add-tags "$VM" --zone "$VM_ZONE" --project "$PROJECT" --tags larry-paper-iap

# 4. Dashboard: push images to the one Artifact Registry repo, deploy the one Cloud Run service.
run gcloud artifacts repositories add-iam-policy-binding "$AR_REPO" --location "$RUN_REGION" \
  --project "$PROJECT" --member "serviceAccount:$SA" --role roles/artifactregistry.writer
run gcloud run services add-iam-policy-binding "$RUN_SERVICE" --region "$RUN_REGION" \
  --project "$PROJECT" --member "serviceAccount:$SA" --role roles/run.developer
run gcloud iam service-accounts add-iam-policy-binding "$RUN_SA" --project "$PROJECT" \
  --member "serviceAccount:$SA" --role roles/iam.serviceAccountUser

echo
echo "Set these as GitHub repository VARIABLES (not secrets, they are not sensitive):"
echo "  GCP_WIF_PROVIDER = projects/$PROJECT_NUMBER/locations/global/workloadIdentityPools/$POOL/providers/$PROVIDER"
echo "  GCP_DEPLOY_SA    = $SA"
echo "Then create the GitHub environment '$ENVIRONMENT' with yourself as required reviewer, main branch only."
$APPLY || echo "(dry run: nothing changed; rerun with --apply)"
