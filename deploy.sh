#!/bin/sh
# HomeProxy Switch one-click deploy script (OpenWrt host, run as root).
#
# What it does:
#   1. obtains the project source (or uses the current checkout)
#   2. checks host prerequisites (HomeProxy + sing-box + Docker)
#   3. patches HomeProxy's generate_client.uc to expose Clash API on 127.0.0.1:9096
#   4. builds the image and (re)creates the container with host networking + host root mount
#
# Environment overrides:
#   APP_DIR=/opt/homeproxy-switch   deploy directory (mounted to /app in container)
#   HP_HTTP_PORT=8666               dashboard HTTP port
#   HP_NO_PATCH=1                   skip generate_client.uc patching
#   HP_REPO_URL=...                 git repository URL

set -eu

REPO_URL="${HP_REPO_URL:-https://github.com/lylc258/homeproxy-switch.git}"
APP_DIR="${APP_DIR:-/opt/homeproxy-switch}"
CONTAINER="${CONTAINER:-homeproxy-switch}"
IMAGE="${IMAGE:-homeproxy-switch:latest}"
PORT="${HP_HTTP_PORT:-8666}"
TIMEZONE="${TZ:-Asia/Shanghai}"
HP_NO_PATCH="${HP_NO_PATCH:-}"
UC_FILE="/etc/homeproxy/scripts/generate_client.uc"
UC_BACKUP="${UC_FILE}.orig-homeproxy-switch"

log() { printf '\033[32m[homeproxy-switch]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[homeproxy-switch]\033[0m %s\n' "$*" >&2; }
die() { printf '\033[31m[homeproxy-switch]\033[0m %s\n' "$*" >&2; exit 1; }

http_get() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsS -m 3 "$1"
  else
    wget -q -T 3 -O - "$1"
  fi
}

# ---------------------------------------------------------------------------
# 1. Source code
# ---------------------------------------------------------------------------
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd || true)
SRC_DIR=""
if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/app.py" ]; then
  SRC_DIR="$SCRIPT_DIR"
fi

if [ -z "$SRC_DIR" ]; then
  if [ -f "$APP_DIR/app.py" ]; then
    SRC_DIR="$APP_DIR"
  else
    log "Downloading source to $APP_DIR ..."
    mkdir -p "$(dirname "$APP_DIR")"
    if [ -e "$APP_DIR" ] && [ ! -f "$APP_DIR/app.py" ]; then
      die "$APP_DIR exists but does not contain app.py; remove it or set APP_DIR"
    fi
    if command -v git >/dev/null 2>&1; then
      git clone --depth 1 "$REPO_URL" "$APP_DIR" || die "git clone failed"
    elif command -v curl >/dev/null 2>&1 && command -v tar >/dev/null 2>&1; then
      TMP_TGZ="/tmp/homeproxy-switch.tar.gz"
      curl -fsSL "${REPO_URL%.git}/archive/refs/heads/main.tar.gz" -o "$TMP_TGZ" || die "download failed"
      TMP_DIR="/tmp/homeproxy-switch-extract"
      rm -rf "$TMP_DIR" && mkdir -p "$TMP_DIR"
      tar -xzf "$TMP_TGZ" -C "$TMP_DIR" || die "extract failed"
      FIRST_DIR=$(find "$TMP_DIR" -mindepth 1 -maxdepth 1 -type d | head -n 1)
      [ -n "$FIRST_DIR" ] || die "extract failed"
      mv "$FIRST_DIR" "$APP_DIR"
      rm -rf "$TMP_DIR" "$TMP_TGZ"
    else
      die "git (or curl + tar) is required to download the project"
    fi
    SRC_DIR="$APP_DIR"
  fi
fi

if [ "$SRC_DIR" != "$APP_DIR" ]; then
  log "Syncing source to $APP_DIR ..."
  mkdir -p "$APP_DIR"
  cp "$SRC_DIR/app.py" "$SRC_DIR/hp_core.py" "$SRC_DIR/collector.py" \
     "$SRC_DIR/Dockerfile" "$SRC_DIR/.dockerignore" "$APP_DIR/"
  rm -rf "$APP_DIR/dashboard"
  cp -R "$SRC_DIR/dashboard" "$APP_DIR/dashboard"
fi

# ---------------------------------------------------------------------------
# 2. Host prerequisites
# ---------------------------------------------------------------------------
log "Checking host prerequisites ..."
[ -f /etc/config/homeproxy ] || die "HomeProxy not found (/etc/config/homeproxy). Install and enable luci-app-homeproxy first."
[ -x /usr/bin/sing-box ] || die "sing-box not found (/usr/bin/sing-box). HomeProxy's sing-box core is required."
command -v docker >/dev/null 2>&1 || die "docker not found. Install dockerd / luci-app-dockerman first."
docker info >/dev/null 2>&1 || die "Docker daemon is not running"
command -v uci >/dev/null 2>&1 || die "uci not found (is this an OpenWrt host?)"
[ "$(id -u)" = "0" ] || die "please run as root"

