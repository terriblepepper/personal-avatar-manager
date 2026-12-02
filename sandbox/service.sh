#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "$(readlink -f -- "$0")")/.."
project=$PWD
case "${1:-}" in start|stop|status) action=$1 ;; *) echo '用法：sandbox/service.sh start|stop|status'; exit 2 ;; esac
if [[ -f .env ]]; then set -a; source .env; set +a; fi
data=$(realpath -m -- "${AVATAR_DATA_DIR:-$project/data}")
root=$data/sandbox
[[ ! -L "$root" && "$(realpath -ms -- "${AVATAR_SANDBOX_DATA_DIR:-$root}")" == "$root" ]] ||
  { echo '沙箱数据目录必须为当前数据目录下的 sandbox' >&2; exit 1; }
if [[ "$action" == start && ( "${AVATAR_SANDBOX_MANAGED:-0}" != 1 || "${AVATAR_SANDBOX_ENABLED:-1}" == 0 ) ]]; then exit 0; fi
if [[ "$action" != start && ! -d "$root" ]]; then echo 'OpenSandbox 已停止'; exit 0; fi
mkdir -p -m 700 -- "$root"
[[ -O "$root" && ! -L "$root/server.lock" ]] || exit 1
chmod 700 "$root"
exec 9>"$root/server.lock"
flock -x 9
cd "$root"
pid=''
if [[ -f server.pid ]]; then read -r pid < server.pid || true; fi
owned() {
  [[ "$pid" =~ ^[1-9][0-9]*$ && -O /proc/$pid && "$(readlink /proc/"$pid"/cwd)" == "$root" ]] || return 1
  local -a argv
  mapfile -d '' -t argv </proc/"$pid"/cmdline || return 1
  [[ ( "${argv[1]:-}" == "$root/venv/bin/opensandbox-server" || "${argv[1]:-}" == "$project/sandbox/server.py" ) && "${argv[2]:-}" == --config &&
     "${argv[3]:-}" == "$root/config.toml" ]]
}
if [[ "$pid" =~ ^[1-9][0-9]*$ ]] && kill -0 "$pid" 2>/dev/null && ! owned; then
  echo 'PID 与本项目控制端不匹配，请检查 server.pid' >&2; exit 1
fi
controller_health() {
  "$project/.venv/bin/python" - "${AVATAR_SANDBOX_URL:-http://127.0.0.1:8090}" <<'PY_HEALTH'
import http.client
import sys
from urllib.parse import urlsplit

url = urlsplit(sys.argv[1])
if url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port:
    sys.exit(1)
client = http.client.HTTPConnection(url.hostname, url.port, timeout=1)
try:
    client.request('GET', '/health')
    sys.exit(0 if client.getresponse().status == 200 else 1)
finally:
    client.close()
PY_HEALTH
}
case "$action" in
  stop)
    if owned; then
      kill -TERM "$pid"
      for _ in {1..50}; do owned || break; sleep .2; done
      if owned; then echo '控制端仍在运行' >&2; exit 1; fi
    fi
    rm -f -- "$root/server.pid" "$root/ready"
    ;;
  status)
    if owned; then echo "OpenSandbox 正在运行，PID=$pid"; else echo 'OpenSandbox 已停止'; fi
    ;;
  start)
    prepare=("$project/.venv/bin/python" "$project/scripts/prepare_sandbox.py" --mode)
    if owned; then
      mapfile -d '' -t running </proc/"$pid"/cmdline
      if [[ "${running[1]}" != "$project/sandbox/server.py" ]]; then
        echo '请等待在途沙箱结束，停止旧控制端后再启动。' >&2; exit 1
      fi
      "${prepare[@]}" validate; exit
    fi
    "${prepare[@]}" initialize
    [[ ! -L server.log && ! -L server.pid ]] || exit 1
    mkdir -p -m 700 -- "$root/tmp" "$root/cache"
    TMPDIR="$root/tmp" XDG_CACHE_HOME="$root/cache" nohup "$root/venv/bin/python" "$project/sandbox/server.py" --config "$root/config.toml" >>server.log 2>&1 9>&- </dev/null &
    pid=$!
    echo "$pid" >server.pid
    for _ in {1..100}; do
      kill -0 "$pid" 2>/dev/null || break
      if owned && controller_health >/dev/null 2>&1; then exit 0; fi
      sleep .2
    done
    if owned; then kill -TERM "$pid"; fi
    echo '控制端启动失败，请检查 data/sandbox/server.log' >&2; exit 1
    ;;
esac
