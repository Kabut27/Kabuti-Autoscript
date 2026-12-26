#!/usr/bin/env python3
"""Kabuti Autoscript v1.3.0 - Full-Control Telegram Admin Bot (pure Python 3 stdlib)."""
import datetime
import json
import os
import re
import secrets
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

APP_VERSION = "1.3.0"
CONFIG_FILE = os.environ.get("KABUTI_BOT_CONF", "/etc/kabuti-autoscript/telegram.conf")
DB_DIR = "/etc/kabuti-autoscript"
USERS_PER_PAGE = 8
USERNAME_RE = re.compile(r"^[a-zA-Z0-9_]{3,32}$")

# In-memory per-admin interactive wizard state: chat_id -> {"step": str, "data": dict, "ts": float}
STATES = {}
STATE_TTL_SEC = 600
# In-memory per-admin active target node: chat_id -> {"id": "local"|node_id, "name": str, "country": str}
ACTIVE_NODE = {}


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
        "EXPIRY_ALERT_DAYS": "2",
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
    cfg["expiry_alert_days"] = max(1, min(14, int(cfg["EXPIRY_ALERT_DAYS"] or 2)))
    return cfg


def is_admin(cfg, chat_id):
    return int(chat_id) in cfg.get("admin_set", set())


def gen_password(length=10):
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def html_esc(val):
    return str(val).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fmt_bw(num_bytes):
    if not num_bytes:
        return "0 MB"
    gb = num_bytes / (1024 ** 3)
    if gb >= 1:
        return f"{gb:.2f} GB"
    return f"{num_bytes / (1024 ** 2):.0f} MB"


def days_left_label(expire_date):
    if not expire_date or expire_date == "Never":
        return "Never"
    try:
        exp = datetime.datetime.strptime(expire_date, "%Y-%m-%d").date()
        delta = (exp - datetime.datetime.now().date()).days
        if delta < 0:
            return f"Expired {abs(delta)}d ago"
        if delta == 0:
            return "Today"
        return f"{delta}d left"
    except ValueError:
        return expire_date


def set_state(chat_id, step, data=None):
    STATES[int(chat_id)] = {"step": step, "data": dict(data or {}), "ts": time.time()}


def get_state(chat_id):
    st = STATES.get(int(chat_id))
    if not st:
        return None
    if time.time() - st["ts"] > STATE_TTL_SEC:
        STATES.pop(int(chat_id), None)
        return None
    return st


def clear_state(chat_id):
    STATES.pop(int(chat_id), None)


def get_active_node(chat_id):
    if chat_id is None:
        return {"id": "local", "name": "Local", "country": ""}
    return ACTIVE_NODE.get(int(chat_id), {"id": "local", "name": "Local", "country": ""})


def set_active_node(chat_id, node_id, name="", country=""):
    if chat_id is None:
        return
    if not node_id or node_id == "local":
        ACTIVE_NODE.pop(int(chat_id), None)
    else:
        ACTIVE_NODE[int(chat_id)] = {"id": node_id, "name": name or node_id, "country": country or ""}


def scoped_panel(local_panel, chat_id):
    active = get_active_node(chat_id)
    if active["id"] == "local":
        return local_panel
    return NodePanelProxy(local_panel, active["id"])


class NodePanelProxy:
    """Routes Panel API calls through local panel's /api/nodes/{id}/action proxy."""
    def __init__(self, local_panel, node_id):
        self.local_panel = local_panel
        self.node_id = node_id

    def request(self, method, path, body=None, timeout=8):
        nid = urllib.parse.quote(self.node_id, safe="")
        payload = {"method": method, "path": path}
        if body is not None:
            payload["body"] = body
        return self.local_panel.request("POST", f"/api/nodes/{nid}/action", payload, timeout=timeout)


class PanelClient:
    def __init__(self, base_url, api_key):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def request(self, method, path, body=None, timeout=8):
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

    def register_commands(self):
        cmds = [
            {"command": "start", "description": "Open main control panel"},
            {"command": "users", "description": "Browse & control SSH users"},
            {"command": "user", "description": "Open control card: /user <name>"},
            {"command": "find", "description": "Search users: /find <query>"},
            {"command": "create", "description": "Create user wizard or args"},
            {"command": "trial", "description": "Create quick trial account"},
            {"command": "bulk", "description": "Bulk create: /bulk pfx qty days"},
            {"command": "online", "description": "Live SSH sessions & kick"},
            {"command": "nodes", "description": "Switch/manage VPS nodes"},
            {"command": "sync", "description": "Sync shared users across all nodes"},
            {"command": "strikes", "description": "Multi-login strikes & locks"},
            {"command": "resellers", "description": "Manage resellers & credits"},
            {"command": "services", "description": "Service status & restart"},
            {"command": "status", "description": "Server overview"},
            {"command": "health", "description": "Panel & Proxy /healthz"},
            {"command": "audit", "description": "Recent audit events"},
            {"command": "backup", "description": "Send backup archive"},
            {"command": "cancel", "description": "Cancel current wizard step"},
        ]
        try:
            self.call("setMyCommands", {"commands": cmds}, timeout=15)
        except Exception as e:
            print(f"[bot] setMyCommands warning: {e}", file=sys.stderr, flush=True)

    def send_message(self, chat_id, text, reply_markup=None):
        payload = {"chat_id": chat_id, "text": text[:4000], "parse_mode": "HTML", "disable_web_page_preview": True}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            return self.call("sendMessage", payload, timeout=15)
        except Exception as e:
            print(f"[bot] sendMessage error: {e}", file=sys.stderr, flush=True)
            return None

    def edit_message(self, chat_id, message_id, text, reply_markup=None):
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:4000],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            return self.call("editMessageText", payload, timeout=15)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="ignore")
            if "message is not modified" in raw.lower():
                return None
            return self.send_message(chat_id, text, reply_markup=reply_markup)
        except Exception:
            return self.send_message(chat_id, text, reply_markup=reply_markup)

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


# --- KEYBOARDS & VIEWS ---
def active_node_badge(chat_id):
    n = get_active_node(chat_id)
    if n["id"] == "local":
        return "📍 Local"
    cc = f" ({html_esc(n['country'])})" if n.get("country") else ""
    return f"🌍 {html_esc(n['name'])}{cc}"


def home_view(chat_id=None):
    text = (
        f"<b>🛡️ Kabuti Autoscript Control Center</b> <code>v{APP_VERSION}</code>\n"
        f"Active Node: <b>{active_node_badge(chat_id)}</b>\n"
        "<i>Select an action below or type /help for commands.</i>"
    )
    kb = {
        "inline_keyboard": [
            [{"text": "👥 Users", "callback_data": "ul:all:0"}, {"text": "🟢 Online", "callback_data": "on:0"}],
            [{"text": "➕ Create User", "callback_data": "wz:start"}, {"text": "⏱ Quick Trial", "callback_data": "tr:menu"}],
            [{"text": "🔍 Search User", "callback_data": "wz:search"}, {"text": "🤝 Resellers", "callback_data": "rl:0"}],
            [{"text": "🌐 Nodes", "callback_data": "nd:list"}, {"text": "⚠️ Strikes", "callback_data": "st:view"}],
            [{"text": "📡 Services", "callback_data": "sv:list"}, {"text": "📊 Status", "callback_data": "sys:status"}],
            [{"text": "🩺 Health", "callback_data": "sys:health"}, {"text": "📜 Audit Log", "callback_data": "sys:audit"}],
            [{"text": "💾 Backup Now", "callback_data": "sys:backup"}, {"text": "❓ Commands", "callback_data": "sys:help"}],
        ]
    }
    return text, kb


def back_home_kb():
    return {"inline_keyboard": [[{"text": "🏠 Main Menu", "callback_data": "home"}]]}


def get_host_and_proxy(panel):
    code, d = panel.request("GET", "/api/dashboard")
    if code != 200:
        return "YOUR_SERVER_IP", 8080
    host = d.get("domain") or d.get("server_ip") or "YOUR_SERVER_IP"
    ports = d.get("proxy_ports") or [8080]
    return host, ports[0]


