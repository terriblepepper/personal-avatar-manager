#!/usr/bin/env bash
# Manage only the Unix socket and Redis instance owned by this checkout.
set -eu
umask 077
action="${1:-}"
case "$action" in
  start|stop) ;;
  *) echo '用法：redis/service.sh start|stop' >&2; exit 2 ;;
esac
cd -- "$(dirname -- "$(readlink -f -- "$0")")/.."
source deploy/env.sh
if [[ "$action" == start && "${AVATAR_REDIS_SOCKET-redis/redis.sock}" != redis/redis.sock ]]; then exit 0; fi
cd redis
if [[ "$action" == start ]]; then
  python=$(avatar_native_tool "${AVATAR_PYTHON:-python3}") || { echo 'Redis 就绪检查需要原生 Python。' >&2; exit 1; }
fi
exec 8>redis.lock
flock -w 30 8 || { echo "Redis 等待服务锁超时" >&2; exit 1; }

wait_ready() {
  "$python" - <<'PING'
import socket
import time

deadline = time.monotonic() + 5
while time.monotonic() < deadline:
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(.5)
            client.connect('redis.sock')
            client.sendall(b'*1\r\n$4\r\nPING\r\n')
            with client.makefile('rb') as reply:
                if reply.readline(64) == b'+PONG\r\n':
                    break
    except OSError:
        pass
    time.sleep(.1)
else:
    raise SystemExit('Redis 未就绪：redis.sock 未返回 PONG，请检查服务日志。')
PING
}

if command -v systemd-run >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
  key="$(printf '%s' "$PWD" | sha256sum)"
  unit="personal-avatar-redis-${key:0:16}.service"
  state="$(systemctl --user show -p ActiveState --value "$unit" 2>/dev/null || true)"
  case "$state" in
    active|activating|reloading)
      if [[ "$action" == stop ]]; then systemctl --user stop "$unit"; else wait_ready; fi
      exit 0 ;;
    failed|deactivating)
      systemctl --user stop "$unit"
      # --collect can unload the transient unit as soon as stop completes.
      systemctl --user reset-failed "$unit" 2>/dev/null || true ;;
  esac
else
  unit=''
fi

native="$(command -v redis-server || true)"
if [[ -z "$native" && -x bin/redis-server ]]; then native="$PWD/bin/redis-server"; fi
if [[ -n "$native" && -r redis.pid ]] && read -r pid <redis.pid &&
   [[ "$pid" =~ ^[1-9][0-9]*$ && "$(readlink "/proc/$pid/cwd" || true)" == "$PWD" &&
      "$(readlink "/proc/$pid/exe" || true)" == "$(readlink -f "$native")" ]]; then
  if [[ "$action" == stop ]]; then
    kill -TERM "$pid"
    for attempt in {1..30}; do [[ -S redis.sock ]] || break; sleep 0.1; done
  else
    wait_ready
  fi
  exit 0
fi

[[ "$action" == start ]] || exit 0
# An operator-managed listener on the same socket takes precedence.
if [[ -S redis.sock ]] && "$python" -c 'import socket; s=socket.socket(socket.AF_UNIX); s.settimeout(.2); s.connect("redis.sock")' 2>/dev/null; then
  wait_ready
  echo '使用已有 Redis 套接字。'
  exit 0
fi
if [[ -z "$native" ]]; then
  command -v apt-get >/dev/null && command -v dpkg-deb >/dev/null || {
    echo 'Redis 缺少服务端，请安装 redis-server 或配置已有 Redis 的 Unix 套接字。' >&2
    exit 1
  }
  # Extract distribution packages as the service user; never install a system-wide daemon.
  stage="$(mktemp -d "$PWD/.redis-install.XXXXXXXX")"
  trap 'rm -rf -- "$stage"' EXIT
  (
    cd "$stage"
    apt-get -o Acquire::Retries=2 -o Acquire::http::Timeout=15 download redis-server redis-tools liblzf1 libjemalloc2
    mkdir unpacked
    for package in ./*.deb; do dpkg-deb -x "$package" unpacked; done
    mkdir bin lib
    for name in redis-server redis-cli; do install -m 0755 "unpacked/usr/bin/$name" "bin/$name"; done
    for library in liblzf.so.1 libjemalloc.so.2; do
      file="$(find unpacked -name "$library" -print -quit)"
      [[ -n "$file" && -f "$file" ]] || { echo "Redis 软件包缺少动态库 $library" >&2; exit 1; }
      install -m 0644 "$file" "lib/$library"
    done
    LD_LIBRARY_PATH="$PWD/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" bin/redis-server --version
  )
  mkdir -p bin lib
  for file in "$stage"/lib/*; do mv -f -- "$file" lib/; done
  mv -f -- "$stage/bin/redis-cli" bin/
  mv -f -- "$stage/bin/redis-server" bin/
  native="$PWD/bin/redis-server"
fi
native=$(avatar_native_tool "$native")
if [[ -d lib ]]; then export LD_LIBRARY_PATH="$PWD/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"; fi
if [[ -n "$unit" ]]; then
  systemd-run --user --unit="$unit" --collect --property=Type=exec --property=Restart=on-failure \
    --property="WorkingDirectory=$PWD" --property=UMask=0077 \
    --setenv="LD_LIBRARY_PATH=${LD_LIBRARY_PATH:-}" "$native" "$PWD/redis.conf" --daemonize no >/dev/null
else
  "$native" redis.conf --daemonize yes --pidfile "$PWD/redis.pid" --logfile redis.log 8>&-
fi
wait_ready
