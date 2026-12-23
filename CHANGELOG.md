# Changelog

All notable changes to **Kabuti Autoscript** are documented in this file.

## [1.0.0] - 2026-12-24
### Added
- Initial release of **Kabuti Autoscript v1.0.0**.
- Interactive terminal manager (`menu`) for SSH/VPN accounts, trials, bulk creation, quotas, bandwidth limiting, backups, and protocol deployment (OpenSSH, BadVPN, UDP Custom, HAProxy Edge, Nginx, DNSTT, Kabuti Proxy, ZiVPN, X-UI/3X-UI).
- Open-source **Kabuti Proxy** (`proxy/` in Go stdlib, static `kabutiproxy-amd64` and `kabutiproxy-arm64` binaries) with `x-kabuti-backend-port` header, loopback-only SSRF protection, optional `--allowed-ports`, max connection cap, Slowloris/idle timeouts, RFC 6455 WebSocket upgrade, pooled 32 KiB buffers, graceful shutdown, and `/healthz`.
- CLI System Health & Diagnostics screen (option `[22]`), plus `--version` and `--help` flags.
- Default deSEC domain configured as `sshscript.rayoo.uk` with external token loading from `/etc/kabuti-autoscript/desec.conf`.
- Telegram community link `@esimtzbot`.
- Web Control Panel with `/api/health`, Audit Log (`/etc/kabuti-autoscript/audit.log`, `GET /api/audit`, Settings UI viewer), CSV/JSON export (`GET /api/users/export`) with formula-injection protection, account status filter pills (`All`, `Online`, `Active`, `Locked`, `Expired`), one-click Reset Bandwidth, dashboard disk stats, and expiring/expired/locked summary chips.
- Repository standards: `LICENSE` (MIT), `.gitignore`, `CHANGELOG.md`, and GitHub Actions CI workflow.

### Security
- Salted `scrypt` password hashing (single-quoted in `panel.conf`, no plaintext admin password stored) with automatic legacy SHA-256 upgrade on login.
- Per-IP login rate limiting (`429 Too Many Requests`), constant-time comparisons, security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Cache-Control: no-store`), `HttpOnly; SameSite=Lax` / conditional `Secure` cookies, and request payload size limits.
- Explicit service allowlist for `/api/protocols/<service>/restart`, PNG magic-byte verification on logo upload, and safe subprocess execution without `shell=True` interpolation.
- `0600` permissions on sensitive panel files, plus `PrivateTmp=true` and `UMask=0077` hardening on `kabuti-autoscript-panel.service`.
- Modernized OpenSSH 8+/9+ configuration with `Include /etc/ssh/sshd_config.d/*.conf` and safe `curl -fsSL` download validation in `install.sh`.
