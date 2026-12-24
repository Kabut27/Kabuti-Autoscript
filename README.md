<div align="center">
  <img src="https://img.shields.io/badge/Kabuti-Autoscript-blue?style=for-the-badge&logo=shield" alt="Kabuti Autoscript" />
  <h1>🛡️ Kabuti Autoscript v1.3.0</h1>
  <p><b>The ultimate, lightning-fast, and beautiful terminal UI manager for VPN tunneling, protocol deployments, and advanced user administration on Linux servers.</b></p>
  
  <a href="https://github.com/Kabut27/Kabuti-Autoscript/releases">
    <img src="https://img.shields.io/github/v/release/Kabut27/Kabuti-Autoscript?style=flat-square&color=success" alt="Latest Release">
  </a>
  <img src="https://img.shields.io/badge/platform-linux-lightgrey?style=flat-square" alt="Platform">
  <img src="https://img.shields.io/badge/bash-%3E%3D4.0-yellow?style=flat-square&logo=gnu-bash" alt="Bash">
  <a href="https://t.me/esimtzbot">
    <img src="https://img.shields.io/badge/Telegram-Channel-blue?style=flat-square&logo=telegram" alt="Telegram">
  </a>
</div>

---

## ✨ Why Kabuti Autoscript?

Kabuti Autoscript is built with an **obsessive focus on speed, fluidity, and aesthetics**. We took the traditional chunky script and refined it into a gorgeous, highly responsive, and relentlessly efficient terminal experience.

Whether you're managing 5 users or 500, deploying complex protocols, or locking down your server traffic—you can do it all in seconds, with zero frustration.

---

## 🚀 Installation

It takes less than a minute to deploy the complete Kabuti Autoscript on your fresh VPS. Choose the installation method that works best for you:

### Primary Method (Recommended)
```bash
curl -L -o install.sh "https://raw.githubusercontent.com/Kabut27/Kabuti-Autoscript/main/install.sh" && chmod +x install.sh && sudo ./install.sh && rm install.sh
```

*(Once installed, simply type `menu` in your terminal to launch the interface!)*

### Easy Uninstall (Script, Services & Optional Packages)
From the menu, choose **`[99] Uninstall Kabuti`** (Quick, Full with packages/users, or Backup + Uninstall), or run:
```bash
sudo menu --uninstall
```
Standalone uninstall (even if `menu` was removed):
```bash
curl -fsSL -o uninstall.sh "https://raw.githubusercontent.com/Kabut27/Kabuti-Autoscript/main/uninstall.sh" && sudo bash uninstall.sh && rm -f uninstall.sh
```

---

## 🌟 Elite Features

### 👤 Hyper-Optimized User Management
* **Batch Operations Engine:** Delete, Lock, Unlock, or Renew multiple users simultaneously. You can type `1 3 5` or ranges like `1-4` to execute massive operations in the blink of an eye.
* **Smart UI Selection:** Automatically detects your user count. If you have fewer than 15 active users, it dynamically skips the search prompt to save you keystrokes.
* **Agile Creation:** Bulk string generation with instant preset defaults (`Enter` for 30 Days, unlimited Bandwidth, 1 Device Connection).
* **Temporary Trial Accounts:** Instantly spin up self-destructing trial accounts spanning 1, 2, 6, 12, or 24 hours (powered autonomously by the `at` daemon).

### 🛠️ One-Click VPN & Protocol Deployers
Easily spin up entire tunneling infrastructures onto your server without touching a single complex config file.
* **BadVPN (UDP Gateway):** Optimize gaming and tunneling packets.
* **UDP Custom:** Manage customizable UDP bypasses.
* **SSL Tunnels:** HAProxy payload routing on port 444.
* **Nginx Reverse Proxy:** Full HTTP/HTTPS webserver installer, featuring **Auto-Certbot integration** for free SSL certificates.
* **DNSTT (SlowDNS):** Bypass heavy firewalls through port 53 DNS records.
* **Kabuti Proxy:** Clean, static Go async TCP/WebSocket SSH tunnel proxy (`amd64` & `arm64`, full source in [`proxy/`](proxy/)) with custom header `x-kabuti-backend-port`, loopback-only SSRF protection, optional `--allowed-ports`, connection cap, idle/header timeouts, RFC 6455 WebSocket upgrade, and `/healthz` endpoint.
* **ZiVPN (UDP):** Accelerated custom UDP handling.
* **3X-UI / X-UI Web Panel:** One-click installer with a chooser menu — 3X-UI (recommended) or legacy X-UI.

