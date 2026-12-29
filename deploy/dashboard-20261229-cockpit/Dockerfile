# Layer the cockpit home page on the dashboard image that serves traffic now.
# The previous dashboard stays in the image and is served at /classic.
ARG BASE
FROM ${BASE}
COPY dashboard_cockpit.py cockpit.html /app/
COPY deploy/dashboard-20261229-cockpit/apply_cockpit.py deploy/dashboard-20261229-cockpit/smoke.py /tmp/cockpit/
# The build fails here, before any deploy, if either page does not load.
RUN python /tmp/cockpit/apply_cockpit.py && python /tmp/cockpit/smoke.py && rm -r /tmp/cockpit
