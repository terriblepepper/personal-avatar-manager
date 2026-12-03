# Source from the deployment root. Keep explicit service settings, including empty values.
avatar_paths() {
  local name value
  export AVATAR_DATA_DIR="${AVATAR_DATA_DIR:-$PWD/data}"
  for name in AVATAR_DATA_DIR AVATAR_PYTHON AVATAR_UV AVATAR_SANDBOX_WHEELHOUSE; do
    value=${!name-}
    if [[ -n "$value" && "$value" != /* && ( "$value" == */* || "$name" == AVATAR_DATA_DIR || "$name" == AVATAR_SANDBOX_WHEELHOUSE ) ]]; then
      export "$name=$PWD/$value"
    fi
  done
}

avatar_config_names() {
  local name
  while IFS= read -r name; do
    case "$name" in
      AVATAR_ENV_*) ;;
      AVATAR_*|DATABASE_URL|WIT_*) printf '%s\n' "$name" ;;
    esac
  done < <(compgen -e)
}

avatar_load_env() {
  local revision=missing name digest old_flags=$-
  local -A supplied=()
  if [[ -f .env ]]; then revision=$(/usr/bin/sha256sum < .env) || return 1; fi
  if [[ ${AVATAR_ENV_ROOT:-} == "$PWD" && ${AVATAR_ENV_REVISION:-} == "$revision" ]]; then
    avatar_paths
    avatar_clean_path
    return
  fi
  # Forget unchanged file values before reloading, including keys removed from .env.
  while IFS= read -r name; do
    if [[ " ${AVATAR_ENV_IMPORTED:-}" == *" $name="* ]]; then
      digest=$(printf '%s' "${!name}" | /usr/bin/sha256sum)
      if [[ " $AVATAR_ENV_IMPORTED" == *" $name=${digest%% *} "* ]]; then
        unset "$name"
        continue
      fi
    fi
    supplied["$name"]=${!name}
  done < <(avatar_config_names)
  if [[ -v AVATAR_ENV_BASE_PATH && "${AVATAR_ENV_CLEAN_PATH:-}" == "$PATH" ]]; then PATH=$AVATAR_ENV_BASE_PATH; fi
  export AVATAR_ENV_BASE_PATH=$PATH
  if [[ -f .env ]]; then
    set -a
    source ./.env
    if [[ "$old_flags" != *a* ]]; then set +a; fi
  fi
  for name in "${!supplied[@]}"; do export "$name=${supplied[$name]}"; done
  avatar_paths
  AVATAR_ENV_IMPORTED=''
  while IFS= read -r name; do
    if [[ ! -v 'supplied[$name]' ]]; then
      digest=$(printf '%s' "${!name}" | /usr/bin/sha256sum)
      AVATAR_ENV_IMPORTED+="$name=${digest%% *} "
    fi
  done < <(avatar_config_names)
  avatar_clean_path
  export AVATAR_ENV_IMPORTED AVATAR_ENV_REVISION="$revision" AVATAR_ENV_ROOT="$PWD" AVATAR_ENV_CLEAN_PATH="$PATH"
}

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
    [[ "$path" == /* ]] || path="$AVATAR_ENV_ROOT/$path"
    [[ -f "$path" && -x "$path" ]] || continue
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

avatar_load_env
unset -f avatar_paths avatar_config_names avatar_load_env avatar_clean_path

# Called under the component lock. Wait for teardown before reusing a transient name.
avatar_prepare_unit() {
  local unit=$1 state
  state=$(systemctl --user show "$unit" --property=ActiveState --value) || return 1
  case "$state" in
    failed|deactivating)
      systemctl --user stop "$unit" || [[ $(systemctl --user show "$unit" --property=LoadState --value) == not-found ]] || return 1
      # --collect can unload the transient unit before reset-failed.
      systemctl --user reset-failed "$unit" 2>/dev/null || [[ $(systemctl --user show "$unit" --property=LoadState --value) == not-found ]] || return 1
      state=inactive ;;
    activating|reloading)
      systemctl --user start "$unit" || return 1
      state=active ;;
  esac
  printf '%s\n' "$state"
}
