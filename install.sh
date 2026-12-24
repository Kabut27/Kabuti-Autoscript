#!/bin/bash
set -e

# Must be root
if [[ $EUID -ne 0 ]]; then
   echo "Error: This script must be run as root."
   exit 1
fi

echo "Installing Kabuti Autoscript..."

# URLs (raw GitHub)
MENU_URL="https://raw.githubusercontent.com/Kabut27/Kabuti-Autoscript/main/menu.sh"
SSHD_URL="https://raw.githubusercontent.com/Kabut27/Kabuti-Autoscript/main/ssh"

# Helper to download files safely (fail on HTTP errors)
download_file() {
    local dest=$1
    local url=$2
    if command -v curl &> /dev/null; then
        curl -fsSL -o "$dest" "$url"
    elif command -v wget &> /dev/null; then
        wget -q -O "$dest" "$url"
    else
        echo "Error: Neither curl nor wget is installed."
        exit 1
    fi
}

# Install menu
download_file /usr/local/bin/menu "$MENU_URL"
if [[ ! -s /usr/local/bin/menu ]] || ! head -n 1 /usr/local/bin/menu | grep -q '^#!/bin/bash'; then
    echo "ERROR: Downloaded menu.sh appears invalid!"
    exit 1
fi
chmod +x /usr/local/bin/menu

echo "Applying Kabuti Autoscript SSH configuration..."

SSHD_CONFIG="/etc/ssh/sshd_config"
BACKUP="/etc/ssh/sshd_config.backup.$(date +%F-%H%M%S)"

# Ensure sshd include directory and default banner file exist before validation
mkdir -p /etc/ssh/sshd_config.d
touch /etc/bannerssh
chmod 644 /etc/bannerssh

# Backup current SSH config
cp "$SSHD_CONFIG" "$BACKUP"

# Download Kabuti Autoscript SSH config
download_file "$SSHD_CONFIG" "$SSHD_URL"
chmod 600 "$SSHD_CONFIG"

# Validate SSH config
if ! sshd -t; then
    echo "ERROR: SSH configuration is invalid!"
    echo "Restoring previous configuration..."
    cp "$BACKUP" "$SSHD_CONFIG"
    chmod 600 "$SSHD_CONFIG"
    exit 1
fi

echo "SSH configuration validated."

# Restart SSH quietly and safely
restart_ssh() {
    if command -v systemctl >/dev/null 2>&1; then
        systemctl restart sshd 2>/dev/null \
        || systemctl restart ssh 2>/dev/null \
        || return 1
    elif command -v service >/dev/null 2>&1; then
        service sshd restart 2>/dev/null \
        || service ssh restart 2>/dev/null \
        || return 1
    elif command -v rc-service >/dev/null 2>&1; then
        rc-service sshd restart 2>/dev/null \
        || rc-service ssh restart 2>/dev/null \
        || return 1
    elif [ -x /etc/init.d/sshd ]; then
        /etc/init.d/sshd restart >/dev/null 2>&1
    elif [ -x /etc/init.d/ssh ]; then
        /etc/init.d/ssh restart >/dev/null 2>&1
    else
        return 1
    fi
}

if restart_ssh; then
    echo "SSH service restarted."
else
    echo "WARNING: SSH restart not supported on this system."
    echo "SSH config applied but service was not restarted automatically."
fi

# Run Kabuti Autoscript setup
bash /usr/local/bin/menu --install-setup

echo "Installation complete! ($(/usr/local/bin/menu --version 2>/dev/null || echo 'Kabuti Autoscript'))"
echo "Type 'menu' to start."