def format_customer_card(u, host, proxy_port=8080, is_trial=False):
    header = "⏱ <b>TRIAL VPN ACCOUNT</b>" if is_trial else "🛡️ <b>SSH / VPN ACCOUNT DETAILS</b>"
    bw_val = f"{u.get('bandwidth_gb', 0)} GB" if u.get("bandwidth_gb", 0) else "Unlimited"
    exp = u.get("expiry_time") or u.get("expire_date") or "-"
    payload = f"GET / HTTP/1.1[crlf]Host: {host}[crlf]Upgrade: websocket[crlf]x-kabuti-backend-port: 22[crlf][crlf]"
    return (
        f"{header}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Host/IP: <code>{html_esc(host)}</code>\n"
        f"Username: <code>{html_esc(u['username'])}</code>\n"
        f"Password: <code>{html_esc(u['password'])}</code>\n"
        f"Expires: <code>{html_esc(exp)}</code>\n"
        f"Devices: <code>{u.get('conn_limit', 1)}</code> | Bandwidth: <code>{html_esc(bw_val)}</code>\n"
        f"SSH Direct: <code>22</code> | Kabuti Proxy: <code>{proxy_port}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>Payload:</b>\n<code>{html_esc(payload)}</code>\n\n"
        "<i>Forward this message to your customer.</i>"
    )


def build_status_view(panel):
    code, d = panel.request("GET", "/api/dashboard")
    if code != 200:
        return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}", back_home_kb()
    svcs = []
    for p in d.get("protocols", []):
        icon = "🟢" if p.get("running") else ("⚪" if not p.get("installed") else "🔴")
        svcs.append(f"{icon} {html_esc(p['name'])} (<code>{html_esc(p['port'])}</code>)")
    host_line = f"\nDomain: <code>{html_esc(d['domain'])}</code>" if d.get("domain") else ""
    text = (
        f"<b>📊 Server Overview</b> <code>v{html_esc(d.get('version', APP_VERSION))}</code>\n"
        f"IP: <code>{html_esc(d.get('server_ip', '-'))}</code>{host_line}\n"
        f"OS: {html_esc(d.get('os_name', '-'))}\n"
        f"Uptime: {html_esc(d.get('uptime', '-'))}\n"
        f"RAM: <b>{d.get('ram_percent', 0)}%</b> ({d.get('ram_used_mb', 0)}/{d.get('ram_total_mb', 0)} MB)\n"
        f"Disk: <b>{d.get('disk_percent', 0)}%</b> ({d.get('disk_used_gb', 0)}/{d.get('disk_total_gb', 0)} GB)\n"
        f"CPU (1m): <b>{d.get('cpu_load_1m', 0)}</b>\n"
        f"Users: <b>{d.get('user_count', 0)}</b> | Online: <b>{d.get('online_sessions', 0)}</b> | "
        f"≤3d: <b>{d.get('expiring_soon_count', 0)}</b> | Exp: <b>{d.get('expired_count', 0)}</b>\n\n"
        + "\n".join(svcs)
    )
    kb = {"inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "sys:status"}, {"text": "🏠 Menu", "callback_data": "home"}]]}
    return text, kb


def build_health_view(panel):
    _, ph = panel.request("GET", "/api/health")
    _, pr = panel.request("GET", "/api/proxy/health")
    lines = [
        "<b>🩺 System Health</b>",
        f"Panel API: <code>{html_esc(ph.get('status', 'down'))}</code> (v{html_esc(ph.get('version', '-'))})",
    ]
    if pr.get("configured"):
        for c in pr.get("checks", []):
            if c.get("ok"):
                cd = c.get("data", {})
                lines.append(
                    f"Proxy :{c['port']}: 🟢 active={cd.get('active_conns', 0)} "
                    f"total={cd.get('total_conns', 0)} rejected={cd.get('rejected', 0)}"
                )
            else:
                lines.append(f"Proxy :{c['port']}: 🔴 {html_esc(c.get('error', 'unreachable'))}")
    else:
        lines.append("Proxy: ⚪ not configured")
    kb = {"inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "sys:health"}, {"text": "🏠 Menu", "callback_data": "home"}]]}
    return "\n".join(lines), kb


def build_online_view(panel):
    code, d = panel.request("GET", "/api/sessions")
    if code != 200:
        return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}", back_home_kb()
    items = d.get("sessions", [])
    if not items:
        return "🟢 <b>Online Sessions (0)</b>\nNo active SSH sessions right now.", {
            "inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "on:0"}, {"text": "🏠 Menu", "callback_data": "home"}]]
        }
    lines = [f"<b>🟢 Online Sessions ({len(items)})</b>"]
    rows = []
    for s in items[:15]:
        ip = f" • {html_esc(s['client_ip'])}" if s.get("client_ip") else ""
        lines.append(f"• <code>{html_esc(s['username'])}</code> PID <code>{s['pid']}</code>{ip}")
        rows.append([
            {"text": f"👤 {s['username']}", "callback_data": f"uv:{s['username']}"},
            {"text": f"⚡ Kick {s['pid']}", "callback_data": f"kp:{s['username']}:{s['pid']}"},
        ])
    rows.append([{"text": "🔄 Refresh", "callback_data": "on:0"}, {"text": "🏠 Menu", "callback_data": "home"}])
    return "\n".join(lines), {"inline_keyboard": rows}


def _filter_users(users, flt, query=""):
    q = query.strip().lower()
    out = []
    for u in users:
        if q and q not in u["username"].lower():
            continue
        if flt == "online" and not (u.get("online_sessions", 0) > 0):
            continue
        if flt == "expired" and not u.get("is_expired"):
            continue
        if flt == "locked" and not (u.get("is_locked") and not u.get("is_expired")):
            continue
        if flt == "active" and (u.get("is_locked") or u.get("is_expired")):
            continue
        out.append(u)
    return out


def build_users_list_view(panel, flt="all", page=0, query=""):
    code, d = panel.request("GET", "/api/users")
    if code != 200:
        return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}", back_home_kb()
    all_users = d.get("users", [])
    filtered = _filter_users(all_users, flt, query)
    total = len(filtered)
    pages = max(1, (total + USERS_PER_PAGE - 1) // USERS_PER_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = filtered[page * USERS_PER_PAGE:(page + 1) * USERS_PER_PAGE]

    title = f"🔍 Search: {html_esc(query)}" if query else f"👥 Users ({flt.title()})"
    lines = [f"<b>{title} — {total} total</b> (Page {page + 1}/{pages})"]
    rows = []
    if not query:
        rows.append([
            {"text": ("• All" if flt == "all" else "All"), "callback_data": "ul:all:0"},
            {"text": ("• Online" if flt == "online" else "Online"), "callback_data": "ul:online:0"},
            {"text": ("• Locked" if flt == "locked" else "Locked"), "callback_data": "ul:locked:0"},
            {"text": ("• Exp" if flt == "expired" else "Exp"), "callback_data": "ul:expired:0"},
        ])
    if not chunk:
        lines.append("<i>No matching users.</i>")
    else:
        for i in range(0, len(chunk), 2):
            pair = []
            for u in chunk[i:i + 2]:
                ic = "🔴" if u.get("is_expired") else ("🟡" if u.get("is_locked") else ("⚡" if u.get("online_sessions", 0) > 0 else "🟢"))
                pair.append({"text": f"{ic} {u['username']}", "callback_data": f"uv:{u['username']}"})
            rows.append(pair)
    if pages > 1 and not query:
        nav = []
        if page > 0:
            nav.append({"text": "◀ Prev", "callback_data": f"ul:{flt}:{page - 1}"})
        if page < pages - 1:
            nav.append({"text": "Next ▶", "callback_data": f"ul:{flt}:{page + 1}"})
        rows.append(nav)
    rows.append([
        {"text": "➕ Create", "callback_data": "wz:start"},
        {"text": "🔍 Search", "callback_data": "wz:search"},
        {"text": "🏠 Menu", "callback_data": "home"},
    ])
    return "\n".join(lines), {"inline_keyboard": rows}


def fetch_user(panel, username):
    code, d = panel.request("GET", "/api/users")
    if code != 200:
        return None
    for u in d.get("users", []):
        if u["username"] == username:
            return u
    return None


def build_user_card_view(panel, username):
    u = fetch_user(panel, username)
    if not u:
        return f"❌ User <code>{html_esc(username)}</code> not found.", {
            "inline_keyboard": [[{"text": "👥 Users", "callback_data": "ul:all:0"}, {"text": "🏠 Menu", "callback_data": "home"}]]
        }
    reason_map = {
        "admin": "🟡 Locked (Admin)",
        "reseller": "🟡 Locked (Reseller Off)",
        "strike_ban": "⛔ Locked (Strike Ban)",
        "strike_temp": "⏳ Locked (Temp Strike)",
        "bw": "📦 Locked (BW Limit)",
        "daily_bw": "📅 Locked (Daily BW)",
        "conn": "⏳ Locked (Conn Cooldown)",
        "system": "🟡 Locked",
    }
    if u.get("is_expired"):
        status = "🔴 Expired"
    elif u.get("is_locked"):
        status = reason_map.get(u.get("lock_reason", ""), "🟡 Locked")
    else:
        status = "🟢 Active"
    bw_used = fmt_bw(u.get("total_used_bytes", 0))
    bw_lim = f"{u.get('bandwidth_gb', 0)} GB" if u.get("bandwidth_gb", 0) else "∞"
    daily_lim = f"{u.get('daily_bandwidth_gb', 0)} GB/day" if u.get("daily_bandwidth_gb", 0) else "∞"
    strikes = int(u.get("strikes", 0) or 0)
    strike_until = int(u.get("strike_until", 0) or 0)
    strike_banned = bool(u.get("strike_banned"))
    strike_line = ""
    if strike_banned:
        strike_line = f"\nStrikes: <b>⛔ Auto-banned</b> ({strikes} strike(s))"
    elif strike_until > 0:
        until_s = datetime.datetime.fromtimestamp(strike_until, datetime.timezone.utc).strftime("%H:%M UTC")
        strike_line = f"\nStrikes: <b>⏳ Temp-locked until {until_s}</b> ({strikes} strike(s))"
    elif strikes > 0:
        strike_line = f"\nStrikes: <b>⚠️ {strikes}</b>"

    text = (
        f"<b>👤 User: <code>{html_esc(u['username'])}</code></b>\n"
        f"Status: {status}\n"
        f"Password: <tg-spoiler><code>{html_esc(u['password'])}</code></tg-spoiler>\n"
        f"Expires: <code>{html_esc(u.get('expire_date', '-'))}</code> ({html_esc(days_left_label(u.get('expire_date', '')))})\n"
        f"Sessions: <b>{u.get('online_sessions', 0)}</b> / {u.get('conn_limit', 1)}\n"
        f"Bandwidth: <code>{bw_used}</code> / <code>{bw_lim}</code> (Daily: {daily_lim})\n"
        f"Type: {html_esc(u.get('account_type', '-'))} | Owner: {html_esc(u.get('owner', 'admin'))}"
        f"{strike_line}"
    )
    un = u["username"]
    lk_btn = {"text": "🔓 Unlock", "callback_data": f"ua:unlock:{un}"} if u.get("is_locked") else {"text": "🔒 Lock", "callback_data": f"ua:lock:{un}"}
    rows = [
        [{"text": "🔄 +7d", "callback_data": f"ur:{un}:7"}, {"text": "🔄 +30d", "callback_data": f"ur:{un}:30"}],
        [{"text": "🔑 Reset Pass", "callback_data": f"up:{un}"}, {"text": "📱 Devices", "callback_data": f"ud:{un}"}],
        [{"text": "📊 BW Limit", "callback_data": f"ub:{un}"}, {"text": "♻️ Reset BW", "callback_data": f"ua:reset-bandwidth:{un}"}],
        [lk_btn, {"text": "⚡ Kick", "callback_data": f"ua:kick:{un}"}],
    ]
    if strikes > 0 or strike_until > 0 or strike_banned:
        rows.append([{"text": "🧹 Reset Strikes", "callback_data": f"ua:reset-strikes:{un}"}])
    rows.append([{"text": "📋 Customer Card", "callback_data": f"uc:{un}"}, {"text": "🗑 Delete", "callback_data": f"ux:{un}"}])
    rows.append([{"text": "◀ Users", "callback_data": "ul:all:0"}, {"text": "🏠 Menu", "callback_data": "home"}])
    return text, {"inline_keyboard": rows}


def build_resellers_view(panel):
    code, d = panel.request("GET", "/api/resellers")
    if code != 200:
        return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}", back_home_kb()
    items = d.get("resellers", [])
    if not items:
        return "<b>🤝 Resellers (0)</b>\n<i>No resellers yet. Use /addreseller &lt;user&gt; &lt;pass|auto&gt; &lt;days&gt; &lt;max_users&gt;.</i>", back_home_kb()
    lines = [f"<b>🤝 Resellers ({len(items)})</b>"]
    rows = []
    for r in items[:20]:
        st = "🟢" if r.get("enabled") and not r.get("is_expired") else "🔴"
        info = f"{r.get('credits', 0)} cr" if r.get("type") == "credits" else f"{r.get('created_users', 0)}/{r.get('max_users', 0)}"
        lines.append(f"{st} <code>{html_esc(r['username'])}</code> ({r.get('type', 'quota')}: {info})")
        rows.append([{"text": f"{st} {r['username']} ({info})", "callback_data": f"rv:{r['username']}"}])
    rows.append([{"text": "🔄 Refresh", "callback_data": "rl:0"}, {"text": "🏠 Menu", "callback_data": "home"}])
    return "\n".join(lines), {"inline_keyboard": rows}


