import os
import tempfile
import unittest

import kabuti_bot


class FakePanel:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, method, path, body=None, timeout=15):
        self.calls.append((method, path, body))
        return self.routes.get((method, path), (404, {"error": "not found"}))


class BotTests(unittest.TestCase):
    def test_load_config_and_admin_allowlist(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write('BOT_TOKEN="tok"\nADMIN_IDS="111, 222"\nPANEL_API_KEY="kbt_abc"\nDISK_ALERT_PCT="90"\n')
            path = f.name
        try:
            cfg = kabuti_bot.load_config(path)
            self.assertTrue(kabuti_bot.is_admin(cfg, 111))
            self.assertTrue(kabuti_bot.is_admin(cfg, 222))
            self.assertFalse(kabuti_bot.is_admin(cfg, 999))
            self.assertEqual(cfg["disk_alert"], 90)
        finally:
            os.remove(path)

    def test_commands_create_kick_status_health(self):
        panel = FakePanel({
            ("GET", "/api/dashboard"): (200, {
                "version": "1.1.0", "server_ip": "1.2.3.4", "os_name": "Ubuntu",
                "uptime": "2 days", "ram_percent": 20, "ram_used_mb": 200, "ram_total_mb": 1000,
                "disk_percent": 30, "disk_used_gb": 6, "disk_total_gb": 20, "cpu_load_1m": 0.1,
                "user_count": 3, "online_sessions": 1, "expiring_soon_count": 0, "expired_count": 0,
                "protocols": [{"name": "Kabuti Proxy", "port": "8080", "installed": True, "running": True}],
            }),
            ("GET", "/api/health"): (200, {"status": "ok", "version": "1.1.0"}),
            ("GET", "/api/proxy/health"): (200, {"configured": True, "checks": [{"port": 8080, "ok": True, "data": {"active_conns": 1, "total_conns": 5, "rejected": 0}}]}),
            ("POST", "/api/users"): (200, {"username": "alice", "password": "pw", "expire_date": "2027-01-23", "conn_limit": 2, "bandwidth_gb": 10}),
            ("POST", "/api/users/alice/kick"): (200, {"success": True}),
        })
        self.assertIn("Kabuti Proxy", kabuti_bot.handle_command("/status", panel))
        self.assertIn("active=1", kabuti_bot.handle_command("/health", panel))
        self.assertIn("alice", kabuti_bot.handle_command("/create alice pw 30 2 10", panel))
        self.assertIn("Kicked", kabuti_bot.handle_command("/kick alice 42", panel))
        self.assertEqual(panel.calls[-1], ("POST", "/api/users/alice/kick", {"pid": 42}))


if __name__ == "__main__":
    unittest.main()
