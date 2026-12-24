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
    def setUp(self):
        kabuti_bot.STATES.clear()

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

    def test_commands_create_kick_status_health_and_controls(self):
        panel = FakePanel({
            ("GET", "/api/dashboard"): (200, {
                "version": "1.2.0", "server_ip": "1.2.3.4", "domain": "vpn.rayoo.uk", "proxy_ports": [8080],
                "os_name": "Debian 13", "uptime": "2 days", "ram_percent": 20, "ram_used_mb": 200, "ram_total_mb": 1000,
                "disk_percent": 30, "disk_used_gb": 6, "disk_total_gb": 20, "cpu_load_1m": 0.1,
                "user_count": 3, "online_sessions": 1, "expiring_soon_count": 0, "expired_count": 0,
                "protocols": [{"name": "Kabuti Proxy", "port": "8080", "installed": True, "running": True}],
            }),
            ("GET", "/api/health"): (200, {"status": "ok", "version": "1.2.0"}),
            ("GET", "/api/proxy/health"): (200, {"configured": True, "checks": [{"port": 8080, "ok": True, "data": {"active_conns": 1, "total_conns": 5, "rejected": 0}}]}),
            ("POST", "/api/users"): (200, {"username": "alice", "password": "pw", "expire_date": "2027-01-23", "conn_limit": 2, "bandwidth_gb": 10}),
            ("POST", "/api/users/alice/kick"): (200, {"success": True}),
            ("PUT", "/api/users/alice"): (200, {"username": "alice", "conn_limit": 3, "bandwidth_gb": 50}),
            ("GET", "/api/users"): (200, {"users": [
                {"username": "alice", "password": "pw", "expire_date": "2027-01-23", "conn_limit": 2, "bandwidth_gb": 10, "daily_bandwidth_gb": 0, "total_used_bytes": 1024, "is_locked": False, "is_expired": False, "online_sessions": 1, "owner": "admin", "account_type": "web"},
            ]}),
        })
        self.assertIn("Kabuti Proxy", kabuti_bot.handle_command("/status", panel))
        self.assertIn("active=1", kabuti_bot.handle_command("/health", panel))
        card = kabuti_bot.handle_command("/create alice pw 30 2 10", panel)
        self.assertIn("vpn.rayoo.uk", card)
        self.assertIn("x-kabuti-backend-port: 22", card)
        self.assertIn("Kicked", kabuti_bot.handle_command("/kick alice 42", panel))
        self.assertEqual(panel.calls[-1], ("POST", "/api/users/alice/kick", {"pid": 42}))
        self.assertIn("3", kabuti_bot.handle_command("/limit alice 3", panel))
        self.assertIn("50.0 GB", kabuti_bot.handle_command("/bw alice 50", panel))

    def test_interactive_wizard_and_delete_confirm(self):
        panel = FakePanel({
            ("GET", "/api/dashboard"): (200, {"server_ip": "1.2.3.4", "proxy_ports": [80]}),
            ("POST", "/api/users"): (200, {"username": "bob", "password": "secret", "expire_date": "2027-01-23", "conn_limit": 2, "bandwidth_gb": 20}),
            ("GET", "/api/users"): (200, {"users": []}),
            ("DELETE", "/api/users/bob"): (200, {"success": True}),
        })
        t, _ = kabuti_bot.handle_callback("wz:start", 111, panel)
        self.assertIn("Step 1/5", t)
        t, _ = kabuti_bot.handle_wizard_text(111, "bob", panel)
        self.assertIn("Step 2/5", t)
        kabuti_bot.handle_callback("wz:autopass", 111, panel)
        kabuti_bot.handle_callback("wz:d:30", 111, panel)
        kabuti_bot.handle_callback("wz:c:2", 111, panel)
        card, _ = kabuti_bot.handle_callback("wz:b:20", 111, panel)
        self.assertIn("bob", card)
        self.assertIn("Kabuti Proxy", card)

        confirm_txt, _ = kabuti_bot.handle_callback("ux:bob", 111, panel)
        self.assertIn("Permanently delete", confirm_txt)
        kabuti_bot.handle_callback("uxy:bob", 111, panel)
        self.assertIn(("DELETE", "/api/users/bob", None), panel.calls)

    def test_resellers_and_service_restart(self):
        panel = FakePanel({
            ("GET", "/api/resellers"): (200, {"resellers": [{"username": "rs1", "password": "p", "type": "credits", "credits": 5, "enabled": True, "is_expired": False}]}),
            ("POST", "/api/resellers/rs1/add-credits"): (200, {"success": True}),
            ("GET", "/api/protocols"): (200, [{"name": "Kabuti Proxy", "service": "kabutiproxy", "port": "8080", "installed": True, "running": True}]),
            ("POST", "/api/protocols/kabutiproxy/restart"): (200, {"success": True}),
        })
        txt, _ = kabuti_bot.handle_callback("rc:rs1:10", 111, panel)
        self.assertIn("rs1", txt)
        txt, _ = kabuti_bot.handle_callback("sr:kabutiproxy", 111, panel)
        self.assertIn("Restarted", txt)


if __name__ == "__main__":
    unittest.main()
