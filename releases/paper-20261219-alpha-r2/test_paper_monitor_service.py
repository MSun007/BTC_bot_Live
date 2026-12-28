import unittest
from unittest.mock import patch, MagicMock
import paper_monitor_service as service


class MonitorServiceTests(unittest.TestCase):
    def test_healthy_check_is_quiet_and_preserves_state_generation(self):
        mirror = MagicMock()
        mirror.read.return_value = ({'status': 'OK'}, 123)
        with patch.dict('os.environ', BTC_LOG_BUCKET='paper-test', PAPER_DASHBOARD_URL='https://example.invalid'), patch.object(service, 'CloudMirror', return_value=mirror), patch.object(service, 'inspect', return_value={'healthy': True, 'reason': 'ok'}), patch.object(service, 'notify') as notify:
            response = service.app.test_client().post('/')
        self.assertEqual(response.status_code, 200)
        notify.assert_not_called()
        self.assertEqual(mirror.write.call_args.kwargs['generation'], 123)

    def test_delivery_failure_does_not_acknowledge_state(self):
        mirror = MagicMock()
        mirror.read.return_value = ({'status': 'OK'}, 123)
        with patch.dict('os.environ', BTC_LOG_BUCKET='paper-test', PAPER_DASHBOARD_URL='https://example.invalid'), patch.object(service, 'CloudMirror', return_value=mirror), patch.object(service, 'inspect', return_value={'healthy': False, 'reason': 'engine_heartbeat_stale'}), patch.object(service, 'notify', side_effect=RuntimeError('test')):
            self.assertEqual(service.app.test_client().post('/').status_code, 500)
        mirror.write.assert_not_called()

    def test_get_cannot_trigger_monitor_alerts(self):
        self.assertEqual(service.app.test_client().get('/').status_code, 405)


if __name__ == '__main__':
    unittest.main()
