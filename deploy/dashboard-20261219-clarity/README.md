# Dashboard performance panels (Dec 19, 2026)

Dashboard only. The engine, paper account and bucket are unchanged.

## Why layer instead of building from the repo

The serving revision (`perp-bot-dashboard-ladder-20261126`) was built by
layering patches on earlier images (entry diagnostics, continuation, market
plans, ladder). Those panels are not in this repository's
`perp_dashboard_app.py`, so a fresh build from the repo would drop them. This
Dockerfile adds the new files on top of the serving image and hooks them in.

## Steps

Run from the repository root with `gcloud` signed in to `btc-bot-v1-live`.

```sh
# 1. Find the image digest of the revision that serves traffic now.
gcloud run services describe perp-bot-dashboard --region us-east1 \
  --format='value(spec.template.spec.containers[0].image)'
gcloud run revisions describe <serving revision> --region us-east1 \
  --format='value(status.imageDigest)'

# 2. Build the layered image and deploy it as a new revision without traffic.
IMAGE=us-east1-docker.pkg.dev/btc-bot-v1-live/cloud-run-source-deploy/perp-bot-dashboard:clarity-20261219
docker build -f deploy/dashboard-20261219-clarity/Dockerfile --build-arg BASE=<digest from step 1> -t $IMAGE .
docker push $IMAGE
gcloud run deploy perp-bot-dashboard --region us-east1 --image $IMAGE \
  --no-traffic --tag clarity --revision-suffix clarity-20261219

# 3. Open the tagged URL, sign in, check the four new panels and that
#    /api/performance?period=previous shows the Sept. 26 run. Then:
gcloud run services update-traffic perp-bot-dashboard --region us-east1 \
  --to-revisions perp-bot-dashboard-clarity-20261219=100
```

Rollback: route 100% of traffic back to the previous revision.

## What a check should show

- Performance, Trade quality, Equity and drawdown and Trades at the top.
- Mission Control, Performance vs BTC and the old equity curve are gone.
  The fill-by-fill tape, strategy transparency, lifecycle, trigger map,
  attribution and spot controls are under Advanced Diagnostics.
- Macro card shows 200 / 800 hourly SMAs (the engine's values).
