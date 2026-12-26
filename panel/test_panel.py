import datetime
import http.server
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

import panel as P


class _StatefulRemoteSyncServer:
    """Simulates a remote Kabuti Autoscript node implementing /api/sync/snapshot and /api/sync/apply."""

    def __init__(self, initial_users=None):
        self.node_uuid = "remote_uuid_px_12345"
        self.users = {}
        for u in (initial_users or []):
            self.users[u["username"]] = dict(u)
        self.tombstones = {}
        self.lock = threading.Lock()

        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, obj):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/api/sync/snapshot":
                    with outer.lock:
                        return self._send(
                            200,
                            {
                                "node_uuid": outer.node_uuid,
                                "server_ts": int(time.time()),
                                "sync_enabled": True,
                                "users": list(outer.users.values()),
                                "tombstones": dict(outer.tombstones),
                            },
                        )
                if self.path == "/api/dashboard":
                    with outer.lock:
                        return self._send(
                            200,
                            {
                                "version": "1.3.0",
                                "user_count": len(outer.users),
                                "online_sessions": 0,
                                "ram_percent": 15,
                                "disk_percent": 10,
                                "cpu_load_1m": 0.05,
                            },
                        )
                self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                if self.path == "/api/sync/apply":
                    created = updated = deleted = 0
                    with outer.lock:
                        for un in body.get("deletes") or []:
                            if un in outer.users:
                                del outer.users[un]
                                deleted += 1
                        for u in body.get("upserts") or []:
                            un = u["username"]
                            if un in outer.users:
                                outer.users[un] = dict(u)
                                updated += 1
                            else:
                                outer.users[un] = dict(u)
                                created += 1
                            outer.tombstones.pop(un, None)
                        for k, v in (body.get("tombstones") or {}).items():
                            if k not in outer.users:
                                outer.tombstones[k] = max(int(v), int(outer.tombstones.get(k, 0)))
                    return self._send(
                        200, {"success": True, "created": created, "updated": updated, "deleted": deleted}
                    )
                self._send(404, {"error": "not found"})

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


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
        P.DROPBEAR_CONF = os.path.join(base, "dropbear.conf")
        P.DROPBEAR_MAP_FILE = os.path.join(base, "dropbear-sessions.map")
        P.SYNC_STATE_FILE = os.path.join(base, "sync_state.json")
        P.SYNC_EVENTS_LOG = os.path.join(base, "sync_events.log")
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

    def test_dropbear_sessions_counted_listed_and_kicked(self):
        killed_pids = []

        def fake_db_cmds(cmd_args, ignore_errors=False, input_data=None):
            if isinstance(cmd_args, list) and cmd_args:
                if cmd_args[0] == "ps" and "dropbear" in cmd_args:
                    return 0, "  500     1\n 5501   500\n", ""
                if cmd_args[0] == "journalctl":
                    return 0, "dropbear[5501]: Password auth succeeded for 'alice' from ::ffff:203.0.113.9:51422\n", ""
                if cmd_args[0] == "kill" and "-9" in cmd_args:
                    killed_pids.append(cmd_args[-1])
                    return 0, "", ""
            return 0, "", ""

        with mock.patch.object(P, "run_cmd", side_effect=fake_db_cmds), mock.patch.object(
            P, "_read_proc_starttime", side_effect=lambda pid: "998877" if pid == 5501 else None
        ):
            self.assertEqual(P.get_online_sessions("alice"), 1)
            detailed = P.get_detailed_sessions()
            self.assertEqual(len(detailed), 1)
            self.assertEqual(detailed[0]["pid"], 5501)
            self.assertEqual(detailed[0]["username"], "alice")
            self.assertEqual(detailed[0]["tty"], "dropbear")
            self.assertEqual(detailed[0]["client_ip"], "203.0.113.9")

            st, res, _ = self.req("POST", "/api/users/alice/kick", {})
            self.assertEqual(st, 200, res)
            self.assertIn("5501", killed_pids)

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

    def test_bidirectional_multi_node_user_sync_and_tombstone_deletes(self):
        now = int(time.time())
        rem = _StatefulRemoteSyncServer(
            initial_users=[
                {
                    "username": "px_user1",
                    "password": "px1",
                    "expire_date": "2028-03-01",
                    "conn_limit": 2,
                    "bandwidth_gb": 25.0,
                    "daily_bandwidth_gb": 0.0,
                    "account_type": "cli",
                    "owner": "admin",
                    "admin_locked": False,
                    "updated_at": now - 50,
                },
                {
                    "username": "px_user2",
                    "password": "px2",
                    "expire_date": "2028-04-01",
                    "conn_limit": 1,
                    "bandwidth_gb": 0.0,
                    "daily_bandwidth_gb": 5.0,
                    "account_type": "web",
                    "owner": "admin",
                    "admin_locked": False,
                    "updated_at": now - 40,
                },
            ]
        )
        self.addCleanup(rem.close)

        # Pause auto-trigger while registering node so we can assert deterministic step-by-step syncs
        st, _, _ = self.req("PUT", "/api/nodes/sync/config", {"sync_enabled": False})
        self.assertEqual(st, 200)

        st, _, _ = self.req(
            "POST",
            "/api/nodes",
            {
                "id": "px1",
                "name": "PX Node",
                "url": f"http://127.0.0.1:{rem.port}",
                "api_key": "kbt_px_remote_key",
                "country": "TZ",
            },
        )
        self.assertEqual(st, 200)

        # 1. Initial union sync: Local has alice; Remote has px_user1, px_user2 -> BOTH must get all 3!
        st, s1, _ = self.req("POST", "/api/nodes/sync", {})
        self.assertEqual(st, 200, s1)
        local_names = {u["username"] for u in P.read_db()}
        self.assertEqual(local_names, {"alice", "px_user1", "px_user2"})
        self.assertEqual(set(rem.users.keys()), {"alice", "px_user1", "px_user2"})
        self.assertEqual(rem.users["alice"]["expire_date"], "2028-01-10")

        # 2. Create new_vip on Local & lock alice -> sync pushes both to Remote
        st, _, _ = self.req(
            "POST",
            "/api/users",
            {"username": "new_vip", "password": "vip_pw", "days": 30, "conn_limit": 3, "bandwidth_gb": 50},
        )
        self.assertEqual(st, 200)
        st, _, _ = self.req("POST", "/api/users/alice/lock", {})
        self.assertEqual(st, 200)

        st, s2, _ = self.req("POST", "/api/nodes/sync", {})
        self.assertEqual(st, 200, s2)
        self.assertIn("new_vip", rem.users)
        self.assertEqual(rem.users["new_vip"]["password"], "vip_pw")
        self.assertEqual(rem.users["new_vip"]["conn_limit"], 3)
        self.assertTrue(rem.users["alice"]["admin_locked"])

        # 3. Delete px_user1 on Local -> tombstone deletes px_user1 on Remote (does NOT re-import!)
        st, _, _ = self.req("DELETE", "/api/users/px_user1")
        self.assertEqual(st, 200)
        st, s3, _ = self.req("POST", "/api/nodes/sync", {})
        self.assertEqual(st, 200, s3)
        self.assertNotIn("px_user1", {u["username"] for u in P.read_db()})
        self.assertNotIn("px_user1", rem.users)

        # 4. Delete px_user2 on Remote (newer tombstone) -> sync deletes px_user2 on Local too!
        with rem.lock:
            del rem.users["px_user2"]
            rem.tombstones["px_user2"] = int(time.time()) + 5
        st, s4, _ = self.req("POST", "/api/nodes/sync", {})
        self.assertEqual(st, 200, s4)
        self.assertNotIn("px_user2", {u["username"] for u in P.read_db()})

        # 5. Simulate CLI deletion of new_vip via SYNC_EVENTS_LOG -> deletes new_vip on Remote!
        with open(P.DB_FILE, "r", encoding="utf-8") as f:
            kept = [ln for ln in f.readlines() if not ln.startswith("new_vip:")]
        with open(P.DB_FILE, "w", encoding="utf-8") as f:
            f.writelines(kept)
        with open(P.SYNC_EVENTS_LOG, "a", encoding="utf-8") as f:
            f.write(f"delete\tnew_vip\t{int(time.time()) + 10}\n")
        st, s5, _ = self.req("POST", "/api/nodes/sync", {})
        self.assertEqual(st, 200, s5)
        self.assertNotIn("new_vip", rem.users)

        # 6. Re-creating px_user1 later clears its tombstone and restores it on both nodes
        st, _, _ = self.req(
            "POST",
            "/api/users",
            {"username": "px_user1", "password": "reborn_pw", "days": 20, "conn_limit": 1},
        )
        self.assertEqual(st, 200)
        st, s6, _ = self.req("POST", "/api/nodes/sync", {})
        self.assertEqual(st, 200, s6)
        self.assertIn("px_user1", {u["username"] for u in P.read_db()})
        self.assertEqual(rem.users["px_user1"]["password"], "reborn_pw")

    def test_unlock_clears_strikes_and_resets_exceeded_bandwidth_without_wiping_normal_usage(self):
        # Case A: alice exceeded 10 GB quota and has 3 strikes -> unlock resets exceeded BW and clears .strikes
        with open(os.path.join(P.BW_DIR, "alice.usage"), "w", encoding="utf-8") as f:
            f.write(str(12 * 1073741824))
        with open(os.path.join(P.BW_DIR, "alice.bw_locked"), "w", encoding="utf-8") as f:
            f.write("1\n")
        now = int(time.time())
        with open(os.path.join(P.BW_DIR, "alice.strikes"), "w", encoding="utf-8") as f:
            f.write(f"{now - 60}\n{now - 30}\n{now - 5}\n")
        with open(os.path.join(P.BW_DIR, "alice.strike_banned"), "w", encoding="utf-8") as f:
            f.write("1\n")

        st, ul1, _ = self.req("POST", "/api/users/alice/unlock", {})
        self.assertEqual(st, 200, ul1)
        self.assertTrue(ul1["bw_reset"])
        self.assertEqual(P.read_file_int(os.path.join(P.BW_DIR, "alice.usage")), 0)
        self.assertFalse(os.path.exists(os.path.join(P.BW_DIR, "alice.strikes")))
        self.assertFalse(os.path.exists(os.path.join(P.BW_DIR, "alice.strike_banned")))
        self.assertFalse(os.path.exists(os.path.join(P.BW_DIR, "alice.bw_locked")))

        # Case B: alice used 3 GB (< 10 GB) and was manually admin-locked -> unlock preserves 3 GB usage
        three_gb = 3 * 1073741824
        with open(os.path.join(P.BW_DIR, "alice.usage"), "w", encoding="utf-8") as f:
            f.write(str(three_gb))
        st, _, _ = self.req("POST", "/api/users/alice/lock", {})
        self.assertEqual(st, 200)

        st, ulist, _ = self.req("GET", "/api/users")
        self.assertEqual(st, 200)
        alice_view = next(u for u in ulist["users"] if u["username"] == "alice")
        self.assertTrue(alice_view["is_locked"])
        self.assertEqual(alice_view["lock_reason"], "admin")

        st, ul2, _ = self.req("POST", "/api/users/alice/unlock", {})
        self.assertEqual(st, 200, ul2)
        self.assertFalse(ul2["bw_reset"])
        self.assertEqual(P.read_file_int(os.path.join(P.BW_DIR, "alice.usage")), three_gb)

        st, ulist2, _ = self.req("GET", "/api/users")
        alice_view2 = next(u for u in ulist2["users"] if u["username"] == "alice")
        self.assertFalse(alice_view2["is_locked"])
        self.assertEqual(alice_view2["lock_reason"], "")

    def test_unlock_expired_account_rejected_and_renew_unlocks_atomically(self):
        with open(P.DB_FILE, "a", encoding="utf-8") as f:
            f.write("bob:bobpw:2020-01-01:1:5:0:web:admin\n")
        with open(os.path.join(P.BW_DIR, "bob.admin_locked"), "w", encoding="utf-8") as f:
            f.write("1\n")
        with open(os.path.join(P.BW_DIR, "bob.strikes"), "w", encoding="utf-8") as f:
            f.write(f"{int(time.time())}\n")
        with open(os.path.join(P.BW_DIR, "bob.usage"), "w", encoding="utf-8") as f:
            f.write(str(6 * 1073741824))

        # Direct unlock on expired account must return 400 expired=True so limiter doesn't re-lock 10s later
        st, err, _ = self.req("POST", "/api/users/bob/unlock", {})
        self.assertEqual(st, 400, err)
        self.assertTrue(err.get("expired"))

        # Renewing with unlock=True clears locks/strikes and resets exceeded BW in one step
        self.mock_run_cmd.reset_mock()
        st, ren, _ = self.req("POST", "/api/users/bob/renew", {"days": 30, "unlock": True, "reset_bandwidth": True})
        self.assertEqual(st, 200, ren)
        self.assertFalse(os.path.exists(os.path.join(P.BW_DIR, "bob.admin_locked")))
        self.assertFalse(os.path.exists(os.path.join(P.BW_DIR, "bob.strikes")))
        self.assertEqual(P.read_file_int(os.path.join(P.BW_DIR, "bob.usage")), 0)
        called_cmds = [c.args[0] for c in self.mock_run_cmd.call_args_list]
        self.assertIn(["usermod", "-U", "bob"], called_cmds)

    def test_stale_sync_upsert_never_relocks_recently_unlocked_user(self):
        # Lock alice, capture snapshot timestamp t_locked, then unlock alice (advancing timestamp to t_unlocked > t_locked)
        st, _, _ = self.req("POST", "/api/users/alice/lock", {})
        self.assertEqual(st, 200)
        snap_locked = P.get_local_sync_snapshot()
        locked_entry = next(u for u in snap_locked["users"] if u["username"] == "alice")
        self.assertTrue(locked_entry["admin_locked"])

        st, _, _ = self.req("POST", "/api/users/alice/unlock", {})
        self.assertEqual(st, 200)
        snap_unlocked = P.get_local_sync_snapshot()
        unlocked_entry = next(u for u in snap_unlocked["users"] if u["username"] == "alice")
        self.assertFalse(unlocked_entry["admin_locked"])
        self.assertGreater(unlocked_entry["updated_at"], locked_entry["updated_at"])

        # Simulate an in-flight stale /api/sync/apply arriving with the older locked_entry
        st, res, _ = self.req("POST", "/api/sync/apply", {"upserts": [locked_entry], "deletes": [], "tombstones": {}})
        self.assertEqual(st, 200, res)
        self.assertEqual(res["updated"], 0)
        self.assertFalse(P._is_admin_locked("alice"))

        # CLI sync event logged within the same wall-clock second must still advance updated_at monotonically
        with open(P.SYNC_EVENTS_LOG, "a", encoding="utf-8") as f:
            f.write(f"upsert\talice\t{unlocked_entry['updated_at']}\n")
        snap_after_cli = P.get_local_sync_snapshot()
        after_cli_entry = next(u for u in snap_after_cli["users"] if u["username"] == "alice")
        self.assertGreater(after_cli_entry["updated_at"], unlocked_entry["updated_at"])

    def test_reseller_disable_uses_reseller_locked_without_clobbering_admin_lock(self):
        st, _, _ = self.req(
            "POST",
            "/api/resellers",
            {"username": "res1", "password": "res1pw", "type": "quota", "days": 30, "max_users": 10},
        )
        self.assertEqual(st, 200)
        with open(P.DB_FILE, "a", encoding="utf-8") as f:
            f.write("u_norm:pw1:2028-05-01:1:10:0:web:res1\n")
            f.write("u_adm:pw2:2028-05-01:1:10:0:web:res1\n")

        # Admin explicitly locks u_adm
        st, _, _ = self.req("POST", "/api/users/u_adm/lock", {})
        self.assertEqual(st, 200)

        # Disable reseller res1 -> both owned users get .reseller_locked
        st, tog1, _ = self.req("POST", "/api/resellers/res1/toggle", {})
        self.assertEqual(st, 200, tog1)
        self.assertFalse(tog1["enabled"])
        self.assertTrue(P._is_reseller_locked("u_norm"))
        self.assertTrue(P._is_reseller_locked("u_adm"))

        # Resetting bandwidth on u_norm while reseller is disabled must NOT unlock u_norm
        self.mock_run_cmd.reset_mock()
        st, _, _ = self.req("POST", "/api/users/u_norm/reset-bandwidth", {})
        self.assertEqual(st, 200)
        called_cmds = [c.args[0] for c in self.mock_run_cmd.call_args_list]
        self.assertNotIn(["usermod", "-U", "u_norm"], called_cmds)

        # Re-enabling reseller res1 unlocks u_norm, but MUST NOT unlock admin-locked u_adm
        self.mock_run_cmd.reset_mock()
        st, tog2, _ = self.req("POST", "/api/resellers/res1/toggle", {})
        self.assertEqual(st, 200, tog2)
        self.assertTrue(tog2["enabled"])
        self.assertFalse(P._is_reseller_locked("u_norm"))
        called_cmds2 = [c.args[0] for c in self.mock_run_cmd.call_args_list]
        self.assertIn(["usermod", "-U", "u_norm"], called_cmds2)
        self.assertNotIn(["usermod", "-U", "u_adm"], called_cmds2)

    def test_cleanup_expired_endpoint_deletes_only_expired_users_and_records_tombstones(self):
        with open(P.DB_FILE, "a", encoding="utf-8") as f:
            f.write("exp_one:pw1:2021-02-01:1:0:0:web:admin\n")
            f.write("exp_two:pw2:2022-03-15:1:0:0:web:admin\n")

        st, res, _ = self.req("POST", "/api/users/cleanup-expired", {})
        self.assertEqual(st, 200, res)
        self.assertEqual(res["count"], 2)
        self.assertEqual(set(res["deleted"]), {"exp_one", "exp_two"})
        remaining = {u["username"] for u in P.read_db()}
        self.assertEqual(remaining, {"alice"})
        tombs = P.get_local_sync_snapshot()["tombstones"]
        self.assertIn("exp_one", tombs)
        self.assertIn("exp_two", tombs)


if __name__ == "__main__":
    unittest.main()
