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

## Authenticated Endpoints
| Method | Path | Auth | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/me` | Any | Current user/role info |
| `GET` | `/api/dashboard` | Any | Stats, RAM/Disk/CPU, expiry counts, services |
| `GET` | `/api/users` | Any | List managed SSH users (includes `strikes`, `strike_until`, `strike_banned`) |
| `POST` | `/api/users` | Any | Create SSH user (`username`, `password`, `days`, `conn_limit`, `bandwidth_gb`, `daily_bandwidth_gb`) |
| `POST` | `/api/users/bulk` | Any | Bulk create users |
| `POST` | `/api/users/trial` | Any | Create self-destructing trial (`hours`, `conn_limit`, `bandwidth_gb`) |
| `PUT` | `/api/users/{username}` | Any | Update password, expiry days, limits |
| `DELETE` | `/api/users/{username}` | Any | Delete user |
| `POST` | `/api/users/{username}/lock` | Any | Lock account |
| `POST` | `/api/users/{username}/unlock` | Any | Unlock account |
| `POST` | `/api/users/{username}/renew` | Any | Renew expiry (`{"days": 30}`) |
| `POST` | `/api/users/{username}/reset-bandwidth` | Any | Reset usage counters and unlock BW flags |
| `POST` | `/api/users/{username}/reset-strikes` | Any | Clear strikes, temp-lock, and auto-ban flags (unlocks unless BW-locked) |
| `POST` | `/api/users/{username}/kick` | Any | Kick all sessions or specific `{"pid": 12345}` without locking |
| `GET` | `/api/users/export?format=csv\|json` | Any | Export managed accounts (CSV formula-safe) |
| `GET` | `/api/sessions` | Any | Live active SSH sessions (`pid`, `username`, `tty`, `started`, `client_ip`) |
| `GET` | `/api/protocols` | Admin | Daemon status list |
| `POST` | `/api/protocols/{service}/restart` | Admin | Restart allowlisted daemon |
| `GET` | `/api/proxy/health` | Admin | Live Kabuti Proxy `/healthz` stats |
| `GET` | `/api/nodes` | Admin | List registered remote VPS nodes (`?check=1` fetches live status; never exposes API keys) |
| `POST` | `/api/nodes` | Admin | Register remote node (`id`, `name`, `url`, `api_key`, optional `country`) |
| `GET` | `/api/nodes/{id}/status` | Admin | Check live health/user stats of one remote node |
| `POST` | `/api/nodes/{id}/action` | Admin | Proxy `{method, path, body}` to remote node (blocks `..`, `://`, and `/api/nodes` recursion) |
| `DELETE` | `/api/nodes/{id}` | Admin | Remove a registered remote node |
| `GET` | `/api/strikes` | Admin | Strike config, active offenders, and latest 50 strike events |
| `PUT` | `/api/strikes/config` | Admin | Update `{enabled, window_min, temp_lock_min, ban_threshold}` |
| `GET` | `/api/audit` | Admin | Latest 100 audit events |
| `POST` | `/api/settings/api-key` | Admin | Generate/rotate REST API key (raw key returned once) |
| `GET` | `/api/settings` | Admin | Panel branding, bind host, `has_api_key` |
| `PUT` | `/api/settings` | Admin | Update credentials, secret path, branding |

## Kabuti Proxy Monitoring
When `kabutiproxy` is running on port `8080`:
- `GET http://127.0.0.1:8080/healthz` → `{"status":"ok","name":"Kabuti Proxy","version":"1.0.0","active_conns":...,"total_conns":...,"rejected":...}`
