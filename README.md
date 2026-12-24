<div align="center">
  <h1>🛡️ Kabuti Autoscript</h1>
  <p><b>Fast, clean SSH/VPN manager for Linux VPS — CLI menu, Web Panel, Multi-Node API, Telegram Bot &amp; Go Proxy.</b></p>

  <a href="https://github.com/Kabut27/Kabuti-Autoscript/actions">
    <img src="https://img.shields.io/github/actions/workflow/status/Kabut27/Kabuti-Autoscript/ci.yml?style=flat-square&label=CI" alt="CI">
  </a>
  <img src="https://img.shields.io/badge/version-v1.3.0-blue?style=flat-square" alt="Version">
  <img src="https://img.shields.io/badge/platform-Ubuntu%20%7C%20Debian-lightgrey?style=flat-square" alt="Platform">
  <img src="https://img.shields.io/badge/proxy-Go%20(amd64%20%2F%20arm64)-00ADD8?style=flat-square" alt="Go Proxy">
  <a href="https://t.me/esimtzbot">
    <img src="https://img.shields.io/badge/Telegram-%40esimtzbot-26A5E4?style=flat-square&logo=telegram" alt="Telegram">
  </a>
</div>

---

## Quick Start

### Install
```bash
curl -fsSL -o install.sh "https://raw.githubusercontent.com/Kabut27/Kabuti-Autoscript/main/install.sh" && chmod +x install.sh && sudo ./install.sh && rm -f install.sh
```
Run `menu` anytime after installation.

### Update
From the menu: **`[26] Updater / Rollback` → `[1]`** (updates `menu`, Web Panel, Telegram Bot, and `kabutiproxy` with automatic `.bak` rollback).

### Uninstall
From the menu: **`[99] Uninstall Kabuti`**, or standalone:
```bash
curl -fsSL -o uninstall.sh "https://raw.githubusercontent.com/Kabut27/Kabuti-Autoscript/main/uninstall.sh" && sudo bash uninstall.sh && rm -f uninstall.sh
```

---

## What's Inside

| Component | Description |
| :--- | :--- |
| **CLI Menu (`menu.sh`)** | 58-column mobile-friendly UI for users, trials, bulk create, limits, bandwidth, backups, Fail2Ban (`[24]`), BBR tuning (`[25]`), and diagnostics (`[22]`). |
| **Kabuti Proxy (`proxy/`)** | Static Go async TCP/WebSocket SSH proxy (`amd64` & `arm64`) with `x-kabuti-backend-port`, loopback-only SSRF guard, partial payload support, and `/healthz`. |
| **Web Control Panel (`panel/`)** | Hardened Python stdlib panel with `scrypt` auth, editable port & localhost bind, live sessions/kick, resellers, audit log, CSV export, and REST API (`kbt_...`). |
| **Multi-Node & Auto-Sync** | Link multiple Kabuti VPS servers via API key with automatic bidirectional shared-user & deletion sync, plus live node switching in Web Panel & Telegram Bot (`/nodes`, `/sync`). |
| **Smart Multi-Login Strikes** | Graduated anti-sharing (`[28]` / `/strikes`): Strike 1 kicks excess + logs warning, Strike 2+ temp-locks (auto-unlocks), Threshold+ auto-bans + Telegram alert. |
| **Telegram Bot (`bot/`)** | Full inline control center (`[27]`): 5-step user wizard, customer cards, search, renew, limits, kick, resellers, service restarts, alerts & auto-backups. |
| **Protocols, Dropbear & 3X-UI** | Dual-engine OpenSSH (`:22`) + **Dropbear SSH** (`:109,:143` fast WS/CloudFront backend), BadVPN, UDP Custom, ZiVPN, DNSTT, HAProxy Edge + Nginx, and 3X-UI chooser. |

---

## Configuration Notes

- **deSEC Free Domain (`sshscript.rayoo.uk`):** Keep your token outside the repo:
  ```bash
  echo 'DESEC_TOKEN="YOUR_TOKEN"' > /etc/kabuti-autoscript/desec.conf && chmod 600 /etc/kabuti-autoscript/desec.conf
  ```
- **REST API & Multi-Node:** Generate an admin key via `menu → [21] → [6]` or Panel `Settings → REST API Key`. Full docs in [`docs/API.md`](docs/API.md).
- **Caddy / Existing Nginx & 3X-UI:** Use `Protocol Manager → [16]` to print ready-to-paste reverse-proxy snippets without overwriting your existing setup.

---

## Project Layout

```text
├── install.sh       # One-command installer
├── uninstall.sh     # Standalone uninstaller
├── menu.sh          # Main terminal manager & background limiter
├── proxy/           # Kabuti Proxy Go source + tests (builds amd64/arm64)
├── panel/           # Web Control Panel (panel.py + index.html)
├── bot/             # Telegram Admin Bot (kabuti_bot.py + tests)
├── docs/API.md      # REST API reference
└── CHANGELOG.md     # Release history
```

---

## Support & License

- **Telegram:** [@esimtzbot](https://t.me/esimtzbot)
- **License:** [MIT](LICENSE)
