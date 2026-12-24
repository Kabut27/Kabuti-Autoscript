# Changelog

All notable changes to **Kabuti Autoscript** are documented in this file.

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