def build_reseller_card_view(panel, name):
    code, d = panel.request("GET", "/api/resellers")
    if code != 200:
        return f"❌ Error ({code})", back_home_kb()
    r = next((x for x in d.get("resellers", []) if x["username"] == name), None)
    if not r:
        return f"❌ Reseller <code>{html_esc(name)}</code> not found.", back_home_kb()
    is_cr = r.get("type") == "credits"
    st = "🔴 Expired" if r.get("is_expired") and not is_cr else ("🟢 Enabled" if r.get("enabled") else "🟡 Disabled")
    text = (
        f"<b>🤝 Reseller: <code>{html_esc(r['username'])}</code></b>\n"
        f"Status: {st} | Type: <code>{r.get('type', 'quota')}</code>\n"
        f"Password: <tg-spoiler><code>{html_esc(r['password'])}</code></tg-spoiler>\n"
        + (f"Credits: <b>{r.get('credits', 0)}</b>" if is_cr else f"Users: <b>{r.get('created_users', 0)}/{r.get('max_users', 0)}</b> | Exp: <code>{html_esc(r.get('expire_date', '-'))}</code>")
    )
    tog_txt = "🔒 Disable" if r.get("enabled") else "🔓 Enable"
    rows = [[{"text": tog_txt, "callback_data": f"rt:{name}"}, {"text": "🗑 Delete", "callback_data": f"rx:{name}"}]]
    if is_cr:
        rows.insert(0, [
            {"text": "+1 Credit", "callback_data": f"rc:{name}:1"},
            {"text": "+5 Credits", "callback_data": f"rc:{name}:5"},
            {"text": "+10 Credits", "callback_data": f"rc:{name}:10"},
        ])
    rows.append([{"text": "◀ Resellers", "callback_data": "rl:0"}, {"text": "🏠 Menu", "callback_data": "home"}])
    return text, {"inline_keyboard": rows}


def build_services_view(panel):
    code, items = panel.request("GET", "/api/protocols")
    if code != 200 or not isinstance(items, list):
        return "❌ Failed to fetch services.", back_home_kb()
    lines = ["<b>📡 Services Control</b>"]
    rows = []
    for p in items:
        if not p.get("installed"):
            lines.append(f"⚪ {html_esc(p['name'])} (not installed)")
            continue
        ic = "🟢" if p.get("running") else "🔴"
        lines.append(f"{ic} {html_esc(p['name'])} — port <code>{html_esc(p['port'])}</code>")
        rows.append([{"text": f"🔄 Restart {p['name']}", "callback_data": f"sr:{p['service']}"}])
    rows.append([{"text": "🔄 Refresh", "callback_data": "sv:list"}, {"text": "🏠 Menu", "callback_data": "home"}])
    return "\n".join(lines), {"inline_keyboard": rows}


