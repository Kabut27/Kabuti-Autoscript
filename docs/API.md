# Kabuti Autoscript REST API (v1.3.0)

Base URL: `http://<server-ip>:44380` (or `https://your-domain` behind Caddy/Nginx).

## Authentication
Two auth modes are supported on protected `/api/*` endpoints:
- **Session cookie** from `POST /api/login` (`HttpOnly; SameSite=Lax`)
- **Admin API Key** (recommended for Telegram bot, billing panels, and automation):
  - `Authorization: Bearer kbt_...`
  - or `X-API-Key: kbt_...`

Generate or rotate an API key via CLI (`menu → [21] → [6]`) or Web Panel (`Settings → REST API Key`). Only a salted `scrypt` hash is stored in `/etc/kabuti-autoscript/panel.conf`.

## Public Endpoints
| Method | Path | Description |
| :--- | :--- | :--- |
| `GET` | `/api/health` | Service health, version, uptime (no secrets) |
| `GET` | `/api/branding` | Panel name and logo config |
| `GET` | `/api/logo` | Serve custom panel logo image if uploaded |
| `POST` | `/api/login` | Authenticate admin/reseller (`username`, `password`) and set session cookie |

> **Secret Path Note:** When `PANEL_SECRET` is configured (e.g. `/ssh`), all `/api/*` endpoints are accessible both at `/api/*` and under `/{PANEL_SECRET}/api/*` (ideal behind Caddy/Nginx path routing).

## Authenticated Endpoints
| Method | Path | Auth | Description |
| :--- | :--- | :--- | :--- |
| `POST` | `/api/logout` | Any | Invalidate active session cookie |
| `GET` | `/api/me` | Any | Current user/role info |
| `GET` | `/api/dashboard` | Any | Stats, RAM/Disk/CPU, expiry counts, services |
| `GET` | `/api/users` | Any | List managed SSH users (includes `lock_reason`, `admin_locked`, `reseller_locked`, `bw_locked`, `daily_locked`, `strikes`, `strike_until`, `strike_banned`) |
| `POST` | `/api/users` | Any | Create SSH user (`username`, `password`, `days`, `conn_limit`, `bandwidth_gb`, `daily_bandwidth_gb`) |
| `POST` | `/api/users/bulk` | Any | Bulk create users (`prefix`, `count`, `days`, `conn_limit`, `bandwidth_gb`, `daily_bandwidth_gb`) |
| `POST` | `/api/users/trial` | Any | Create self-destructing trial (`hours`, `conn_limit`, `bandwidth_gb`) |
| `POST` | `/api/users/cleanup-expired` | Any | Delete all expired SSH accounts (scoped to owned users for resellers) |
| `PUT` | `/api/users/{username}` | Any | Update password, expiry days, limits |
| `DELETE` | `/api/users/{username}` | Any | Delete user |
| `POST` | `/api/users/{username}/lock` | Any | Lock account and terminate active SSH/Dropbear sessions |
| `POST` | `/api/users/{username}/unlock` | Any | Unlock non-expired account, clear all lock/strike markers, and auto-reset exceeded BW quota (returns `400 {"expired": true}` if expired) |
| `POST` | `/api/users/{username}/renew` | Any | Renew expiry (`{"days": 30, "unlock": true, "reset_bandwidth": false}`) |
| `POST` | `/api/users/{username}/reset-bandwidth` | Any | Reset usage counters and unlock BW flags |
| `POST` | `/api/users/{username}/reset-strikes` | Any | Clear strikes, temp-lock, and auto-ban flags (unlocks unless BW-locked) |
| `POST` | `/api/users/{username}/kick` | Any | Kick all sessions or specific `{"pid": 12345}` without locking |
| `GET` | `/api/users/export?format=csv\|json` | Any | Export managed accounts (CSV formula-safe) |
| `GET` | `/api/sessions` | Any | Live active SSH sessions (`pid`, `username`, `tty`, `started`, `client_ip`) |
| `GET` | `/api/protocols` | Admin | Daemon status list |
| `POST` | `/api/protocols/{service}/restart` | Admin | Restart allowlisted daemon |
| `GET` | `/api/proxy/health` | Admin | Live Kabuti Proxy `/healthz` stats |
| `GET` | `/api/nodes` | Admin | List registered remote VPS nodes (`?check=1` fetches live status + sync info; never exposes API keys) |
| `POST` | `/api/nodes` | Admin | Register remote node (`id`, `name`, `url`, `api_key`, optional `country`) & trigger auto-sync |
| `GET` | `/api/nodes/{id}/status` | Admin | Check live health/user stats of one remote node |
| `POST` | `/api/nodes/{id}/action` | Admin | Proxy `{method, path, body}` to remote node (blocks `..`, `://`, and `/api/nodes` recursion) |
| `DELETE` | `/api/nodes/{id}` | Admin | Remove a registered remote node |
| `GET` | `/api/nodes/sync/status` | Admin | Multi-node shared-user sync status, interval, and last summary |
| `POST` | `/api/nodes/sync` | Admin | Run immediate bidirectional user & deletion sync across all online nodes |
| `PUT` | `/api/nodes/sync/config` | Admin | Configure `{sync_enabled, sync_interval_sec}` |
| `GET` | `/api/sync/snapshot` | Admin | Node local user & deletion-tombstone snapshot for inter-node sync |
| `POST` | `/api/sync/apply` | Admin | Apply batch `{upserts, deletes, tombstones}` on a node |
| `GET` | `/api/strikes` | Admin | Strike config, active offenders, and latest 50 strike events |
| `PUT` | `/api/strikes/config` | Admin | Update `{enabled, window_min, temp_lock_min, ban_threshold}` |
| `GET` | `/api/audit` | Admin | Latest 100 audit events |
| `GET` | `/api/resellers` | Admin | List reseller accounts (`quota` & `credits` types) |
| `POST` | `/api/resellers` | Admin | Create reseller (`username`, `password`, `type`, `days`, `max_users`, `credits`) |
| `PUT` | `/api/resellers/{username}` | Admin | Edit reseller (`password`, `days`, `max_users`, `add_credits`, `set_credits`) |
| `POST` | `/api/resellers/{username}/toggle` | Admin | Enable/disable reseller and lock/unlock owned accounts |
| `POST` | `/api/resellers/{username}/add-credits` | Admin | Top up reseller credits (`{"credits": 50}`) |
| `DELETE` | `/api/resellers/{username}` | Admin | Delete reseller (optional `?delete_users=true` deletes owned users) |
| `POST` | `/api/logo` | Admin | Upload custom PNG logo (max 2 MB) |
| `DELETE` | `/api/logo` | Admin | Remove custom logo and revert to emoji/text branding |
| `POST` | `/api/system/reboot` | Admin | Schedule immediate system reboot (`shutdown -r now`) |
| `POST` | `/api/settings/api-key` | Admin | Generate/rotate REST API key (raw key returned once) |
| `GET` | `/api/settings` | Admin | Panel branding, bind host, `has_api_key` |
| `PUT` | `/api/settings` | Admin | Update credentials, secret path, branding |

## Kabuti Proxy Monitoring
When `kabutiproxy` is running on port `8080`:
- `GET http://127.0.0.1:8080/healthz` → `{"status":"ok","name":"Kabuti Proxy","version":"1.0.0","active_conns":...,"total_conns":...,"rejected":...}`
