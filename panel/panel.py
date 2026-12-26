#!/usr/bin/env python3
import os
import sys
import json
import math
import time
import subprocess
import secrets
import hashlib
import hmac
import shutil
import threading
import glob
import re
import csv
import io
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from http import cookies
from urllib.parse import urlparse, parse_qs, unquote
from datetime import datetime, timedelta, timezone
try:
    import pwd as _pwd_mod
except ImportError:
    _pwd_mod = None

# --- CONSTANTS ---
APP_VERSION = "1.3.0"
STARTED_AT = time.time()
DB_FILE = "/etc/kabuti-autoscript/users.db"
RESELLERS_DB = "/etc/kabuti-autoscript/resellers.db"
BW_DIR = "/etc/kabuti-autoscript/bandwidth"
PANEL_CONF = "/etc/kabuti-autoscript/panel.conf"
PANEL_HTML = "/etc/kabuti-autoscript/panel/index.html"
AUDIT_LOG = "/etc/kabuti-autoscript/audit.log"
PROXY_CONF = "/etc/kabuti-autoscript/kabutiproxy_config.conf"
DROPBEAR_CONF = "/etc/kabuti-autoscript/dropbear.conf"
DROPBEAR_MAP_FILE = "/run/kabuti-dropbear-sessions.map"
DROPBEAR_AUTH_RE = re.compile(r"dropbear\[(\d+)\]:\s+\S+\s+auth succeeded for '([^']+)' from (\S+)", re.IGNORECASE)
NODES_FILE = "/etc/kabuti-autoscript/nodes.json"
SYNC_STATE_FILE = "/etc/kabuti-autoscript/sync_state.json"
SYNC_EVENTS_LOG = "/etc/kabuti-autoscript/sync_events.log"
TOMBSTONE_TTL_SEC = 30 * 86400
PROTECTED_SYSTEM_USERS = frozenset({
    "root", "daemon", "bin", "sys", "sync", "games", "man", "lp", "mail", "news",
    "uucp", "proxy", "www-data", "backup", "list", "irc", "gnats", "nobody",
    "systemd-network", "systemd-resolve", "messagebus", "sshd", "ubuntu",
    "debian", "centos", "rocky", "almalinux", "ec2-user", "admin", "fedora",
})
STRIKES_CONF = "/etc/kabuti-autoscript/strikes.conf"
STRIKE_EVENTS_LOG = "/etc/kabuti-autoscript/strike_events.log"
NODE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{2,24}$")
FF_USERS_GROUP = "ffusers"
PORT = int(os.environ.get("PANEL_PORT", "44380"))
BIND_HOST = os.environ.get("PANEL_BIND", "").strip()
MAX_JSON_BYTES = 1024 * 1024  # 1MB
MAX_LOGO_BYTES = 2 * 1024 * 1024  # 2MB
LOGIN_WINDOW_SEC = 60
LOGIN_MAX_FAILS = 8
ALLOWED_SERVICES = set()

# --- GLOBAL STATE ---
SESSION_FILE = "/etc/kabuti-autoscript/sessions.json"
sessions = {}  # token -> {"username": str, "role": "admin"|"reseller", "created_at": float}
sessions_lock = threading.Lock()
login_attempts = {}  # ip -> [timestamp, ...]
login_lock = threading.Lock()
audit_lock = threading.Lock()
sync_state_lock = threading.RLock()
sync_run_lock = threading.Lock()
_sync_pending = threading.Event()
_ip_cache = {"ip": "", "ts": 0.0}

def _chmod_private(path):
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass

