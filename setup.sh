#!/usr/bin/env bash
set -Eeuo pipefail
trap 'echo "[Vizion V4] ERROR at line $LINENO: $BASH_COMMAND" >&2' ERR

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${OMEGA_INSTALL_DIR:-/opt/omega-panel}"
SERVICE_USER="${OMEGA_SERVICE_USER:-omega-panel}"
WITH_LXD=0
NONINTERACTIVE=0
NODE_ONLY=0

for arg in "$@"; do
  case "$arg" in
    --with-lxd) WITH_LXD=1 ;;
    --noninteractive|-y) NONINTERACTIVE=1 ;;
    --node-only) NODE_ONLY=1 ;;
    --service-user=*) SERVICE_USER="${arg#*=}" ;;
    --help)
      cat <<EOF
Vizion Panel V4 Stable installer

Usage: sudo bash setup.sh [--noninteractive] [--with-lxd] [--node-only]

Features:
  * Incus containers + Incus/QEMU virtual machines
  * KVM/libvirt/QEMU capability detection
  * Optional LXD snap compatibility install (only when safe)
  * Flask + Gunicorn panel, SQLite WAL, 24/7 systemd restart
  * Automatic guest OS update configuration
  * Configurable hostname, default: rgnodes-vps
EOF
      exit 0 ;;
  esac
done

if [[ "$(id -u)" -ne 0 ]]; then echo "Run as root: sudo bash setup.sh"; exit 1; fi
if ! command -v systemctl >/dev/null 2>&1; then echo "systemd is required for the 24/7 service mode."; exit 1; fi

. /etc/os-release
ID_FAMILY="${ID_LIKE:-$ID}"
install_apt() { apt-get update; DEBIAN_FRONTEND=noninteractive apt-get install -y "$@"; }
install_dnf() { dnf -y makecache; dnf -y install "$@"; }

if command -v apt-get >/dev/null 2>&1; then
  if [[ "${ID:-}" == "ubuntu" ]]; then install_apt software-properties-common; add-apt-repository -y universe >/dev/null 2>&1 || true; fi
  install_apt ca-certificates curl wget git jq python3 python3-venv python3-pip sudo openssl \
    cpu-checker qemu-kvm qemu-system-x86 qemu-utils cloud-image-utils \
    libvirt-daemon-system libvirt-clients \
    bridge-utils virtinst virt-manager socat openssh-client
  timeout 90 systemctl enable --now libvirtd 2>/dev/null || timeout 90 systemctl enable --now virtqemud 2>/dev/null || true
elif command -v dnf >/dev/null 2>&1; then
  install_dnf ca-certificates curl wget git jq python3 python3-pip sudo openssl \
    qemu-kvm qemu-img libvirt libvirt-daemon-config-network libvirt-client bridge-utils virt-install socat openssh-clients
  systemctl enable --now libvirtd 2>/dev/null || true
else
  echo "Supported package managers: apt-get or dnf."; exit 1
fi

# KVM is a capability, not a promise: nested/unprivileged hosts can legitimately lack /dev/kvm.
if command -v kvm-ok >/dev/null 2>&1; then
  echo "[Vizion V4] $(kvm-ok 2>&1 || true)"
fi

# Install/validate Incus without purging LXD/Incus packages. This avoids the V3 destructive conflict path.
if ! command -v incus >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    apt-get update
    if ! DEBIAN_FRONTEND=noninteractive apt-get install -y incus; then
      install -d -m 0755 /etc/apt/keyrings
      curl -fsSL https://pkgs.zabbly.com/key.asc -o /etc/apt/keyrings/zabbly.asc
      CODENAME="${VERSION_CODENAME:-$(lsb_release -sc)}"
      printf 'deb [signed-by=/etc/apt/keyrings/zabbly.asc] https://pkgs.zabbly.com/incus/stable %s main\n' "$CODENAME" >/etc/apt/sources.list.d/incus.list
      apt-get update
      DEBIAN_FRONTEND=noninteractive apt-get install -y incus
    fi
  else
    echo "Incus package is not available from this distro package manager."; exit 1
  fi
fi

