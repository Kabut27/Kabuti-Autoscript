#!/usr/bin/env python3
"""Kabuti Autoscript v1.1.0 - Telegram Admin Bot & Alert/Backup Daemon (stdlib only)."""
import datetime
import json
import os
import secrets
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

CONFIG_FILE = os.environ.get("KABUTI_BOT_CONF", "/etc/kabuti-autoscript/telegram.conf")
DB_DIR = "/etc/kabuti-autoscript"


def load_config(path=CONFIG_FILE):
    cfg = {
        "BOT_TOKEN": "",
        "ADMIN_IDS": "",
        "PANEL_URL": "http://127.0.0.1:44380",
        "PANEL_API_KEY": "",
        "ALERT_INTERVAL_SEC": "300",
        "DISK_ALERT_PCT": "85",
        "RAM_ALERT_PCT": "90",
        "DAILY_BACKUP": "0",
        "BACKUP_HOUR_UTC": "3",
    }
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k in cfg:
                    cfg[k] = v
    admins = set()
    for tok in cfg["ADMIN_IDS"].replace(" ", "").split(","):
        if tok.isdigit() or (tok.startswith("-") and tok[1:].isdigit()):
            admins.add(int(tok))
    cfg["admin_set"] = admins
    cfg["alert_interval"] = max(60, int(cfg["ALERT_INTERVAL_SEC"] or 300))
    cfg["disk_alert"] = max(50, min(99, int(cfg["DISK_ALERT_PCT"] or 85)))
    cfg["ram_alert"] = max(50, min(99, int(cfg["RAM_ALERT_PCT"] or 90)))
    cfg["daily_backup"] = cfg["DAILY_BACKUP"] in ("1", "true", "yes", "on")
    cfg["backup_hour"] = max(0, min(23, int(cfg["BACKUP_HOUR_UTC"] or 3)))
    return cfg


def is_admin(cfg, chat_id):
    return int(chat_id) in cfg.get("admin_set", set())


def gen_password(length=10):
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))


class PanelClient:
    def __init__(self, base_url, api_key):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def request(self, method, path, body=None, timeout=15):
        url = f"{self.base_url}{path}"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8")
                return r.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="ignore")
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {"error": raw or str(e)}
        except Exception as e:
            return 0, {"error": str(e)}


