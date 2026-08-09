#!/bin/bash

# SwapManager - one-click system swap file manager for fnOS
# /cgi/ThirdParty/SwapManager/index.cgi/
#   GET  index.cgi/api/status        -> JSON status
#   POST index.cgi/api/enable        -> create + activate swap
#   POST index.cgi/api/disable       -> deactivate + delete swap
#   GET  index.cgi/...               -> static UI files

APPNAME="SwapManager"
WWW_DIR="/var/apps/${APPNAME}/target/www"
ETC_DIR="${TRIM_PKGETC:-/var/apps/${APPNAME}/etc}"
CONFIG_FILE="${ETC_DIR}/swap.conf"
FSTAB="/etc/fstab"
FSTAB_BEGIN="# SwapManager:swap-config-begin"
FSTAB_END="# SwapManager:swap-config-end"

URI_NO_QUERY="${REQUEST_URI%%\?*}"

# --------------------------------------------------------------- helpers
fail() {
  local escaped
  escaped=$(printf '%s' "$1" | sed 's/["\\]/\\&/g')
  echo "Content-Type: application/json; charset=utf-8"
  echo ""
  echo "{\"ok\": false, \"error\": \"${escaped}\"}"
  exit 0
}

ok_json() {
  echo "Content-Type: application/json; charset=utf-8"
  echo ""
  echo "{ \"ok\": true, $1 }"
  exit 0
}

load_config() {
  SIZE_MB=2048
  SWAP_PATH="/swapfile"
  AUTO_ENABLE=1
  [ -f "$CONFIG_FILE" ] && . "$CONFIG_FILE" 2>/dev/null
}

save_config() {
  mkdir -p "$ETC_DIR"
  printf 'size_mb=%s\npath=%s\nauto_enable=%s\n' "$SIZE_MB" "$SWAP_PATH" "$AUTO_ENABLE" > "$CONFIG_FILE"
}

valid_path() {
  local p="$1"
  [[ "$p" =~ ^/[A-Za-z0-9_./-]+$ ]] || return 1
  case "$p" in
    *".."*|*" "*) return 1 ;;
  esac
  return 0
}

body_num()  { sed -n "s/.*\"$1\"[[:space:]]*:[[:space:]]*\([0-9][0-9]*\).*/\1/p" <<< "$BODY" | head -n1; }
body_str()  { sed -n "s/.*\"$1\"[[:space:]]*:[[:space:]]*\"\([^\\\"]*\)\".*/\1/p" <<< "$BODY" | head -n1; }
body_bool() { sed -n "s/.*\"$1\"[[:space:]]*:[[:space:]]*\(true\|false\).*/\1/p" <<< "$BODY" | head -n1; }

is_swap_file() {
  local f="$1" m1 m2
  [ -f "$f" ] || return 1
  m1=$(dd if="$f" bs=1 skip=4086 count=10 2>/dev/null)
  m2=$(dd if="$f" bs=1 skip=4052 count=10 2>/dev/null)
  [ "$m1" = "SWAPSPACE2" ] || [ "$m2" = "SWAPSPACE1" ]
}

swapon_active() { grep -qwF "$1" /proc/swaps 2>/dev/null; }

fs_avail_kb() { df -P -k "$1" 2>/dev/null | awk 'END {print $4}'; }

fstab_managed() {
  [ -f "$FSTAB" ] && grep -qF "$FSTAB_BEGIN" "$FSTAB" 2>/dev/null
}

# $1 = "none" -> remove managed block, $1 = path -> replace block with entry
fstab_sync() {
  local path="$1" tmp
  [ -f "$FSTAB" ] || return 0
  cp -f "$FSTAB" "$FSTAB.swap-backup" 2>/dev/null
  tmp=$(mktemp)
  sed "/${FSTAB_BEGIN}/,/${FSTAB_END}/d" "$FSTAB" > "$tmp"
  if [ "$path" != "none" ]; then
    printf '%s\n' "$FSTAB_BEGIN" >> "$tmp"
    printf '%s none swap sw 0 0\n' "$path" >> "$tmp"
    printf '%s\n' "$FSTAB_END" >> "$tmp"
  fi
  cat "$tmp" > "$FSTAB"
  rm -f "$tmp"
}

swap_totals() {
  awk 'NR>1 {t+=$3; u+=$4} END {print t " " u}' /proc/swaps 2>/dev/null
}