if [ -f /etc/init.d/open-box ] || [ -d /opt/open-box ]; then
  warn "Open-Box appears to be installed; it conflicts with HomeProxy (firewall/DNS). Make sure it is stopped/removed."
fi

# ---------------------------------------------------------------------------
# 3. Ensure HomeProxy exposes Clash API on 127.0.0.1:9096
# ---------------------------------------------------------------------------
patch_homeproxy_clash_api() {
  [ "$HP_NO_PATCH" = "1" ] && { log "Skipping HomeProxy patch (HP_NO_PATCH=1)"; return 0; }

  ROUTING_MODE=$(uci -q get homeproxy.config.routing_mode || true)
  case "$ROUTING_MODE" in
    bypass_mainland_china|custom) ;;
    *) warn "homeproxy.config.routing_mode='$ROUTING_MODE'; HomeProxy only emits clash_api for bypass_mainland_china/custom." ;;
  esac

  [ -f "$UC_FILE" ] || die "generate_client.uc not found: $UC_FILE"
  if grep -q "external_controller" "$UC_FILE" && grep -q "127.0.0.1:9096" "$UC_FILE"; then
    log "HomeProxy Clash API already configured (127.0.0.1:9096)"
    return 0
  fi
  if grep -q "clash_api" "$UC_FILE"; then
    warn "$UC_FILE already contains a clash_api block not using 127.0.0.1:9096; skipping automatic patch."
    return 0
  fi

  log "Patching $UC_FILE to enable clash_api (127.0.0.1:9096) ..."
  [ -f "$UC_BACKUP" ] || cp -p "$UC_FILE" "$UC_BACKUP"
  TMP_FILE="${UC_FILE}.tmp.$$"
  if ! awk '
    {
      print
    }
    !done && $0 ~ /config\.experimental[[:space:]]*=[[:space:]]*\{/ {
      print "\t\tclash_api: {"
      print "\t\t\texternal_controller: \047127.0.0.1:9096\047,"
      print "\t\t\tsecret: \047\047"
      print "\t\t},"
      done = 1
    }
    END { if (!done) exit 3 }
  ' "$UC_FILE" > "$TMP_FILE"; then
    rm -f "$TMP_FILE"
    die "could not find experimental block in $UC_FILE (unsupported HomeProxy version)"
  fi
  cat "$TMP_FILE" > "$UC_FILE"
  rm -f "$TMP_FILE"

  log "Restarting HomeProxy ..."
  /etc/init.d/homeproxy restart >/dev/null 2>&1 || true
  i=0
  while [ "$i" -lt 20 ]; do
    if http_get "http://127.0.0.1:9096/version" >/dev/null 2>&1; then
      log "HomeProxy Clash API is up on 127.0.0.1:9096"
      return 0
    fi
    i=$((i + 1))
    sleep 1
  done
  warn "Clash API did not come up; restoring backup $UC_BACKUP"
  cp -p "$UC_BACKUP" "$UC_FILE"
  /etc/init.d/homeproxy restart >/dev/null 2>&1 || true
  die "HomeProxy Clash API verification failed. Check 'logread | grep homeproxy'."
}
patch_homeproxy_clash_api

# ---------------------------------------------------------------------------
# 4. Build + run
# ---------------------------------------------------------------------------
log "Building image $IMAGE ..."
docker build -t "$IMAGE" "$APP_DIR" || die "docker build failed"

log "Recreating container $CONTAINER ..."
docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
docker run -d --name "$CONTAINER" --restart unless-stopped \
  --network host --privileged --pid host \
  -v /:/host \
  -v "$APP_DIR:/app" \
  -e "TZ=$TIMEZONE" \
  -e "HP_HTTP_PORT=$PORT" \
  -e "HP_HOST_APP_PATH=$APP_DIR" \
  --label "hp.probe.port=$PORT" \
  --label "hp.probe.title=打开 HomeProxy Switch 面板" \
  "$IMAGE" >/dev/null || die "docker run failed"

i=0
while [ "$i" -lt 20 ]; do
  if http_get "http://127.0.0.1:$PORT/api/overview" >/dev/null 2>&1; then
    LAN_IP=$(uci -q get network.lan.ipaddr || true)
    [ -n "$LAN_IP" ] || LAN_IP=$(hostname -i 2>/dev/null | awk '{print $1}' || true)
    [ -n "$LAN_IP" ] || LAN_IP="<OpenWrt-IP>"
    log "Deployment complete."
    log "Dashboard: http://${LAN_IP}:${PORT}/"
    log "Logs:      docker logs -f $CONTAINER"
    exit 0
  fi
  i=$((i + 1))
  sleep 1
done

warn "Dashboard did not respond on port $PORT; recent container logs:"
docker logs --tail 50 "$CONTAINER" >&2 || true
die "deployment failed"