class TelegramClient:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}"

    def call(self, method, payload=None, timeout=35):
        url = f"{self.base}/{method}"
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def send_message(self, chat_id, text, reply_markup=None):
        payload = {"chat_id": chat_id, "text": text[:4000], "parse_mode": "HTML"}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            return self.call("sendMessage", payload, timeout=15)
        except Exception as e:
            print(f"[bot] sendMessage error: {e}", file=sys.stderr, flush=True)
            return None

    def send_document(self, chat_id, file_path, caption=""):
        boundary = "----KabutiBot" + secrets.token_hex(8)
        filename = os.path.basename(file_path)
        with open(file_path, "rb") as f:
            file_bytes = f.read()
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n".encode(),
        ]
        if caption:
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption}\r\n".encode())
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{filename}\"\r\nContent-Type: application/gzip\r\n\r\n".encode()
            + file_bytes
            + f"\r\n--{boundary}--\r\n".encode()
        )
        body = b"".join(parts)
        req = urllib.request.Request(
            f"{self.base}/sendDocument",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8"))


def main_keyboard():
    return {
        "inline_keyboard": [
            [{"text": "📊 Status", "callback_data": "cmd:/status"}, {"text": "🟢 Online", "callback_data": "cmd:/online"}],
            [{"text": "👥 Users", "callback_data": "cmd:/users"}, {"text": "⏱ 2h Trial", "callback_data": "cmd:/trial 2"}],
            [{"text": "🩺 Health", "callback_data": "cmd:/health"}, {"text": "💾 Backup", "callback_data": "cmd:/backup"}],
            [{"text": "📜 Audit", "callback_data": "cmd:/audit"}],
        ]
    }


def html_esc(val):
    return str(val).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def create_backup_archive(source_dir=DB_DIR):
    stamp = datetime.datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    fd, out_path = tempfile.mkstemp(prefix=f"kabuti-backup-{stamp}-", suffix=".tar.gz")
    os.close(fd)
    with tarfile.open(out_path, "w:gz") as tf:
        if os.path.exists(source_dir):
            tf.add(source_dir, arcname=os.path.basename(source_dir))
    return out_path


def handle_command(text, panel, tg=None, chat_id=None):
    parts = text.strip().split()
    if not parts:
        return "Use /help for commands."
    cmd = parts[0].split("@")[0].lower()
    args = parts[1:]

    if cmd in ("/start", "/menu", "/help"):
        return (
            "<b>🛡️ Kabuti Autoscript Bot v1.1.0</b>\n\n"
            "/status — Server &amp; services overview\n"
            "/health — Panel &amp; Kabuti Proxy /healthz\n"
            "/online — Live SSH sessions (PID &amp; IP)\n"
            "/users — List managed SSH users\n"
            "/create &lt;user&gt; &lt;pass|auto&gt; &lt;days&gt; [conn] [bw_gb]\n"
            "/trial &lt;hours&gt; [conn] [bw_gb]\n"
            "/renew &lt;user&gt; &lt;days&gt;\n"
            "/lock &lt;user&gt; | /unlock &lt;user&gt;\n"
            "/kick &lt;user&gt; [pid]\n"
            "/resetbw &lt;user&gt; | /delete &lt;user&gt;\n"
            "/audit — Recent audit events\n"
            "/backup — Send backup archive here"
        )

    if cmd == "/status":
        code, d = panel.request("GET", "/api/dashboard")
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        svcs = []
        for p in d.get("protocols", []):
            icon = "🟢" if p.get("running") else ("⚪" if not p.get("installed") else "🔴")
            svcs.append(f"{icon} {html_esc(p['name'])} ({html_esc(p['port'])})")
        return (
            f"<b>📊 Kabuti Autoscript v{html_esc(d.get('version', '1.1.0'))}</b>\n"
            f"IP: <code>{html_esc(d.get('server_ip', '-'))}</code>\n"
            f"OS: {html_esc(d.get('os_name', '-'))}\n"
            f"Uptime: {html_esc(d.get('uptime', '-'))}\n"
            f"RAM: {d.get('ram_percent', 0)}% ({d.get('ram_used_mb', 0)}/{d.get('ram_total_mb', 0)} MB)\n"
            f"Disk: {d.get('disk_percent', 0)}% ({d.get('disk_used_gb', 0)}/{d.get('disk_total_gb', 0)} GB)\n"
            f"CPU (1m): {d.get('cpu_load_1m', 0)}\n"
            f"Users: {d.get('user_count', 0)} | Online: {d.get('online_sessions', 0)} | "
            f"Expiring≤3d: {d.get('expiring_soon_count', 0)} | Expired: {d.get('expired_count', 0)}\n\n"
            + "\n".join(svcs)
        )

    if cmd == "/health":
        _, ph = panel.request("GET", "/api/health")
        _, pr = panel.request("GET", "/api/proxy/health")
        lines = [
            f"<b>🩺 Health Check</b>",
            f"Panel: <code>{html_esc(ph.get('status', 'down'))}</code> (v{html_esc(ph.get('version', '-'))})",
        ]
        if pr.get("configured"):
            for c in pr.get("checks", []):
                if c.get("ok"):
                    cd = c.get("data", {})
                    lines.append(
                        f"Proxy :{c['port']}: 🟢 active={cd.get('active_conns', 0)} total={cd.get('total_conns', 0)} rejected={cd.get('rejected', 0)}"
                    )
                else:
                    lines.append(f"Proxy :{c['port']}: 🔴 {html_esc(c.get('error', 'unreachable'))}")
        else:
            lines.append("Proxy: not configured")
        return "\n".join(lines)

    if cmd == "/online":
        code, d = panel.request("GET", "/api/sessions")
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        items = d.get("sessions", [])
        if not items:
            return "No active SSH sessions."
        lines = [f"<b>🟢 Online Sessions ({len(items)})</b>"]
        for s in items[:40]:
            ip = f" • {html_esc(s['client_ip'])}" if s.get("client_ip") else ""
            lines.append(f"• <code>{html_esc(s['username'])}</code> PID <code>{s['pid']}</code>{ip}")
        return "\n".join(lines)

    if cmd == "/users":
        code, d = panel.request("GET", "/api/users")
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        users = d.get("users", [])
        if not users:
            return "No managed users."
        lines = [f"<b>👥 Users ({len(users)})</b>"]
        for u in users[:40]:
            st = "🔴" if u.get("is_expired") else ("🟡" if u.get("is_locked") else "🟢")
            bw_used_gb = round((u.get("total_used_bytes", 0) or 0) / (1024 ** 3), 2)
            bw_lim = f"{u.get('bandwidth_gb', 0)}G" if u.get("bandwidth_gb", 0) else "∞"
            lines.append(
                f"{st} <code>{html_esc(u['username'])}</code> exp={html_esc(u.get('expire_date', '-'))} "
                f"on={u.get('online_sessions', 0)}/{u.get('conn_limit', 1)} bw={bw_used_gb}/{bw_lim}"
            )
        if len(users) > 40:
            lines.append(f"...and {len(users) - 40} more.")
        return "\n".join(lines)

    if cmd == "/create":
        if len(args) < 3:
            return "Usage: /create &lt;user&gt; &lt;pass|auto&gt; &lt;days&gt; [conn=1] [bw_gb=0]"
        un, pw, days_s = args[0], args[1], args[2]
        if pw.lower() == "auto":
            pw = gen_password()
        try:
            days = int(days_s)
            conn = int(args[3]) if len(args) > 3 else 1
            bw = float(args[4]) if len(args) > 4 else 0.0
        except ValueError:
            return "❌ days, conn, and bw_gb must be numbers."
        code, d = panel.request("POST", "/api/users", {
            "username": un, "password": pw, "days": days, "conn_limit": conn, "bandwidth_gb": bw,
        })
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        return (
            f"✅ <b>Account Created</b>\n"
            f"User: <code>{html_esc(d['username'])}</code>\n"
            f"Pass: <code>{html_esc(d['password'])}</code>\n"
            f"Expires: <code>{html_esc(d['expire_date'])}</code>\n"
            f"Devices: {d.get('conn_limit', conn)} | BW: {d.get('bandwidth_gb', bw)} GB"
        )

    if cmd == "/trial":
        try:
            hours = int(args[0]) if args else 2
            conn = int(args[1]) if len(args) > 1 else 1
            bw = float(args[2]) if len(args) > 2 else 0.0
        except ValueError:
            return "Usage: /trial &lt;hours&gt; [conn=1] [bw_gb=0]"
        code, d = panel.request("POST", "/api/users/trial", {
            "hours": hours, "conn_limit": conn, "bandwidth_gb": bw,
        })
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        return (
            f"⏱ <b>Trial Created ({hours}h)</b>\n"
            f"User: <code>{html_esc(d['username'])}</code>\n"
            f"Pass: <code>{html_esc(d['password'])}</code>\n"
            f"Expires: <code>{html_esc(d.get('expiry_time', d.get('expire_date', '-')))}</code>"
        )

    if cmd == "/renew":
        if len(args) < 2:
            return "Usage: /renew &lt;user&gt; &lt;days&gt;"
        try:
            days = int(args[1])
        except ValueError:
            return "❌ days must be an integer."
        un = urllib.parse.quote(args[0], safe="")
        code, d = panel.request("POST", f"/api/users/{un}/renew", {"days": days})
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        return f"🔄 Renewed <code>{html_esc(args[0])}</code> → expires <code>{html_esc(d.get('expire_date', '-'))}</code>"

    if cmd in ("/lock", "/unlock", "/resetbw"):
        if not args:
            return f"Usage: {cmd} &lt;user&gt;"
        action = {"/lock": "lock", "/unlock": "unlock", "/resetbw": "reset-bandwidth"}[cmd]
        un = urllib.parse.quote(args[0], safe="")
        code, d = panel.request("POST", f"/api/users/{un}/{action}")
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        return f"✅ <code>{html_esc(args[0])}</code>: {action} done."

    if cmd == "/kick":
        if not args:
            return "Usage: /kick &lt;user&gt; [pid]"
        body = {}
        if len(args) > 1:
            if not args[1].isdigit():
                return "❌ PID must be numeric."
            body["pid"] = int(args[1])
        un = urllib.parse.quote(args[0], safe="")
        code, d = panel.request("POST", f"/api/users/{un}/kick", body)
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        return f"⚡ Kicked session(s) for <code>{html_esc(args[0])}</code>."

    if cmd == "/delete":
        if not args:
            return "Usage: /delete &lt;user&gt;"
        un = urllib.parse.quote(args[0], safe="")
        code, d = panel.request("DELETE", f"/api/users/{un}")
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        return f"🗑 Deleted <code>{html_esc(args[0])}</code>."

    if cmd == "/audit":
        code, d = panel.request("GET", "/api/audit")
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        ev = d.get("events", [])[:10]
        if not ev:
            return "Audit log is empty."
        lines = ["<b>📜 Recent Audit Events</b>"]
        for e in ev:
            lines.append(
                f"• <b>{html_esc(e.get('action', ''))}</b> {html_esc(e.get('target', ''))} "
                f"by {html_esc(e.get('actor', '-'))} <i>{html_esc(e.get('ts', ''))}</i>"
            )
        return "\n".join(lines)

    if cmd == "/backup":
        if tg is None or chat_id is None:
            return "Backup requires Telegram client context."
        archive = create_backup_archive()
        try:
            tg.send_document(chat_id, archive, caption="Kabuti Autoscript backup archive")
            return "✅ Backup archive sent."
        finally:
            try:
                os.remove(archive)
            except OSError:
                pass

    return "Unknown command. Send /help to list commands."


def alert_loop(cfg, panel, tg, stop_event):
    last_alerts = {}
    last_backup_day = ""
    while not stop_event.is_set():
        stop_event.wait(cfg["alert_interval"])
        if stop_event.is_set():
            break
        now = time.time()
        code, d = panel.request("GET", "/api/dashboard")
        if code == 200:
            alerts = []
            if d.get("disk_percent", 0) >= cfg["disk_alert"]:
                alerts.append(("disk", f"⚠️ High Disk usage: {d['disk_percent']}% ({d.get('disk_used_gb', 0)}/{d.get('disk_total_gb', 0)} GB)"))
            if d.get("ram_percent", 0) >= cfg["ram_alert"]:
                alerts.append(("ram", f"⚠️ High RAM usage: {d['ram_percent']}% ({d.get('ram_used_mb', 0)}/{d.get('ram_total_mb', 0)} MB)"))
            for p in d.get("protocols", []):
                if p.get("installed") and not p.get("running"):
                    alerts.append((f"svc_{p['service']}", f"🔴 Service stopped: {p['name']}"))
            for key, msg in alerts:
                if now - last_alerts.get(key, 0) > 3600:
                    last_alerts[key] = now
                    for admin_id in cfg["admin_set"]:
                        tg.send_message(admin_id, msg)
        if cfg["daily_backup"]:
            now_dt = datetime.datetime.utcnow()
            day_key = now_dt.strftime("%Y-%m-%d")
            if now_dt.hour == cfg["backup_hour"] and day_key != last_backup_day:
                last_backup_day = day_key
                try:
                    archive = create_backup_archive()
                    for admin_id in cfg["admin_set"]:
                        tg.send_document(admin_id, archive, caption=f"Daily Kabuti Autoscript backup ({day_key})")
                    os.remove(archive)
                except Exception as e:
                    print(f"[bot] daily backup error: {e}", file=sys.stderr, flush=True)


def run_bot():
    cfg = load_config()
    if not cfg["BOT_TOKEN"] or not cfg["admin_set"] or not cfg["PANEL_API_KEY"]:
        print("Error: BOT_TOKEN, ADMIN_IDS, and PANEL_API_KEY must be set in " + CONFIG_FILE, file=sys.stderr)
        sys.exit(1)

    tg = TelegramClient(cfg["BOT_TOKEN"])
    panel = PanelClient(cfg["PANEL_URL"], cfg["PANEL_API_KEY"])
    stop_event = threading.Event()
    threading.Thread(target=alert_loop, args=(cfg, panel, tg, stop_event), daemon=True).start()

    print("[bot] Kabuti Autoscript Telegram Bot v1.1.0 started.", flush=True)
    offset = 0
    while True:
        try:
            resp = tg.call("getUpdates", {"offset": offset, "timeout": 25}, timeout=35)
            for upd in resp.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message")
                cb = upd.get("callback_query")
                if cb:
                    chat_id = cb["message"]["chat"]["id"]
                    data = cb.get("data", "")
                    if not is_admin(cfg, chat_id):
                        continue
                    try:
                        tg.call("answerCallbackQuery", {"callback_query_id": cb["id"]}, timeout=10)
                    except Exception:
                        pass
                    if data.startswith("cmd:"):
                        reply = handle_command(data[4:], panel, tg=tg, chat_id=chat_id)
                        tg.send_message(chat_id, reply, reply_markup=main_keyboard())
                    continue
                if not msg or "text" not in msg:
                    continue
                chat_id = msg["chat"]["id"]
                if not is_admin(cfg, chat_id):
                    tg.send_message(chat_id, "⛔ Unauthorized.")
                    continue
                reply = handle_command(msg["text"], panel, tg=tg, chat_id=chat_id)
                tg.send_message(chat_id, reply, reply_markup=main_keyboard())
        except KeyboardInterrupt:
            stop_event.set()
            print("[bot] stopped.", flush=True)
            return
        except Exception as e:
            print(f"[bot] polling error: {e}", file=sys.stderr, flush=True)
            time.sleep(5)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--version":
        print("Kabuti Autoscript Telegram Bot v1.1.0")
        sys.exit(0)
    run_bot()