# --------------------------------------------------------------- status
# 以实际 swap 文件为准返回大小；无文件时回落配置文件里的设定值
actual_size_mb() {
  local kb mb
  kb=$(awk -v p="$SWAP_PATH" '$1==p {print $3; exit}' /proc/swaps 2>/dev/null)
  if [ -n "$kb" ] && [ "$kb" -gt 0 ]; then
    echo $((kb / 1024)); return
  fi
  # 配置路径未启用；取当前活跃的任一文件型 swap（排除设备）
  kb=$(awk 'NR>1 && $1 ~ /^\// && $1 !~ /^\/dev/ {print $3; exit}' /proc/swaps 2>/dev/null)
  if [ -n "$kb" ] && [ "$kb" -gt 0 ]; then
    echo $((kb / 1024)); return
  fi
  if [ -f "$SWAP_PATH" ]; then
    mb=$(stat -c %s "$SWAP_PATH" 2>/dev/null)
    if [ -n "$mb" ] && [ "$mb" -gt 0 ]; then
      echo $((mb / 1048576)); return
    fi
  fi
  echo "$SIZE_MB"
}

route_status() {
  load_config
  SIZE_MB="$(actual_size_mb)"

  read -r TOT_SWAP USED_SWAP <<< "$(swap_totals)"
  TOT_SWAP=${TOT_SWAP:-0}
  USED_SWAP=${USED_SWAP:-0}

  MEMTOTAL=$(awk '/MemTotal/ {print $2}' /proc/meminfo)
  MEMAVAIL=$(awk '/MemAvailable/ {print $2}' /proc/meminfo)
  SWAPPINESS=$(cat /proc/sys/vm/swappiness 2>/dev/null || echo "-")

  if valid_path "$SWAP_PATH"; then
    DDIR="$(dirname "$SWAP_PATH")"
  else
    DDIR="/"
  fi
  DISK_AVAIL=$(fs_avail_kb "$DDIR"); DISK_AVAIL=${DISK_AVAIL:-0}

  OUR_ACTIVE=false; swapon_active "$SWAP_PATH" 2>/dev/null && OUR_ACTIVE=true
  ROOT=false; [ "$(id -u)" = "0" ] && ROOT=true
  [ -f "$SWAP_PATH" ] && FE=true || FE=false
  fstab_managed && FM=true || FM=false
  [ "$AUTO_ENABLE" = "1" ] && AE=1 || AE=0

  SWAPS_JSON=""
  {
    first=1
    while read -r n t s u p; do
      [ -z "$n" ] && continue
      if [ $first -eq 1 ]; then
        SWAPS_JSON="{\"name\":\"$n\",\"type\":\"$t\",\"size_kb\":$s,\"used_kb\":$u,\"prio\":$p}"
        first=0
      else
        SWAPS_JSON="$SWAPS_JSON,{\"name\":\"$n\",\"type\":\"$t\",\"size_kb\":$s,\"used_kb\":$u,\"prio\":$p}"
      fi
    done < <(awk 'NR>1 {print $1, $2, $3, $4, $5}' /proc/swaps 2>/dev/null)
  }

  ok_json "\"root\": $ROOT,
\"our_active\": $OUR_ACTIVE,
\"total_swap_kb\": $TOT_SWAP,
\"used_swap_kb\": $USED_SWAP,
\"total_mem_kb\": ${MEMTOTAL:-0},
\"avail_mem_kb\": ${MEMAVAIL:-0},
\"swappiness\": \"$SWAPPINESS\",
\"disk_avail_kb\": $DISK_AVAIL,
\"config\": { \"size_mb\": $SIZE_MB, \"path\": \"$SWAP_PATH\", \"auto_enable\": $AUTO_ENABLE, \"file_exists\": $FE },
\"fstab\": { \"managed\": $FM },
\"swaps\": [ $SWAPS_JSON ]"
}

# --------------------------------------------------------------- enable
route_enable() {
  local D FREE MSGS=""
  [ "$(id -u)" = "0" ] || fail "无 root 权限，无法操作系统 Swap"
  valid_path "$SWAP_PATH" || fail "路径无效: $SWAP_PATH"
  D="$(dirname "$SWAP_PATH")"

  FREE=$(fs_avail_kb "$D")
  if [ -n "$FREE" ] && [ "$FREE" -lt $(((SIZE_MB + 64) * 1024)) ]; then
    fail "磁盘空间不足：剩余 $((FREE / 1024)) MB，需要约 ${SIZE_MB} MB"
  fi

  if swapon_active "$SWAP_PATH"; then
    if ! swapoff "$SWAP_PATH" 2>/dev/null; then
      fail "旧 swap 停用失败: $(basename "$SWAP_PATH")"
    fi
    MSGS="旧 swap 已停用; "
  fi

  if [ -f "$SWAP_PATH" ]; then
    rm -f "$SWAP_PATH" || fail "无法删除旧文件 $SWAP_PATH"
    MSGS="${MSGS}旧文件已删除; "
  fi

  if fallocate -l "${SIZE_MB}M" "$SWAP_PATH" 2>/dev/null; then
    MSGS="${MSGS}已创建 ${SIZE_MB} MB 文件 (fallocate); "
  elif dd if=/dev/zero of="$SWAP_PATH" bs=1M count="$SIZE_MB" status=none 2>/dev/null; then
    MSGS="${MSGS}已创建 ${SIZE_MB} MB 文件 (dd); "
  else
    fail "创建 swap 文件失败: $SWAP_PATH"
  fi

  chmod 600 "$SWAP_PATH" || fail "设置文件权限失败"
  mkswap "$SWAP_PATH" >/dev/null 2>&1 || fail "格式化失败 (mkswap)"

  if ! swapon "$SWAP_PATH" 2>/dev/null; then
    fail "启用失败 (swapon)；文件可能位于不支持的格式（如 zfs/btrfs/overlay）上"
  fi
  MSGS="${MSGS}; 已启用"

  save_config
  if [ "$AUTO_ENABLE" = "1" ]; then
    fstab_sync "$SWAP_PATH"
    MSGS="${MSGS}; 已写入开机自启 (fstab)"
  else
    fstab_sync "none"
  fi

  ok_json "\"message\": \"${MSGS}\", \"config\": { \"size_mb\": $SIZE_MB, \"path\": \"$SWAP_PATH\", \"auto_enable\": $AUTO_ENABLE }"
}

