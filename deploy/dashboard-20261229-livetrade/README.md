# Cockpit live-trade section

Adds a "Live trade" section to the cockpit while a position is open, and ignores finished
parts of a trade when working out the nearest stop. Display only.

Deploy: Deploy Larry workflow, `target=dashboard`, `release_dir=dashboard-20261229-livetrade`,
then `target=promote-dashboard` with the revision it prints.

Rollback: `target=promote-dashboard`, `revision=perp-bot-dashboard-20261229-cockpit-4d1eaa3`.
