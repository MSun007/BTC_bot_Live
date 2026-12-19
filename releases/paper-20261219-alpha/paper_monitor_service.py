"""IAM-protected, request-billed external monitor; preserves watchdog state."""
import json
import os
from flask import Flask, jsonify
from paper_runtime import CloudMirror
from paper_watchdog import inspect, transition, notify

app = Flask(__name__)


@app.post('/')
def check():
    try:
        mirror = CloudMirror(os.environ['BTC_LOG_BUCKET'])
        previous, generation = mirror.read('external_watchdog_state.json')
        assessment = inspect(mirror, os.environ['PAPER_DASHBOARD_URL'])
        state, message = transition(previous or {}, assessment, source='external')
        if message:
            notify(message)
        mirror.write('external_watchdog_state.json', state, generation=generation if generation is not None else 0)
        result = dict(event='paper_monitor_check', source='external',
                      observed_healthy=assessment.get('healthy'), reason=assessment.get('reason'),
                      alert_status=state.get('status', 'PENDING'), alert_sent=bool(message))
        print(json.dumps(dict(severity='INFO', **result)), flush=True)
        return jsonify(result), 200
    except Exception as exc:
        print(json.dumps(dict(severity='ERROR', event='paper_monitor_failure', error_type=type(exc).__name__)), flush=True)
        return jsonify(ok=False, error_type=type(exc).__name__), 500


@app.get('/healthz')
def health():
    # Container health only. Scheduled POST performs the actual external check.
    return jsonify(ok=True), 200
