# Deploy paper-20261219-alpha with a fresh $10,000 paper account

Run these from a machine with `gcloud` signed in to `btc-bot-v1-live`, from the repository root.

```sh
python deploy/paper-20261219-alpha/build_package.py /tmp/paper-20261219-alpha.tar.gz
# prints: <sha256> /tmp/paper-20261219-alpha.tar.gz
gcloud compute scp /tmp/paper-20261219-alpha.tar.gz deploy/paper-20261219-alpha/deploy.py \
  larry-paper:/tmp/ --zone us-west1-b --project btc-bot-v1-live
gcloud compute ssh larry-paper --zone us-west1-b --project btc-bot-v1-live -- \
  sudo /opt/larry-paper/venv/bin/python /tmp/deploy.py \
  --package /tmp/paper-20261219-alpha.tar.gz --sha256 <sha256>
```

The script stops if the Sept. 26 account holds an open position. Rerun it once
the account is flat, or add `--allow-open` to leave that position in the
archived account.

After it prints the deployment record, open the dashboard. Check for the PAPER
label, a new inception time and $10,000 equity. Then update
`LARRY_PAPER/CURRENT_RELEASE.json` and `DEPLOYMENT_RECORD.md` in the owner's
workspace.

**Rollback.** Stop `larry-paper.service`, delete
`/etc/systemd/system/larry-paper.service.d/81-paper-20261219-alpha.conf`, and
copy `archive/paper-10k-20260926-final/paper_snapshot.json` back to the bucket
root. Then run `systemctl daemon-reload` and start the service. That brings
back the Nov 26 ladder release on the Sept. 26 account. The new account's
database stays at `/var/lib/larry-paper/paper-10k-20261219.sqlite3`.