def build_trial_menu():
    return "<b>⏱ Quick Trial Account</b>\nSelect trial duration:", {
        "inline_keyboard": [
            [{"text": "1 Hour", "callback_data": "tr:go:1"}, {"text": "2 Hours", "callback_data": "tr:go:2"}, {"text": "6 Hours", "callback_data": "tr:go:6"}],
            [{"text": "12 Hours", "callback_data": "tr:go:12"}, {"text": "24 Hours", "callback_data": "tr:go:24"}, {"text": "72 Hours", "callback_data": "tr:go:72"}],
            [{"text": "🏠 Main Menu", "callback_data": "home"}],
        ]
    }


def build_nodes_view(local_panel, chat_id):
    code, d = local_panel.request("GET", "/api/nodes?check=1")
    active_id = get_active_node(chat_id)["id"]
    lines = ["<b>🌐 Multi-Server Nodes</b>"]
    local_mark = " ✓" if active_id == "local" else ""
    lines.append(f"• 📍 <b>Local Server</b>{local_mark}")
    rows = [[{"text": f"📍 Local{local_mark}", "callback_data": "nd:use:local"}]]
    nodes = d.get("nodes", []) if code == 200 else []
    if code != 200:
        lines.append(f"<i>Remote check error ({code}): {html_esc(d.get('error', 'Failed'))}</i>")
    elif not nodes:
        lines.append("<i>No remote VPS nodes added yet.</i>")
    else:
        for n in nodes:
            nid = n.get("id", "")
            cc = f" ({html_esc(n['country'])})" if n.get("country") else ""
            mark = " ✓" if active_id == nid else ""
            if n.get("online"):
                lines.append(
                    f"• 🟢 <b>{html_esc(n.get('name', nid))}</b>{cc} [<code>{html_esc(nid)}</code>]{mark} — "
                    f"Users: {n.get('user_count', 0)}, Online: {n.get('online_sessions', 0)}, RAM: {n.get('ram_percent', 0)}%"
                )
            else:
                lines.append(
                    f"• 🔴 <b>{html_esc(n.get('name', nid))}</b>{cc} [<code>{html_esc(nid)}</code>]{mark} — "
                    f"<i>{html_esc(n.get('error', 'offline'))}</i>"
                )
            rows.append([{"text": f"{'🟢' if n.get('online') else '🔴'} {n.get('name', nid)}{mark}", "callback_data": f"nd:use:{nid}"}])
    sy = d.get("sync", {}) if code == 200 and isinstance(d, dict) else {}
    if sy:
        en_lbl = "ON" if sy.get("sync_enabled", True) else "PAUSED"
        lines.append(f"\n🔄 <b>Auto-Sync Users:</b> <code>{en_lbl}</code> — <i>{html_esc(sy.get('last_sync_summary', 'Ready'))}</i>")
    lines.append("\n<i>Add: /addnode &lt;id&gt; &lt;name&gt; &lt;url&gt; &lt;api_key&gt; [cc]\nRemove: /delnode &lt;id&gt; | Sync: /sync</i>")
    if nodes:
        rows.append([
            {"text": "🔄 Sync Users Now", "callback_data": "nd:sync"},
            {"text": "⏸ Pause Sync" if sy.get("sync_enabled", True) else "▶️ Enable Sync", "callback_data": "nd:synctog"},
        ])
    rows.append([{"text": "🔄 Refresh", "callback_data": "nd:list"}, {"text": "🏠 Menu", "callback_data": "home"}])
    return "\n".join(lines), {"inline_keyboard": rows}


def build_strikes_view(panel):
    code, d = panel.request("GET", "/api/strikes")
    if code != 200:
        return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}", back_home_kb()
    cfg = d.get("config", {})
    en = bool(cfg.get("enabled", True))
    win = cfg.get("window_min", 60)
    tlock = cfg.get("temp_lock_min", 15)
    thresh = cfg.get("ban_threshold", 3)
    lines = [
        "<b>⚠️ Smart Multi-Login Strike System</b>",
        f"Status: <b>{'🟢 Enabled' if en else '⚪ Disabled'}</b> | Window: <b>{win}m</b>",
        f"Strike 2+: Temp-lock <b>{tlock}m</b> | Auto-ban at: <b>{thresh}</b> strikes",
    ]
    rows = [[{"text": "🔴 Disable" if en else "🟢 Enable", "callback_data": "st:toggle"}]]
    offenders = d.get("offenders", [])
    if offenders:
        lines.append("\n<b>Active Offenders:</b>")
        for o in offenders[:10]:
            un = o["username"]
            badge = "⛔ Banned" if o.get("strike_banned") else ("⏳ Temp-locked" if o.get("strike_until", 0) > 0 else f"⚠️ {o.get('strikes', 0)}")
            lines.append(f"• <code>{html_esc(un)}</code> — {badge} ({o.get('strikes', 0)}/{thresh})")
            rows.append([
                {"text": f"👤 {un}", "callback_data": f"uv:{un}"},
                {"text": f"🧹 Reset {un}", "callback_data": f"st:reset:{un}"},
            ])
    else:
        lines.append("\n<i>No active offenders right now.</i>")
    events = d.get("events", [])[:6]
    if events:
        lines.append("\n<b>Recent Events:</b>")
        for ev in events:
            lines.append(
                f"• <code>{html_esc(ev.get('user', '-'))}</code> → <b>{html_esc(ev.get('action', ''))}</b> "
                f"({ev.get('strikes', 0)}/{ev.get('threshold', thresh)}) <i>{html_esc(ev.get('ts', ''))}</i>"
            )
    rows.append([{"text": "🔄 Refresh", "callback_data": "st:view"}, {"text": "🏠 Menu", "callback_data": "home"}])
    return "\n".join(lines), {"inline_keyboard": rows}


