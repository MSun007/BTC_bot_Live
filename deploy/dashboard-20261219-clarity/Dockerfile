# Layer the performance panels on the dashboard image that serves traffic now.
# BASE is that revision's image digest, e.g.
#   us-east1-docker.pkg.dev/btc-bot-v1-live/cloud-run-source-deploy/perp-bot-dashboard@sha256:...
ARG BASE
FROM ${BASE}
COPY dashboard_performance.py dashboard_clarity.py dashboard_expectations.json /app/
COPY deploy/dashboard-20261219-clarity/apply_clarity.py /tmp/apply_clarity.py
RUN python /tmp/apply_clarity.py && rm /tmp/apply_clarity.py && python -c "import sys; sys.path.insert(0, '/app'); import dashboard_clarity"
