#!/usr/bin/env bash
# Manage the user service or a project-owned local process.
set -euo pipefail
cd -- "$(dirname -- "$(readlink -f -- "$0")")"
umask 077
action="${1:---help}"
usage='用法：./service.sh start|restart|stop|install|check-sandbox'
[[ $# -le 1 ]] || { echo "$usage" >&2; exit 2; }
case "$action" in
  -h|--help) echo "$usage"; exit 0 ;;
  start|restart|stop|install|check-sandbox) ;;
  *) echo "$usage" >&2; exit 2 ;;
esac
source deploy/env.sh
service="${AVATAR_SERVICE_UNIT:-personal-avatar.service}"
[[ "$service" =~ ^personal-avatar(-[a-zA-Z0-9_-]+)?\.service$ ]] || { echo 'AVATAR_SERVICE_UNIT 名称无效。' >&2; exit 2; }
service_file="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$service"
python="${AVATAR_PYTHON:-$PWD/.venv/bin/python}"
if [[ "$action" != stop && ! -x "$python" ]]; then
  if [[ -z "${AVATAR_PYTHON:-}" && -f uv.lock ]]; then
    uv=$(avatar_native_tool uv)
    "$uv" sync --locked
  else
    echo '缺少平台 Python，请先安装发布 wheel 或配置 AVATAR_PYTHON。' >&2; exit 1
  fi
fi
if [[ "$action" != stop ]]; then
  if [[ ${AVATAR_ENV_YAML_PENDING:-0} == 1 ]]; then source deploy/env.sh; fi
  avatar_require_yaml
  python=$(avatar_native_tool "$python")
fi
if [[ "$action" == check-sandbox ]]; then exec ./run.sh --check-sandbox; fi

owned_process() {
  [[ "$1" =~ ^[1-9][0-9]*$ && -O /proc/$1 ]] &&
    [[ "$(readlink /proc/"$1"/cwd 2>/dev/null)" == "$PWD" ]] || return 1
  local -a process_args
  mapfile -d '' -t process_args 2>/dev/null < /proc/"$1"/cmdline || return 1
  [[ "${process_args[1]:-}" == -m && "${process_args[2]:-}" == uvicorn &&
     "${process_args[3]:-}" == avatar.api.app:create_app ]]
}

stop_local() {
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || { echo 'PID 文件无效。' >&2; return 1; }
  if kill -0 "$pid" 2>/dev/null; then
    owned_process "$pid" || { echo 'PID 与本项目进程不匹配，拒绝终止。' >&2; return 1; }
    kill -TERM "$pid"
    for attempt in {1..100}; do owned_process "$pid" || break; sleep .2; done
    if owned_process "$pid"; then echo '进程尚未退出，请检查日志。' >&2; return 1; fi
  fi
  rm -f data/avatar.pid
  pid=''
}

mkdir -p data
exec 9>data/process.lock
flock -x 9
pid=''
if [[ -f data/avatar.pid ]]; then read -r pid <data/avatar.pid || true; fi

if [[ -f "$service_file" ]] && ! grep -Fxq -- "WorkingDirectory=$PWD" "$service_file"; then
  echo '此用户服务已关联其他目录，请选择独立的 AVATAR_SERVICE_UNIT。' >&2; exit 1
fi

if [[ "$action" == install ]]; then
  if [[ "$PWD" == *'%'* || "$PWD" == *'"'* || "$PWD" == *'$'* || "$PWD" == *'\'* || "$PWD" =~ [[:cntrl:]] || "$PWD" == *' ' ]]; then
    echo 'systemd 安装路径不能包含 %、$、双引号、反斜杠、控制字符或末尾空格。' >&2; exit 1
  fi
  systemctl --user show-environment >/dev/null || { echo '用户级 systemd 不可用。' >&2; exit 1; }
  mkdir -p -- "$(dirname -- "$service_file")"
  unit_tmp=$(mktemp -- "$service_file.XXXXXXXX")
  trap 'rm -f -- "$unit_tmp"' EXIT
  "$python" - "$PWD" "$unit_tmp" <<'PY'
from pathlib import Path
import sys
project, output = sys.argv[1:]
Path(output).write_text(Path('deploy/personal-avatar.service.in').read_text().replace('@PROJECT_DIR@', project))
PY
  already_active=0
  if [[ -f "$service_file" ]] && systemctl --user is-active --quiet "$service"; then already_active=1; fi
  if [[ -f data/avatar.pid ]]; then stop_local; fi
  mv -f -- "$unit_tmp" "$service_file"
  systemctl --user daemon-reload
  systemctl --user enable "$service"
  if (( already_active )); then
    echo '服务单元已安装。当前进程仍在运行，执行 ./service.sh restart 应用配置。'
    exit 0
  fi
  action=start
fi

if [[ -f "$service_file" ]]; then
  systemctl --user "$action" "$service"
  [[ "$action" != stop ]] || { echo 'systemd 服务已停止。'; exit 0; }
else
  if [[ "$action" == stop || "$action" == restart ]] && [[ -f data/avatar.pid ]]; then stop_local; fi
  if [[ "$action" == stop ]]; then echo '系统已停止。'; exit 0; fi
  if [[ -f data/avatar.pid ]] && ! owned_process "$pid"; then
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] && ! kill -0 "$pid" 2>/dev/null || { echo 'PID 与本项目进程不匹配。' >&2; exit 1; }
    rm -f data/avatar.pid
    pid=''
  fi
  if [[ -z "$pid" ]]; then
    ./run.sh --prepare 9>&-
    nohup ./run.sh --serve >>data/server.log 2>&1 9>&- </dev/null &
    pid=$!
    echo "$pid" >data/avatar.pid
  fi
fi
owns_listener() {
  "$python" - "$1" "${AVATAR_PORT:-18080}" <<'PY'
import sys
import psutil
try:
    sockets = psutil.Process(int(sys.argv[1])).net_connections(kind='tcp')
    ready = any(s.status == psutil.CONN_LISTEN and s.laddr.port == int(sys.argv[2]) for s in sockets)
except (psutil.NoSuchProcess, psutil.AccessDenied):
    ready = False
sys.exit(0 if ready else 1)
PY
}

# The first import in a fresh uv environment can compile modules before opening the port.
deadline=$((SECONDS + 120))
while (( SECONDS < deadline )); do
  if [[ -f "$service_file" ]]; then
    if [[ $(systemctl --user show "$service" --property=ActiveState --value) == failed ]]; then
      echo "服务启动失败，请检查 journalctl --user -u $service。" >&2; exit 1
    fi
    pid=$(systemctl --user show "$service" --property=MainPID --value)
  elif ! kill -0 "$pid" 2>/dev/null; then
    rm -f data/avatar.pid
    echo '应用进程已退出，请检查 data/server.log。' >&2; exit 1
  fi
  if owned_process "$pid" && owns_listener "$pid" &&
     curl -fsS --max-time 2 "http://127.0.0.1:${AVATAR_PORT:-18080}/api/health" >/dev/null 2>&1; then
    echo "系统已启动：${AVATAR_PUBLIC_URL:-http://127.0.0.1:${AVATAR_PORT:-18080}}"
    exit 0
  fi
  sleep 1
done
echo "启动未通过健康检查，请检查 journalctl --user -u $service 或 data/server.log。" >&2
exit 1