def log_audit(actor, action, target="", detail="", ip=""):
    """Append a structured audit event without ever storing secrets."""
    entry = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "actor": str(actor)[:64],
        "action": str(action)[:64],
        "target": str(target)[:64],
        "detail": str(detail)[:160],
        "ip": str(ip)[:64],
    }
    try:
        with audit_lock:
            os.makedirs(os.path.dirname(AUDIT_LOG), exist_ok=True)
            with open(AUDIT_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            _chmod_private(AUDIT_LOG)
            if os.path.getsize(AUDIT_LOG) > 512 * 1024:
                with open(AUDIT_LOG, "r", encoding="utf-8") as f:
                    lines = f.readlines()[-1000:]
                with open(AUDIT_LOG, "w", encoding="utf-8") as f:
                    f.writelines(lines)
                _chmod_private(AUDIT_LOG)
    except Exception:
        pass

def read_audit_log(limit=100):
    if not os.path.exists(AUDIT_LOG):
        return []
    try:
        with open(AUDIT_LOG, "r", encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
        events = []
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except Exception:
                continue
        return events
    except Exception:
        return []

def hash_password(plain):
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(plain.encode("utf-8"), salt=salt.encode("utf-8"), n=16384, r=8, p=1).hex()
    return f"scrypt${salt}${digest}"

def verify_password(plain, stored_hash):
    if not stored_hash or plain is None:
        return False
    if stored_hash.startswith("scrypt$"):
        parts = stored_hash.split("$")
        if len(parts) != 3:
            return False
        _, salt, expected = parts
        try:
            actual = hashlib.scrypt(plain.encode("utf-8"), salt=salt.encode("utf-8"), n=16384, r=8, p=1).hex()
            return hmac.compare_digest(actual, expected)
        except Exception:
            return False
    # Legacy unsalted SHA-256 fallback (auto-upgraded on next login/save)
    legacy = hashlib.sha256(plain.encode("utf-8")).hexdigest()
    return hmac.compare_digest(legacy, stored_hash)

def csv_safe(value):
    s = str(value)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s

def check_rate_limit(ip):
    now = time.time()
    with login_lock:
        recent = [t for t in login_attempts.get(ip, []) if now - t < LOGIN_WINDOW_SEC]
        login_attempts[ip] = recent
        if len(recent) >= LOGIN_MAX_FAILS:
            retry_after = max(1, int(LOGIN_WINDOW_SEC - (now - recent[0])))
            return False, retry_after
        return True, 0

def record_login_failure(ip):
    now = time.time()
    with login_lock:
        recent = [t for t in login_attempts.get(ip, []) if now - t < LOGIN_WINDOW_SEC]
        recent.append(now)
        login_attempts[ip] = recent

def clear_login_failures(ip):
    with login_lock:
        login_attempts.pop(ip, None)

def load_sessions():
    global sessions
    try:
        if os.path.exists(SESSION_FILE):
            with open(SESSION_FILE, "r") as f:
                sessions = json.load(f)
    except Exception:
        sessions = {}

def save_sessions():
    try:
        os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
        tmp = SESSION_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(sessions, f)
        os.replace(tmp, SESSION_FILE)
        _chmod_private(SESSION_FILE)
    except Exception:
        pass

load_sessions()
db_lock = threading.Lock()

PROTOCOLS = [
    {"name": "OpenSSH", "service": "sshd", "service_alt": "ssh", "check_file": None, "port": "22"},
    {"name": "Dropbear SSH", "service": "dropbear", "check_file": "/etc/kabuti-autoscript/dropbear.conf", "port": "109/143"},
    {"name": "BadVPN (UDPGW)", "service": "badvpn", "check_file": "/etc/systemd/system/badvpn.service", "port": "7300"},
    {"name": "UDP Custom", "service": "udp-custom", "check_file": "/etc/systemd/system/udp-custom.service", "port": "36712"},
    {"name": "HAProxy Edge", "service": "haproxy", "check_file": "/etc/haproxy/haproxy.cfg", "port": "80/443"},
    {"name": "Nginx Proxy", "service": "nginx", "check_file": "/etc/nginx/sites-available/default", "port": "8880/8443"},
    {"name": "DNSTT (SlowDNS)", "service": "dnstt", "check_file": "/etc/systemd/system/dnstt.service", "port": "53"},
    {"name": "Kabuti Proxy", "service": "kabutiproxy", "check_file": "/etc/systemd/system/kabutiproxy.service", "port": "8080"},
    {"name": "ZiVPN", "service": "zivpn", "check_file": "/etc/systemd/system/zivpn.service", "port": "5667"},
    {"name": "X-UI / 3X-UI", "service": "x-ui", "check_file": "/etc/systemd/system/x-ui.service", "port": "2053"},
]
ALLOWED_SERVICES = {p["service"] for p in PROTOCOLS} | {p["service_alt"] for p in PROTOCOLS if "service_alt" in p}

# --- UTILS ---
def run_cmd(cmd_args, ignore_errors=False, input_data=None):
    try:
        if isinstance(cmd_args, str):
            res = subprocess.run(cmd_args, shell=True, input=input_data, capture_output=True, text=True, timeout=10)
        else:
            res = subprocess.run(cmd_args, input=input_data, capture_output=True, text=True, timeout=10)
        if not ignore_errors and res.returncode != 0:
            print(f"Command error: {cmd_args} -> {res.stderr}", file=sys.stderr)
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except Exception as e:
        print(f"Exception running command {cmd_args}: {e}", file=sys.stderr)
        return -1, "", str(e)

def _safe_remove(path):
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass

def remove_user_artifacts(username):
    if not username or os.path.basename(username) != username:
        return
    for p in glob.glob(os.path.join(BW_DIR, f"{glob.escape(username)}.*")):
        _safe_remove(p)
    for p in glob.glob(os.path.join(BW_DIR, "pidtrack", f"{glob.escape(username)}__*.last")):
        _safe_remove(p)
    _safe_remove(os.path.join("/etc/kabuti-autoscript/banners", f"{username}.txt"))

def _is_bw_locked(username):
    return any(
        os.path.exists(os.path.join(BW_DIR, f"{username}.{ext}"))
        for ext in ("bw_locked", "conn_locked", "daily_locked")
    )

def _is_admin_locked(username):
    return os.path.exists(os.path.join(BW_DIR, f"{username}.admin_locked"))

def _is_reseller_locked(username):
    return os.path.exists(os.path.join(BW_DIR, f"{username}.reseller_locked"))

def _is_strike_locked(username):
    if os.path.exists(os.path.join(BW_DIR, f"{username}.strike_banned")):
        return True
    until = read_file_int(os.path.join(BW_DIR, f"{username}.strike_until"), 0)
    return until > int(time.time())

def _is_user_expired(expire_date, today=None):
    if not expire_date or expire_date == "Never":
        return False
    try:
        exp_d = datetime.strptime(str(expire_date).strip(), "%Y-%m-%d").date()
        return exp_d < (today or datetime.now().date())
    except ValueError:
        return False

def _use_direct_etc_auth_files():
    return (
        DB_FILE == "/etc/kabuti-autoscript/users.db"
        and os.access("/etc/passwd", os.R_OK)
        and os.access("/etc/shadow", os.R_OK)
    )

def _get_system_account_states(usernames):
    """Batch-check OS existence and shadow lock state without 2*N subprocesses."""
    target = set(usernames or ())
    if not target:
        return {}
    states = {}
    if _use_direct_etc_auth_files():
        try:
            passwd_users = set()
            with open("/etc/passwd", "r", encoding="utf-8", errors="replace") as pf:
                for line in pf:
                    uname = line.split(":", 1)[0].strip()
                    if uname:
                        passwd_users.add(uname)
            shadow_locked = set()
            with open("/etc/shadow", "r", encoding="utf-8", errors="replace") as sf:
                for line in sf:
                    parts = line.split(":", 2)
                    if len(parts) >= 2 and parts[0] in target and parts[1].startswith("!"):
                        shadow_locked.add(parts[0])
            for un in target:
                states[un] = {"exists": un in passwd_users, "os_locked": un in shadow_locked}
            return states
        except Exception:
            pass

    seen = {}
    code_sa, out_sa, _ = run_cmd(["passwd", "-Sa"], ignore_errors=True)
    if code_sa == 0 and out_sa:
        for line in out_sa.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                seen[parts[0]] = (parts[1] == "L")

    for un in target:
        if un in seen:
            states[un] = {"exists": True, "os_locked": seen[un]}
        else:
            c_id, _, _ = run_cmd(["id", un], ignore_errors=True)
            states[un] = {"exists": (c_id == 0), "os_locked": False}
    return states

def _is_system_user_locked(username):
    if _use_direct_etc_auth_files():
        try:
            with open("/etc/shadow", "r", encoding="utf-8", errors="replace") as sf:
                for line in sf:
                    parts = line.split(":", 2)
                    if len(parts) >= 2 and parts[0] == username:
                        return parts[1].startswith("!")
            return False
        except Exception:
            pass
    code_p, out_p, _ = run_cmd(["passwd", "-S", username], ignore_errors=True)
    return code_p == 0 and len(out_p.split()) >= 2 and out_p.split()[1] == "L"

def _ensure_system_user_unlocked(username, user_rec=None, force_chage=False):
    """Reliably unlock an OS user even if double-locked (!!), empty-hash locked (!), or PAM-faillocked."""
    code_u, _, _ = run_cmd(["usermod", "-U", username], ignore_errors=True)
    if code_u != 0 or _is_system_user_locked(username):
        run_cmd(["usermod", "-U", username], ignore_errors=True)
        if _is_system_user_locked(username) and user_rec and user_rec.get("password"):
            run_cmd(["chpasswd"], input_data=f"{username}:{user_rec['password']}\n", ignore_errors=True)
    if force_chage and user_rec is not None and not _is_user_expired(user_rec.get("expire_date")):
        exp_val = user_rec.get("expire_date") or "Never"
        run_cmd(["chage", "-E", ("-1" if exp_val == "Never" else exp_val), username], ignore_errors=True)
    if DB_FILE == "/etc/kabuti-autoscript/users.db" and (
        os.path.exists("/usr/sbin/faillock") or os.path.exists("/sbin/faillock")
    ):
        run_cmd(["faillock", "--user", username, "--reset"], ignore_errors=True)

def _validate_password(pwd):
    s = str(pwd or "")
    if not s or len(s) > 128 or ":" in s or "\n" in s or "\r" in s:
        raise ValueError("Invalid password (1-128 chars, cannot contain ':' or newlines)")
    return s

def _validate_limits(days=None, conn=None, bw=None, dbw=None, hours=None):
    if days is not None:
        days = int(days)
        if days < 1 or days > 3650:
            raise ValueError("Days must be between 1 and 3650")
    if hours is not None:
        hours = int(hours)
        if hours < 1 or hours > 720:
            raise ValueError("Trial hours must be between 1 and 720")
    if conn is not None:
        conn = int(conn)
        if conn < 1 or conn > 100:
            raise ValueError("Connection limit must be between 1 and 100")
    if bw is not None:
        bw = float(bw)
        if not math.isfinite(bw) or bw < 0 or bw > 100000:
            raise ValueError("Bandwidth limit must be between 0 and 100000 GB")
    if dbw is not None:
        dbw = float(dbw)
        if not math.isfinite(dbw) or dbw < 0 or dbw > 100000:
            raise ValueError("Daily bandwidth limit must be between 0 and 100000 GB")
    return days, conn, bw, dbw, hours

def _write_db_lines_atomic(lines):
    os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
    tmp = DB_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.writelines(lines)
    os.replace(tmp, DB_FILE)

def force_delete_system_user(username):
    """Kill all processes (OpenSSH & Dropbear) and force-delete a Linux system user."""
    import time as _time
    kill_dropbear_sessions_for_user(username)
    # Kill all processes owned by this user
    run_cmd(["pkill", "-9", "-u", username], ignore_errors=True)
    run_cmd(["killall", "-u", username, "-9"], ignore_errors=True)
    _time.sleep(0.5)
    # Force delete with retry
    code, _, _ = run_cmd(["userdel", "-rf", username], ignore_errors=True)
    if code != 0:
        # Retry after killing harder
        run_cmd(["pkill", "-9", "-u", username], ignore_errors=True)
        _time.sleep(1)
        run_cmd(["userdel", "-rf", username], ignore_errors=True)

# --- USERS DB ---
def parse_db_line(line):
    parts = line.strip().split(":")
    if len(parts) < 5:
        return None
    try:
        bw_gb = float(parts[4])
    except ValueError:
        bw_gb = 0.0
    user = {
        "username": parts[0],
        "password": parts[1],
        "expire_date": parts[2],
        "conn_limit": int(parts[3]) if parts[3].isdigit() else 1,
        "bandwidth_gb": bw_gb,
        "daily_bandwidth_gb": 0.0,
        "account_type": "",
        "owner": "admin"
    }
    if len(parts) > 5:
        try:
            user["daily_bandwidth_gb"] = float(parts[5])
        except ValueError:
            user["daily_bandwidth_gb"] = 0.0
    if len(parts) > 6:
        user["account_type"] = parts[6]
    if len(parts) > 7:
        user["owner"] = parts[7] if parts[7] else "admin"
    return user

def read_db():
    users = []
    if not os.path.exists(DB_FILE):
        return users
    with open(DB_FILE, "r") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            u = parse_db_line(line)
            if u:
                users.append(u)
    return users

def _fmt_bw(v):
    """Format bandwidth: 0.0 -> '0', 3.5 -> '3.5', 10.0 -> '10'"""
    f = float(v)
    return str(int(f)) if f == int(f) else str(f)

def format_db_line(u):
    bw = _fmt_bw(u.get('bandwidth_gb', 0))
    dbw = _fmt_bw(u.get('daily_bandwidth_gb', 0))
    owner = u.get('owner', 'admin')
    return f"{u['username']}:{u['password']}:{u['expire_date']}:{u['conn_limit']}:{bw}:{dbw}:{u.get('account_type','web')}:{owner}\n"

# --- RESELLERS DB ---
def parse_reseller_line(line):
    parts = line.strip().split(":")
    if len(parts) < 5:
        return None
    return {
        "username": parts[0],
        "password": parts[1],
        "expire_date": parts[2],
        "max_users": int(parts[3]) if parts[3].isdigit() else 10,
        "enabled": parts[4] == "1",
        "type": parts[5] if len(parts) > 5 else "quota",
        "credits": int(parts[6]) if len(parts) > 6 and parts[6].isdigit() else 0
    }

def read_resellers():
    resellers = []
    if not os.path.exists(RESELLERS_DB):
        return resellers
    with open(RESELLERS_DB, "r") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            r = parse_reseller_line(line)
            if r:
                resellers.append(r)
    return resellers

def format_reseller_line(r):
    enabled = "1" if r.get("enabled", True) else "0"
    rtype = r.get("type", "quota")
    credits = r.get("credits", 0)
    return f"{r['username']}:{r['password']}:{r['expire_date']}:{r['max_users']}:{enabled}:{rtype}:{credits}\n"

def write_resellers(resellers):
    os.makedirs(os.path.dirname(RESELLERS_DB), exist_ok=True)
    tmp = RESELLERS_DB + ".tmp"
    with open(tmp, "w") as f:
        for r in resellers:
            f.write(format_reseller_line(r))
    os.replace(tmp, RESELLERS_DB)
    _chmod_private(RESELLERS_DB)

def calculate_credit_cost(days):
    """Calculate credit cost: 1 credit per 30 days, rounded up."""
    return math.ceil(days / 30)

# --- ONLINE SESSIONS (OpenSSH + Dropbear) ---
def _read_proc_starttime(pid_int):
    try:
        with open(f"/proc/{pid_int}/stat", "r", encoding="utf-8") as f:
            after_comm = f.read().rsplit(")", 1)[1].split()
            return after_comm[19] if len(after_comm) >= 20 else "0"
    except Exception:
        return None

def get_dropbear_sessions(allowed_usernames=None):
    """Return active Dropbear child sessions: [{pid, username, client_ip}]."""
    code, out, _ = run_cmd(["ps", "-C", "dropbear", "-o", "pid=,ppid="], ignore_errors=True)
    if code != 0 or not out:
        return []

    active_starts = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid_int, ppid_int = int(parts[0]), int(parts[1])
        if ppid_int == 1:
            continue
        st = _read_proc_starttime(pid_int)
        if st is not None:
            active_starts[pid_int] = st

    if not active_starts:
        _safe_remove(DROPBEAR_MAP_FILE)
        return []

    cached = {}
    if os.path.exists(DROPBEAR_MAP_FILE):
        try:
            with open(DROPBEAR_MAP_FILE, "r", encoding="utf-8") as f:
                for raw in f:
                    cols = raw.rstrip("\n").split("\t")
                    if len(cols) >= 3 and cols[0].isdigit():
                        mpid = int(cols[0])
                        mst = cols[1]
                        muser = cols[2]
                        mip = cols[3] if len(cols) > 3 else ""
                        if active_starts.get(mpid) == mst and muser:
                            cached[mpid] = (muser, mip)
        except Exception:
            pass

    if any(p not in cached for p in active_starts):
        jc, jout, _ = run_cmd(["journalctl", "-u", "dropbear", "--no-pager", "-n", "1500", "-o", "cat"], ignore_errors=True)
        if jc == 0 and jout:
            for jline in jout.splitlines():
                m = DROPBEAR_AUTH_RE.search(jline)
                if not m:
                    continue
                lpid = int(m.group(1))
                if lpid in active_starts:
                    luser = m.group(2)
                    laddr = m.group(3)
                    lip = laddr.rsplit(":", 1)[0] if ":" in laddr else laddr
                    if lip.startswith("::ffff:"):
                        lip = lip[7:]
                    cached[lpid] = (luser, lip)
        try:
            tmp_map = f"{DROPBEAR_MAP_FILE}.tmp.{os.getpid()}"
            with open(tmp_map, "w", encoding="utf-8") as f:
                for cpid, (cuser, cip) in cached.items():
                    if cpid in active_starts:
                        f.write(f"{cpid}\t{active_starts[cpid]}\t{cuser}\t{cip or '-'}\n")
            os.replace(tmp_map, DROPBEAR_MAP_FILE)
        except OSError:
            pass

    results = []
    for cpid, (cuser, cip) in cached.items():
        if cpid not in active_starts:
            continue
        if allowed_usernames is not None and cuser not in allowed_usernames:
            continue
        results.append({"pid": cpid, "username": cuser, "client_ip": "" if cip == "-" else cip})
    return results

def kill_dropbear_sessions_for_user(username):
    for s in get_dropbear_sessions({username}):
        run_cmd(["kill", "-9", str(s["pid"])], ignore_errors=True)

def get_online_sessions(target_user=None):
    managed_users = set(u["username"] for u in read_db())
    if target_user and target_user not in managed_users:
        return 0
    allowed = {target_user} if target_user else managed_users
    user_pids = get_online_sessions_for_users(allowed)
    if target_user:
        return len(user_pids.get(target_user, set()))
    return sum(len(pids) for pids in user_pids.values())

def get_online_sessions_for_users(usernames):
    """Get online session counts for a set of usernames efficiently (OpenSSH + Dropbear)."""
    user_pids = {}
    if not usernames:
        return user_pids
    try:
        code, out, _ = run_cmd(["ps", "-C", "sshd,sshd-session", "-o", "pid=,user="], ignore_errors=True)
        if code == 0 and out:
            for line in out.strip().splitlines():
                parts = line.split()
                if len(parts) != 2:
                    continue
                pid, owner = parts
                if owner in ("root", "sshd", "") or owner not in usernames:
                    continue
                user_pids.setdefault(owner, set()).add(str(pid))
        for ds in get_dropbear_sessions(set(usernames)):
            user_pids.setdefault(ds["username"], set()).add(str(ds["pid"]))
    except Exception as e:
        print(f"Error checking online sessions: {e}", file=sys.stderr)
    return user_pids

def read_file_int(path, default=0):
    try:
        if os.path.exists(path):
            with open(path, "r") as f:
                return int(f.read().strip())
    except Exception:
        pass
    return default

def refresh_ssh_banner_config():
    """Refresh dynamic SSH banner sshd config when banners are enabled."""
    if not os.path.exists("/etc/kabuti-autoscript/banners_enabled"):
        return
    sshd_ff_config = "/etc/ssh/sshd_config.d/kabuti-autoscript.conf"
    banner_dir = "/etc/kabuti-autoscript/banners"
    os.makedirs(banner_dir, exist_ok=True)
    
    lines = ["# Kabuti Autoscript - Dynamic per-user SSH banners\n"]
    users = read_db()
    for u in users:
        un = u["username"]
        lines.append(f"Match User {un}\n")
        lines.append(f"    Banner {banner_dir}/{un}.txt\n")
    
    new_content = "".join(lines)
    
    # Only update if changed
    old_content = ""
    if os.path.exists(sshd_ff_config):
        try:
            with open(sshd_ff_config, "r") as f:
                old_content = f.read()
        except:
            pass
    
    if new_content != old_content:
        try:
            with open(sshd_ff_config, "w") as f:
                f.write(new_content)
            # Ensure Include directive exists
            try:
                with open("/etc/ssh/sshd_config", "r") as f:
                    sshd_content = f.read()
                if "Include /etc/ssh/sshd_config.d/" not in sshd_content:
                    with open("/etc/ssh/sshd_config", "a") as f:
                        f.write("\nInclude /etc/ssh/sshd_config.d/*.conf\n")
            except:
                pass
            run_cmd("systemctl reload sshd 2>/dev/null || systemctl reload ssh 2>/dev/null", ignore_errors=True)
        except Exception as e:
            print(f"Error refreshing SSH banner config: {e}", file=sys.stderr)

# --- PANEL CREDS ---
def get_panel_creds():
    creds = {
        "PANEL_USER": "",
        "PANEL_PASS_HASH": "",
        "PANEL_API_KEY_HASH": "",
        "PANEL_BIND": "0.0.0.0",
        "PANEL_PORT": "44380",
        "PANEL_SECRET": "",
        "PANEL_NAME": "Kabuti Autoscript",
        "PANEL_LOGO": "🛡️",
    }
    if os.path.exists(PANEL_CONF):
        with open(PANEL_CONF, "r") as f:
            for line in f:
                line = line.strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    v = v.strip().strip('"').strip("'")
                    if k in creds:
                        creds[k] = v
    return creds

def _save_panel_creds_dict(creds):
    creds.pop("PANEL_PASS_PLAIN", None)
    os.makedirs(os.path.dirname(PANEL_CONF), exist_ok=True)
    tmp = PANEL_CONF + ".tmp"
    with open(tmp, "w") as f:
        for k, v in creds.items():
            val = str(v).replace("\n", " ").replace("\r", " ")
            if k in ("PANEL_PASS_HASH", "PANEL_API_KEY_HASH"):
                f.write(f"{k}='{val}'\n")
            else:
                safe = val.replace("\\", "\\\\").replace('"', '\\"')
                f.write(f'{k}="{safe}"\n')
    os.replace(tmp, PANEL_CONF)
    _chmod_private(PANEL_CONF)

def rotate_panel_api_key():
    key = "kbt_" + secrets.token_hex(24)
    creds = get_panel_creds()
    creds["PANEL_API_KEY_HASH"] = hash_password(key)
    _save_panel_creds_dict(creds)
    return key

def _extract_api_key(headers):
    auth = headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return headers.get("X-API-Key", "").strip()

def get_detailed_sessions(allowed_usernames=None):
    """Return active SSH sessions with pid, username, tty, started, client_ip."""
    managed = set(u["username"] for u in read_db())
    if allowed_usernames is not None:
        managed &= set(allowed_usernames)
    if not managed:
        return []
    who_map = {}
    code_w, out_w, _ = run_cmd(["who", "-u"], ignore_errors=True)
    if code_w == 0 and out_w:
        for line in out_w.splitlines():
            parts = line.split()
            if len(parts) >= 6:
                u = parts[0]
                tty = parts[1]
                started = f"{parts[2]} {parts[3]}"
                pid = None
                for tok in parts[4:]:
                    if tok.isdigit() and len(tok) <= 7:
                        pid = int(tok)
                        break
                ip_match = re.search(r'\(([^)]+)\)', line)
                ip = ip_match.group(1) if ip_match else ""
                if pid:
                    who_map[pid] = {"tty": tty, "started": started, "client_ip": ip}
    sessions_list = []
    code, out, _ = run_cmd(["ps", "-C", "sshd,sshd-session", "-o", "pid=,user=,args="], ignore_errors=True)
    if code == 0 and out:
        for line in out.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) < 2 or not parts[0].isdigit():
                continue
            pid = int(parts[0])
            user = parts[1]
            args = parts[2] if len(parts) > 2 else ""
            if user not in managed:
                continue
            if "[priv]" in args:
                continue
            # Avoid duplicating privileged monitor parent when session child exists
            info = who_map.get(pid, {})
            sessions_list.append({
                "pid": pid,
                "username": user,
                "tty": info.get("tty", "tunnel"),
                "started": info.get("started", ""),
                "client_ip": info.get("client_ip", ""),
            })
    seen_pids = {s["pid"] for s in sessions_list}
    for ds in get_dropbear_sessions(managed):
        if ds["pid"] not in seen_pids:
            sessions_list.append({
                "pid": ds["pid"],
                "username": ds["username"],
                "tty": "dropbear",
                "started": "",
                "client_ip": ds["client_ip"],
            })
    return sessions_list

def get_proxy_health():
    """Fetch live /healthz from configured local Kabuti Proxy port(s)."""
    import urllib.request
    ports = []
    if os.path.exists(PROXY_CONF):
        try:
            with open(PROXY_CONF, "r") as f:
                for line in f:
                    if line.strip().startswith("PORTS="):
                        val = line.split("=", 1)[1].strip().strip('"').strip("'")
                        for tok in re.split(r'[,\s]+', val):
                            if tok.isdigit():
                                ports.append(int(tok))
        except Exception:
            pass
    if not ports:
        return {"configured": False, "ports": [], "checks": []}
    checks = []
    for p in ports:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{p}/healthz", timeout=2) as r:
                checks.append({"port": p, "ok": True, "data": json.loads(r.read().decode("utf-8"))})
        except Exception as e:
            checks.append({"port": p, "ok": False, "error": str(e)[:120]})
    return {"configured": True, "ports": ports, "checks": checks}

# --- MULTI-NODE REGISTRY ---
def load_nodes():
    if not os.path.exists(NODES_FILE):
        return []
    try:
        with open(NODES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []

def save_nodes(nodes):
    os.makedirs(os.path.dirname(NODES_FILE), exist_ok=True)
    tmp = NODES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(nodes, f, indent=2)
    os.replace(tmp, NODES_FILE)
    _chmod_private(NODES_FILE)

def sanitize_node(n):
    return {
        "id": n.get("id", ""),
        "name": n.get("name", ""),
        "url": n.get("url", ""),
        "country": n.get("country", ""),
        "enabled": bool(n.get("enabled", True)),
        "has_key": bool(n.get("api_key", "")),
    }

def remote_node_request(node, method, path, body=None, timeout=5):
    import urllib.request
    import urllib.error
    base = str(node.get("url", "")).rstrip("/")
    if not (base.startswith("http://") or base.startswith("https://")):
        return 400, {"error": "Invalid node URL"}
    if not path.startswith("/api/") or ".." in path or "://" in path or path.startswith("/api/nodes"):
        return 400, {"error": "Disallowed remote API path"}
    headers = {"Authorization": f"Bearer {node.get('api_key', '')}"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", errors="replace")
            try:
                return r.status, json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return 502, {"error": "Invalid JSON from remote node (check Panel URL / port / secret path)"}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="ignore")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"error": raw or str(e)}
    except Exception as e:
        return 502, {"error": str(e)[:160]}

def check_node_status(node):
    info = sanitize_node(node)
    code, dash = remote_node_request(node, "GET", "/api/dashboard", timeout=3)
    if code == 200:
        info.update({
            "online": True,
            "version": dash.get("version", ""),
            "user_count": dash.get("user_count", 0),
            "online_sessions": dash.get("online_sessions", 0),
            "ram_percent": dash.get("ram_percent", 0),
            "disk_percent": dash.get("disk_percent", 0),
            "cpu_load_1m": dash.get("cpu_load_1m", 0),
            "server_ip": dash.get("server_ip", ""),
            "domain": dash.get("domain", ""),
        })
    else:
        info.update({"online": False, "error": dash.get("error", f"HTTP {code}")})
    return info

# --- MULTI-NODE USER SYNC ENGINE ---
def _default_sync_state():
    return {
        "node_uuid": secrets.token_hex(16),
        "sync_enabled": True,
        "sync_interval_sec": 60,
        "last_sync_ts": 0,
        "last_sync_summary": "Not synced yet",
        "user_updated_at": {},
        "tombstones": {},
    }

def _sync_state_path():
    if SYNC_STATE_FILE == "/etc/kabuti-autoscript/sync_state.json" and os.path.dirname(NODES_FILE) != "/etc/kabuti-autoscript":
        return os.path.join(os.path.dirname(NODES_FILE), "sync_state.json")
    return SYNC_STATE_FILE

def _sync_events_path():
    if SYNC_EVENTS_LOG == "/etc/kabuti-autoscript/sync_events.log" and os.path.dirname(NODES_FILE) != "/etc/kabuti-autoscript":
        return os.path.join(os.path.dirname(NODES_FILE), "sync_events.log")
    return SYNC_EVENTS_LOG

def _load_sync_state_locked():
    st = _default_sync_state()
    spath = _sync_state_path()
    need_save = not os.path.exists(spath)
    if not need_save:
        try:
            with open(spath, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                st.update(loaded)
        except Exception:
            need_save = True
    if not st.get("node_uuid"):
        st["node_uuid"] = secrets.token_hex(16)
        need_save = True
    if not isinstance(st.get("user_updated_at"), dict):
        st["user_updated_at"] = {}
        need_save = True
    if not isinstance(st.get("tombstones"), dict):
        st["tombstones"] = {}
        need_save = True
    if _ingest_cli_sync_events_locked(st):
        need_save = True
    now = int(time.time())
    stale_tombs = [u for u, ts in st["tombstones"].items() if now - int(ts or 0) > TOMBSTONE_TTL_SEC]
    for u in stale_tombs:
        del st["tombstones"][u]
        need_save = True
    if need_save:
        _save_sync_state_locked(st)
    return st

def _save_sync_state_locked(st):
    spath = _sync_state_path()
    try:
        os.makedirs(os.path.dirname(spath), exist_ok=True)
        tmp = spath + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=2)
        os.replace(tmp, spath)
        _chmod_private(spath)
    except OSError:
        pass

def _ingest_cli_sync_events_locked(st):
    epath = _sync_events_path()
    if not os.path.exists(epath):
        return False
    changed = False
    try:
        with open(epath, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if lines:
            with open(epath, "w", encoding="utf-8") as f:
                f.write("")
            _chmod_private(epath)
        for raw in lines:
            parts = raw.strip().split("\t")
            if len(parts) < 2:
                continue
            action, un = parts[0], parts[1].strip()
            if not un or un in PROTECTED_SYSTEM_USERS:
                continue
            try:
                ts = int(parts[2]) if len(parts) > 2 else int(time.time())
            except ValueError:
                ts = int(time.time())
            if action == "upsert":
                prev = int(st["user_updated_at"].get(un, 0))
                new_ts = max(ts, prev + 1)
                st["user_updated_at"][un] = new_ts
                if new_ts >= int(st["tombstones"].get(un, 0)):
                    st["tombstones"].pop(un, None)
                changed = True
            elif action == "delete":
                prev_u = int(st["user_updated_at"].pop(un, 0))
                prev_t = int(st["tombstones"].get(un, 0))
                st["tombstones"][un] = max(ts, prev_u + 1, prev_t + 1)
                changed = True
    except Exception:
        pass
    return changed

def record_user_sync_upsert(usernames, trigger=True):
    if isinstance(usernames, str):
        usernames = [usernames]
    now = int(time.time())
    with sync_state_lock:
        st = _load_sync_state_locked()
        for un in usernames:
            if not un or un in PROTECTED_SYSTEM_USERS:
                continue
            st["user_updated_at"][un] = max(now, int(st["user_updated_at"].get(un, 0)) + 1)
            st["tombstones"].pop(un, None)
        _save_sync_state_locked(st)
        enabled = bool(st.get("sync_enabled", True))
    if trigger and enabled:
        trigger_sync_async()

def record_user_sync_delete(usernames, trigger=True):
    if isinstance(usernames, str):
        usernames = [usernames]
    now = int(time.time())
    with sync_state_lock:
        st = _load_sync_state_locked()
        for un in usernames:
            if not un or un in PROTECTED_SYSTEM_USERS:
                continue
            prev_u = int(st["user_updated_at"].pop(un, 0))
            prev_t = int(st["tombstones"].get(un, 0))
            st["tombstones"][un] = max(now, prev_u + 1, prev_t + 1)
        _save_sync_state_locked(st)
        enabled = bool(st.get("sync_enabled", True))
    if trigger and enabled:
        trigger_sync_async()

def get_sync_status():
    with sync_state_lock:
        st = _load_sync_state_locked()
    nodes = [n for n in load_nodes() if n.get("enabled", True)]
    return {
        "sync_enabled": bool(st.get("sync_enabled", True)),
        "sync_interval_sec": int(st.get("sync_interval_sec", 60) or 60),
        "last_sync_ts": int(st.get("last_sync_ts", 0) or 0),
        "last_sync_summary": st.get("last_sync_summary", "Not synced yet"),
        "node_count": len(nodes),
        "tombstone_count": len(st.get("tombstones", {})),
    }

def update_sync_config(sync_enabled=None, sync_interval_sec=None):
    with sync_state_lock:
        st = _load_sync_state_locked()
        if sync_enabled is not None:
            st["sync_enabled"] = bool(sync_enabled)
        if sync_interval_sec is not None:
            st["sync_interval_sec"] = max(15, min(3600, int(sync_interval_sec)))
        _save_sync_state_locked(st)
    return get_sync_status()

def get_local_sync_snapshot():
    with sync_state_lock:
        st = _load_sync_state_locked()
        users = read_db()
        current_names = {u["username"] for u in users}
        now = int(time.time())
        db_mtime = int(os.path.getmtime(DB_FILE)) if os.path.exists(DB_FILE) else now
        dirty = False

        # Detect external removals of previously tracked users
        for tracked_u in list(st["user_updated_at"].keys()):
            if tracked_u not in current_names and tracked_u not in PROTECTED_SYSTEM_USERS:
                prev_u = int(st["user_updated_at"].pop(tracked_u, 0))
                st["tombstones"][tracked_u] = max(now, prev_u + 1, int(st["tombstones"].get(tracked_u, 0)))
                dirty = True

        snap_users = []
        for u in users:
            un = u["username"]
            if un in PROTECTED_SYSTEM_USERS or not re.match(r"^[a-zA-Z0-9_]{3,32}$", un):
                continue
            if un not in st["user_updated_at"]:
                tomb_ts = int(st["tombstones"].get(un, 0))
                init_ts = max(db_mtime, tomb_ts + 1) if tomb_ts > 0 else db_mtime
                st["user_updated_at"][un] = init_ts
                st["tombstones"].pop(un, None)
                dirty = True
            snap_users.append({
                "username": un,
                "password": u["password"],
                "expire_date": u["expire_date"],
                "conn_limit": int(u.get("conn_limit", 1) or 1),
                "bandwidth_gb": float(u.get("bandwidth_gb", 0.0) or 0.0),
                "daily_bandwidth_gb": float(u.get("daily_bandwidth_gb", 0.0) or 0.0),
                "account_type": u.get("account_type") or "web",
                "owner": u.get("owner") or "admin",
                "admin_locked": _is_admin_locked(un),
                "updated_at": int(st["user_updated_at"][un]),
            })
        if dirty:
            _save_sync_state_locked(st)
        return {
            "node_uuid": st["node_uuid"],
            "server_ts": now,
            "sync_enabled": bool(st.get("sync_enabled", True)),
            "users": snap_users,
            "tombstones": {k: int(v) for k, v in st["tombstones"].items()},
        }

def _is_safe_os_account_for_sync(username, existing_db_names):
    if not username or username in PROTECTED_SYSTEM_USERS:
        return False
    if not re.match(r"^[a-zA-Z0-9_]{3,32}$", username):
        return False
    if username in existing_db_names:
        return True
    if _pwd_mod is not None:
        try:
            pw_ent = _pwd_mod.getpwnam(username)
            shell = pw_ent.pw_shell or ""
            if pw_ent.pw_uid < 1000:
                return False
            if not (shell.endswith("/nologin") or shell.endswith("/false")):
                return False
        except KeyError:
            pass
    return True

def _user_sync_differs(a, b):
    return (
        a.get("password") != b.get("password")
        or a.get("expire_date") != b.get("expire_date")
        or int(a.get("conn_limit", 1)) != int(b.get("conn_limit", 1))
        or round(float(a.get("bandwidth_gb", 0.0)), 3) != round(float(b.get("bandwidth_gb", 0.0)), 3)
        or round(float(a.get("daily_bandwidth_gb", 0.0)), 3) != round(float(b.get("daily_bandwidth_gb", 0.0)), 3)
        or (a.get("account_type") or "web") != (b.get("account_type") or "web")
        or (a.get("owner") or "admin") != (b.get("owner") or "admin")
        or bool(a.get("admin_locked", False)) != bool(b.get("admin_locked", False))
    )

def apply_sync_operations(upserts=None, deletes=None, tombstones=None):
    upserts = upserts or []
    deletes = deletes or []
    tombstones = tombstones or {}
    created_count = 0
    updated_count = 0
    deleted_count = 0

    with sync_state_lock:
        st_snapshot = _load_sync_state_locked()
        local_updated_at = {k: int(v or 0) for k, v in st_snapshot.get("user_updated_at", {}).items()}
        local_tombstones = {k: int(v or 0) for k, v in st_snapshot.get("tombstones", {}).items()}

    with db_lock:
        current_users = read_db()
        by_name = {u["username"]: u for u in current_users}
        existing_names = set(by_name.keys())

        # 1. Process deletions (only delete accounts currently managed in users.db and not newer locally)
        deleted_set = set()
        for raw_un in deletes:
            un = str(raw_un or "").strip()
            if not un or un in PROTECTED_SYSTEM_USERS or un not in existing_names:
                continue
            tomb_ts = int(tombstones.get(un, 0) or 0)
            local_u_ts = int(local_updated_at.get(un, 0) or 0)
            if tomb_ts > 0 and local_u_ts > tomb_ts:
                continue
            force_delete_system_user(un)
            remove_user_artifacts(un)
            deleted_set.add(un)
            existing_names.discard(un)
            by_name.pop(un, None)
            deleted_count += 1

        # 2. Process upserts (creates & updates, rejecting stale timestamps)
        upserted_timestamps = {}
        today = datetime.now().date()
        for item in upserts:
            if not isinstance(item, dict):
                continue
            un = str(item.get("username", "")).strip()
            if not _is_safe_os_account_for_sync(un, existing_names):
                continue
            raw_upd_ts = item.get("updated_at")
            has_upd_ts = raw_upd_ts is not None
            upd_ts = int(raw_upd_ts or time.time())
            local_u_ts = int(local_updated_at.get(un, 0) or 0)
            local_t_ts = int(local_tombstones.get(un, 0) or 0)
            if un in existing_names and has_upd_ts and upd_ts < local_u_ts:
                continue
            if un not in existing_names and has_upd_ts and local_t_ts > 0 and upd_ts <= local_t_ts:
                continue
            try:
                pwd_val = _validate_password(item.get("password", ""))
                _, conn_val, bw_val, dbw_val, _ = _validate_limits(
                    conn=item.get("conn_limit", 1),
                    bw=item.get("bandwidth_gb", 0),
                    dbw=item.get("daily_bandwidth_gb", 0),
                )
            except Exception:
                continue
            exp_val = str(item.get("expire_date", "Never") or "Never").strip()
            if exp_val != "Never" and not re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", exp_val):
                continue
            acct_type = str(item.get("account_type", "web") or "web").replace(":", "")[:24]
            owner_val = str(item.get("owner", "admin") or "admin").replace(":", "")[:32]
            admin_locked = bool(item.get("admin_locked", False))

            new_rec = {
                "username": un,
                "password": pwd_val,
                "expire_date": exp_val,
                "conn_limit": conn_val,
                "bandwidth_gb": bw_val,
                "daily_bandwidth_gb": dbw_val,
                "account_type": acct_type,
                "owner": owner_val,
            }

            if un not in existing_names:
                code_id, _, _ = run_cmd(["id", un], ignore_errors=True)
                if code_id != 0:
                    run_cmd(["useradd", "-m", "-s", "/usr/sbin/nologin", un])
                run_cmd(["usermod", "-aG", FF_USERS_GROUP, un], ignore_errors=True)
                run_cmd(["chpasswd"], input_data=f"{un}:{pwd_val}\n")
                run_cmd(["chage", "-E", ("-1" if exp_val == "Never" else exp_val), un], ignore_errors=True)
                os.makedirs(BW_DIR, exist_ok=True)
                for fn in (f"{un}.usage", f"{un}.daily_usage"):
                    fp = os.path.join(BW_DIR, fn)
                    if not os.path.exists(fp):
                        with open(fp, "w", encoding="utf-8") as f:
                            f.write("0")
                if admin_locked:
                    with open(os.path.join(BW_DIR, f"{un}.admin_locked"), "w", encoding="utf-8") as f:
                        f.write("1\n")
                    run_cmd(["usermod", "-L", un], ignore_errors=True)
                else:
                    _safe_remove(os.path.join(BW_DIR, f"{un}.admin_locked"))
                by_name[un] = new_rec
                existing_names.add(un)
                deleted_set.discard(un)
                created_count += 1
            else:
                cur_rec = by_name[un]
                cur_with_lock = dict(cur_rec, admin_locked=_is_admin_locked(un))
                target_with_lock = dict(new_rec, admin_locked=admin_locked)
                if _user_sync_differs(cur_with_lock, target_with_lock):
                    if cur_rec.get("password") != pwd_val:
                        run_cmd(["chpasswd"], input_data=f"{un}:{pwd_val}\n")
                    if cur_rec.get("expire_date") != exp_val:
                        run_cmd(["chage", "-E", ("-1" if exp_val == "Never" else exp_val), un], ignore_errors=True)
                    os.makedirs(BW_DIR, exist_ok=True)
                    if admin_locked:
                        with open(os.path.join(BW_DIR, f"{un}.admin_locked"), "w", encoding="utf-8") as f:
                            f.write("1\n")
                        run_cmd(["usermod", "-L", un], ignore_errors=True)
                        kill_dropbear_sessions_for_user(un)
                        run_cmd(["killall", "-u", un, "-9"], ignore_errors=True)
                    else:
                        _safe_remove(os.path.join(BW_DIR, f"{un}.admin_locked"))
                        is_exp = _is_user_expired(exp_val, today)
                        if (
                            not is_exp
                            and not _is_reseller_locked(un)
                            and not _is_bw_locked(un)
                            and not _is_strike_locked(un)
                        ):
                            _ensure_system_user_unlocked(un, new_rec)
                    by_name[un] = new_rec
                    updated_count += 1

            upserted_timestamps[un] = upd_ts

        if created_count > 0 or updated_count > 0 or deleted_count > 0:
            existing_lines = []
            if os.path.exists(DB_FILE):
                with open(DB_FILE, "r", encoding="utf-8") as f:
                    existing_lines = f.readlines()
            written = set()
            out_lines = []
            for line in existing_lines:
                s = line.strip()
                if not s or s.startswith("#"):
                    out_lines.append(line)
                    continue
                uname = s.split(":", 1)[0]
                if uname in deleted_set:
                    continue
                if uname in by_name:
                    out_lines.append(format_db_line(by_name[uname]))
                    written.add(uname)
                else:
                    out_lines.append(line)
            for uname, rec in by_name.items():
                if uname not in written:
                    out_lines.append(format_db_line(rec))
            _write_db_lines_atomic(out_lines)

    with sync_state_lock:
        st = _load_sync_state_locked()
        for un in deleted_set:
            st["user_updated_at"].pop(un, None)
        for un, ts_val in tombstones.items():
            if un in PROTECTED_SYSTEM_USERS:
                continue
            ts_int = int(ts_val or 0)
            if un not in upserted_timestamps and ts_int > int(st["user_updated_at"].get(un, 0)):
                st["tombstones"][un] = max(ts_int, int(st["tombstones"].get(un, 0)))
                st["user_updated_at"].pop(un, None)
        for un, ts_val in upserted_timestamps.items():
            st["user_updated_at"][un] = max(int(ts_val), int(st["user_updated_at"].get(un, 0)))
            if int(ts_val) >= int(st["tombstones"].get(un, 0)):
                st["tombstones"].pop(un, None)
        _save_sync_state_locked(st)

    if created_count > 0 or updated_count > 0 or deleted_count > 0:
        refresh_ssh_banner_config()

    return {
        "success": True,
        "created": created_count,
        "updated": updated_count,
        "deleted": deleted_count,
    }

def _fetch_remote_sync_snapshot(node, local_ts):
    nid = node.get("id", "")
    code, data = remote_node_request(node, "GET", "/api/sync/snapshot", timeout=6)
    if code == 200 and isinstance(data, dict) and isinstance(data.get("users"), list):
        rem_ts = int(data.get("server_ts") or local_ts)
        offset = local_ts - rem_ts
        norm_users = []
        for u in data["users"]:
            if not isinstance(u, dict) or not u.get("username"):
                continue
            u_copy = dict(u)
            u_copy["updated_at"] = max(1, int(u.get("updated_at") or 1) + offset)
            norm_users.append(u_copy)
        norm_tombs = {}
        for k, v in (data.get("tombstones") or {}).items():
            norm_tombs[k] = max(1, int(v or 1) + offset)
        return {
            "id": nid,
            "node": node,
            "ok": True,
            "supports_sync_api": True,
            "node_uuid": data.get("node_uuid", ""),
            "users": norm_users,
            "tombstones": norm_tombs,
        }
    if code == 404:
        # Backward-compatible fallback if remote node has not updated panel.py yet
        c2, d2 = remote_node_request(node, "GET", "/api/users", timeout=6)
        if c2 == 200 and isinstance(d2, dict) and isinstance(d2.get("users"), list):
            legacy_users = []
            for u in d2["users"]:
                if not isinstance(u, dict) or not u.get("username"):
                    continue
                legacy_users.append({
                    "username": u["username"],
                    "password": u.get("password", ""),
                    "expire_date": u.get("expire_date", "Never"),
                    "conn_limit": int(u.get("conn_limit", 1) or 1),
                    "bandwidth_gb": float(u.get("bandwidth_gb", 0.0) or 0.0),
                    "daily_bandwidth_gb": float(u.get("daily_bandwidth_gb", 0.0) or 0.0),
                    "account_type": u.get("account_type") or "web",
                    "owner": u.get("owner") or "admin",
                    "admin_locked": False,
                    "updated_at": 1,
                })
            return {
                "id": nid,
                "node": node,
                "ok": True,
                "supports_sync_api": False,
                "node_uuid": "",
                "users": legacy_users,
                "tombstones": {},
            }
    err_msg = data.get("error", f"HTTP {code}") if isinstance(data, dict) else f"HTTP {code}"
    return {"id": nid, "node": node, "ok": False, "error": err_msg}

def sync_all_nodes(force=False):
    if not sync_run_lock.acquire(blocking=force):
        _sync_pending.set()
        st = get_sync_status()
        return {"success": True, "skipped": True, "summary": "Sync already in progress", **st}
    try:
        last_result = {"success": True, "nodes": [], "summary": "No remote nodes configured"}
        for _pass in range(2):
            _sync_pending.clear()
            pre_snap = get_local_sync_snapshot()
            if not force and not pre_snap["sync_enabled"]:
                return {"success": True, "skipped": True, "nodes": [], "summary": "Auto-sync is paused"}
            nodes = [n for n in load_nodes() if n.get("enabled", True)]
            if not nodes:
                return {"success": True, "nodes": [], "summary": "No remote nodes configured"}

            local_ts = pre_snap["server_ts"]
            with ThreadPoolExecutor(max_workers=min(8, len(nodes))) as ex:
                fetched = list(ex.map(lambda n: _fetch_remote_sync_snapshot(n, local_ts), nodes))

            # Re-read local snapshot AFTER remote HTTP calls so local edits/unlocks made mid-flight always win!
            local_snap = get_local_sync_snapshot()

            online_snaps = []
            node_reports = []
            for item in fetched:
                if not item.get("ok"):
                    node_reports.append({"id": item["id"], "ok": False, "error": item.get("error", "Offline"), "created": 0, "updated": 0, "deleted": 0})
                    continue
                if item.get("node_uuid") and item["node_uuid"] == local_snap["node_uuid"]:
                    node_reports.append({"id": item["id"], "ok": True, "skipped": "self", "created": 0, "updated": 0, "deleted": 0})
                    continue
                online_snaps.append(item)

            if not online_snaps:
                summary = f"0/{len(nodes)} node(s) reachable"
                with sync_state_lock:
                    st = _load_sync_state_locked()
                    st["last_sync_ts"] = int(time.time())
                    st["last_sync_summary"] = summary
                    _save_sync_state_locked(st)
                return {"success": True, "nodes": node_reports, "summary": summary}

            # Merge tombstones across Local + all online nodes
            merged_tombstones = dict(local_snap["tombstones"])
            for rsnap in online_snaps:
                for un, ts_val in rsnap["tombstones"].items():
                    if un not in PROTECTED_SYSTEM_USERS:
                        merged_tombstones[un] = max(int(merged_tombstones.get(un, 0)), int(ts_val))

            # Merge users across Local + all online nodes (Last-Write-Wins, ties favor Local)
            candidates = {}
            all_sources = [("local", local_snap["users"])] + [(rs["id"], rs["users"]) for rs in online_snaps]
            for src_id, ulist in all_sources:
                is_local = 1 if src_id == "local" else 0
                for u in ulist:
                    un = u["username"]
                    if un in PROTECTED_SYSTEM_USERS:
                        continue
                    rank = (int(u.get("updated_at", 1)), is_local)
                    prev = candidates.get(un)
                    if prev is None or rank > prev[0]:
                        candidates[un] = (rank, u)

            desired_users = {}
            for un, (rank, best_u) in candidates.items():
                best_ts = rank[0]
                tomb_ts = int(merged_tombstones.get(un, 0))
                if tomb_ts > best_ts:
                    continue
                merged_tombstones.pop(un, None)
                desired_users[un] = best_u

            # Apply diff to Local first
            local_map = {u["username"]: u for u in local_snap["users"]}
            local_upserts = [u for un, u in desired_users.items() if un not in local_map or _user_sync_differs(local_map[un], u)]
            local_deletes = [un for un in local_map if un not in desired_users]
            local_res = apply_sync_operations(local_upserts, local_deletes, merged_tombstones)
            total_created = local_res["created"]
            total_updated = local_res["updated"]
            total_deleted = local_res["deleted"]

            # Apply diff to each online remote node
            for rsnap in online_snaps:
                node = rsnap["node"]
                nid = rsnap["id"]
                rem_map = {u["username"]: u for u in rsnap["users"]}
                rem_upserts = [u for un, u in desired_users.items() if un not in rem_map or _user_sync_differs(rem_map[un], u)]
                rem_deletes = [un for un in rem_map if un not in desired_users]
                rem_tombs = rsnap["tombstones"]
                has_new_tombs = any(int(rem_tombs.get(k, 0)) < int(v) for k, v in merged_tombstones.items())

                if not rem_upserts and not rem_deletes and not has_new_tombs:
                    node_reports.append({"id": nid, "ok": True, "created": 0, "updated": 0, "deleted": 0})
                    continue

                if rsnap["supports_sync_api"]:
                    rc, rresp = remote_node_request(
                        node,
                        "POST",
                        "/api/sync/apply",
                        {"upserts": rem_upserts, "deletes": rem_deletes, "tombstones": merged_tombstones},
                        timeout=15,
                    )
                    if rc == 200 and isinstance(rresp, dict):
                        c_n = int(rresp.get("created", 0))
                        u_n = int(rresp.get("updated", 0))
                        d_n = int(rresp.get("deleted", 0))
                        total_created += c_n
                        total_updated += u_n
                        total_deleted += d_n
                        node_reports.append({"id": nid, "ok": True, "created": c_n, "updated": u_n, "deleted": d_n})
                    else:
                        err_m = rresp.get("error", f"HTTP {rc}") if isinstance(rresp, dict) else f"HTTP {rc}"
                        node_reports.append({"id": nid, "ok": False, "error": err_m, "created": 0, "updated": 0, "deleted": 0})
                else:
                    c_n = u_n = d_n = 0
                    today_d = datetime.now().date()
                    for un in rem_deletes:
                        rc, _ = remote_node_request(node, "DELETE", f"/api/users/{un}", timeout=10)
                        if rc == 200:
                            d_n += 1
                    for u in rem_upserts:
                        un = u["username"]
                        days_left = 30
                        if u.get("expire_date") and u["expire_date"] != "Never":
                            try:
                                exp_d = datetime.strptime(u["expire_date"], "%Y-%m-%d").date()
                                days_left = max(1, min(3650, (exp_d - today_d).days))
                            except ValueError:
                                days_left = 30
                        if un not in rem_map:
                            rc, _ = remote_node_request(node, "POST", "/api/users", {
                                "username": un,
                                "password": u["password"],
                                "days": days_left,
                                "conn_limit": u["conn_limit"],
                                "bandwidth_gb": u["bandwidth_gb"],
                                "daily_bandwidth_gb": u["daily_bandwidth_gb"],
                            }, timeout=10)
                            if rc == 200:
                                c_n += 1
                        else:
                            rc, _ = remote_node_request(node, "PUT", f"/api/users/{un}", {
                                "password": u["password"],
                                "days": days_left,
                                "conn_limit": u["conn_limit"],
                                "bandwidth_gb": u["bandwidth_gb"],
                                "daily_bandwidth_gb": u["daily_bandwidth_gb"],
                            }, timeout=10)
                            if rc == 200:
                                u_n += 1
                    total_created += c_n
                    total_updated += u_n
                    total_deleted += d_n
                    node_reports.append({"id": nid, "ok": True, "created": c_n, "updated": u_n, "deleted": d_n})

            ok_nodes = sum(1 for r in node_reports if r.get("ok"))
            summary = f"Synced {ok_nodes}/{len(nodes)} node(s) (+{total_created} created, ~{total_updated} updated, -{total_deleted} deleted)"
            with sync_state_lock:
                st = _load_sync_state_locked()
                st["last_sync_ts"] = int(time.time())
                st["last_sync_summary"] = summary
                _save_sync_state_locked(st)
            last_result = {
                "success": True,
                "local": local_res,
                "nodes": node_reports,
                "total_shared_users": len(desired_users),
                "summary": summary,
            }
            if not _sync_pending.is_set():
                break
        return last_result
    finally:
        sync_run_lock.release()

def trigger_sync_async():
    if not os.path.exists(NODES_FILE):
        return
    _sync_pending.set()
    def _worker():
        time.sleep(0.25)
        try:
            sync_all_nodes(force=False)
        except Exception as e:
            print(f"[sync] async sync error: {e}", file=sys.stderr)
    threading.Thread(target=_worker, daemon=True).start()

def _background_sync_loop():
    while True:
        time.sleep(15)
        try:
            if not os.path.exists(NODES_FILE):
                continue
            st = get_sync_status()
            if not st["sync_enabled"] or st["node_count"] == 0:
                continue
            if int(time.time()) - st["last_sync_ts"] >= st["sync_interval_sec"]:
                sync_all_nodes(force=False)
        except Exception as e:
            print(f"[sync] periodic sync error: {e}", file=sys.stderr)

# --- STRIKE SYSTEM ---
def get_strike_config():
    cfg = {
        "STRIKE_ENABLED": "0",
        "STRIKE_WINDOW_MIN": "60",
        "STRIKE_TEMP_LOCK_MIN": "15",
        "STRIKE_BAN_THRESHOLD": "3",
    }
    if os.path.exists(STRIKES_CONF):
        try:
            with open(STRIKES_CONF, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k in cfg:
                        cfg[k] = v
        except Exception:
            pass
    return {
        "enabled": cfg["STRIKE_ENABLED"] in ("1", "true", "yes", "on"),
        "window_min": max(5, min(1440, int(cfg["STRIKE_WINDOW_MIN"] or 60))),
        "temp_lock_min": max(1, min(1440, int(cfg["STRIKE_TEMP_LOCK_MIN"] or 15))),
        "ban_threshold": max(2, min(20, int(cfg["STRIKE_BAN_THRESHOLD"] or 3))),
    }

def save_strike_config(enabled, window_min, temp_lock_min, ban_threshold):
    os.makedirs(os.path.dirname(STRIKES_CONF), exist_ok=True)
    with open(STRIKES_CONF, "w", encoding="utf-8") as f:
        f.write(f'STRIKE_ENABLED="{"1" if enabled else "0"}"\n')
        f.write(f'STRIKE_WINDOW_MIN="{int(window_min)}"\n')
        f.write(f'STRIKE_TEMP_LOCK_MIN="{int(temp_lock_min)}"\n')
        f.write(f'STRIKE_BAN_THRESHOLD="{int(ban_threshold)}"\n')
    _chmod_private(STRIKES_CONF)

def get_user_strike_state(username, window_min=60):
    now = int(time.time())
    cutoff = now - (window_min * 60)
    strikes = 0
    sfile = os.path.join(BW_DIR, f"{username}.strikes")
    if os.path.exists(sfile):
        try:
            with open(sfile, "r", encoding="utf-8") as f:
                for line in f:
                    tok = line.strip()
                    if tok.isdigit() and int(tok) >= cutoff:
                        strikes += 1
        except Exception:
            pass
    strike_until = read_file_int(os.path.join(BW_DIR, f"{username}.strike_until"), 0)
    if strike_until <= now:
        strike_until = 0
    strike_banned = os.path.exists(os.path.join(BW_DIR, f"{username}.strike_banned"))
    return {"strikes": strikes, "strike_until": strike_until, "strike_banned": strike_banned}

def read_strike_events(limit=50):
    if not os.path.exists(STRIKE_EVENTS_LOG):
        return []
    try:
        with open(STRIKE_EVENTS_LOG, "r", encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
        events = []
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except Exception:
                continue
        return events
    except Exception:
        return []

def write_panel_creds(user, pass_plain=None, secret=None, panel_name=None, panel_logo=None):
    creds = get_panel_creds()
    creds["PANEL_USER"] = user
    if pass_plain:
        creds["PANEL_PASS_HASH"] = hash_password(pass_plain)
    if secret is not None:
        creds["PANEL_SECRET"] = secret.strip().strip('/')
    if panel_name is not None:
        creds["PANEL_NAME"] = panel_name.strip() or "Kabuti Autoscript"
    if panel_logo is not None:
        creds["PANEL_LOGO"] = panel_logo.strip() or "🛡️"
    _save_panel_creds_dict(creds)

# --- SESSION ---
def cleanup_sessions():
    now = time.time()
    with sessions_lock:
        expired = [t for t, s in sessions.items() if now - s.get("created_at", 0) > 86400]
        for t in expired:
            del sessions[t]
        if expired:
            save_sessions()

def generate_password(length=8):
    chars = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return "".join(secrets.choice(chars) for _ in range(length))

def calculate_expire_date(days, base_date_str=None):
    base = datetime.now().date()
    if base_date_str and base_date_str != "Never":
        try:
            parsed = datetime.strptime(base_date_str, "%Y-%m-%d").date()
            if parsed > base:
                base = parsed
        except ValueError:
            pass
    return (base + timedelta(days=int(days))).strftime("%Y-%m-%d")

def check_session(headers):
    """Returns session info dict from Cookie or admin Bearer/X-API-Key, or None."""
    api_key = _extract_api_key(headers)
    if api_key:
        creds = get_panel_creds()
        key_hash = creds.get("PANEL_API_KEY_HASH", "")
        if key_hash and verify_password(api_key, key_hash):
            return {"username": creds.get("PANEL_USER") or "api", "role": "admin", "auth": "api_key"}
        return None
    cleanup_sessions()
    if "Cookie" in headers:
        try:
            C = cookies.SimpleCookie(headers["Cookie"])
            if "session" in C:
                token = C["session"].value
                with sessions_lock:
                    if token in sessions:
                        return dict(sessions[token])
        except Exception:
            pass
    return None

# --- HTTP HANDLER ---
class PanelAPIHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # Suppress default logging

    def _security_headers(self, is_api=False):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cache-Control', 'no-store')

    def _client_ip(self):
        fwd = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        return fwd or (self.client_address[0] if self.client_address else "")

    def _is_https(self):
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def _session_cookie(self, token, max_age=86400):
        parts = [f"session={token}", "Path=/", "HttpOnly", "SameSite=Lax", f"Max-Age={max_age}"]
        if self._is_https():
            parts.append("Secure")
        return "; ".join(parts)

    def _normalize_api_path(self, raw_path, creds=None):
        if creds is None:
            creds = get_panel_creds()
        secret = creds.get("PANEL_SECRET", "").strip().strip('/')
        if secret and raw_path.startswith(f"/{secret}/api/"):
            return raw_path[len(secret) + 1:]
        return raw_path

    def _read_body_bytes(self, max_bytes):
        raw_len = self.headers.get('Content-Length', '0')
        try:
            length = int(raw_len)
        except ValueError:
            self.send_json(400, {"error": "Invalid Content-Length"})
            return None
        if length < 0 or length > max_bytes:
            self.send_json(413, {"error": f"Payload too large (max {max_bytes} bytes)"})
            return None
        return self.rfile.read(length) if length > 0 else b''

    def send_json(self, status, data, extra_headers=None):
        payload = json.dumps(data).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self._security_headers(is_api=True)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def _get_session(self):
        """Helper: returns session dict or sends 401 and returns None."""
        s = check_session(self.headers)
        if not s:
            self.send_json(401, {"error": "Unauthorized"})
        return s

    def _require_admin(self, session):
        """Helper: returns True if admin, else sends 403 and returns False."""
        if session.get("role") != "admin":
            self.send_json(403, {"error": "Admin access required"})
            return False
        return True

    def do_GET(self):
        try:
            parsed_path = urlparse(self.path)
            raw_path = parsed_path.path.strip()
            creds = get_panel_creds()
            secret = creds.get("PANEL_SECRET", "").strip().strip('/')
            
            # Check secret path matching for HTML serving
            is_html_request = False
            if not secret:
                if raw_path in ("/", "/index.html"):
                    is_html_request = True
            else:
                valid_paths = (f"/{secret}", f"/{secret}/", f"/{secret}/index.html")
                if raw_path in valid_paths:
                    is_html_request = True

            if is_html_request:
                if os.path.exists(PANEL_HTML):
                    with open(PANEL_HTML, "rb") as f:
                        content = f.read()
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self._security_headers(is_api=False)
                    self.end_headers()
                    self.wfile.write(content)
                else:
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"HTML not found")
                return

            # Clean API path if prefixed with secret
            api_path = self._normalize_api_path(raw_path, creds)
            
            if not api_path.startswith("/api/"):
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"Not Found")
                return

            # Public health endpoint (no auth, no secrets)
            if api_path == "/api/health":
                self.send_json(200, {
                    "status": "ok",
                    "version": APP_VERSION,
                    "uptime_seconds": int(time.time() - STARTED_AT)
                })
                return

            # Public endpoint: branding (no auth required)
            if api_path == "/api/branding":
                creds = get_panel_creds()
                self.send_json(200, {
                    "panel_name": creds.get("PANEL_NAME", "Kabuti Autoscript"),
                    "panel_logo": creds.get("PANEL_LOGO", "🛡️"),
                    "has_custom_logo": os.path.exists("/etc/kabuti-autoscript/panel/logo.png") and creds.get("PANEL_LOGO") == "custom"
                })
                return

            # Serve custom logo image (public, no auth)
            logo_path = "/etc/kabuti-autoscript/panel/logo.png"
            if api_path == "/api/logo.png":
                if os.path.exists(logo_path):
                    with open(logo_path, "rb") as f:
                        img_data = f.read()
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/png')
                    self.send_header('Cache-Control', 'public, max-age=3600')
                    self.end_headers()
                    self.wfile.write(img_data)
                else:
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"No custom logo")
                return

            session = self._get_session()
            if not session:
                return

            if api_path == "/api/me":
                self.handle_get_me(session)
            elif api_path == "/api/dashboard":
                self.handle_get_dashboard(session)
            elif api_path == "/api/users":
                self.handle_get_users(session)
            elif api_path == "/api/users/export":
                qs = parse_qs(parsed_path.query)
                fmt = qs.get("format", ["csv"])[0].lower()
                self.handle_export_users(session, fmt)
            elif api_path == "/api/audit":
                if not self._require_admin(session):
                    return
                self.send_json(200, {"events": read_audit_log(100)})
            elif api_path == "/api/sessions":
                allowed = None
                if session.get("role") == "reseller":
                    allowed = [u["username"] for u in read_db() if u.get("owner") == session["username"]]
                self.send_json(200, {"sessions": get_detailed_sessions(allowed)})
            elif api_path == "/api/proxy/health":
                if not self._require_admin(session):
                    return
                self.send_json(200, get_proxy_health())
            elif api_path == "/api/nodes":
                if not self._require_admin(session):
                    return
                qs = parse_qs(parsed_path.query)
                do_check = qs.get("check", ["0"])[0] == "1"
                nodes = load_nodes()
                if do_check and nodes:
                    with ThreadPoolExecutor(max_workers=min(8, len(nodes))) as ex:
                        out = list(ex.map(check_node_status, nodes))
                else:
                    out = [sanitize_node(n) for n in nodes]
                self.send_json(200, {"nodes": out, "sync": get_sync_status()})
            elif api_path == "/api/nodes/sync/status":
                if not self._require_admin(session):
                    return
                self.send_json(200, get_sync_status())
            elif api_path == "/api/sync/snapshot":
                if not self._require_admin(session):
                    return
                self.send_json(200, get_local_sync_snapshot())
            elif api_path.startswith("/api/nodes/") and api_path.endswith("/status"):
                if not self._require_admin(session):
                    return
                parts = api_path.split("/")
                nid = unquote(parts[3]) if len(parts) >= 5 else ""
                node = next((n for n in load_nodes() if n.get("id") == nid), None)
                if not node:
                    return self.send_json(404, {"error": "Node not found"})
                self.send_json(200, check_node_status(node))
            elif api_path == "/api/strikes":
                if not self._require_admin(session):
                    return
                scfg = get_strike_config()
                offenders = []
                for u in read_db():
                    un = u["username"]
                    st = get_user_strike_state(un, scfg["window_min"])
                    if st["strikes"] > 0 or st["strike_until"] > 0 or st["strike_banned"]:
                        offenders.append({"username": un, **st})
                self.send_json(200, {"config": scfg, "offenders": offenders, "events": read_strike_events(50)})
            elif api_path == "/api/protocols":
                if not self._require_admin(session):
                    return
                self.handle_get_protocols()
            elif api_path == "/api/settings":
                if not self._require_admin(session):
                    return
                self.handle_get_settings()
            elif api_path == "/api/resellers":
                if not self._require_admin(session):
                    return
                self.handle_get_resellers()
            else:
                self.send_json(404, {"error": "Not Found"})
        except Exception as e:
            print(f"Error handling GET {self.path}: {e}", file=sys.stderr)
            self.send_json(500, {"error": str(e) or type(e).__name__})

    def do_POST(self):
        try:
            self._handle_POST()
        except Exception as e:
            print(f"Error handling POST {self.path}: {e}", file=sys.stderr)
            self.send_json(500, {"error": str(e) or type(e).__name__})

    def _handle_POST(self):
        parsed_path = urlparse(self.path)
        path = self._normalize_api_path(parsed_path.path)
        
        # Handle logo upload BEFORE reading body as JSON (binary upload)
        if path == "/api/logo/upload":
            session = self._get_session()
            if not session:
                return
            if not self._require_admin(session):
                return
            raw_data = self._read_body_bytes(MAX_LOGO_BYTES)
            if raw_data is None:
                return
            self.handle_logo_upload(raw_data, session)
            return
        
        post_data = self._read_body_bytes(MAX_JSON_BYTES)
        if post_data is None:
            return
        try:
            body = json.loads(post_data.decode('utf-8')) if post_data else {}
        except json.JSONDecodeError:
            body = {}

        if path == "/api/login":
            self.handle_login(body)
            return

        session = self._get_session()
        if not session:
            return

        if path == "/api/logout":
            self.handle_logout(session)
        elif path == "/api/logo/delete":
            if not self._require_admin(session):
                return
            self.handle_logo_delete(session)
        elif path == "/api/users":
            self.handle_post_users(body, session)
        elif path == "/api/users/bulk":
            self.handle_post_users_bulk(body, session)
        elif path == "/api/users/trial":
            self.handle_post_trial_user(body, session)
        elif path == "/api/users/cleanup-expired":
            self.handle_cleanup_expired_users(session)
        elif path.startswith("/api/users/") and path.endswith("/lock"):
            parts = path.split("/")
            if len(parts) < 5 or not parts[3]:
                return self.send_json(400, {"error": "Invalid user path"})
            self.handle_user_action(unquote(parts[3]), "lock", session=session)
        elif path.startswith("/api/users/") and path.endswith("/unlock"):
            parts = path.split("/")
            if len(parts) < 5 or not parts[3]:
                return self.send_json(400, {"error": "Invalid user path"})
            self.handle_user_action(unquote(parts[3]), "unlock", session=session)
        elif path.startswith("/api/users/") and path.endswith("/renew"):
            parts = path.split("/")
            if len(parts) < 5 or not parts[3]:
                return self.send_json(400, {"error": "Invalid user path"})
            self.handle_user_action(unquote(parts[3]), "renew", body=body, session=session)
        elif path.startswith("/api/users/") and path.endswith("/reset-bandwidth"):
            parts = path.split("/")
            if len(parts) < 5 or not parts[3]:
                return self.send_json(400, {"error": "Invalid user path"})
            self.handle_user_action(unquote(parts[3]), "reset-bandwidth", session=session)
        elif path.startswith("/api/users/") and path.endswith("/kick"):
            parts = path.split("/")
            if len(parts) < 5 or not parts[3]:
                return self.send_json(400, {"error": "Invalid user path"})
            self.handle_user_action(unquote(parts[3]), "kick", body=body, session=session)
        elif path.startswith("/api/users/") and path.endswith("/reset-strikes"):
            parts = path.split("/")
            if len(parts) < 5 or not parts[3]:
                return self.send_json(400, {"error": "Invalid user path"})
            self.handle_user_action(unquote(parts[3]), "reset-strikes", session=session)
        elif path == "/api/nodes":
            if not self._require_admin(session):
                return
            self.handle_post_node(body, session)
        elif path == "/api/nodes/sync":
            if not self._require_admin(session):
                return
            res = sync_all_nodes(force=True)
            log_audit(session.get("username", ""), "nodes_sync", detail=res.get("summary", ""), ip=self._client_ip())
            self.send_json(200, res)
        elif path == "/api/sync/apply":
            if not self._require_admin(session):
                return
            res = apply_sync_operations(
                upserts=body.get("upserts"),
                deletes=body.get("deletes"),
                tombstones=body.get("tombstones"),
            )
            self.send_json(200, res)
        elif path.startswith("/api/nodes/") and path.endswith("/action"):
            if not self._require_admin(session):
                return
            parts = path.split("/")
            if len(parts) < 5 or not parts[3]:
                return self.send_json(400, {"error": "Invalid node path"})
            self.handle_node_action(unquote(parts[3]), body, session)
        elif path == "/api/settings/api-key":
            if not self._require_admin(session):
                return
            new_key = rotate_panel_api_key()
            log_audit(session.get("username", ""), "api_key_rotate", ip=self._client_ip())
            self.send_json(200, {"success": True, "api_key": new_key})
        elif path.startswith("/api/protocols/") and path.endswith("/restart"):
            if not self._require_admin(session):
                return
            parts = path.split("/")
            if len(parts) < 5 or not parts[3]:
                return self.send_json(400, {"error": "Invalid service path"})
            self.handle_protocol_restart(unquote(parts[3]), session)
        elif path == "/api/resellers":
            if not self._require_admin(session):
                return
            self.handle_post_reseller(body)
        elif path == "/api/system/reboot":
            if not self._require_admin(session):
                return
            self.handle_system_reboot(session)
        elif path.startswith("/api/resellers/") and path.endswith("/toggle"):
            if not self._require_admin(session):
                return
            parts = path.split("/")
            if len(parts) < 5 or not parts[3]:
                return self.send_json(400, {"error": "Invalid reseller path"})
            self.handle_toggle_reseller(unquote(parts[3]))
        elif path.startswith("/api/resellers/") and path.endswith("/add-credits"):
            if not self._require_admin(session):
                return
            parts = path.split("/")
            if len(parts) < 5 or not parts[3]:
                return self.send_json(400, {"error": "Invalid reseller path"})
            self.handle_add_credits(unquote(parts[3]), body)
        else:
            self.send_json(404, {"error": "Not Found"})

    def do_PUT(self):
        try:
            self._handle_PUT()
        except Exception as e:
            print(f"Error handling PUT {self.path}: {e}", file=sys.stderr)
            self.send_json(500, {"error": str(e) or type(e).__name__})

    def _handle_PUT(self):
        parsed_path = urlparse(self.path)
        path = self._normalize_api_path(parsed_path.path)
        
        session = self._get_session()
        if not session:
            return

        post_data = self._read_body_bytes(MAX_JSON_BYTES)
        if post_data is None:
            return
        try:
            body = json.loads(post_data.decode('utf-8')) if post_data else {}
        except json.JSONDecodeError:
            body = {}

        if path.startswith("/api/users/"):
            parts = path.split("/")
            if len(parts) < 4 or not parts[3]:
                return self.send_json(400, {"error": "Invalid user path"})
            self.handle_put_user(unquote(parts[3]), body, session)
        elif path == "/api/settings":
            if not self._require_admin(session):
                return
            self.handle_put_settings(body, session)
        elif path == "/api/strikes/config":
            if not self._require_admin(session):
                return
            try:
                enabled = bool(body.get("enabled", True))
                win = max(5, min(1440, int(body.get("window_min", 60))))
                tlock = max(1, min(1440, int(body.get("temp_lock_min", 15))))
                thresh = max(2, min(20, int(body.get("ban_threshold", 3))))
                save_strike_config(enabled, win, tlock, thresh)
                log_audit(session.get("username", ""), "strikes_config_update", detail=f"en={enabled},win={win},lock={tlock},ban={thresh}", ip=self._client_ip())
                self.send_json(200, {"success": True, "config": get_strike_config()})
            except Exception as e:
                self.send_json(400, {"error": str(e)})
        elif path == "/api/nodes/sync/config":
            if not self._require_admin(session):
                return
            try:
                st = update_sync_config(
                    sync_enabled=body["sync_enabled"] if "sync_enabled" in body else None,
                    sync_interval_sec=body["sync_interval_sec"] if "sync_interval_sec" in body else None,
                )
                log_audit(session.get("username", ""), "nodes_sync_config", detail=f"en={st['sync_enabled']},sec={st['sync_interval_sec']}", ip=self._client_ip())
                self.send_json(200, {"success": True, "sync": st})
            except Exception as e:
                self.send_json(400, {"error": str(e)})
        elif path.startswith("/api/resellers/"):
            if not self._require_admin(session):
                return
            parts = path.split("/")
            if len(parts) < 4 or not parts[3]:
                return self.send_json(400, {"error": "Invalid reseller path"})
            self.handle_put_reseller(unquote(parts[3]), body)
        else:
            self.send_json(404, {"error": "Not Found"})

    def do_DELETE(self):
        try:
            self._handle_DELETE()
        except Exception as e:
            print(f"Error handling DELETE {self.path}: {e}", file=sys.stderr)
            self.send_json(500, {"error": str(e) or type(e).__name__})

    def _handle_DELETE(self):
        parsed_path = urlparse(self.path)
        path = self._normalize_api_path(parsed_path.path)
        
        session = self._get_session()
        if not session:
            return

        if path.startswith("/api/resellers/"):
            if not self._require_admin(session):
                return
            parts = path.split("/")
            if len(parts) < 4 or not parts[3]:
                return self.send_json(400, {"error": "Invalid reseller path"})
            qs = parse_qs(urlparse(self.path).query)
            delete_users = qs.get("delete_users", ["0"])[0] == "1"
            self.handle_delete_reseller(unquote(parts[3]), delete_users)
        elif path.startswith("/api/nodes/"):
            if not self._require_admin(session):
                return
            parts = path.split("/")
            if len(parts) < 4 or not parts[3]:
                return self.send_json(400, {"error": "Invalid node path"})
            nid = unquote(parts[3])
            nodes = load_nodes()
            new_nodes = [n for n in nodes if n.get("id") != nid]
            if len(new_nodes) == len(nodes):
                return self.send_json(404, {"error": "Node not found"})
            save_nodes(new_nodes)
            log_audit(session.get("username", ""), "node_delete", target=nid, ip=self._client_ip())
            self.send_json(200, {"success": True})
        elif path.startswith("/api/users/"):
            parts = path.split("/")
            if len(parts) < 4 or not parts[3]:
                return self.send_json(400, {"error": "Invalid user path"})
            self.handle_delete_user(unquote(parts[3]), session)
        else:
            self.send_json(404, {"error": "Not Found"})

    # --- OWNERSHIP CHECK ---
    def _check_user_ownership(self, username, session):
        """Check if the session owner can manage this user. Returns True if allowed."""
        if session.get("role") == "admin":
            return True
        # Reseller can only manage their own users
        users = read_db()
        user = next((u for u in users if u["username"] == username), None)
        if not user:
            return False
        return user.get("owner", "admin") == session.get("username")

    # --- HANDLERS ---
    def handle_login(self, body):
        client_ip = self._client_ip()
        allowed, retry_after = check_rate_limit(client_ip)
        if not allowed:
            log_audit("anonymous", "login_rate_limited", ip=client_ip, detail=f"retry_after={retry_after}s")
            return self.send_json(429, {"error": f"Too many login attempts. Retry in {retry_after}s."}, {"Retry-After": str(retry_after)})

        user = str(body.get("username", ""))
        pwd = str(body.get("password", ""))
        
        # Check admin credentials first
        creds = get_panel_creds()
        stored_hash = creds.get("PANEL_PASS_HASH", "")
        if user == creds.get("PANEL_USER") and verify_password(pwd, stored_hash):
            clear_login_failures(client_ip)
            # Transparently upgrade legacy SHA-256 hash to salted scrypt
            if stored_hash and not stored_hash.startswith("scrypt$"):
                write_panel_creds(user, pwd)
            token = secrets.token_hex(32)
            with sessions_lock:
                sessions[token] = {"username": user, "role": "admin", "created_at": time.time()}
                save_sessions()
            log_audit(user, "login_success", detail="role=admin", ip=client_ip)
            cookie_str = self._session_cookie(token, 86400)
            self.send_json(200, {"success": True, "role": "admin"}, {"Set-Cookie": cookie_str})
            return

        # Check reseller credentials
        resellers = read_resellers()
        today = datetime.now().date()
        for r in resellers:
            if hmac.compare_digest(r["username"], user) and hmac.compare_digest(r["password"], pwd):
                if not r["enabled"]:
                    log_audit(user, "login_denied", detail="disabled", ip=client_ip)
                    return self.send_json(401, {"error": "Account is disabled"})
                try:
                    if r["expire_date"] != "Never" and r["expire_date"]:
                        exp = datetime.strptime(r["expire_date"], "%Y-%m-%d").date()
                        if exp < today:
                            log_audit(user, "login_denied", detail="expired", ip=client_ip)
                            return self.send_json(401, {"error": "Account has expired"})
                except ValueError:
                    pass
                clear_login_failures(client_ip)
                token = secrets.token_hex(32)
                with sessions_lock:
                    sessions[token] = {"username": user, "role": "reseller", "created_at": time.time()}
                    save_sessions()
                log_audit(user, "login_success", detail="role=reseller", ip=client_ip)
                cookie_str = self._session_cookie(token, 86400)
                self.send_json(200, {"success": True, "role": "reseller"}, {"Set-Cookie": cookie_str})
                return

        record_login_failure(client_ip)
        log_audit(user or "unknown", "login_failed", ip=client_ip)
        self.send_json(401, {"error": "Invalid credentials"})

    def handle_logout(self, session=None):
        if "Cookie" in self.headers:
            try:
                C = cookies.SimpleCookie(self.headers["Cookie"])
                if "session" in C:
                    token = C["session"].value
                    with sessions_lock:
                        if token in sessions:
                            del sessions[token]
                            save_sessions()
            except Exception:
                pass
        if session:
            log_audit(session.get("username", ""), "logout", ip=self._client_ip())
        cookie_str = self._session_cookie("", 0)
        self.send_json(200, {"success": True}, {"Set-Cookie": cookie_str})

    def handle_get_me(self, session):
        creds = get_panel_creds()
        data = {
            "role": session.get("role", "admin"),
            "username": session.get("username", ""),
            "panel_name": creds.get("PANEL_NAME", "Kabuti Autoscript"),
            "panel_logo": creds.get("PANEL_LOGO", "🛡️"),
            "has_custom_logo": os.path.exists("/etc/kabuti-autoscript/panel/logo.png") and creds.get("PANEL_LOGO") == "custom"
        }
        if session.get("role") == "reseller":
            resellers = read_resellers()
            r = next((x for x in resellers if x["username"] == session["username"]), None)
            if r:
                data["expire_date"] = r["expire_date"]
                data["max_users"] = r["max_users"]
                data["reseller_type"] = r.get("type", "quota")
                data["credits"] = r.get("credits", 0)
                users = read_db()
                owned = [u for u in users if u.get("owner") == session["username"]]
                data["created_users"] = len(owned)
        self.send_json(200, data)

    def handle_get_dashboard(self, session):
        users = read_db()

        if session.get("role") == "reseller":
            # Reseller sees only their stats
            owned_users = [u for u in users if u.get("owner") == session["username"]]
            owned_usernames = set(u["username"] for u in owned_users)
            online_pids = get_online_sessions_for_users(owned_usernames)
            online_total = sum(len(pids) for pids in online_pids.values())
            
            resellers = read_resellers()
            r = next((x for x in resellers if x["username"] == session["username"]), None)
            max_users = r["max_users"] if r else 0
            expire_date = r["expire_date"] if r else "N/A"

            self.send_json(200, {
                "user_count": len(owned_users),
                "online_sessions": online_total,
                "protocols": [],
                "reseller_info": {
                    "max_users": max_users,
                    "created_users": len(owned_users),
                    "expire_date": expire_date,
                    "type": r.get("type", "quota") if r else "quota",
                    "credits": r.get("credits", 0) if r else 0
                }
            })
            return

        # --- ADMIN BRANCH ---
        now_ip = time.time()
        if _ip_cache["ip"] and (now_ip - _ip_cache["ts"] < 600):
            ip = _ip_cache["ip"]
        else:
            _, ip, _ = run_cmd("curl -s -4 --max-time 3 icanhazip.com", ignore_errors=True)
            if ip:
                _ip_cache["ip"] = ip
                _ip_cache["ts"] = now_ip
            else:
                ip = _ip_cache["ip"] or "-"
        
        os_name = "Unknown OS"
        try:
            with open("/etc/os-release") as f:
                for line in f:
                    if line.startswith("PRETTY_NAME="):
                        os_name = line.split("=")[1].strip().strip('"')
                        break
        except Exception:
            pass

        _, uptime_str, _ = run_cmd("uptime -p")
        if uptime_str.startswith("up "):
            uptime_str = uptime_str[3:]

        ram_total = 0
        ram_available = 0
        try:
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        ram_total = int(line.split()[1]) // 1024
                    elif line.startswith("MemAvailable:"):
                        ram_available = int(line.split()[1]) // 1024
        except Exception:
            pass
        ram_used = ram_total - ram_available if ram_total > 0 else 0
        ram_percent = round((ram_used / ram_total) * 100, 1) if ram_total > 0 else 0.0

        cpu_load = 0.0
        try:
            with open("/proc/loadavg") as f:
                cpu_load = float(f.read().split()[0])
        except Exception:
            pass

        disk_total_gb = 0.0
        disk_used_gb = 0.0
        disk_percent = 0.0
        try:
            du = shutil.disk_usage("/")
            disk_total_gb = round(du.total / (1024 ** 3), 1)
            disk_used_gb = round(du.used / (1024 ** 3), 1)
            disk_percent = round((du.used / du.total) * 100, 1) if du.total else 0.0
        except Exception:
            pass

        today = datetime.now().date()
        expired_count = 0
        expiring_soon_count = 0
        locked_count = 0
        sys_states = _get_system_account_states([u["username"] for u in users])
        for u in users:
            un = u["username"]
            is_exp = _is_user_expired(u.get("expire_date"), today)
            if is_exp:
                expired_count += 1
            else:
                try:
                    if u["expire_date"] != "Never" and u["expire_date"]:
                        exp_date = datetime.strptime(u["expire_date"], "%Y-%m-%d").date()
                        if (exp_date - today).days <= 3:
                            expiring_soon_count += 1
                except ValueError:
                    pass
                os_locked = sys_states.get(un, {}).get("os_locked", False)
                if (
                    os_locked
                    or _is_admin_locked(un)
                    or _is_reseller_locked(un)
                    or _is_bw_locked(un)
                    or _is_strike_locked(un)
                ):
                    locked_count += 1

        # Admin sees everything
        proxy_info = get_proxy_health()
        domain = ""
        for cfg_path, key_name in (("/etc/kabuti-autoscript/edge_cert.conf", "EDGE_DOMAIN="), ("/etc/kabuti-autoscript/dns_info.conf", "FULL_DOMAIN=")):
            if os.path.exists(cfg_path):
                try:
                    with open(cfg_path, "r") as f:
                        for line in f:
                            if line.strip().startswith(key_name):
                                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                                if val and not domain:
                                    domain = val
                except Exception:
                    pass
        online_sessions = get_online_sessions()
        procs = self.get_protocols_status()
        self.send_json(200, {
            "version": APP_VERSION,
            "server_ip": ip,
            "domain": domain,
            "proxy_ports": proxy_info.get("ports", []),
            "os_name": os_name,
            "uptime": uptime_str,
            "ram_percent": ram_percent,
            "ram_used_mb": ram_used,
            "ram_total_mb": ram_total,
            "disk_percent": disk_percent,
            "disk_used_gb": disk_used_gb,
            "disk_total_gb": disk_total_gb,
            "cpu_load_1m": cpu_load,
            "user_count": len(users),
            "expired_count": expired_count,
            "expiring_soon_count": expiring_soon_count,
            "locked_count": locked_count,
            "online_sessions": online_sessions,
            "protocols": procs
        })

    def get_protocols_status(self):
        procs = []
        for p in PROTOCOLS:
            installed = False
            if p["check_file"] is None:
                installed = True
            else:
                installed = os.path.exists(p["check_file"])
                
            running = False
            if installed:
                code, _, _ = run_cmd(["systemctl", "is-active", p["service"]])
                if code == 0:
                    running = True
                elif "service_alt" in p:
                    code2, _, _ = run_cmd(["systemctl", "is-active", p["service_alt"]])
                    if code2 == 0:
                        running = True
                        
            port_disp = p["port"]
            if p["service"] == "dropbear" and os.path.exists(DROPBEAR_CONF):
                try:
                    with open(DROPBEAR_CONF, "r", encoding="utf-8") as dbf:
                        for dbl in dbf:
                            if dbl.strip().startswith("DROPBEAR_PORTS="):
                                v = dbl.split("=", 1)[1].strip().strip('"').strip("'")
                                if v:
                                    port_disp = v
                except Exception:
                    pass
            procs.append({
                "name": p["name"],
                "service": p["service"],
                "installed": installed,
                "running": running,
                "port": port_disp
            })
        return procs

    def handle_get_users(self, session):
        users = read_db()
        
        # Scope by role
        if session.get("role") == "reseller":
            users = [u for u in users if u.get("owner") == session["username"]]

        # Efficient batch online session & system account state lookup (zero 2*N subprocess storm)
        all_usernames = set(u["username"] for u in users)
        online_pids = get_online_sessions_for_users(all_usernames)
        sys_states = _get_system_account_states(all_usernames)

        result = []
        today = datetime.now().date()
        strike_win_min = get_strike_config()["window_min"]
        for u in users:
            un = u["username"]
            total_bw = read_file_int(f"{BW_DIR}/{un}.usage")
            daily_bw = read_file_int(f"{BW_DIR}/{un}.daily_usage")

            sys_st = sys_states.get(un, {"exists": False, "os_locked": False})
            os_locked = bool(sys_st["os_locked"])
            exists_on_system = bool(sys_st["exists"])
            is_expired = _is_user_expired(u.get("expire_date"), today)

            online_count = len(online_pids.get(un, set()))
            st_info = get_user_strike_state(un, strike_win_min)

            admin_locked = _is_admin_locked(un)
            reseller_locked = _is_reseller_locked(un)
            bw_locked = os.path.exists(os.path.join(BW_DIR, f"{un}.bw_locked"))
            daily_locked = os.path.exists(os.path.join(BW_DIR, f"{un}.daily_locked"))
            conn_locked = os.path.exists(os.path.join(BW_DIR, f"{un}.conn_locked"))
            strike_banned = bool(st_info["strike_banned"])
            strike_until = int(st_info["strike_until"])

            is_locked = bool(
                os_locked
                or admin_locked
                or reseller_locked
                or bw_locked
                or daily_locked
                or conn_locked
                or strike_banned
                or (strike_until > 0)
            )

            bw_gb = float(u.get("bandwidth_gb", 0) or 0)
            dbw_gb = float(u.get("daily_bandwidth_gb", 0) or 0)
            if is_expired:
                lock_reason = "expired"
            elif admin_locked:
                lock_reason = "admin"
            elif reseller_locked:
                lock_reason = "reseller"
            elif strike_banned:
                lock_reason = "strike_ban"
            elif strike_until > 0:
                lock_reason = "strike_temp"
            elif bw_locked:
                lock_reason = "bw"
            elif daily_locked:
                lock_reason = "daily_bw"
            elif conn_locked:
                lock_reason = "conn"
            elif os_locked:
                if bw_gb > 0 and total_bw >= int(bw_gb * 1073741824):
                    lock_reason = "bw"
                elif dbw_gb > 0 and daily_bw >= int(dbw_gb * 1073741824):
                    lock_reason = "daily_bw"
                else:
                    lock_reason = "system"
            else:
                lock_reason = ""

            u_ext = dict(u)
            u_ext["total_used_bytes"] = total_bw
            u_ext["daily_used_bytes"] = daily_bw
            u_ext["is_locked"] = is_locked
            u_ext["lock_reason"] = lock_reason
            u_ext["admin_locked"] = admin_locked
            u_ext["reseller_locked"] = reseller_locked
            u_ext["bw_locked"] = bw_locked
            u_ext["daily_locked"] = daily_locked
            u_ext["is_expired"] = is_expired
            u_ext["is_online"] = online_count > 0
            u_ext["online_sessions"] = online_count
            u_ext["exists_on_system"] = exists_on_system
            u_ext["strikes"] = st_info["strikes"]
            u_ext["strike_until"] = strike_until
            u_ext["strike_banned"] = strike_banned

            result.append(u_ext)

        self.send_json(200, {"users": result})

    def _create_user(self, un, pwd, days, conn, bw, dbw, acct_type="web", owner="admin"):
        if not re.match(r'^[a-zA-Z0-9_]{3,32}$', un) or un in PROTECTED_SYSTEM_USERS:
            raise ValueError("Invalid or reserved username (3-32 chars: letters, numbers, underscore)")
        pwd = _validate_password(pwd)
        days, conn, bw, dbw, _ = _validate_limits(days=days, conn=conn, bw=bw, dbw=dbw)
            
        if any(u["username"] == un for u in read_db()):
            raise ValueError("User already exists in DB")
            
        code, _, _ = run_cmd(["id", un])
        if code == 0:
            raise ValueError("User already exists on system")

        run_cmd(["useradd", "-m", "-s", "/usr/sbin/nologin", un])
        run_cmd(["usermod", "-aG", FF_USERS_GROUP, un], ignore_errors=True)
        run_cmd(["chpasswd"], input_data=f"{un}:{pwd}\n")
        
        exp_date_str = calculate_expire_date(days)
        run_cmd(["chage", "-E", exp_date_str, un])
        
        new_u = {
            "username": un,
            "password": pwd,
            "expire_date": exp_date_str,
            "conn_limit": conn,
            "bandwidth_gb": bw,
            "daily_bandwidth_gb": dbw,
            "account_type": acct_type,
            "owner": owner
        }
        
        with db_lock:
            os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
            with open(DB_FILE, "a") as f:
                f.write(format_db_line(new_u))
        
        # Initialize bandwidth usage files to prevent immediate locking
        os.makedirs(BW_DIR, exist_ok=True)
        with open(f"{BW_DIR}/{un}.usage", "w") as f:
            f.write("0")
        with open(f"{BW_DIR}/{un}.daily_usage", "w") as f:
            f.write("0")
                
        refresh_ssh_banner_config()
        return new_u

    def handle_post_users(self, body, session):
        try:
            owner = session.get("username", "admin") if session.get("role") == "reseller" else "admin"
            un = str(body.get("username", "")).strip()
            pwd = _validate_password(body.get("password", "") or generate_password())
            days, conn, bw, dbw, _ = _validate_limits(
                days=body.get("days", 30),
                conn=body.get("conn_limit", 1),
                bw=body.get("bandwidth_gb", 0),
                dbw=body.get("daily_bandwidth_gb", 0),
            )

            # Reseller quota check
            if session.get("role") == "reseller":
                resellers = read_resellers()
                r = next((x for x in resellers if x["username"] == session["username"]), None)
                if not r:
                    return self.send_json(403, {"error": "Reseller account not found"})
                
                if r.get("type") == "credits":
                    cost = calculate_credit_cost(days)
                    if r.get("credits", 0) < cost:
                        return self.send_json(403, {"error": f"Not enough credits. Need {cost}, have {r.get('credits', 0)}"})
                else:
                    users = read_db()
                    owned = [u for u in users if u.get("owner") == session["username"]]
                    if len(owned) >= r["max_users"]:
                        return self.send_json(403, {"error": f"User limit reached ({r['max_users']})"})
            
            new_u = self._create_user(un, pwd, days, conn, bw, dbw, owner=owner)
            
            # Deduct credits if credit-based reseller
            if session.get("role") == "reseller":
                resellers = read_resellers()
                r = next((x for x in resellers if x["username"] == session["username"]), None)
                if r and r.get("type") == "credits":
                    cost = calculate_credit_cost(days)
                    r["credits"] = max(0, r.get("credits", 0) - cost)
                    write_resellers(resellers)
            
            log_audit(session.get("username", ""), "user_create", target=un, detail=f"days={days},conn={conn},bw={bw}", ip=self._client_ip())
            record_user_sync_upsert(un)
            self.send_json(200, new_u)
        except Exception as e:
            self.send_json(400, {"error": str(e)})

    def handle_post_users_bulk(self, body, session):
        try:
            owner = session.get("username", "admin") if session.get("role") == "reseller" else "admin"
            prefix = str(body.get("prefix", "user")).strip()
            if not re.match(r"^[a-zA-Z0-9_]{1,24}$", prefix):
                return self.send_json(400, {"error": "Invalid prefix (1-24 chars: letters, numbers, underscore)"})
            requested_count = int(body.get("count", 1))
            if requested_count < 1 or requested_count > 100:
                return self.send_json(400, {"error": "Count must be between 1 and 100"})
            days, conn, bw, dbw, _ = _validate_limits(
                days=body.get("days", 30),
                conn=body.get("conn_limit", 1),
                bw=body.get("bandwidth_gb", 0),
                dbw=body.get("daily_bandwidth_gb", 0),
            )

            # Reseller quota check
            remaining_quota = 100
            if session.get("role") == "reseller":
                resellers = read_resellers()
                r = next((x for x in resellers if x["username"] == session["username"]), None)
                if not r:
                    return self.send_json(403, {"error": "Reseller account not found"})
                
                if r.get("type") == "credits":
                    cost_per = calculate_credit_cost(days)
                    max_affordable = r.get("credits", 0) // cost_per if cost_per > 0 else 0
                    remaining_quota = max_affordable
                    if remaining_quota <= 0:
                        return self.send_json(403, {"error": f"Not enough credits. Need {cost_per} per user, have {r.get('credits', 0)}"})
                else:
                    users = read_db()
                    owned = [u for u in users if u.get("owner") == session["username"]]
                    remaining_quota = r["max_users"] - len(owned)
                    if remaining_quota <= 0:
                        return self.send_json(403, {"error": f"User limit reached ({r['max_users']})"})

            count = min(requested_count, int(remaining_quota))
            created = []
            existing_users = set(u["username"] for u in read_db())
            
            idx = 1
            last_err = None
            for _ in range(count):
                while f"{prefix}{idx}" in existing_users or len(f"{prefix}{idx}") < 3:
                    idx += 1
                un = f"{prefix}{idx}"
                pwd = generate_password()
                
                try:
                    u = self._create_user(un, pwd, days, conn, bw, dbw, "bulk", owner=owner)
                    created.append(u)
                    existing_users.add(un)
                except Exception as create_err:
                    last_err = create_err
                idx += 1

            if not created and last_err is not None:
                return self.send_json(400, {"error": str(last_err)})
                
            # Deduct credits if credit-based reseller
            if session.get("role") == "reseller" and len(created) > 0:
                resellers = read_resellers()
                r = next((x for x in resellers if x["username"] == session["username"]), None)
                if r and r.get("type") == "credits":
                    total_cost = len(created) * calculate_credit_cost(days)
                    r["credits"] = max(0, r.get("credits", 0) - total_cost)
                    write_resellers(resellers)
            
            log_audit(session.get("username", ""), "user_bulk_create", detail=f"prefix={prefix},count={len(created)}", ip=self._client_ip())
            if created:
                record_user_sync_upsert([u["username"] for u in created])
            self.send_json(200, {"users": created})
        except Exception as e:
            self.send_json(400, {"error": str(e)})

    def handle_post_trial_user(self, body, session):
        try:
            owner = session.get("username", "admin") if session.get("role") == "reseller" else "admin"
            un = str(body.get("username", "")).strip()
            if not un:
                un = "trial_" + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(5))
            pwd = _validate_password(body.get("password", "") or generate_password())
            _, conn, bw, _, hours = _validate_limits(
                conn=body.get("conn_limit", 1),
                bw=body.get("bandwidth_gb", 0),
                hours=body.get("hours", 1),
            )
            days = hours // 24 if hours >= 24 else 1

            # Reseller quota / credits check
            if session.get("role") == "reseller":
                resellers = read_resellers()
                r = next((x for x in resellers if x["username"] == session["username"]), None)
                if not r:
                    return self.send_json(403, {"error": "Reseller account not found"})
                if r.get("type") == "credits":
                    cost = calculate_credit_cost(days)
                    if r.get("credits", 0) < cost:
                        return self.send_json(403, {"error": f"Not enough credits. Need {cost}, have {r.get('credits', 0)}"})
                else:
                    users = read_db()
                    owned = [u for u in users if u.get("owner") == session["username"]]
                    if len(owned) >= r["max_users"]:
                        return self.send_json(403, {"error": f"User limit reached ({r['max_users']})"})
            
            new_u = self._create_user(un, pwd, days, conn, bw, 0, acct_type="trial", owner=owner)
            
            # Schedule auto-cleanup via 'at' daemon
            cleanup_script = "/usr/local/bin/kabuti-autoscript-trial-cleanup.sh"
            if os.path.exists(cleanup_script):
                run_cmd(["at", "now", "+", str(int(hours)), "hours"], input_data=f"{cleanup_script} {un}\n", ignore_errors=True)
            
            expiry_time = (datetime.now() + timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
            new_u["expiry_time"] = expiry_time
            new_u["hours"] = hours
            
            # Deduct credits if credit-based reseller
            if session.get("role") == "reseller":
                resellers = read_resellers()
                r = next((x for x in resellers if x["username"] == session["username"]), None)
                if r and r.get("type") == "credits":
                    cost = calculate_credit_cost(days)
                    r["credits"] = max(0, r.get("credits", 0) - cost)
                    write_resellers(resellers)
            
            log_audit(session.get("username", ""), "user_trial_create", target=un, detail=f"hours={hours}", ip=self._client_ip())
            record_user_sync_upsert(un)
            self.send_json(200, new_u)
        except Exception as e:
            self.send_json(400, {"error": str(e)})

    def handle_put_user(self, username, body, session):
        if username in PROTECTED_SYSTEM_USERS:
            return self.send_json(400, {"error": "Protected system user"})
        if not self._check_user_ownership(username, session):
            return self.send_json(403, {"error": "Access denied"})

        try:
            new_pwd = _validate_password(body["password"]) if "password" in body and body["password"] is not None else None
            new_days, new_conn, new_bw, new_dbw, _ = _validate_limits(
                days=body["days"] if "days" in body and body["days"] is not None else None,
                conn=body["conn_limit"] if "conn_limit" in body and body["conn_limit"] is not None else None,
                bw=body["bandwidth_gb"] if "bandwidth_gb" in body and body["bandwidth_gb"] is not None else None,
                dbw=body["daily_bandwidth_gb"] if "daily_bandwidth_gb" in body and body["daily_bandwidth_gb"] is not None else None,
            )
        except Exception as e:
            return self.send_json(400, {"error": str(e)})

        if new_days is not None and session.get("role") == "reseller":
            resellers = read_resellers()
            r = next((x for x in resellers if x["username"] == session["username"]), None)
            if not r:
                return self.send_json(403, {"error": "Reseller account not found"})
            if r.get("type") == "credits":
                cost = calculate_credit_cost(new_days)
                if r.get("credits", 0) < cost:
                    return self.send_json(403, {"error": f"Not enough credits. Need {cost}, have {r.get('credits', 0)}"})

        with db_lock:
            users = read_db()
            idx = next((i for i, u in enumerate(users) if u["username"] == username), -1)
            if idx == -1:
                return self.send_json(404, {"error": "User not found"})
                
            u = users[idx]
            prev_conn = int(u.get("conn_limit", 1) or 1)
            
            if new_pwd is not None:
                u["password"] = new_pwd
                run_cmd(["chpasswd"], input_data=f"{username}:{u['password']}\n")
                
            if new_days is not None:
                u["expire_date"] = calculate_expire_date(new_days)
                run_cmd(["chage", "-E", u["expire_date"], username])
                
            conn_increased = False
            if new_conn is not None:
                if new_conn > prev_conn:
                    conn_increased = True
                    for ext in ("conn_locked", "strikes", "strike_until", "strike_banned"):
                        _safe_remove(os.path.join(BW_DIR, f"{username}.{ext}"))
                u["conn_limit"] = new_conn
                
            if new_bw is not None:
                u["bandwidth_gb"] = new_bw
                used_b = read_file_int(os.path.join(BW_DIR, f"{username}.usage"), 0)
                if new_bw == 0 or used_b < int(new_bw * 1073741824):
                    _safe_remove(os.path.join(BW_DIR, f"{username}.bw_locked"))
                
            if new_dbw is not None:
                u["daily_bandwidth_gb"] = new_dbw
                d_used_b = read_file_int(os.path.join(BW_DIR, f"{username}.daily_usage"), 0)
                if new_dbw == 0 or d_used_b < int(new_dbw * 1073741824):
                    _safe_remove(os.path.join(BW_DIR, f"{username}.daily_locked"))

            if (
                (new_bw is not None or new_dbw is not None or new_days is not None or conn_increased)
                and not _is_user_expired(u.get("expire_date"))
                and not _is_admin_locked(username)
                and not _is_reseller_locked(username)
                and not _is_bw_locked(username)
                and not _is_strike_locked(username)
            ):
                _ensure_system_user_unlocked(username, u)

            lines = []
            if os.path.exists(DB_FILE):
                with open(DB_FILE, "r", encoding="utf-8") as f:
                    lines = f.readlines()
            out_lines = [format_db_line(u) if line.startswith(f"{username}:") else line for line in lines]
            _write_db_lines_atomic(out_lines)

        if new_days is not None and session.get("role") == "reseller":
            resellers = read_resellers()
            r = next((x for x in resellers if x["username"] == session["username"]), None)
            if r and r.get("type") == "credits":
                cost = calculate_credit_cost(new_days)
                r["credits"] = max(0, r.get("credits", 0) - cost)
                write_resellers(resellers)

        log_audit(session.get("username", ""), "user_edit", target=username, detail=",".join(sorted(body.keys())), ip=self._client_ip())
        record_user_sync_upsert(username)
        self.send_json(200, u)

    def handle_delete_user(self, username, session):
        if username in PROTECTED_SYSTEM_USERS:
            return self.send_json(400, {"error": "Protected system user"})
        if not self._check_user_ownership(username, session):
            return self.send_json(403, {"error": "Access denied"})
        if not any(u["username"] == username for u in read_db()):
            return self.send_json(404, {"error": "User not found"})

        force_delete_system_user(username)
        
        with db_lock:
            if os.path.exists(DB_FILE):
                with open(DB_FILE, "r", encoding="utf-8") as f:
                    lines = f.readlines()
                _write_db_lines_atomic([line for line in lines if not line.startswith(f"{username}:")])
                            
        remove_user_artifacts(username)
        log_audit(session.get("username", ""), "user_delete", target=username, ip=self._client_ip())
        record_user_sync_delete(username)
        refresh_ssh_banner_config()
        
        self.send_json(200, {"success": True})

    def handle_cleanup_expired_users(self, session):
        today = datetime.now().date()
        is_admin = session.get("role") == "admin"
        owner_name = session.get("username", "")
        users = read_db()
        expired_names = [
            u["username"]
            for u in users
            if u["username"] not in PROTECTED_SYSTEM_USERS
            and (is_admin or u.get("owner") == owner_name)
            and _is_user_expired(u.get("expire_date"), today)
        ]
        if not expired_names:
            return self.send_json(200, {"success": True, "deleted": [], "count": 0})

        for un in expired_names:
            force_delete_system_user(un)
            remove_user_artifacts(un)

        expired_set = set(expired_names)
        with db_lock:
            if os.path.exists(DB_FILE):
                with open(DB_FILE, "r", encoding="utf-8") as f:
                    lines = f.readlines()
                _write_db_lines_atomic([
                    line for line in lines
                    if not (line.strip() and not line.strip().startswith("#") and line.strip().split(":", 1)[0] in expired_set)
                ])

        log_audit(owner_name, "users_cleanup_expired", detail=f"count={len(expired_names)}", ip=self._client_ip())
        record_user_sync_delete(expired_names)
        refresh_ssh_banner_config()
        self.send_json(200, {"success": True, "deleted": expired_names, "count": len(expired_names)})

    def handle_user_action(self, username, action, body=None, session=None):
        if username in PROTECTED_SYSTEM_USERS:
            return self.send_json(400, {"error": "Protected system user"})
        if not self._check_user_ownership(username, session):
            return self.send_json(403, {"error": "Access denied"})

        users_snapshot = read_db()
        target_u = next((x for x in users_snapshot if x["username"] == username), None)
        if not target_u:
            return self.send_json(404, {"error": "User not found"})

        if action == "lock":
            os.makedirs(BW_DIR, exist_ok=True)
            with open(os.path.join(BW_DIR, f"{username}.admin_locked"), "w", encoding="utf-8") as f:
                f.write("1\n")
            run_cmd(["usermod", "-L", username])
            kill_dropbear_sessions_for_user(username)
            run_cmd(["killall", "-u", username, "-9"], ignore_errors=True)
            log_audit(session.get("username", ""), "user_lock", target=username, ip=self._client_ip())
            record_user_sync_upsert(username)
            self.send_json(200, {"success": True})
            
        elif action == "unlock":
            if _is_user_expired(target_u.get("expire_date")):
                return self.send_json(400, {
                    "error": f"Account '{username}' expired on {target_u['expire_date']}. Renew the account to unlock it.",
                    "expired": True,
                    "expire_date": target_u["expire_date"],
                })
            os.makedirs(BW_DIR, exist_ok=True)
            had_bw_lock = os.path.exists(os.path.join(BW_DIR, f"{username}.bw_locked"))
            had_daily_lock = os.path.exists(os.path.join(BW_DIR, f"{username}.daily_locked"))
            used_b = read_file_int(os.path.join(BW_DIR, f"{username}.usage"), 0)
            daily_b = read_file_int(os.path.join(BW_DIR, f"{username}.daily_usage"), 0)
            bw_gb = float(target_u.get("bandwidth_gb", 0) or 0)
            dbw_gb = float(target_u.get("daily_bandwidth_gb", 0) or 0)
            bw_reset = False
            daily_bw_reset = False
            if bw_gb > 0 and (had_bw_lock or used_b >= int(bw_gb * 1073741824)):
                with open(os.path.join(BW_DIR, f"{username}.usage"), "w", encoding="utf-8") as f:
                    f.write("0")
                bw_reset = True
            if dbw_gb > 0 and (had_daily_lock or daily_b >= int(dbw_gb * 1073741824)):
                with open(os.path.join(BW_DIR, f"{username}.daily_usage"), "w", encoding="utf-8") as f:
                    f.write("0")
                daily_bw_reset = True

            for ext in (
                "admin_locked", "reseller_locked", "bw_locked", "conn_locked",
                "daily_locked", "strikes", "strike_until", "strike_banned",
            ):
                _safe_remove(os.path.join(BW_DIR, f"{username}.{ext}"))
            _ensure_system_user_unlocked(username, target_u, force_chage=True)
            detail = "bw_reset" if (bw_reset or daily_bw_reset) else ""
            log_audit(session.get("username", ""), "user_unlock", target=username, detail=detail, ip=self._client_ip())
            record_user_sync_upsert(username)
            self.send_json(200, {"success": True, "bw_reset": bw_reset, "daily_bw_reset": daily_bw_reset})

        elif action == "reset-strikes":
            for ext in ("strikes", "strike_until", "strike_banned"):
                _safe_remove(os.path.join(BW_DIR, f"{username}.{ext}"))
            if (
                not _is_user_expired(target_u.get("expire_date"))
                and not _is_admin_locked(username)
                and not _is_reseller_locked(username)
                and not _is_bw_locked(username)
            ):
                _ensure_system_user_unlocked(username, target_u)
            log_audit(session.get("username", ""), "user_reset_strikes", target=username, ip=self._client_ip())
            self.send_json(200, {"success": True})
            
        elif action == "renew":
            try:
                days, _, _, _, _ = _validate_limits(days=body.get("days", 30) if body else 30)
            except Exception as e:
                return self.send_json(400, {"error": str(e)})
            reset_bw = bool(body.get("reset_bandwidth", False)) if body else False
            do_unlock = bool(body.get("unlock", False)) if body else False

            # Check credit balance before modifying DB
            if session and session.get("role") == "reseller":
                resellers = read_resellers()
                r = next((x for x in resellers if x["username"] == session["username"]), None)
                if not r:
                    return self.send_json(403, {"error": "Reseller account not found"})
                if r.get("type") == "credits":
                    cost = calculate_credit_cost(days)
                    if r.get("credits", 0) < cost:
                        return self.send_json(403, {"error": f"Not enough credits. Need {cost}, have {r.get('credits', 0)}"})
            
            with db_lock:
                users = read_db()
                u = next((x for x in users if x["username"] == username), None)
                if not u:
                    return self.send_json(404, {"error": "User not found"})
                u["expire_date"] = calculate_expire_date(days, base_date_str=u.get("expire_date"))
                run_cmd(["chage", "-E", u["expire_date"], username])
                os.makedirs(BW_DIR, exist_ok=True)
                if reset_bw:
                    with open(os.path.join(BW_DIR, f"{username}.usage"), "w", encoding="utf-8") as f:
                        f.write("0")
                    with open(os.path.join(BW_DIR, f"{username}.daily_usage"), "w", encoding="utf-8") as f:
                        f.write("0")
                    for ext in ("bw_locked", "conn_locked", "daily_locked"):
                        _safe_remove(os.path.join(BW_DIR, f"{username}.{ext}"))
                if do_unlock:
                    bw_gb = float(u.get("bandwidth_gb", 0) or 0)
                    dbw_gb = float(u.get("daily_bandwidth_gb", 0) or 0)
                    if bw_gb > 0 and (
                        os.path.exists(os.path.join(BW_DIR, f"{username}.bw_locked"))
                        or read_file_int(os.path.join(BW_DIR, f"{username}.usage"), 0) >= int(bw_gb * 1073741824)
                    ):
                        with open(os.path.join(BW_DIR, f"{username}.usage"), "w", encoding="utf-8") as f:
                            f.write("0")
                    if dbw_gb > 0 and (
                        os.path.exists(os.path.join(BW_DIR, f"{username}.daily_locked"))
                        or read_file_int(os.path.join(BW_DIR, f"{username}.daily_usage"), 0) >= int(dbw_gb * 1073741824)
                    ):
                        with open(os.path.join(BW_DIR, f"{username}.daily_usage"), "w", encoding="utf-8") as f:
                            f.write("0")
                    for ext in (
                        "admin_locked", "reseller_locked", "bw_locked", "conn_locked",
                        "daily_locked", "strikes", "strike_until", "strike_banned",
                    ):
                        _safe_remove(os.path.join(BW_DIR, f"{username}.{ext}"))

                if (
                    not _is_admin_locked(username)
                    and not _is_reseller_locked(username)
                    and not _is_bw_locked(username)
                    and not _is_strike_locked(username)
                ):
                    _ensure_system_user_unlocked(username, u)
                
                lines = []
                if os.path.exists(DB_FILE):
                    with open(DB_FILE, "r", encoding="utf-8") as f:
                        lines = f.readlines()
                _write_db_lines_atomic([format_db_line(u) if line.startswith(f"{username}:") else line for line in lines])

            if session and session.get("role") == "reseller":
                resellers = read_resellers()
                r = next((x for x in resellers if x["username"] == session["username"]), None)
                if r and r.get("type") == "credits":
                    cost = calculate_credit_cost(days)
                    r["credits"] = max(0, r.get("credits", 0) - cost)
                    write_resellers(resellers)

            log_audit(session.get("username", ""), "user_renew", target=username, detail=f"days={days},exp={u['expire_date']},unlock={do_unlock},rbw={reset_bw}", ip=self._client_ip())
            record_user_sync_upsert(username)
            self.send_json(200, {"success": True, "expire_date": u["expire_date"]})

        elif action == "kick":
            target_pid = body.get("pid") if body else None
            if target_pid is not None:
                try:
                    pid_int = int(target_pid)
                except (ValueError, TypeError):
                    return self.send_json(400, {"error": "Invalid PID"})
                user_sessions = get_detailed_sessions([username])
                if not any(s["pid"] == pid_int for s in user_sessions):
                    return self.send_json(404, {"error": "Session PID not found for user"})
                run_cmd(["kill", "-9", str(pid_int)], ignore_errors=True)
                log_audit(session.get("username", ""), "user_kick_pid", target=username, detail=f"pid={pid_int}", ip=self._client_ip())
                return self.send_json(200, {"success": True, "kicked": [pid_int]})
            kill_dropbear_sessions_for_user(username)
            run_cmd(["pkill", "-9", "-u", username], ignore_errors=True)
            log_audit(session.get("username", ""), "user_kick", target=username, ip=self._client_ip())
            self.send_json(200, {"success": True})
            
        elif action == "reset-bandwidth":
            os.makedirs(BW_DIR, exist_ok=True)
            with open(f"{BW_DIR}/{username}.usage", "w") as f:
                f.write("0")
            with open(f"{BW_DIR}/{username}.daily_usage", "w") as f:
                f.write("0")
            for ext in ("bw_locked", "conn_locked", "daily_locked"):
                _safe_remove(os.path.join(BW_DIR, f"{username}.{ext}"))
            if (
                not _is_user_expired(target_u.get("expire_date"))
                and not _is_admin_locked(username)
                and not _is_reseller_locked(username)
                and not _is_strike_locked(username)
            ):
                _ensure_system_user_unlocked(username, target_u)
            log_audit(session.get("username", ""), "user_reset_bw", target=username, ip=self._client_ip())
            self.send_json(200, {"success": True})
            
        else:
            self.send_json(400, {"error": "Unknown action"})

    def handle_post_node(self, body, session=None):
        nid = str(body.get("id", "")).strip()
        name = str(body.get("name", "")).strip()
        url = str(body.get("url", "")).strip().rstrip("/")
        api_key = str(body.get("api_key", "")).strip()
        country = str(body.get("country", "")).strip().upper()[:8]
        if nid.lower() == "local" or not NODE_ID_RE.match(nid):
            return self.send_json(400, {"error": "Invalid node ID (2-24 chars, alphanumeric/_/-, not 'local')"})
        if not name:
            return self.send_json(400, {"error": "Node name is required"})
        if not (url.startswith("http://") or url.startswith("https://")):
            return self.send_json(400, {"error": "Node URL must start with http:// or https://"})
        if not api_key:
            return self.send_json(400, {"error": "Node API key is required"})
        nodes = load_nodes()
        if any(n.get("id") == nid for n in nodes):
            return self.send_json(400, {"error": "Node ID already exists"})
        node = {"id": nid, "name": name[:40], "url": url, "api_key": api_key, "country": country, "enabled": True}
        nodes.append(node)
        save_nodes(nodes)
        if session:
            log_audit(session.get("username", ""), "node_add", target=nid, detail=f"url={url}", ip=self._client_ip())
        trigger_sync_async()
        self.send_json(200, {"success": True, "node": sanitize_node(node)})

    def handle_node_action(self, nid, body, session=None):
        node = next((n for n in load_nodes() if n.get("id") == nid), None)
        if not node:
            return self.send_json(404, {"error": "Node not found"})
        method = str(body.get("method", "GET")).upper()
        path = str(body.get("path", ""))
        payload = body.get("body", None)
        if method not in ("GET", "POST", "PUT", "DELETE"):
            return self.send_json(400, {"error": "Invalid HTTP method"})
        code, resp = remote_node_request(node, method, path, body=payload)
        if session and method != "GET":
            log_audit(session.get("username", ""), "node_action", target=nid, detail=f"{method} {path} rc={code}", ip=self._client_ip())
            if code == 200 and path.startswith("/api/users"):
                trigger_sync_async()
        self.send_json(code if 100 <= code <= 599 else 502, resp)

    def handle_get_protocols(self):
        self.send_json(200, self.get_protocols_status())

    def handle_export_users(self, session, fmt="csv"):
        users = read_db()
        if session.get("role") == "reseller":
            users = [u for u in users if u.get("owner") == session["username"]]
        rows = []
        for u in users:
            un = u["username"]
            rows.append({
                "username": un,
                "expire_date": u.get("expire_date", ""),
                "conn_limit": u.get("conn_limit", 1),
                "bandwidth_gb": u.get("bandwidth_gb", 0),
                "daily_bandwidth_gb": u.get("daily_bandwidth_gb", 0),
                "used_bytes": read_file_int(f"{BW_DIR}/{un}.usage"),
                "account_type": u.get("account_type", ""),
                "owner": u.get("owner", "admin"),
            })
        log_audit(session.get("username", ""), "users_export", detail=f"format={fmt},count={len(rows)}", ip=self._client_ip())
        if fmt == "json":
            return self.send_json(200, {"users": rows})
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["username", "expire_date", "conn_limit", "bandwidth_gb", "daily_bandwidth_gb", "used_bytes", "account_type", "owner"])
        for r in rows:
            writer.writerow([csv_safe(r[k]) for k in ("username", "expire_date", "conn_limit", "bandwidth_gb", "daily_bandwidth_gb", "used_bytes", "account_type", "owner")])
        payload = buf.getvalue().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", 'attachment; filename="kabuti-autoscript-users.csv"')
        self._security_headers(is_api=True)
        self.end_headers()
        self.wfile.write(payload)

    def handle_protocol_restart(self, service, session=None):
        if service not in ALLOWED_SERVICES:
            return self.send_json(400, {"success": False, "error": "Service not allowed"})
        code, out, err = run_cmd(["systemctl", "restart", service])
        if session:
            log_audit(session.get("username", ""), "service_restart", target=service, detail=f"rc={code}", ip=self._client_ip())
        if code == 0:
            self.send_json(200, {"success": True})
        else:
            self.send_json(500, {"success": False, "error": err})

    def handle_system_reboot(self, session=None):
        if session:
            log_audit(session.get("username", ""), "system_reboot", ip=self._client_ip())
        self.send_json(200, {"success": True, "message": "Rebooting system..."})
        threading.Timer(2.0, lambda: subprocess.run(["reboot"])).start()

    def handle_logo_upload(self, raw_data, session=None):
        try:
            if len(raw_data) > MAX_LOGO_BYTES:
                return self.send_json(400, {"error": "File too large (max 2MB)"})
            if len(raw_data) == 0:
                return self.send_json(400, {"error": "No file data"})
            if not raw_data.startswith(b'\x89PNG\r\n\x1a\n'):
                return self.send_json(400, {"error": "Invalid PNG image"})
            
            logo_path = "/etc/kabuti-autoscript/panel/logo.png"
            os.makedirs(os.path.dirname(logo_path), exist_ok=True)
            with open(logo_path, "wb") as f:
                f.write(raw_data)
            
            creds = get_panel_creds()
            creds["PANEL_LOGO"] = "custom"
            _save_panel_creds_dict(creds)
            if session:
                log_audit(session.get("username", ""), "logo_upload", ip=self._client_ip())
            
            self.send_json(200, {"success": True, "panel_logo": "custom"})
        except Exception as e:
            self.send_json(500, {"error": str(e)})

    def handle_logo_delete(self, session=None):
        logo_path = "/etc/kabuti-autoscript/panel/logo.png"
        try:
            if os.path.exists(logo_path):
                os.remove(logo_path)
            creds = get_panel_creds()
            creds["PANEL_LOGO"] = "🛡️"
            _save_panel_creds_dict(creds)
            if session:
                log_audit(session.get("username", ""), "logo_delete", ip=self._client_ip())
            self.send_json(200, {"success": True, "panel_logo": "🛡️"})
        except Exception as e:
            self.send_json(500, {"error": str(e)})

    def handle_get_settings(self):
        creds = get_panel_creds()
        self.send_json(200, {
            "username": creds.get("PANEL_USER", ""),
            "secret": creds.get("PANEL_SECRET", ""),
            "panel_name": creds.get("PANEL_NAME", "Kabuti Autoscript"),
            "panel_logo": creds.get("PANEL_LOGO", "🛡️"),
            "panel_bind": creds.get("PANEL_BIND", "0.0.0.0"),
            "panel_port": int(os.environ.get("PANEL_PORT") or creds.get("PANEL_PORT", "44380") or 44380),
            "has_api_key": bool(creds.get("PANEL_API_KEY_HASH", "")),
            "has_custom_logo": os.path.exists("/etc/kabuti-autoscript/panel/logo.png") and creds.get("PANEL_LOGO") == "custom"
        })

    def handle_put_settings(self, body, session=None):
        creds = get_panel_creds()
        curr_pwd = body.get("current_password", "")
        new_user = body.get("new_username", "").strip() or creds.get("PANEL_USER", "")
        new_pwd = body.get("new_password", "").strip() or None
        new_secret = body.get("new_secret", "").strip().strip('/')
        new_name = body.get("panel_name", "").strip()
        new_logo = body.get("panel_logo", "").strip()
        
        if not verify_password(curr_pwd, creds.get("PANEL_PASS_HASH", "")):
            return self.send_json(401, {"error": "Invalid current password"})
            
        write_panel_creds(new_user, pass_plain=new_pwd, secret=new_secret, panel_name=new_name or None, panel_logo=new_logo or None)
        if session:
            log_audit(session.get("username", ""), "settings_update", detail=f"user={new_user},pwd_changed={bool(new_pwd)}", ip=self._client_ip())
        self.send_json(200, {"success": True, "secret": new_secret, "panel_name": new_name or creds.get("PANEL_NAME", "Kabuti Autoscript"), "panel_logo": new_logo or creds.get("PANEL_LOGO", "🛡️")})

    # --- RESELLER HANDLERS (admin only) ---
    def handle_get_resellers(self):
        resellers = read_resellers()
        users = read_db()
        result = []
        for r in resellers:
            owned = [u for u in users if u.get("owner") == r["username"]]
            is_expired = False
            try:
                if r["expire_date"] != "Never" and r["expire_date"]:
                    exp = datetime.strptime(r["expire_date"], "%Y-%m-%d").date()
                    is_expired = exp < datetime.now().date()
            except ValueError:
                pass
            result.append({
                "username": r["username"],
                "password": r["password"],
                "expire_date": r["expire_date"],
                "max_users": r["max_users"],
                "created_users": len(owned),
                "enabled": r["enabled"],
                "is_expired": is_expired,
                "type": r.get("type", "quota"),
                "credits": r.get("credits", 0)
            })
        self.send_json(200, {"resellers": result})

    def handle_post_reseller(self, body):
        try:
            un = body.get("username", "").strip()
            pwd = _validate_password(body.get("password", "") or generate_password())
            days = int(body.get("days", 30))
            max_users = int(body.get("max_users", 10))

            if not re.match(r'^[a-zA-Z0-9_]{3,32}$', un):
                return self.send_json(400, {"error": "Invalid username (3-32 chars, alphanumeric + underscore)"})

            creds = get_panel_creds()
            if un == creds.get("PANEL_USER"):
                return self.send_json(400, {"error": "Username conflicts with admin"})

            resellers = read_resellers()
            if any(r["username"] == un for r in resellers):
                return self.send_json(400, {"error": "Reseller already exists"})

            rtype = body.get("type", "quota")
            if rtype == "credits":
                credits_amount = int(body.get("credits", 0))
                if credits_amount < 0:
                    return self.send_json(400, {"error": "Credits cannot be negative"})
                new_r = {
                    "username": un,
                    "password": pwd,
                    "expire_date": "Never",
                    "max_users": 0,
                    "enabled": True,
                    "type": "credits",
                    "credits": credits_amount
                }
            else:
                if days < 1 or days > 3650 or max_users < 1:
                    return self.send_json(400, {"error": "Days (1-3650) and max_users (>=1) must be positive"})
                new_r = {
                    "username": un,
                    "password": pwd,
                    "expire_date": calculate_expire_date(days),
                    "max_users": max_users,
                    "enabled": True,
                    "type": "quota",
                    "credits": 0
                }
            resellers.append(new_r)
            write_resellers(resellers)
            self.send_json(200, new_r)
        except Exception as e:
            self.send_json(400, {"error": str(e)})

    def handle_put_reseller(self, username, body):
        resellers = read_resellers()
        idx = next((i for i, r in enumerate(resellers) if r["username"] == username), -1)
        if idx == -1:
            return self.send_json(404, {"error": "Reseller not found"})

        try:
            r = resellers[idx]
            if "password" in body and body["password"]:
                r["password"] = _validate_password(body["password"])
            if "days" in body:
                d_val = int(body["days"])
                if d_val < 1 or d_val > 3650:
                    return self.send_json(400, {"error": "Days must be between 1 and 3650"})
                r["expire_date"] = calculate_expire_date(d_val, base_date_str=r.get("expire_date"))
            if "max_users" in body:
                mu = int(body["max_users"])
                if mu < 1:
                    return self.send_json(400, {"error": "max_users must be >= 1"})
                r["max_users"] = mu
            if "add_credits" in body:
                r["credits"] = max(0, r.get("credits", 0) + int(body["add_credits"]))
            if "set_credits" in body:
                sc = int(body["set_credits"])
                if sc < 0:
                    return self.send_json(400, {"error": "Credits cannot be negative"})
                r["credits"] = sc
        except Exception as e:
            return self.send_json(400, {"error": str(e)})

        resellers[idx] = r
        write_resellers(resellers)
        self.send_json(200, r)

    def handle_toggle_reseller(self, username):
        resellers = read_resellers()
        idx = next((i for i, r in enumerate(resellers) if r["username"] == username), -1)
        if idx == -1:
            return self.send_json(404, {"error": "Reseller not found"})

        resellers[idx]["enabled"] = not resellers[idx]["enabled"]
        now_enabled = resellers[idx]["enabled"]
        write_resellers(resellers)

        # Lock/unlock all SSH users owned by this reseller
        os.makedirs(BW_DIR, exist_ok=True)
        users = read_db()
        owned = [u for u in users if u.get("owner") == username]
        today = datetime.now().date()
        for u in owned:
            un = u["username"]
            if now_enabled:
                _safe_remove(os.path.join(BW_DIR, f"{un}.reseller_locked"))
                is_exp = _is_user_expired(u.get("expire_date"), today)
                if (
                    not is_exp
                    and not _is_admin_locked(un)
                    and not _is_bw_locked(un)
                    and not _is_strike_locked(un)
                ):
                    _ensure_system_user_unlocked(un, u)
            else:
                with open(os.path.join(BW_DIR, f"{un}.reseller_locked"), "w", encoding="utf-8") as f:
                    f.write("1\n")
                run_cmd(["usermod", "-L", un], ignore_errors=True)
                kill_dropbear_sessions_for_user(un)
                run_cmd(["killall", "-u", un, "-9"], ignore_errors=True)

        # Invalidate reseller's panel sessions when disabling
        if not now_enabled:
            with sessions_lock:
                tokens_to_remove = [t for t, s in sessions.items() if s.get("username") == username and s.get("role") == "reseller"]
                for t in tokens_to_remove:
                    del sessions[t]
                if tokens_to_remove:
                    save_sessions()

        self.send_json(200, {"success": True, "enabled": now_enabled, "affected_users": len(owned)})

    def handle_add_credits(self, username, body):
        resellers = read_resellers()
        idx = next((i for i, r in enumerate(resellers) if r["username"] == username), -1)
        if idx == -1:
            return self.send_json(404, {"error": "Reseller not found"})
        
        try:
            amount = int(body.get("credits", 0))
        except (ValueError, TypeError):
            return self.send_json(400, {"error": "Invalid credits value"})
        if amount <= 0:
            return self.send_json(400, {"error": "Credits must be positive"})
        
        resellers[idx]["credits"] = resellers[idx].get("credits", 0) + amount
        write_resellers(resellers)
        self.send_json(200, {"success": True, "credits": resellers[idx]["credits"]})

    def handle_delete_reseller(self, username, delete_users=False):
        resellers = read_resellers()
        idx = next((i for i, r in enumerate(resellers) if r["username"] == username), -1)
        if idx == -1:
            return self.send_json(404, {"error": "Reseller not found"})

        if delete_users:
            users = read_db()
            owned = [u for u in users if u.get("owner") == username]
            for u in owned:
                un = u["username"]
                force_delete_system_user(un)
                remove_user_artifacts(un)
            
            with db_lock:
                if os.path.exists(DB_FILE):
                    with open(DB_FILE, "r", encoding="utf-8") as f:
                        lines = f.readlines()
                    owned_names = set(u["username"] for u in owned)
                    _write_db_lines_atomic([
                        line for line in lines
                        if not (line.strip() and line.strip().split(":")[0] in owned_names)
                    ])
            if owned:
                record_user_sync_delete([u["username"] for u in owned])

        del resellers[idx]
        write_resellers(resellers)

        # Invalidate reseller's sessions
        with sessions_lock:
            tokens_to_remove = [t for t, s in sessions.items() if s.get("username") == username and s.get("role") == "reseller"]
            for t in tokens_to_remove:
                del sessions[t]
            if tokens_to_remove:
                save_sessions()

        self.send_json(200, {"success": True})

def main():
    os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
    creds = get_panel_creds()
    bind_host = BIND_HOST or creds.get("PANEL_BIND", "0.0.0.0") or "0.0.0.0"
    port_raw = os.environ.get("PANEL_PORT") or creds.get("PANEL_PORT", "44380") or "44380"
    port = int(port_raw) if str(port_raw).isdigit() else PORT
    server_address = (bind_host, port)
    httpd = ThreadingHTTPServer(server_address, PanelAPIHandler)
    threading.Thread(target=_background_sync_loop, daemon=True).start()
    trigger_sync_async()
    print(f"Starting Kabuti Autoscript Panel v{APP_VERSION} on {bind_host}:{port}...", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    httpd.server_close()
    print("Server stopped.")

if __name__ == '__main__':
    main()