def build_audit_view(panel):
    code, d = panel.request("GET", "/api/audit")
    if code != 200:
        return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}", back_home_kb()
    ev = d.get("events", [])[:12]
    if not ev:
        return "<b>📜 Audit Log</b>\n<i>No events yet.</i>", back_home_kb()
    lines = ["<b>📜 Recent Audit Events</b>"]
    for e in ev:
        tgt = f" → <code>{html_esc(e['target'])}</code>" if e.get("target") else ""
        lines.append(f"• <b>{html_esc(e.get('action', ''))}</b>{tgt} by {html_esc(e.get('actor', '-'))} <i>{html_esc(e.get('ts', ''))}</i>")
    kb = {"inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "sys:audit"}, {"text": "🏠 Menu", "callback_data": "home"}]]}
    return "\n".join(lines), kb


def create_backup_archive(source_dir=DB_DIR):
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    fd, out_path = tempfile.mkstemp(prefix=f"kabuti-backup-{stamp}-", suffix=".tar.gz")
    os.close(fd)
    with tarfile.open(out_path, "w:gz") as tf:
        if os.path.exists(source_dir):
            tf.add(source_dir, arcname=os.path.basename(source_dir))
    return out_path


def _finish_wizard_create(panel, data):
    code, d = panel.request("POST", "/api/users", {
        "username": data["username"],
        "password": data["password"],
        "days": data["days"],
        "conn_limit": data["conn_limit"],
        "bandwidth_gb": data["bandwidth_gb"],
    })
    if code != 200:
        return f"❌ Failed ({code}): {html_esc(d.get('error', 'Error'))}", back_home_kb()
    host, proxy_port = get_host_and_proxy(panel)
    card = format_customer_card(d, host, proxy_port=proxy_port)
    kb = {"inline_keyboard": [
        [{"text": "👤 Manage User", "callback_data": f"uv:{d['username']}"}, {"text": "➕ Create Another", "callback_data": "wz:start"}],
        [{"text": "🏠 Main Menu", "callback_data": "home"}],
    ]}
    return card, kb


def handle_wizard_text(chat_id, text, panel):
    st = get_state(chat_id)
    if not st:
        return None
    step = st["step"]
    data = st["data"]
    val = text.strip()
    active_panel = scoped_panel(panel, chat_id)

    if val.lower() == "/cancel":
        clear_state(chat_id)
        return home_view(chat_id)

    if step == "search":
        clear_state(chat_id)
        return build_users_list_view(active_panel, flt="all", page=0, query=val)

    if step == "create_user":
        if not USERNAME_RE.match(val):
            return "❌ Username must be 3-32 chars (letters, numbers, underscore). Try again or /cancel.", None
        data["username"] = val
        set_state(chat_id, "create_pass", data)
        return (
            f"<b>➕ New User: <code>{html_esc(val)}</code></b>\nStep 2/5: Send a password or tap Auto Generate:",
            {"inline_keyboard": [[{"text": "🎲 Auto Generate", "callback_data": "wz:autopass"}, {"text": "❌ Cancel", "callback_data": "wz:cancel"}]]},
        )

    if step == "create_pass":
        if val.lower() == "auto":
            data["password"] = gen_password()
        else:
            if ":" in val or any(c.isspace() for c in val) or len(val) < 1 or len(val) > 64:
                return "❌ Password must be 1-64 chars without ':' or spaces. Try again or tap Auto Generate.", None
            data["password"] = val
        set_state(chat_id, "create_days", data)
        return _wizard_days_view(data)

    if step == "create_days":
        if not val.isdigit() or int(val) < 1:
            return "❌ Enter a valid number of days (e.g. 30) or tap a button.", None
        data["days"] = int(val)
        set_state(chat_id, "create_conn", data)
        return _wizard_conn_view(data)

    if step == "create_conn":
        if not val.isdigit() or int(val) < 1:
            return "❌ Enter a valid device limit (e.g. 1).", None
        data["conn_limit"] = int(val)
        set_state(chat_id, "create_bw", data)
        return _wizard_bw_view(data)

    if step == "create_bw":
        try:
            bw = float(val)
            if bw < 0:
                raise ValueError()
        except ValueError:
            return "❌ Enter bandwidth in GB (0 = unlimited).", None
        data["bandwidth_gb"] = bw
        clear_state(chat_id)
        return _finish_wizard_create(active_panel, data)

    clear_state(chat_id)
    return None


def _wizard_days_view(data):
    return (
        f"<b>➕ New User: <code>{html_esc(data['username'])}</code></b>\nStep 3/5: Pick duration (or type custom days):",
        {"inline_keyboard": [
            [{"text": "7 Days", "callback_data": "wz:d:7"}, {"text": "14 Days", "callback_data": "wz:d:14"}, {"text": "30 Days", "callback_data": "wz:d:30"}],
            [{"text": "60 Days", "callback_data": "wz:d:60"}, {"text": "90 Days", "callback_data": "wz:d:90"}, {"text": "❌ Cancel", "callback_data": "wz:cancel"}],
        ]},
    )


def _wizard_conn_view(data):
    return (
        f"<b>➕ New User: <code>{html_esc(data['username'])}</code></b> ({data['days']}d)\nStep 4/5: Max concurrent devices:",
        {"inline_keyboard": [
            [{"text": "1 Device", "callback_data": "wz:c:1"}, {"text": "2 Devices", "callback_data": "wz:c:2"}],
            [{"text": "3 Devices", "callback_data": "wz:c:3"}, {"text": "5 Devices", "callback_data": "wz:c:5"}],
            [{"text": "❌ Cancel", "callback_data": "wz:cancel"}],
        ]},
    )


def _wizard_bw_view(data):
    return (
        f"<b>➕ New User: <code>{html_esc(data['username'])}</code></b> ({data['days']}d, {data['conn_limit']} dev)\nStep 5/5: Bandwidth limit:",
        {"inline_keyboard": [
            [{"text": "∞ Unlimited", "callback_data": "wz:b:0"}, {"text": "10 GB", "callback_data": "wz:b:10"}, {"text": "20 GB", "callback_data": "wz:b:20"}],
            [{"text": "50 GB", "callback_data": "wz:b:50"}, {"text": "100 GB", "callback_data": "wz:b:100"}, {"text": "❌ Cancel", "callback_data": "wz:cancel"}],
        ]},
    )


def handle_callback(data, chat_id, panel, tg=None):
    local_panel = panel
    panel = scoped_panel(local_panel, chat_id)

    if data == "home":
        clear_state(chat_id)
        return home_view(chat_id)
    if data == "nd:list":
        return build_nodes_view(local_panel, chat_id)
    if data == "nd:sync":
        code, sres = local_panel.request("POST", "/api/nodes/sync", {}, timeout=25)
        text, kb = build_nodes_view(local_panel, chat_id)
        note = f"\n\n✅ {html_esc(sres.get('summary', 'Synced'))}" if code == 200 else f"\n\n❌ Sync failed: {html_esc(sres.get('error', 'Error'))}"
        return text + note, kb
    if data == "nd:synctog":
        c0, st0 = local_panel.request("GET", "/api/nodes/sync/status")
        cur_en = bool(st0.get("sync_enabled", True)) if c0 == 200 else True
        local_panel.request("PUT", "/api/nodes/sync/config", {"sync_enabled": not cur_en})
        return build_nodes_view(local_panel, chat_id)
    if data.startswith("nd:use:"):
        target_id = data[7:]
        if target_id == "local":
            set_active_node(chat_id, "local")
        else:
            code, nd = local_panel.request("GET", "/api/nodes")
            found = next((n for n in (nd.get("nodes", []) if code == 200 else []) if n.get("id") == target_id), None)
            if found:
                set_active_node(chat_id, target_id, found.get("name", target_id), found.get("country", ""))
            else:
                set_active_node(chat_id, target_id, target_id, "")
        return home_view(chat_id)
    if data == "st:view":
        return build_strikes_view(panel)
    if data == "st:toggle":
        code, sd = panel.request("GET", "/api/strikes")
        if code == 200:
            cfg = sd.get("config", {})
            panel.request("PUT", "/api/strikes/config", {
                "enabled": not bool(cfg.get("enabled", True)),
                "window_min": int(cfg.get("window_min", 60)),
                "temp_lock_min": int(cfg.get("temp_lock_min", 15)),
                "ban_threshold": int(cfg.get("ban_threshold", 3)),
            })
        return build_strikes_view(panel)
    if data.startswith("st:reset:"):
        un = data[9:]
        panel.request("POST", f"/api/users/{urllib.parse.quote(un, safe='')}/reset-strikes", {})
        return build_strikes_view(panel)
    if data == "sys:status":
        return build_status_view(panel)
    if data == "sys:health":
        return build_health_view(panel)
    if data == "sys:audit":
        return build_audit_view(panel)
    if data == "sys:help":
        return handle_command_with_kb("/help", local_panel, tg=tg, chat_id=chat_id)
    if data == "sys:backup":
        msg = handle_command("/backup", local_panel, tg=tg, chat_id=chat_id)
        return msg, back_home_kb()

    if data.startswith("on:"):
        return build_online_view(panel)
    if data.startswith("kp:"):
        _, un, pid_s = data.split(":", 2)
        panel.request("POST", f"/api/users/{urllib.parse.quote(un, safe='')}/kick", {"pid": int(pid_s)})
        return build_online_view(panel)

    if data.startswith("ul:"):
        _, flt, page_s = data.split(":", 2)
        return build_users_list_view(panel, flt=flt, page=int(page_s))
    if data.startswith("uv:"):
        return build_user_card_view(panel, data[3:])
    if data.startswith("uc:"):
        un = data[3:]
        u = fetch_user(panel, un)
        if not u:
            return f"❌ User <code>{html_esc(un)}</code> not found.", back_home_kb()
        host, pp = get_host_and_proxy(panel)
        return format_customer_card(u, host, proxy_port=pp), {
            "inline_keyboard": [[{"text": "◀ Back to User", "callback_data": f"uv:{un}"}, {"text": "🏠 Menu", "callback_data": "home"}]]
        }
    if data.startswith("ua:"):
        _, action, un = data.split(":", 2)
        code, resp = panel.request("POST", f"/api/users/{urllib.parse.quote(un, safe='')}/{action}", {})
        text, kb = build_user_card_view(panel, un)
        if code != 200:
            text += f"\n\n⚠️ <b>{html_esc(resp.get('error', f'HTTP {code}'))}</b>"
        elif action == "unlock" and (resp.get("bw_reset") or resp.get("daily_bw_reset")):
            text += "\n\n✅ <i>Unlocked and reset exceeded bandwidth quota.</i>"
        return text, kb
    if data.startswith("ur:"):
        _, un, days_s = data.split(":", 2)
        code, resp = panel.request("POST", f"/api/users/{urllib.parse.quote(un, safe='')}/renew", {"days": int(days_s), "unlock": True})
        text, kb = build_user_card_view(panel, un)
        if code != 200:
            text += f"\n\n⚠️ <b>{html_esc(resp.get('error', f'HTTP {code}'))}</b>"
        return text, kb
    if data.startswith("up:"):
        un = data[3:]
        new_pw = gen_password()
        panel.request("PUT", f"/api/users/{urllib.parse.quote(un, safe='')}", {"password": new_pw})
        return build_user_card_view(panel, un)
    if data.startswith("ud:"):
        un = data[3:]
        return f"<b>📱 Set device limit for <code>{html_esc(un)}</code></b>", {
            "inline_keyboard": [
                [{"text": "1", "callback_data": f"uds:{un}:1"}, {"text": "2", "callback_data": f"uds:{un}:2"}, {"text": "3", "callback_data": f"uds:{un}:3"}, {"text": "5", "callback_data": f"uds:{un}:5"}],
                [{"text": "◀ Back", "callback_data": f"uv:{un}"}],
            ]
        }
    if data.startswith("uds:"):
        _, un, lim = data.split(":", 2)
        panel.request("PUT", f"/api/users/{urllib.parse.quote(un, safe='')}", {"conn_limit": int(lim)})
        return build_user_card_view(panel, un)
    if data.startswith("ub:"):
        un = data[3:]
        return f"<b>📊 Set bandwidth limit for <code>{html_esc(un)}</code></b>", {
            "inline_keyboard": [
                [{"text": "∞ Unlimited", "callback_data": f"ubs:{un}:0"}, {"text": "10 GB", "callback_data": f"ubs:{un}:10"}, {"text": "20 GB", "callback_data": f"ubs:{un}:20"}],
                [{"text": "50 GB", "callback_data": f"ubs:{un}:50"}, {"text": "100 GB", "callback_data": f"ubs:{un}:100"}, {"text": "◀ Back", "callback_data": f"uv:{un}"}],
            ]
        }
    if data.startswith("ubs:"):
        _, un, gb = data.split(":", 2)
        panel.request("PUT", f"/api/users/{urllib.parse.quote(un, safe='')}", {"bandwidth_gb": float(gb)})
        return build_user_card_view(panel, un)
    if data.startswith("ux:"):
        un = data[3:]
        return f"⚠️ Permanently delete user <code>{html_esc(un)}</code>?", {
            "inline_keyboard": [[{"text": "🗑 Confirm Delete", "callback_data": f"uxy:{un}"}, {"text": "↩ Cancel", "callback_data": f"uv:{un}"}]]
        }
    if data.startswith("uxy:"):
        un = data[4:]
        panel.request("DELETE", f"/api/users/{urllib.parse.quote(un, safe='')}")
        return build_users_list_view(panel, flt="all", page=0)

    if data == "tr:menu":
        return build_trial_menu()
    if data.startswith("tr:go:"):
        hours = int(data.split(":")[2])
        code, d = panel.request("POST", "/api/users/trial", {"hours": hours, "conn_limit": 1, "bandwidth_gb": 0})
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}", back_home_kb()
        host, pp = get_host_and_proxy(panel)
        return format_customer_card(d, host, proxy_port=pp, is_trial=True), {
            "inline_keyboard": [[{"text": "👤 Manage", "callback_data": f"uv:{d['username']}"}, {"text": "🏠 Menu", "callback_data": "home"}]]
        }

    if data == "rl:0":
        return build_resellers_view(panel)
    if data.startswith("rv:"):
        return build_reseller_card_view(panel, data[3:])
    if data.startswith("rt:"):
        name = data[3:]
        panel.request("POST", f"/api/resellers/{urllib.parse.quote(name, safe='')}/toggle", {})
        return build_reseller_card_view(panel, name)
    if data.startswith("rc:"):
        _, name, amt = data.split(":", 2)
        panel.request("POST", f"/api/resellers/{urllib.parse.quote(name, safe='')}/add-credits", {"credits": int(amt)})
        return build_reseller_card_view(panel, name)
    if data.startswith("rx:"):
        name = data[3:]
        return f"⚠️ Delete reseller <code>{html_esc(name)}</code>?", {
            "inline_keyboard": [[{"text": "🗑 Confirm", "callback_data": f"rxy:{name}"}, {"text": "↩ Cancel", "callback_data": f"rv:{name}"}]]
        }
    if data.startswith("rxy:"):
        name = data[4:]
        panel.request("DELETE", f"/api/resellers/{urllib.parse.quote(name, safe='')}?delete_users=0")
        return build_resellers_view(panel)

    if data == "sv:list":
        return build_services_view(panel)
    if data.startswith("sr:"):
        svc = data[3:]
        code, d = panel.request("POST", f"/api/protocols/{urllib.parse.quote(svc, safe='')}/restart", {})
        text, kb = build_services_view(panel)
        note = f"\n\n✅ Restarted <code>{html_esc(svc)}</code>." if code == 200 else f"\n\n❌ Restart failed: {html_esc(d.get('error', 'err'))}"
        return text + note, kb

    # Wizard callbacks
    if data == "wz:cancel":
        clear_state(chat_id)
        return home_view(chat_id)
    if data == "wz:search":
        set_state(chat_id, "search")
        return "🔍 Send a username (or part of it) to search. Send /cancel to abort.", {
            "inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "wz:cancel"}]]
        }
    if data == "wz:start":
        set_state(chat_id, "create_user")
        return "<b>➕ Create New User</b>\nStep 1/5: Send username (3-32 chars: letters, numbers, <code>_</code>):", {
            "inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "wz:cancel"}]]
        }
    if data == "wz:autopass":
        st = get_state(chat_id)
        if not st:
            return home_view(chat_id)
        st["data"]["password"] = gen_password()
        set_state(chat_id, "create_days", st["data"])
        return _wizard_days_view(st["data"])
    if data.startswith("wz:d:"):
        st = get_state(chat_id)
        if not st:
            return home_view(chat_id)
        st["data"]["days"] = int(data.split(":")[2])
        set_state(chat_id, "create_conn", st["data"])
        return _wizard_conn_view(st["data"])
    if data.startswith("wz:c:"):
        st = get_state(chat_id)
        if not st:
            return home_view(chat_id)
        st["data"]["conn_limit"] = int(data.split(":")[2])
        set_state(chat_id, "create_bw", st["data"])
        return _wizard_bw_view(st["data"])
    if data.startswith("wz:b:"):
        st = get_state(chat_id)
        if not st:
            return home_view(chat_id)
        st["data"]["bandwidth_gb"] = float(data.split(":")[2])
        clear_state(chat_id)
        return _finish_wizard_create(panel, st["data"])

    if data.startswith("cmd:"):
        return handle_command_with_kb(data[4:], local_panel, tg=tg, chat_id=chat_id)
    return home_view(chat_id)


