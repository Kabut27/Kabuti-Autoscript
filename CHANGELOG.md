# Changelog

All notable changes to **Kabuti Autoscript** are documented in this file.

## [1.3.0] - 2026-12-24
### Added
- **Multi-Server / Multi-Location Node Manager:** Register and manage multiple Kabuti VPS nodes from one Web Panel (`Settings → Remote Nodes`), CLI (`[21] → [8]`), and Telegram Bot (`🌐 Nodes`, `/nodes`, `/node <id|local>`, `/addnode`, `/delnode`). Adds `GET/POST /api/nodes`, `GET /api/nodes/{id}/status`, `POST /api/nodes/{id}/action` (audited proxy blocking traversal/recursion), and `DELETE /api/nodes/{id}`. Remote API keys are never exposed in responses.
- **Smart Multi-Login Strike System:** Upgraded limiter (`2026-12-24.1`) with graduated anti-sharing rules (`STRIKE_ENABLED`, `STRIKE_WINDOW_MIN`, `STRIKE_TEMP_LOCK_MIN`, `STRIKE_BAN_THRESHOLD`): Strike 1 kicks excess sessions and logs a warning, Strike 2+ temp-locks and auto-unlocks after cooldown (without overriding BW locks or permanent bans), and Threshold+ permanently auto-locks. Added CLI `[28] Multi-Login Strikes`, Web Panel rules/offenders/events card and `Reset Strikes` actions, `/api/strikes`, `PUT /api/strikes/config`, `POST /api/users/{username}/reset-strikes`, Telegram `/strikes` view, and near-instant `temp_lock`/`auto_lock` alerts.

## [1.2.0] - 2026-12-24
### Added
- **Editable Web Panel Port:** Choose custom port on install (`[21] → [1]`) or edit it anytime in `[21] → [4] Change Credentials / Port`. Syncs `PANEL_PORT` across `panel.conf`, `kabuti-autoscript-panel.service`, firewall, and `telegram.conf` (`PANEL_URL`), and exposes `panel_port` in `GET /api/settings` & Settings UI.
- **Full-Control Telegram Admin Bot (`v1.2.0`):** Upgraded to inline `editMessageText` navigation, `setMyCommands` autocomplete, 5-step Create User wizard with Auto Generate password & ready-to-forward Customer Card (auto-filled domain/IP, Kabuti Proxy port, and `x-kabuti-backend-port: 22` payload), paginated/filtered Users browser (`All/Online/Locked/Exp`), Search (`/find`), full per-user control card (`+7d/+30d`, Reset Pass, Devices, BW Limit, Reset BW, Lock/Unlock, Kick, Customer Card, 2-step Delete confirm), `/bulk`, Quick Trial picker, Resellers manager (`+1/+5/+10` credits, toggle, delete confirm), Services restart menu, and daily expiry-soon digest alert.
- **Dashboard Metadata:** Added `domain` and `proxy_ports` to `GET /api/dashboard` and `user_edit` audit event in `PUT /api/users/{username}`.

## [1.1.0] - 2026-12-24
### Added
- **REST API Key Auth:** `POST /api/settings/api-key` and CLI (`[21] → [6]`) generate/rotate `kbt_...` admin keys stored as salted `scrypt` hashes, accepted via `Authorization: Bearer` or `X-API-Key`. Full reference in `docs/API.md`.
- **Telegram Admin Bot (`bot/kabuti_bot.py`):** Zero-dependency pure Python 3 stdlib daemon (`[27]`) with strict admin ID allowlist, inline buttons, user CRUD/trial/renew/lock/unlock/kick/resetbw/delete, `/status`, `/health`, `/online`, `/audit`, `/backup` (`sendDocument`), high disk/RAM/service alerts, and optional daily backups.
- **Live Active Sessions & Kick:** `GET /api/sessions`, `POST /api/users/{username}/kick` (all or specific PID without locking), Web Panel dashboard card + Kick buttons, and CLI (`[23]`).
- **Caddy / Existing-Nginx Integration Generator (`Protocol Manager → [16]`):** Coexists cleanly with existing Caddy/Nginx and user-configured 3X-UI/V2Ray backends, plus conflict detection in `install_ssl_tunnel()`.
- **Kabuti Proxy Settings & Live `/healthz` Monitor (`Protocol Manager → [17]` & `GET /api/proxy/health`).**
- **Fail2Ban SSH Brute-Force Guard (`[24]`)** and **TCP BBR & Open-Files Tuner (`[25]`).**
- **Safe Self-Updater & Rollback (`[26]`):** Validates downloads (`#!/bin/bash`, `bash -n`, `py_compile`), logs SHA-256, backs up previous binaries, and supports rollback.
- **Panel Localhost Binding (`PANEL_BIND` / `[21] → [7]`):** Bind panel to `127.0.0.1:44380` behind Caddy/Nginx.
- **Kabuti Proxy Payload Template** added to Client Config Generator (`[8]`).

## [1.0.0] - 2026-12-24
### Added
- Initial standalone release of **Kabuti Autoscript v1.0.0**.
- Open-source **Kabuti Proxy** (`proxy/` in Go stdlib, static `kabutiproxy-amd64` and `kabutiproxy-arm64` binaries) with `x-kabuti-backend-port` header, loopback-only SSRF protection, optional `--allowed-ports`, `--simple-101`, partial-payload compatibility (`--partial-timeout 1s`), max connection cap, `16384`-byte headers, `30m` idle timeout, RFC 6455 WebSocket upgrade, pooled 32 KiB buffers, graceful shutdown, and `/healthz`.
- Interactive terminal manager (`menu`) for SSH/VPN accounts, trials, bulk creation, quotas, bandwidth limiting, backups, and protocol deployment.
- System Health & Diagnostics screen (`[22]`), `--version`/`--help` flags (non-root friendly), and Web Control Panel with `scrypt` auth, rate limiting, security headers, Audit Log, CSV/JSON export, status filter pills, and Reset Bandwidth.
- Default deSEC domain `sshscript.rayoo.uk` (token in `/etc/kabuti-autoscript/desec.conf`) and Telegram `@esimtzbot`.
- Repository standards: `LICENSE` (MIT), `.gitignore`, `CHANGELOG.md`, and GitHub Actions CI.