### 🌐 Hardened Web Control Panel & Diagnostics
* **Security Hardened:** Salted `scrypt` password hashing (no plaintext admin password stored), per-IP login rate limiting (`429`), security headers, `HttpOnly; SameSite=Lax` cookies, and safe subprocess execution.
* **Audit Logging & CSV Export:** Track admin/reseller actions via the Settings Audit Log viewer and export managed accounts safely to CSV or JSON.
* **Smart Filtering & Bandwidth Reset:** Filter accounts by `All`, `Online`, `Active`, `Locked`, or `Expired`, and reset bandwidth limits in one click.
* **System Health Check & Ops Tools:** Built-in CLI diagnostics (`[22]`), Live Sessions viewer & Kick (`[23]`), Fail2Ban SSH Guard (`[24]`), TCP BBR + FD Tuning (`[25]`), Safe Self-Updater with SHA-256 & Rollback (`[26]`), and Telegram Bot (`[27]`) — plus unauthenticated `/api/health`.
* **Caddy / Existing-Nginx & 3X-UI Friendly:** Conflict detection prevents HAProxy/Nginx from overwriting an existing Caddy or Nginx setup. Use Protocol Manager `[16]` to generate ready-to-paste Caddyfile / Nginx snippets for Kabuti Proxy, Web Panel, and your own 3X-UI backend, and `[17]` to tune Kabuti Proxy settings & view live `/healthz` stats.
* **REST API & Full-Control Telegram Admin Bot (`v1.3.0`):** Pure-stdlib bot ([`bot/kabuti_bot.py`](bot/kabuti_bot.py)) with inline `editMessageText` UI, 5-step Create User wizard, paginated/filtered Users browser, Search (`/find`), per-user control card (renew `+7d/+30d`, reset pass, device limit, BW limit, reset BW, reset strikes, lock/unlock, kick, customer card with Kabuti Proxy payload, 2-step delete confirm), Resellers & Services restart control, quick trial picker, `/bulk`, daily expiry digest, auto-backups, and alerts. Authenticated via `Authorization: Bearer kbt_...` (`scrypt`-hashed). See [`docs/API.md`](docs/API.md).
* **Multi-Server / Multi-Location Node Manager (`[21] → [8]`, Web Panel Settings, `/nodes`):** Register multiple Kabuti VPS nodes using each node's `kbt_...` API key, inspect live online/users/RAM status, and switch your Telegram bot's active target node (`/node <id|local>`) to manage users across all servers from one chat. Remote actions proxy securely through the local panel with audit logging.
* **Smart Multi-Login Strike System (`[28]`, Web Panel Settings, `/strikes`):** Graduated anti-sharing enforcement with configurable window, temp-lock duration, and ban threshold — Strike 1 kicks excess sessions + logs warning, Strike 2+ temp-locks (auto-unlocks after cooldown), Threshold+ permanently auto-locks with instant Telegram alert.

### 📊 Advanced Quotas & Network Safety
* **Strict Bandwidth Limiting:** Assign gigabyte allowances (e.g., 50GB) upon creation. Background services will safely and automatically lock users who exceed their usage.
* **Active Connection Limits:** Ensure nobody shares their account by enforcing strict concurrent session limits. 
* **Live Traffic Monitor:** Check high-speed Bash network tracking (or install `vnstat` for persistent metrics).
* **Anti-Torrent Guard:** Deploy stateful iptables payload inspection to permanently drop `BitTorrent` data, protecting your host from abuse complaints.

### 🎨 Beautiful SSH Customization
* **Dynamic Login Banners:** Kabuti Autoscript overrides the default SSH `sshd_config` to inject an intelligent script. 
* When your users connect via an HTTP injector or SSH tunnel app, they are greeted by a beautiful customized text box detailing their exact:
  * Expiry Date
  * Quota Remaining
  * Real-Time Active Connections

### 💾 Backup & Restore Stability
* Automatically collect your payload records, user databases, TLS certificates, and bandwidth usage statistics into single portable `.tar.gz` archives. Restore entire businesses onto a new server with one menu click.

---

### ⚙️ Free Domain (deSEC) Setup
The default deSEC domain is configured as `sshscript.rayoo.uk`. To enable automated DNS creation/deletion (Free Domain & DNSTT), configure your API token securely outside the repository:
```bash
echo 'DESEC_TOKEN="YOUR_DESEC_TOKEN"' > /etc/kabuti-autoscript/desec.conf && chmod 600 /etc/kabuti-autoscript/desec.conf
```

---

## 💬 Community & Support

* **Telegram:** [@esimtzbot](https://t.me/esimtzbot) - Join for updates and support!
* **License:** Released under the [MIT License](LICENSE).

---

<div align="center">
  <b>Built by Kabuti Autoscript</b><br>
  <i>"Fast configuration, Secure tunneling, Beautiful interfaces."</i>
</div>