def handle_command_with_kb(text, panel, tg=None, chat_id=None):
    local_panel = panel
    active_panel = scoped_panel(local_panel, chat_id)
    parts = text.strip().split()
    if not parts:
        return home_view(chat_id)
    cmd = parts[0].split("@")[0].lower()
    args = parts[1:]

    if cmd in ("/start", "/menu"):
        if chat_id is not None:
            clear_state(chat_id)
        return home_view(chat_id)
    if cmd == "/cancel":
        if chat_id is not None:
            clear_state(chat_id)
        return home_view(chat_id)
    if cmd == "/nodes":
        return build_nodes_view(local_panel, chat_id)
    if cmd == "/sync":
        code, sres = local_panel.request("POST", "/api/nodes/sync", {}, timeout=25)
        text, kb = build_nodes_view(local_panel, chat_id)
        note = f"\n\n✅ {html_esc(sres.get('summary', 'Synced'))}" if code == 200 else f"\n\n❌ Sync failed: {html_esc(sres.get('error', 'Error'))}"
        return text + note, kb
    if cmd == "/node":
        if not args:
            return build_nodes_view(local_panel, chat_id)
        tid = args[0].strip()
        if tid.lower() == "local":
            set_active_node(chat_id, "local")
            return home_view(chat_id)
        code, nd = local_panel.request("GET", "/api/nodes")
        found = next((n for n in (nd.get("nodes", []) if code == 200 else []) if n.get("id") == tid), None)
        if not found:
            return f"❌ Node <code>{html_esc(tid)}</code> not found.", back_home_kb()
        set_active_node(chat_id, tid, found.get("name", tid), found.get("country", ""))
        return home_view(chat_id)
    if cmd == "/strikes":
        return build_strikes_view(active_panel)
    if cmd == "/status":
        return build_status_view(active_panel)
    if cmd == "/health":
        return build_health_view(active_panel)
    if cmd == "/online":
        return build_online_view(active_panel)
    if cmd == "/users":
        flt = args[0].lower() if args and args[0].lower() in ("all", "online", "active", "locked", "expired") else "all"
        return build_users_list_view(active_panel, flt=flt, page=0)
    if cmd == "/user" and args:
        return build_user_card_view(active_panel, args[0])
    if cmd == "/find":
        if not args:
            if chat_id is not None:
                set_state(chat_id, "search")
            return "🔍 Send a username to search:", {"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "wz:cancel"}]]}
        return build_users_list_view(active_panel, flt="all", page=0, query=" ".join(args))
    if cmd == "/create" and not args:
        if chat_id is not None:
            set_state(chat_id, "create_user")
        return "<b>➕ Create New User</b>\nStep 1/5: Send username (3-32 chars):", {
            "inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "wz:cancel"}]]
        }
    if cmd == "/resellers":
        return build_resellers_view(active_panel)
    if cmd == "/services":
        return build_services_view(active_panel)
    if cmd == "/audit":
        return build_audit_view(active_panel)

    target_p = local_panel if cmd in ("/addnode", "/delnode", "/backup") else active_panel
    return handle_command(text, target_p, tg=tg, chat_id=chat_id), back_home_kb()


def handle_command(text, panel, tg=None, chat_id=None):
    parts = text.strip().split()
    if not parts:
        return "Use /help for commands."
    cmd = parts[0].split("@")[0].lower()
    args = parts[1:]

    if cmd in ("/start", "/menu", "/help"):
        return (
            f"<b>🛡️ Kabuti Autoscript Bot v{APP_VERSION}</b>\n\n"
            "/start — Interactive Control Center\n"
            "/users [all|online|locked|expired]\n"
            "/user &lt;name&gt; — Full user control card\n"
            "/find &lt;query&gt; — Search users\n"
            "/create [user pass|auto days conn bw_gb]\n"
            "/trial &lt;hours&gt; [conn] [bw_gb]\n"
            "/bulk &lt;prefix&gt; &lt;count&gt; &lt;days&gt; [conn]\n"
            "/renew &lt;user&gt; &lt;days&gt; | /pass &lt;user&gt; &lt;new|auto&gt;\n"
            "/limit &lt;user&gt; &lt;conn&gt; | /bw &lt;user&gt; &lt;gb&gt;\n"
            "/lock &lt;user&gt; | /unlock &lt;user&gt; | /kick &lt;user&gt; [pid]\n"
            "/resetbw &lt;user&gt; | /resetstrikes &lt;user&gt; | /delete &lt;user&gt;\n"
            "/nodes | /node &lt;id|local&gt; | /addnode &lt;id&gt; &lt;name&gt; &lt;url&gt; &lt;key&gt; [cc] | /delnode &lt;id&gt;\n"
            "/strikes — Multi-login strikes &amp; auto-lock rules\n"
            "/resellers | /addreseller &lt;u&gt; &lt;p|auto&gt; &lt;days&gt; &lt;max&gt;\n"
            "/services | /status | /health | /audit | /backup"
        )

    if cmd == "/status":
        return build_status_view(panel)[0]
    if cmd == "/health":
        return build_health_view(panel)[0]
    if cmd == "/online":
        return build_online_view(panel)[0]
    if cmd == "/users":
        return build_users_list_view(panel)[0]
    if cmd == "/user" and args:
        return build_user_card_view(panel, args[0])[0]
    if cmd == "/find" and args:
        return build_users_list_view(panel, query=" ".join(args))[0]
    if cmd == "/resellers":
        return build_resellers_view(panel)[0]
    if cmd == "/services":
        return build_services_view(panel)[0]
    if cmd == "/audit":
        return build_audit_view(panel)[0]
    if cmd == "/strikes":
        return build_strikes_view(panel)[0]
    if cmd == "/nodes":
        return build_nodes_view(panel, chat_id)[0]
    if cmd == "/addnode":
        if len(args) < 4:
            return "Usage: /addnode &lt;id&gt; &lt;name&gt; &lt;url&gt; &lt;api_key&gt; [country]"
        nid, name, url, api_key = args[0], args[1], args[2], args[3]
        country = args[4] if len(args) > 4 else ""
        code, d = panel.request("POST", "/api/nodes", {
            "id": nid, "name": name, "url": url, "api_key": api_key, "country": country,
        })
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        return f"✅ Added node <code>{html_esc(nid)}</code> ({html_esc(name)}). Use /node {html_esc(nid)} to switch."
    if cmd == "/delnode":
        if not args:
            return "Usage: /delnode &lt;id&gt;"
        nid = args[0]
        code, d = panel.request("DELETE", f"/api/nodes/{urllib.parse.quote(nid, safe='')}")
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        if chat_id is not None and get_active_node(chat_id)["id"] == nid:
            set_active_node(chat_id, "local")
        return f"🗑 Removed node <code>{html_esc(nid)}</code>."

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
        host, pp = get_host_and_proxy(panel)
        return format_customer_card(d, host, proxy_port=pp)

    if cmd == "/bulk":
        if len(args) < 3:
            return "Usage: /bulk &lt;prefix&gt; &lt;count&gt; &lt;days&gt; [conn=1]"
        try:
            pfx, count, days = args[0], int(args[1]), int(args[2])
            conn = int(args[3]) if len(args) > 3 else 1
        except ValueError:
            return "❌ count, days, and conn must be numbers."
        code, d = panel.request("POST", "/api/users/bulk", {"prefix": pfx, "count": min(count, 25), "days": days, "conn_limit": conn})
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        users = d.get("users", [])
        lines = [f"<b>👥 Created {len(users)} Accounts</b>"]
        for u in users:
            lines.append(f"<code>{html_esc(u['username'])}</code> : <code>{html_esc(u['password'])}</code> (exp {html_esc(u['expire_date'])})")
        return "\n".join(lines)

    if cmd == "/trial":
        try:
            hours = int(args[0]) if args else 2
            conn = int(args[1]) if len(args) > 1 else 1
            bw = float(args[2]) if len(args) > 2 else 0.0
        except ValueError:
            return "Usage: /trial &lt;hours&gt; [conn=1] [bw_gb=0]"
        code, d = panel.request("POST", "/api/users/trial", {"hours": hours, "conn_limit": conn, "bandwidth_gb": bw})
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        host, pp = get_host_and_proxy(panel)
        return format_customer_card(d, host, proxy_port=pp, is_trial=True)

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

    if cmd == "/pass":
        if len(args) < 2:
            return "Usage: /pass &lt;user&gt; &lt;newpass|auto&gt;"
        pw = gen_password() if args[1].lower() == "auto" else args[1]
        un = urllib.parse.quote(args[0], safe="")
        code, d = panel.request("PUT", f"/api/users/{un}", {"password": pw})
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        return f"🔑 Password updated for <code>{html_esc(args[0])}</code> → <code>{html_esc(pw)}</code>"

    if cmd == "/limit":
        if len(args) < 2 or not args[1].isdigit():
            return "Usage: /limit &lt;user&gt; &lt;devices&gt;"
        un = urllib.parse.quote(args[0], safe="")
        code, d = panel.request("PUT", f"/api/users/{un}", {"conn_limit": int(args[1])})
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        return f"📱 Device limit for <code>{html_esc(args[0])}</code> set to <b>{args[1]}</b>."

    if cmd == "/bw":
        if len(args) < 2:
            return "Usage: /bw &lt;user&gt; &lt;gb&gt; (0=unlimited)"
        try:
            gb = float(args[1])
        except ValueError:
            return "❌ gb must be a number."
        un = urllib.parse.quote(args[0], safe="")
        code, d = panel.request("PUT", f"/api/users/{un}", {"bandwidth_gb": gb})
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        return f"📊 Bandwidth limit for <code>{html_esc(args[0])}</code> set to <b>{gb} GB</b>."

    if cmd in ("/lock", "/unlock", "/resetbw", "/resetstrikes"):
        if not args:
            return f"Usage: {cmd} &lt;user&gt;"
        action = {
            "/lock": "lock",
            "/unlock": "unlock",
            "/resetbw": "reset-bandwidth",
            "/resetstrikes": "reset-strikes",
        }[cmd]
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

    if cmd == "/addreseller":
        if len(args) < 4:
            return "Usage: /addreseller &lt;user&gt; &lt;pass|auto&gt; &lt;days&gt; &lt;max_users&gt;"
        pw = gen_password() if args[1].lower() == "auto" else args[1]
        try:
            days, max_u = int(args[2]), int(args[3])
        except ValueError:
            return "❌ days and max_users must be integers."
        code, d = panel.request("POST", "/api/resellers", {
            "username": args[0], "password": pw, "type": "quota", "days": days, "max_users": max_u
        })
        if code != 200:
            return f"❌ Error ({code}): {html_esc(d.get('error', 'Failed'))}"
        return f"✅ Reseller <code>{html_esc(d['username'])}</code> created (pass: <code>{html_esc(pw)}</code>, max: {max_u}, exp: {html_esc(d['expire_date'])})"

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


def poll_strike_alerts(panel, seen_keys, seeded):
    """Fetch strike events and return new alert messages (seeds silently on first run)."""
    code, sd = panel.request("GET", "/api/strikes")
    if code != 200:
        return [], seen_keys, seeded
    events = sd.get("events", [])
    messages = []
    if not seeded:
        for ev in events:
            seen_keys.add((ev.get("ts", ""), ev.get("user", ""), ev.get("action", "")))
        return [], seen_keys, True
    for ev in reversed(events):
        key = (ev.get("ts", ""), ev.get("user", ""), ev.get("action", ""))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        act = ev.get("action", "")
        if act in ("temp_lock", "auto_lock"):
            icon = "⛔" if act == "auto_lock" else "⏳"
            label = "Permanent Auto-Lock" if act == "auto_lock" else "Temp-Lock"
            messages.append(
                f"{icon} <b>Multi-Login Strike Alert ({label})</b>\n"
                f"User: <code>{html_esc(ev.get('user', '-'))}</code>\n"
                f"Strikes: <b>{ev.get('strikes', 0)}/{ev.get('threshold', 3)}</b> — {html_esc(ev.get('detail', ''))}"
            )
    if len(seen_keys) > 600:
        seen_keys = set(list(seen_keys)[-300:])
    return messages, seen_keys, True


def alert_loop(cfg, panel, tg, stop_event):
    last_alerts = {}
    last_backup_day = ""
    last_expiry_day = ""
    last_dash_check = 0.0
    seen_strike_keys = set()
    strike_seeded = False
    tick_sec = min(cfg["alert_interval"], 30)
    while not stop_event.is_set():
        stop_event.wait(tick_sec)
        if stop_event.is_set():
            break
        now = time.time()
        strike_msgs, seen_strike_keys, strike_seeded = poll_strike_alerts(panel, seen_strike_keys, strike_seeded)
        for sm in strike_msgs:
            for admin_id in cfg["admin_set"]:
                tg.send_message(admin_id, sm)

        if now - last_dash_check < cfg["alert_interval"]:
            continue
        last_dash_check = now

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

            # Daily expiring-soon digest
            day_key = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
            if d.get("expiring_soon_count", 0) > 0 and day_key != last_expiry_day:
                last_expiry_day = day_key
                for admin_id in cfg["admin_set"]:
                    tg.send_message(
                        admin_id,
                        f"📅 <b>Expiry Alert:</b> {d['expiring_soon_count']} user(s) expiring within 3 days. Tap /users to renew."
                    )

        if cfg["daily_backup"]:
            now_dt = datetime.datetime.now(datetime.timezone.utc)
            day_key = now_dt.strftime("%Y-%m-%d")
            if now_dt.hour == cfg["backup_hour"] and day_key != last_backup_day:
                last_backup_day = day_key
                archive = None
                try:
                    archive = create_backup_archive()
                    for admin_id in cfg["admin_set"]:
                        tg.send_document(admin_id, archive, caption=f"Daily Kabuti Autoscript backup ({day_key})")
                except Exception as e:
                    print(f"[bot] daily backup error: {e}", file=sys.stderr, flush=True)
                finally:
                    if archive:
                        try:
                            os.remove(archive)
                        except OSError:
                            pass


def run_bot():
    cfg = load_config()
    if not cfg["BOT_TOKEN"] or not cfg["admin_set"] or not cfg["PANEL_API_KEY"]:
        print("Error: BOT_TOKEN, ADMIN_IDS, and PANEL_API_KEY must be set in " + CONFIG_FILE, file=sys.stderr)
        sys.exit(1)

    tg = TelegramClient(cfg["BOT_TOKEN"])
    tg.register_commands()
    panel = PanelClient(cfg["PANEL_URL"], cfg["PANEL_API_KEY"])
    stop_event = threading.Event()
    threading.Thread(target=alert_loop, args=(cfg, panel, tg, stop_event), daemon=True).start()

    print(f"[bot] Kabuti Autoscript Telegram Bot v{APP_VERSION} started.", flush=True)
    offset = 0
    while True:
        try:
            resp = tg.call("getUpdates", {"offset": offset, "timeout": 25}, timeout=35)
            for upd in resp.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message")
                cb = upd.get("callback_query")
                if cb:
                    cb_msg = cb.get("message")
                    if not cb_msg or "chat" not in cb_msg:
                        continue
                    chat_id = cb_msg["chat"]["id"]
                    msg_id = cb_msg["message_id"]
                    data = cb.get("data", "")
                    if not is_admin(cfg, chat_id):
                        continue
                    try:
                        tg.call("answerCallbackQuery", {"callback_query_id": cb["id"]}, timeout=10)
                    except Exception:
                        pass
                    text, kb = handle_callback(data, chat_id, panel, tg=tg)
                    tg.edit_message(chat_id, msg_id, text, reply_markup=kb)
                    continue
                if not msg or "text" not in msg:
                    continue
                chat_id = msg["chat"]["id"]
                if not is_admin(cfg, chat_id):
                    tg.send_message(chat_id, "⛔ Unauthorized.")
                    continue
                wiz = None
                if not msg["text"].startswith("/") or msg["text"].lower().startswith("/cancel"):
                    wiz = handle_wizard_text(chat_id, msg["text"], panel)
                if wiz is not None:
                    text, kb = wiz
                else:
                    text, kb = handle_command_with_kb(msg["text"], panel, tg=tg, chat_id=chat_id)
                tg.send_message(chat_id, text, reply_markup=kb)
        except KeyboardInterrupt:
            stop_event.set()
            print("[bot] stopped.", flush=True)
            return
        except Exception as e:
            print(f"[bot] polling error: {e}", file=sys.stderr, flush=True)
            time.sleep(5)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--version":
        print(f"Kabuti Autoscript Telegram Bot v{APP_VERSION}")
        sys.exit(0)
    run_bot()