systemctl enable --now incus 2>/dev/null || systemctl enable --now incus.service 2>/dev/null || true
if command -v incus >/dev/null 2>&1; then
  # Root normally reaches the socket right away; give it a moment instead of
  # asking the daemon something it is not ready for yet.
  echo "[Vizion V4] Waiting for the Incus daemon (max 30s)…"
  for _ in 1 2 3 4 5 6; do
    timeout 5 incus info >/dev/null 2>&1 && break
    sleep 1
  done
  if ! timeout 5 incus info >/dev/null 2>&1; then
    # `incus admin init` is the step that silently hangs an unattended update:
    # it can wait on stdin or on a daemon that never comes up. Close stdin and
    # cap the runtime so the update always continues within about two minutes.
    echo "[Vizion V4] Initializing Incus storage and network (max 60s)…"
    timeout 60 incus admin init --auto </dev/null >/dev/null 2>&1 \
      || timeout 60 incus admin init --minimal </dev/null >/dev/null 2>&1 \
      || echo "[Vizion V4] WARNING: Incus is not initialized; run 'sudo incus admin init --auto' manually." >&2
  fi
  echo "[Vizion V4] Incus step finished; continuing."
  timeout 15 incus config set images.auto_update_cached true </dev/null >/dev/null 2>&1 || true
  timeout 15 incus config set images.auto_update_interval 6 </dev/null >/dev/null 2>&1 || true
fi

# Optional LXD compatibility. Never purge Incus/LXC packages to make this happen.
if [[ "$WITH_LXD" -eq 1 ]]; then
  if ! command -v snap >/dev/null 2>&1 && command -v apt-get >/dev/null 2>&1; then install_apt snapd; systemctl enable --now snapd.socket 2>/dev/null || true; sleep 2; fi
  if command -v lxd >/dev/null 2>&1; then
    echo "[Vizion V4] LXD already present: $(lxd --version 2>/dev/null || true)"
  elif command -v snap >/dev/null 2>&1; then
    snap install lxd
    lxd init --auto || true
  else
    echo "[Vizion V4] snap not found; LXD was not installed. Incus remains the supported primary backend."
  fi
fi

