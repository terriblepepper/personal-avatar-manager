#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$(readlink -f -- "$0")")"
umask 077
source deploy/env.sh
avatar_require_yaml
python="${AVATAR_PYTHON:-$PWD/.venv/bin/python}"
[[ -x "$python" ]] || { echo '缺少平台 Python，请先安装发布 wheel 或执行 uv sync --locked。' >&2; exit 1; }

python=$(avatar_native_tool "$python")

pg_start() (
  local home="${AVATAR_PG_HOME:-$HOME/.local/pgsql-16}"
  local bin="$home/usr/lib/postgresql/16/bin"
  local data="$AVATAR_DATA_DIR/pgsql"
  [[ -d "$data" ]] || return 0
  [[ -x "$bin/pg_ctl" ]] || { echo '存在自管 PostgreSQL 数据目录，但找不到 pg_ctl，请检查 AVATAR_PG_HOME。' >&2; return 1; }
  avatar_native_tool "$bin/pg_ctl" >/dev/null
  local log="$AVATAR_DATA_DIR/pgsql.startup.log"
  export LD_LIBRARY_PATH="$home/usr/lib/$(uname -m)-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  exec 8>"$AVATAR_DATA_DIR/pgsql.start.lock"
  flock -x 8
  local -a start=("$bin/pg_ctl" -D "$data" -l "$log" -w start)
  if command -v systemd-run >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
    local key unit state
    key=$(printf '%s' "$(realpath -- "$data")" | sha256sum)
    unit="personal-avatar-postgres-${key:0:16}.service"
    state=$(avatar_prepare_unit "$unit")
    "$bin/pg_ctl" -D "$data" status >/dev/null 2>&1 && return 0
    if [[ "$state" == active ]]; then echo 'PostgreSQL 单元正在运行，但数据目录未就绪。' >&2; return 1; fi
    systemd-run --user --collect --unit="$unit" \
      --property=Type=forking --property=KillMode=mixed --property=KillSignal=SIGINT \
      --property=UMask=0077 --working-directory="$PWD" --setenv="LD_LIBRARY_PATH=$LD_LIBRARY_PATH" \
      "${start[@]}"
  else
    "$bin/pg_ctl" -D "$data" status >/dev/null 2>&1 && return 0
    # The database daemon must not retain the provisioning lock.
    "${start[@]}" 8>&-
  fi
)

check_sandbox() {
  ./sandbox/service.sh start
  "$python" scripts/prepare_sandbox.py --mode check
}

prepare() {
  pg_start
  ./redis/service.sh start
  ./kafka/service.sh start
  local enabled=0
  if [[ "${AVATAR_SANDBOX_MANAGED:-0}" == 1 || -n "${AVATAR_SANDBOX_URL:-}" ]]; then enabled=1; fi
  if [[ "${AVATAR_SANDBOX_ENABLED-$enabled}" == 1 ]]; then check_sandbox; fi
}

case "${1:-}" in
  --check-sandbox) check_sandbox; exit ;;
  --prepare) prepare; exit ;;
  --serve) ;;
  '') prepare ;;
  *) echo '用法：./run.sh [--prepare|--serve|--check-sandbox]' >&2; exit 2 ;;
esac
exec "$python" -m uvicorn avatar.api.app:create_app --factory \
  --host "${AVATAR_HOST:-0.0.0.0}" --port "${AVATAR_PORT:-18080}" \
  --loop asyncio --workers 1 --no-proxy-headers --no-access-log
