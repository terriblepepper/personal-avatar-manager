#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "$(readlink -f -- "$0")")/.."
project=$PWD
case "${1:-}" in start|stop|status) action=$1 ;; *) echo '用法：sandbox/service.sh start|stop|status'; exit 2 ;; esac
source deploy/env.sh
avatar_require_yaml
python=$(realpath -ms -- "${AVATAR_PYTHON:-$project/.venv/bin/python}")
data=$(realpath -m -- "${AVATAR_DATA_DIR:-$project/data}")
root=$data/sandbox
[[ ! -L "$root" && "$(realpath -ms -- "${AVATAR_SANDBOX_DATA_DIR:-$root}")" == "$root" ]] ||
  { echo '沙箱数据目录必须为当前数据目录下的 sandbox' >&2; exit 1; }
if [[ "$action" == start && ( "${AVATAR_SANDBOX_MANAGED:-0}" != 1 || "${AVATAR_SANDBOX_ENABLED-1}" != 1 ) ]]; then exit 0; fi
if [[ "$action" != start && ! -d "$root" ]]; then echo 'OpenSandbox 已停止'; exit 0; fi
mkdir -p -m 700 -- "$root"
[[ -O "$root" && ! -L "$root/server.lock" && ! -L "$root/server.pid" ]] || exit 1
chmod 700 "$root"
exec 9>"$root/server.lock"
flock -x 9
cd "$root"
unit=''
state=inactive
unit_pid=0
if command -v systemd-run >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
  key=$(printf '%s' "$root" | sha256sum)
  unit="personal-avatar-sandbox-${key:0:16}.service"
  if [[ "$action" == start ]]; then state=$(avatar_prepare_unit "$unit"); fi
  unit_pid=$(systemctl --user show "$unit" --property=MainPID --value)
fi
pid=''
if [[ "$unit_pid" =~ ^[1-9][0-9]*$ ]]; then
  pid=$unit_pid
elif [[ -f server.pid ]]; then
  read -r pid < server.pid || true
fi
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
  avatar_native_tool "$python" >/dev/null || return 1
  "$python" - "${AVATAR_SANDBOX_URL:-http://127.0.0.1:8090}" <<'PY_HEALTH'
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
    if [[ "$unit_pid" =~ ^[1-9][0-9]*$ ]]; then
      owned || { echo '控制端单元不属于此项目' >&2; exit 1; }
      systemctl --user stop "$unit"
    elif owned; then
      kill -TERM "$pid"
      for _ in {1..50}; do owned || break; sleep .2; done
      if owned; then echo '控制端仍在运行' >&2; exit 1; fi
    fi
    rm -f -- "$root/server.pid" "$root/ready"
    ;;
  status)
    if owned; then
      controller_health || { echo "OpenSandbox 未就绪，PID=$pid" >&2; exit 1; }
      echo "OpenSandbox 正在运行，PID=$pid"
    else
      echo 'OpenSandbox 已停止'
    fi
    ;;
  start)
    python=$(avatar_native_tool "$python")
    if [[ -x "$root/venv/bin/python" ]]; then avatar_native_tool "$root/venv/bin/python" >/dev/null; fi
    prepare=("$python" "$project/scripts/prepare_sandbox.py" --mode)
    if owned; then
      mapfile -d '' -t running </proc/"$pid"/cmdline
      if [[ "${running[1]}" != "$project/sandbox/server.py" ]]; then
        echo '请等待在途沙箱结束，停止旧控制端后再启动。' >&2; exit 1
      fi
      echo "$pid" >server.pid
      "${prepare[@]}" validate
      controller_health || { echo '控制端健康检查失败' >&2; exit 1; }
      exit 0
    fi
    if [[ "$state" == active ]]; then echo 'OpenSandbox 单元正在运行，但无法确认控制端 PID。' >&2; exit 1; fi
    if controller_health >/dev/null 2>&1; then
      echo '托管地址已有其他健康控制端，请检查 AVATAR_SANDBOX_URL 和数据目录。' >&2
      exit 1
    fi
    if [[ -z "$unit" ]] && grep -Eq '^NoNewPrivs:[[:space:]]+1$' /proc/self/status; then
      echo '受限服务不能直接启动 FUSE 控制端，请先启动独立控制端或恢复用户 systemd。' >&2
      exit 1
    fi
    "${prepare[@]}" initialize
    [[ ! -L server.log && ! -L server.pid ]] || exit 1
    mkdir -p -m 700 -- "$root/tmp" "$root/cache"
    export TMPDIR="$root/tmp" XDG_CACHE_HOME="$root/cache"
    export AVATAR_SANDBOX_IMAGE=${AVATAR_SANDBOX_IMAGE-avatar-sandbox:2.0}
    export AVATAR_SANDBOX_STORAGE_MIB=${AVATAR_SANDBOX_STORAGE_MIB-5120}
    controller=$(avatar_native_tool "$root/venv/bin/python")
    command=("$controller" "$project/sandbox/server.py" --config "$root/config.toml")
    # Pass only controller settings and host runtime connections, never the application database or identity keys.
    variables=()
    for name in HOME USER LOGNAME PATH LANG LC_ALL XDG_RUNTIME_DIR TMPDIR XDG_CACHE_HOME LD_LIBRARY_PATH \
        DOCKER_HOST DOCKER_TLS_VERIFY DOCKER_CERT_PATH DOCKER_CONFIG SSL_CERT_FILE REQUESTS_CA_BUNDLE \
        http_proxy https_proxy no_proxy HTTP_PROXY HTTPS_PROXY NO_PROXY AVATAR_SANDBOX_IMAGE AVATAR_SANDBOX_STORAGE_MIB; do
      [[ ! -v "$name" ]] || variables+=("$name")
    done
    if [[ -n "$unit" ]]; then
      forward=()
      for name in "${variables[@]}"; do forward+=("--setenv=$name"); done
      systemd-run --user --collect --unit="$unit" --property=Type=exec --property=KillMode=mixed \
        --property=UMask=0077 --working-directory="$root" --property="StandardOutput=append:$root/server.log" \
        --property=StandardError=inherit "${forward[@]}" "${command[@]}" >/dev/null
      pid=$(systemctl --user show "$unit" --property=MainPID --value)
    else
      (
        while read -r name; do export -n "$name"; done < <(compgen -e)
        export "${variables[@]}"
        exec nohup "${command[@]}"
      ) >>server.log 2>&1 9>&- </dev/null &
      pid=$!
    fi
    echo "$pid" >server.pid
    for _ in {1..100}; do
      [[ "$pid" =~ ^[1-9][0-9]*$ ]] && kill -0 "$pid" 2>/dev/null || break
      if owned && controller_health >/dev/null 2>&1; then exit 0; fi
      sleep .2
    done
    if [[ -n "$unit" ]]; then systemctl --user stop "$unit" || true
    elif owned; then kill -TERM "$pid"; fi
    rm -f -- server.pid ready
    echo '控制端启动失败，请检查 data/sandbox/server.log' >&2; exit 1
    ;;
esac
