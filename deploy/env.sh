# Source from the deployment root. Keep explicit service settings, including empty values.
avatar_load_env() {
  local name
  local -A supplied=()
  while IFS= read -r name; do
    case "$name" in
      AVATAR_*|DATABASE_URL|WIT_*) supplied["$name"]=${!name} ;;
    esac
  done < <(compgen -e)
  set -a
  source ./.env
  set +a
  for name in "${!supplied[@]}"; do
    export "$name=${supplied[$name]}"
  done
}

if [[ ${AVATAR_ENV_ROOT:-} != "$PWD" && -f .env ]]; then
  avatar_load_env
fi
unset -f avatar_load_env
export AVATAR_ENV_ROOT="$PWD"
export AVATAR_DATA_DIR="${AVATAR_DATA_DIR:-$PWD/data}"
if [[ "$AVATAR_DATA_DIR" != /* ]]; then export AVATAR_DATA_DIR="$PWD/$AVATAR_DATA_DIR"; fi

# Snap and Flatpak export command shims into PATH, sometimes through directory symlinks.
avatar_packaged_path() {
  case "$1/" in
    /snap/*|/var/snap/*|/var/lib/snapd/*|/var/lib/flatpak/*|"${HOME:-/nonexistent}"/snap/*|"${HOME:-/nonexistent}"/.local/share/flatpak/*|"${XDG_DATA_HOME:-${HOME:-/nonexistent}/.local/share}"/flatpak/*) return 0 ;;
    *) return 1 ;;
  esac
}

avatar_clean_path() {
  local rest="${PATH:-}:" dir resolved
  local -a keep=()
  while [[ -n "$rest" ]]; do
    dir=${rest%%:*}
    rest=${rest#*:}
    resolved=$(/usr/bin/realpath -m -- "${dir:-.}") || return 1
    if ! avatar_packaged_path "$dir" && ! avatar_packaged_path "$resolved"; then keep+=("$dir"); fi
  done
  local IFS=:
  if (( ${#keep[@]} )); then export PATH="${keep[*]}"; else export PATH=/dev/null; fi
}

avatar_native_tool() {
  local tool=$1 path resolved
  local forward="^(#![[:space:]]*|[[:space:]]*((exec|command)[[:space:]]+([^#]*[[:space:]])?)?)"
  local launcher="[\"']?((/[^[:space:]]*/)?(snap|flatpak)([\"'[:space:]]|$)|/(snap|var/lib/(snapd|flatpak))/)"
  local -a paths=()
  if [[ "$tool" == uv && -n "${AVATAR_UV:-}" ]]; then
    paths=("$AVATAR_UV")
  elif [[ "$tool" == */* ]]; then
    paths=("$tool")
  elif [[ "$tool" == uv ]]; then
    mapfile -t paths < <(type -ap -- uv)
    paths+=("${HOME:-/nonexistent}/.local/bin/uv")
  else
    path=$(type -P -- "$tool") && paths=("$path")
  fi
  for path in "${paths[@]}"; do
    [[ -f "$path" && -x "$path" ]] || continue
    [[ "$path" == /* ]] || path="$PWD/$path"
    resolved=$(/usr/bin/realpath -e -- "$path") || return 1
    if avatar_packaged_path "$path" || avatar_packaged_path "$resolved" ||
       [[ "${resolved##*/}" == snap || "${resolved##*/}" == flatpak ]]; then continue; fi
    # Transition packages can install a native-looking script that forwards to a package launcher.
    if [[ "$(/usr/bin/head -c 2 -- "$resolved")" == '#!' ]] &&
       LC_ALL=C /usr/bin/grep -Eq "$forward$launcher" "$resolved"; then continue; fi
    printf '%s\n' "$path"
    return 0
  done
  echo "缺少原生工具或命中 Snap/Flatpak 启动器：$tool" >&2
  return 1
}

avatar_clean_path
unset -f avatar_clean_path
