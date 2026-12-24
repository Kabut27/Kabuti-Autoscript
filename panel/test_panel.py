import datetime
import http.server
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

import panel as P


class _MockNodeHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/api/dashboard":
            body = {
                "version": "1.3.0",
                "user_count": 4,
                "online_sessions": 2,
                "ram_percent": 18,
                "disk_percent": 12,
                "cpu_load_1m": 0.1,
                "server_ip": "198.51.100.10",
                "domain": "node1.example.com",
            }
        elif self.path == "/api/users":
            body = {"users": [{"username": "remote_alice"}]}
        else:
            self.send_response(404)
            self.end_headers()
            return
        raw = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class PanelAPITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        P.DB_FILE = os.path.join(base, "users.db")
        P.RESELLERS_DB = os.path.join(base, "resellers.db")
        P.BW_DIR = os.path.join(base, "bw")
        P.PANEL_CONF = os.path.join(base, "panel.conf")
        P.SESSION_FILE = os.path.join(base, "sessions.json")
        P.AUDIT_LOG = os.path.join(base, "audit.log")
        P.NODES_FILE = os.path.join(base, "nodes.json")
        P.STRIKES_CONF = os.path.join(base, "strikes.conf")
        P.STRIKE_EVENTS_LOG = os.path.join(base, "strike_events.log")
        P.HTML_FILE = os.path.join(os.path.dirname(__file__), "index.html")
        os.makedirs(os.path.join(P.BW_DIR, "pidtrack"), exist_ok=True)

        self.api_key = "kbt_unit_test_admin_key_987654321"
        with open(P.PANEL_CONF, "w", encoding="utf-8") as f:
            f.write(
                f"PANEL_USER='admin'\n"
                f"PANEL_PASS_HASH='{P.hash_password('adminpass')}'\n"
                f"PANEL_API_KEY_HASH='{P.hash_password(self.api_key)}'\n"
                f"PANEL_SECRET='ssh'\n"
            )
        with open(P.DB_FILE, "w", encoding="utf-8") as f:
            f.write("alice:pass123:2028-01-10:1:10:0:web:admin\n")

        P.sessions.clear()
        P.login_attempts.clear()

        # Stub privileged OS account commands during unit tests
        self.run_cmd_patcher = mock.patch.object(
            P, "run_cmd", side_effect=self._fake_run_cmd
        )
        self.mock_run_cmd = self.run_cmd_patcher.start()

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), P.PanelAPIHandler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

        self.mock_node = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockNodeHandler)
        self.mock_node_port = self.mock_node.server_address[1]
        threading.Thread(target=self.mock_node.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.mock_node.shutdown()
        self.mock_node.server_close()
        self.run_cmd_patcher.stop()
        self.tmp.cleanup()

    def _fake_run_cmd(self, cmd_args, ignore_errors=False, input_data=None):
        if isinstance(cmd_args, list) and cmd_args and cmd_args[0] == "id":
            u = cmd_args[-1]
            exists = any(rec["username"] == u for rec in P.read_db())
            return (0 if exists else 1), "", ""
        if isinstance(cmd_args, list) and cmd_args and cmd_args[0] == "passwd" and "-Sa" in cmd_args:
            return 0, "alice P 2026-12-24 0 99999 7 -1\n", ""
        return 0, "", ""

    def req(self, method, path, body=None, headers=None, use_admin_key=True):
        hdrs = dict(headers or {})
        if use_admin_key and "Authorization" not in hdrs and "Cookie" not in hdrs:
            hdrs["Authorization"] = f"Bearer {self.api_key}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        r = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, headers=hdrs, method=method
        )
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8")), resp.headers
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8")
            return e.code, (json.loads(raw) if raw else {}), e.headers

    def test_secret_prefixed_api_routes_and_bulk_create_no_inf_crash(self):
        # Secret-prefixed API requests (e.g. /ssh/api/health and /ssh/api/users/bulk) work behind reverse proxies
        st, h, _ = self.req("GET", "/ssh/api/health", use_admin_key=False)
        self.assertEqual(st, 200)
        self.assertEqual(h["version"], "1.3.0")

        # Previously crashed with OverflowError: cannot convert float infinity to integer for admin
        st, res, _ = self.req(
            "POST",
            "/ssh/api/users/bulk",
            {"prefix": "vip", "count": 3, "days": 15, "conn_limit": 2, "bandwidth_gb": 5},
        )
        self.assertEqual(st, 200, res)
        self.assertEqual(len(res["users"]), 3)
        names = [u["username"] for u in P.read_db()]
        self.assertTrue({"vip1", "vip2", "vip3"}.issubset(set(names)))

    def test_password_colon_rejected_and_early_renew_extends_existing_expiry(self):
        st, err, _ = self.req(
            "POST",
            "/api/users",
            {"username": "badpw", "password": "abc:def", "days": 10},
        )
        self.assertEqual(st, 400)
        self.assertIn("':'", err.get("error", ""))

        # alice expires on 2028-01-10 (future); renewing +10 days must yield 2028-01-20, not today+10
        st, ren, _ = self.req("POST", "/api/users/alice/renew", {"days": 10})
        self.assertEqual(st, 200, ren)
        self.assertEqual(ren["expire_date"], "2028-01-20")

    def test_credit_reseller_trial_and_negative_days_exploit_blocked(self):
        # Create a credit-based reseller with 3 credits (max_users=0)
        st, cr, _ = self.req(
            "POST",
            "/api/resellers",
            {"username": "seller1", "password": "sellerpw", "type": "credits", "credits": 3},
        )
        self.assertEqual(st, 200, cr)
        self.assertEqual(cr["type"], "credits")
        self.assertEqual(cr["credits"], 3)

        # Login as seller1
        st, lg, hdrs = self.req(
            "POST",
            "/api/login",
            {"username": "seller1", "password": "sellerpw"},
            use_admin_key=False,
        )
        self.assertEqual(st, 200, lg)
        cookie = hdrs.get("Set-Cookie", "").split(";", 1)[0]
        r_hdr = {"Cookie": cookie}

        # Negative days exploit must be rejected (cannot mint credits)
        st, bad, _ = self.req(
            "POST",
            "/api/users",
            {"username": "exploit1", "password": "pw1", "days": -100},
            headers=r_hdr,
            use_admin_key=False,
        )
        self.assertEqual(st, 400, bad)

        # Credit reseller creating a 2-hour trial (1 credit) must succeed even though max_users == 0
        st, tr, _ = self.req(
            "POST",
            "/api/users/trial",
            {"hours": 2, "conn_limit": 1, "bandwidth_gb": 1},
            headers=r_hdr,
            use_admin_key=False,
        )
        self.assertEqual(st, 200, tr)
        trial_user = tr["username"]

        # Editing days via PUT must also deduct credits (2 credits left -> 60 days = 2 credits)
        st, up, _ = self.req(
            "PUT",
            f"/api/users/{trial_user}",
            {"days": 60},
            headers=r_hdr,
            use_admin_key=False,
        )
        self.assertEqual(st, 200, up)

        # Now 0 credits remain -> another PUT days extension must fail with 403
        st, denied, _ = self.req(
            "PUT",
            f"/api/users/{trial_user}",
            {"days": 30},
            headers=r_hdr,
            use_admin_key=False,
        )
        self.assertEqual(st, 403, denied)

    def test_bw_lock_and_strike_lock_do_not_clobber_each_other(self):
        bw_lock = os.path.join(P.BW_DIR, "alice.bw_locked")
        st_ban = os.path.join(P.BW_DIR, "alice.strike_banned")
        with open(bw_lock, "w", encoding="utf-8") as f:
            f.write("1\n")
        with open(st_ban, "w", encoding="utf-8") as f:
            f.write("1\n")

        # Resetting bandwidth while strike-banned clears bw_locked, but MUST NOT call usermod -U
        self.mock_run_cmd.reset_mock()
        st, _, _ = self.req("POST", "/api/users/alice/reset-bandwidth", {})
        self.assertEqual(st, 200)
        self.assertFalse(os.path.exists(bw_lock))
        called_cmds = [c.args[0] for c in self.mock_run_cmd.call_args_list]
        self.assertNotIn(["usermod", "-U", "alice"], called_cmds)

        # Now clearing strikes unlocks alice because bw_locked is gone
        st, _, _ = self.req("POST", "/api/users/alice/reset-strikes", {})
        self.assertEqual(st, 200)
        self.assertFalse(os.path.exists(st_ban))
        called_cmds = [c.args[0] for c in self.mock_run_cmd.call_args_list]
        self.assertIn(["usermod", "-U", "alice"], called_cmds)

    def test_openssh_98_sshd_session_detected(self):
        def fake_ps_who(cmd_args, ignore_errors=False, input_data=None):
            if isinstance(cmd_args, list) and cmd_args and cmd_args[0] == "who":
                return 0, "", ""
            if isinstance(cmd_args, list) and cmd_args and cmd_args[0] == "ps":
                out = (
                    " 1001 root     sshd-session: alice [priv]\n"
                    " 1002 alice    sshd-session: alice@notty\n"
                )
                return 0, out, ""
            return 0, "", ""

        with mock.patch.object(P, "run_cmd", side_effect=fake_ps_who):
            sessions = P.get_detailed_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["pid"], 1002)
        self.assertEqual(sessions[0]["username"], "alice")

    def test_multi_node_status_and_path_traversal_guard(self):
        st, added, _ = self.req(
            "POST",
            "/api/nodes",
            {
                "id": "node1",
                "name": "Node One",
                "url": f"http://127.0.0.1:{self.mock_node_port}",
                "api_key": "kbt_remote_node_secret",
                "country": "tz",
            },
        )
        self.assertEqual(st, 200, added)
        self.assertNotIn("api_key", added["node"])

        st, nl, _ = self.req("GET", "/api/nodes?check=1")
        self.assertEqual(st, 200)
        self.assertTrue(nl["nodes"][0]["online"])
        self.assertEqual(nl["nodes"][0]["user_count"], 4)

        st, proxied, _ = self.req(
            "POST", "/api/nodes/node1/action", {"method": "GET", "path": "/api/users"}
        )
        self.assertEqual(st, 200, proxied)
        self.assertEqual(proxied["users"][0]["username"], "remote_alice")

        for bad in ["/api/nodes", "/api/users/../settings", "http://127.0.0.1/api/users"]:
            st, _, _ = self.req(
                "POST", "/api/nodes/node1/action", {"method": "GET", "path": bad}
            )
            self.assertEqual(st, 400, f"Expected 400 for {bad}")


if __name__ == "__main__":
    unittest.main()