# Copy the clean release into a stable service path.
mkdir -p "$INSTALL_DIR"
if [[ "$APP_DIR" != "$INSTALL_DIR" ]]; then cp -a "$APP_DIR"/. "$INSTALL_DIR"/; fi
# Stale bytecode copied from a checkout can shadow freshly installed modules
# and a leftover virtualenv from another host is never reused here.
find "$INSTALL_DIR" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
if [[ "$APP_DIR" != "$INSTALL_DIR" ]]; then rm -rf "$INSTALL_DIR/.venv" 2>/dev/null || true; fi
chmod +x "$INSTALL_DIR"/scripts/*.sh "$INSTALL_DIR/vizion.sh" 2>/dev/null || true

# Service account + directories.
id "$SERVICE_USER" >/dev/null 2>&1 || useradd --system --create-home --home-dir /var/lib/omega-panel --shell /usr/sbin/nologin "$SERVICE_USER"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0750 /var/lib/omega-panel /etc/omega-panel

# Give both the interactive operator and service account access where appropriate.
PRIMARY_USER="${SUDO_USER:-}"
for u in "$PRIMARY_USER" "$SERVICE_USER"; do
  [[ -n "$u" ]] || continue
  usermod -aG kvm "$u" 2>/dev/null || true
  usermod -aG libvirt "$u" 2>/dev/null || true
  usermod -aG lxd "$u" 2>/dev/null || true
  usermod -aG incus-admin "$u" 2>/dev/null || true
  usermod -aG incus "$u" 2>/dev/null || true
  usermod -aG incus-admin "$u" 2>/dev/null || true
done

# Incus native access for service user when possible.
if command -v incus >/dev/null 2>&1; then
  usermod -aG incus-admin "$SERVICE_USER" 2>/dev/null || true
  usermod -aG incus "$SERVICE_USER" 2>/dev/null || true
fi

# A systemd unit keeps the supplementary groups it started with, so a panel that
# was already running before the usermod above can still be locked out of the
# Incus socket - which is what made status and reinstall report "unknown".
# Restart the services here so they pick up incus-admin/incus/kvm.
restart_if_installed() {
  local unit="$1"
  [[ -f "/etc/systemd/system/${unit}" ]] || return 0
  systemctl restart "$unit" 2>/dev/null || true
}
restart_if_installed omega-panel.service
restart_if_installed omega-node.service
restart_if_installed omega-jobs.service
restart_if_installed omega-bot.service

# Python virtualenv. Use the distro Python rather than downloading old interpreters.
PYTHON_BIN="$(command -v python3)"
"$PYTHON_BIN" -m venv "$INSTALL_DIR/venv"
"$INSTALL_DIR/venv/bin/python" -m pip install --upgrade pip wheel >/dev/null
"$INSTALL_DIR/venv/bin/pip" install --no-cache-dir -r "$INSTALL_DIR/requirements.txt"

# Initialize the panel database and the first admin account. The panel resolves
# database.db from its working directory, so this runs inside $INSTALL_DIR -
# the same directory omega-panel.service uses.
export PYTHONPATH="$INSTALL_DIR"
( cd "$INSTALL_DIR" && "$INSTALL_DIR/venv/bin/python" - <<'PY'
import os
import sys

# This step must never abort an update: a missing admin or an unreadable
# database prints a warning, the operator can still finish the upgrade.
try:
    from app import (init_db, migrate_nodes, get_db, ensure_default_admin,
                     DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD, DEFAULT_ADMIN_EMAIL)

    init_db()
    migrate_nodes()

    # admin / admin / admin@gmail.com is the documented default. The helper only
    # creates a missing admin and never resets a password that was changed.
    created = ensure_default_admin()
    username = os.environ.get('OMEGA_ADMIN_USER') or DEFAULT_ADMIN_USERNAME
    password = os.environ.get('OMEGA_ADMIN_PASSWORD') or DEFAULT_ADMIN_PASSWORD
    email = (os.environ.get('OMEGA_ADMIN_EMAIL') or DEFAULT_ADMIN_EMAIL).strip().lower()

    # One connection for both reads and the local-node seed: closing it between
    # them raised "Cannot operate on a closed database" and failed the update.
    conn = get_db()
    try:
        admin = conn.execute(
            "SELECT username,email FROM users WHERE is_admin=1 ORDER BY id LIMIT 1").fetchone()
        if admin:
            print(f"[Vizion V4] Admin account: {admin['username']} <{admin['email']}>")
        else:
            print('[Vizion V4] WARNING: no admin account exists; check the panel database permissions.')
        local = conn.execute("SELECT id FROM nodes WHERE is_local=1 LIMIT 1").fetchone()
        if not local:
            conn.execute(
                "INSERT INTO nodes(name,hostname,node_url,api_key,is_local,status) VALUES(?,?,?,?,1,'online')",
                (os.environ.get('OMEGA_HOSTNAME', 'rgnodes-vps'), '127.0.0.1', '', ''),
            )
            conn.commit()
    finally:
        conn.close()

    if created:
        credentials_file = '/var/lib/omega-panel/first_admin_credentials.txt'
        os.makedirs(os.path.dirname(credentials_file), exist_ok=True)
        with open(credentials_file, 'w', encoding='utf-8') as fh:
            fh.write(f"username: {username}\npassword: {password}\nemail: {email}\n")
        os.chmod(credentials_file, 0o600)
        print(f"[Vizion V4] First admin created: {username} / {password} / {email}")
        print(f"[Vizion V4] Credentials file: {credentials_file}")
except Exception as exc:
    print(f"[Vizion V4] WARNING: admin/seed step skipped: {exc}")
    sys.exit(0)
PY
)
chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR" /var/lib/omega-panel
chown "$SERVICE_USER:$SERVICE_USER" /etc/omega-panel/secret /etc/omega-panel/node-token 2>/dev/null || true
chmod 0640 /etc/omega-panel/secret /etc/omega-panel/node-token 2>/dev/null || true
chmod 0750 /var/lib/omega-panel
chmod 0640 /etc/omega-panel/secret /etc/omega-panel/node-token 2>/dev/null || true
chmod 0600 /var/lib/omega-panel/first_admin_credentials.txt 2>/dev/null || true
cat > /etc/omega-panel/omega.env <<ENV
OMEGA_HOSTNAME=${OMEGA_HOSTNAME:-rgnodes-vps}
OMEGA_BIND=${OMEGA_BIND:-0.0.0.0}
OMEGA_PORT=${OMEGA_PORT:-5000}
OMEGA_SECRET_FILE=/etc/omega-panel/secret
OMEGA_NODE_TOKEN_FILE=/etc/omega-panel/node-token
OMEGA_DATA_DIR=/var/lib/omega-panel
OMEGA_DB=/var/lib/omega-panel/omega.db
OMEGA_TIMEZONE=${OMEGA_TIMEZONE:-Asia/Dhaka}
ENV
chown root:$SERVICE_USER /etc/omega-panel/omega.env
chmod 0640 /etc/omega-panel/omega.env

# Install services and reload systemd.
# The unit files are named vizion-* in the repo, but they are still installed
# under the original unit names: renaming a live unit would leave the old one
# enabled next to the new one and break `systemctl restart omega-panel`.
install -m 0644 "$INSTALL_DIR/systemd/vizion-panel.service" /etc/systemd/system/omega-panel.service
install -m 0644 "$INSTALL_DIR/systemd/vizion-node.service" /etc/systemd/system/omega-node.service
install -m 0644 "$INSTALL_DIR/systemd/vizion-jobs.service" /etc/systemd/system/omega-jobs.service
# Discord bot + background workers. The unit is written inline so a missing
# systemd/vizion-bot.service file in the checkout can never abort the install.
if [[ -f "$INSTALL_DIR/bot_runner.py" ]]; then
cat > /etc/systemd/system/omega-bot.service <<UNIT
[Unit]
Description=Vizion Panel Discord bot and background workers
After=network-online.target incus.service omega-panel.service
Wants=network-online.target

[Service]
Type=simple
User=${SERVICE_USER}
Group=${SERVICE_USER}
WorkingDirectory=${INSTALL_DIR}
Environment=PYTHONPATH=${INSTALL_DIR}
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=-/etc/omega-panel/omega.env
ExecStart=${INSTALL_DIR}/venv/bin/python ${INSTALL_DIR}/bot_runner.py
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ReadWritePaths=/var/lib/omega-panel /etc/omega-panel

[Install]
WantedBy=multi-user.target
UNIT
chmod 0644 /etc/systemd/system/omega-bot.service
else
  echo "[Vizion] WARNING: bot_runner.py is missing, Discord bot service skipped. Push bot_runner.py to the repo and run --update." >&2
fi
install -m 0644 "$INSTALL_DIR/systemd/vizion-watchdog.service" /etc/systemd/system/omega-watchdog.service
install -m 0644 "$INSTALL_DIR/systemd/vizion-watchdog.timer" /etc/systemd/system/omega-watchdog.timer
install -m 0644 "$INSTALL_DIR/systemd/vizion-image-refresh.service" /etc/systemd/system/omega-image-refresh.service
install -m 0644 "$INSTALL_DIR/systemd/vizion-image-refresh.timer" /etc/systemd/system/omega-image-refresh.timer
systemctl daemon-reload
systemctl enable --now omega-panel.service
systemctl enable --now omega-node.service
systemctl enable --now omega-jobs.service
if [[ -f /etc/systemd/system/omega-bot.service ]]; then
  systemctl enable omega-bot.service || true
  systemctl restart omega-bot.service || true
fi
systemctl enable --now omega-watchdog.timer
systemctl enable --now omega-image-refresh.timer

# Prove the panel account can actually talk to Incus; without this it silently
# reports every VPS as "unknown" and nothing can be started or reinstalled.
if command -v incus >/dev/null 2>&1; then
  if timeout 20 runuser -u "$SERVICE_USER" -- incus list >/dev/null 2>&1; then
    echo "[Vizion V4] Incus socket reachable for ${SERVICE_USER}."
  else
    echo "[Vizion V4] WARNING: ${SERVICE_USER} cannot run 'incus list'." >&2
    echo "[Vizion V4]   VPS status will show 'unknown'. Fix with:" >&2
    echo "[Vizion V4]   usermod -aG incus-admin ${SERVICE_USER} && systemctl restart incus omega-panel" >&2
  fi
fi

if [[ "$NODE_ONLY" -eq 0 ]]; then
  echo
  echo "=============================================="
  echo " Vizion Panel V4 Stable - installed"
  echo " Hostname: ${OMEGA_HOSTNAME:-rgnodes-vps}"
  echo " Panel: http://127.0.0.1:${OMEGA_PORT:-5000}"
  echo " Login: admin / admin (change after the first login)"
  echo " Menu: sudo bash vizion.sh"
  echo " Install path: $INSTALL_DIR"
  echo " Primary backend: Incus (containers + QEMU VMs)"
  echo " KVM/libvirt/QEMU: capability detected above"
  echo " 24/7: systemd Restart=always + watchdog timer"
  echo "=============================================="
fi
