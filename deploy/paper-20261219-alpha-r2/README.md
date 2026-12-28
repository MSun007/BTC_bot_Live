# Deploy paper-20261219-alpha-r2 (code-only, keeps the Dec 19 account)

Preferred: GitHub > Actions > Deploy Larry > Run workflow on `main` with
target `paper` and release_dir `paper-20261219-alpha-r2`, then approve the
`larry-deploy` environment.

By hand, from a machine with `gcloud` signed in to `btc-bot-v1-live`, from the repository root:

```sh
python deploy/paper-20261219-alpha-r2/build_package.py /tmp/paper-20261219-alpha-r2.tar.gz
gcloud compute scp /tmp/paper-20261219-alpha-r2.tar.gz deploy/paper-20261219-alpha-r2/deploy.py \
  larry-paper:/tmp/ --zone us-west1-b --project btc-bot-v1-live --tunnel-through-iap
gcloud compute ssh larry-paper --zone us-west1-b --project btc-bot-v1-live --tunnel-through-iap -- \
  sudo /opt/larry-paper/venv/bin/python /tmp/deploy.py \
  --package /tmp/paper-20261219-alpha-r2.tar.gz --sha256 <sha256>
```

The script refuses unless the VM runs paper-20261219-alpha, and it checks that
settings, config and the engine file are byte-identical to the running release.
It succeeds only when the new release publishes a healthy snapshot with a valid
market plan on the same account (same start time, no fills lost).

**Rollback.** Stop `larry-paper.service`, delete
`/etc/systemd/system/larry-paper.service.d/82-paper-20261219-alpha-r2.conf`,
run `systemctl daemon-reload` and start the service. That runs
paper-20261219-alpha again on the same database.
