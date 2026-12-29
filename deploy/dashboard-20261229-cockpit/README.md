# Cockpit dashboard

New home page (`cockpit.html`, `dashboard_cockpit.py`) layered on the serving dashboard image.
Display only: the trading engine is not touched.

- `/` is the cockpit. `/classic` is the previous dashboard, unchanged apart from a link back.
- `/api/cockpit` (login required) is the data behind the new page.
- "Get out now" uses the existing PIN-checked `/api/emergency_flatten`.

Deploy with the Deploy Larry workflow: `target=dashboard`, `release_dir=dashboard-20261229-cockpit`,
then `target=promote-dashboard` with the revision it prints.

Rollback: `target=promote-dashboard`, `revision=perp-bot-dashboard-clarity-20261219`.