# --------------------------------------------------------------- disable
route_disable() {
  local MSGS=""
  [ "$(id -u)" = "0" ] || fail "无 root 权限，无法操作系统 Swap"
  load_config
  PATH_IN="$(body_str path)"
  if [ -n "$PATH_IN" ] && valid_path "$PATH_IN"; then
    SWAP_PATH="$PATH_IN"
  fi

  if swapon_active "$SWAP_PATH"; then
    if swapoff "$SWAP_PATH" 2>/dev/null; then
      MSGS="已停用 swap; "
    elif swapoff -f "$SWAP_PATH" 2>/dev/null; then
      MSGS="已强制停用 swap; "
    else
      fail "停用失败: $SWAP_PATH（内存紧张，请先释放内存再试）"
    fi
  else
    MSGS="swap 未在运行; "
  fi

  if [ -f "$SWAP_PATH" ]; then
    if is_swap_file "$SWAP_PATH"; then
      rm -f "$SWAP_PATH" && MSGS="${MSGS}已删除文件; "
    else
      MSGS="${MSGS}文件不是 swap 文件，已保留"
    fi
  else
    MSGS="${MSGS}无文件可删除"
  fi

  fstab_sync "none"

  ok_json "\"message\": \"$MSGS\", \"deleted\": $([ -f "$SWAP_PATH" ] && echo false || echo true)"
}

# --------------------------------------------------------------- static
serve_static() {
  local rel="$1" target mime
  case "$rel" in
    ""|"/") rel="/index.html" ;;
  esac
  case "$rel" in
    *".."*|*"//"*) rel="" ;;
  esac
  target="${WWW_DIR}${rel}"
  if [ -z "$rel" ] || [ ! -f "$target" ]; then
    echo "Status: 404 Not Found"
    echo "Content-Type: text/plain; charset=utf-8"
    echo ""
    echo "404 Not Found"
    exit 0
  fi
  case "${target##*.}" in
    html|htm) mime="text/html; charset=utf-8" ;;
    css)      mime="text/css; charset=utf-8" ;;
    js)       mime="application/javascript; charset=utf-8" ;;
    png)      mime="image/png" ;;
    jpg|jpeg) mime="image/jpeg" ;;
    svg)      mime="image/svg+xml" ;;
    ico)      mime="image/x-icon" ;;
    *)        mime="application/octet-stream" ;;
  esac
  echo "Content-Type: $mime"
  echo ""
  cat "$target"
  exit 0
}

# ------------------------------------------------------------------ main
load_config

case "$URI_NO_QUERY" in
  *index.cgi/api/status)
    route_status
    ;;
  *index.cgi/api/enable)
    BODY="$(cat)"
    SZ_IN="$(body_num size_mb)"
    PATH_IN="$(body_str path)"
    AUTO_IN="$(body_bool auto_enable)"
    if [ -n "$SZ_IN" ] && [ "$SZ_IN" -ge 64 ] && [ "$SZ_IN" -le 524288 ] 2>/dev/null; then
      SIZE_MB="$SZ_IN"
    fi
    if [ -n "$PATH_IN" ] && valid_path "$PATH_IN"; then
      SWAP_PATH="$PATH_IN"
    fi
    if [ "$AUTO_IN" = "true" ]; then AUTO_ENABLE=1
    elif [ "$AUTO_IN" = "false" ]; then AUTO_ENABLE=0
    fi
    valid_path "$SWAP_PATH" || fail "路径无效: $SWAP_PATH"
    route_enable
    ;;
  *index.cgi/api/disable)
    BODY="$(cat)"
    route_disable
    ;;
  *)
    serve_static "${URI_NO_QUERY##*index.cgi}"
    ;;
esac