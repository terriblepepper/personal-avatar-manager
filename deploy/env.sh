# Source from the deployment root. Keep explicit service settings, including empty values.
avatar_paths() {
  local name value
  export AVATAR_DATA_DIR="${AVATAR_DATA_DIR:-$PWD/data}"
  for name in AVATAR_DATA_DIR AVATAR_PYTHON AVATAR_UV AVATAR_CONFIG_FILE; do
    value=${!name-}
    if [[ "$name" == AVATAR_CONFIG_FILE && -v AVATAR_CONFIG_FILE && "$value" =~ ^[[:space:]]*$ ]]; then
      export AVATAR_CONFIG_FILE=''
      continue
    fi
    if [[ -n "$value" && "$value" != /* && ( "$value" == */* || "$name" == AVATAR_DATA_DIR || "$name" == AVATAR_CONFIG_FILE ) ]]; then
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

avatar_yaml_path() {
  if [[ -v AVATAR_CONFIG_FILE ]]; then
    [[ $AVATAR_CONFIG_FILE =~ ^[[:space:]]*$ ]] && return 0
    [[ -f "$AVATAR_CONFIG_FILE" ]] || {
      echo "AVATAR_CONFIG_FILE 须指向现有普通文件：$AVATAR_CONFIG_FILE" >&2
      return 1
    }
    printf '%s' "$AVATAR_CONFIG_FILE"
  elif [[ -e "$PWD/config.yaml" || -L "$PWD/config.yaml" ]]; then
    [[ -f "$PWD/config.yaml" ]] || { echo "config.yaml 须为普通文件" >&2; return 1; }
    printf '%s' "$PWD/config.yaml"
  fi
}

avatar_imported_value() {
  local name=$1 digest
  digest=$(printf '%s' "${!name}" | /usr/bin/sha256sum) || return 2
  [[ " ${AVATAR_ENV_IMPORTED:-} " == *" $name=${digest%% *} "* ]]
}

avatar_load_env() {
  local env_digest=missing cfg cfg_digest=missing revision name digest old_flags=$- python output line
  local -A supplied=()
  if [[ -f .env ]]; then env_digest=$(/usr/bin/sha256sum < .env) || return 1; fi
  # The hint can come from a previous .env. Re-resolve after applying the current file.
  cfg=$(avatar_yaml_path 2>/dev/null) || cfg=
  if [[ -n "$cfg" ]]; then cfg_digest=$(/usr/bin/sha256sum < "$cfg") || return 1; fi
  revision="$env_digest:$cfg:$cfg_digest:${AVATAR_CONFIG_FILE-<auto>}"
  if [[ ${AVATAR_ENV_ROOT:-} == "$PWD" && ${AVATAR_ENV_REVISION:-} == "$revision" &&
        ${AVATAR_ENV_YAML_PENDING:-0} == 0 ]]; then
    avatar_paths
    avatar_clean_path
    return
  fi
  while IFS= read -r name; do
    if avatar_imported_value "$name"; then
      unset "$name"
    else
      supplied["$name"]=${!name}
    fi
  done < <(avatar_config_names)
  if [[ -v AVATAR_ENV_BASE_PATH && "${AVATAR_ENV_CLEAN_PATH:-}" == "$PATH" ]]; then PATH=$AVATAR_ENV_BASE_PATH; fi
  export AVATAR_ENV_BASE_PATH=$PATH
  if [[ -f .env ]]; then
    set -a
    if ! source ./.env; then
      [[ "$old_flags" == *a* ]] || set +a
      return 1
    fi
    [[ "$old_flags" == *a* ]] || set +a
  fi
  for name in "${!supplied[@]}"; do export "$name=${supplied[$name]}"; done
  avatar_paths
  cfg=$(avatar_yaml_path) || return 1
  export AVATAR_ENV_YAML_PENDING=0
  if [[ -n "$cfg" ]]; then
    cfg_digest=$(/usr/bin/sha256sum < "$cfg") || return 1
    export AVATAR_ENV_YAML_PENDING=1
    for python in "${AVATAR_PYTHON:-}" "$PWD/.venv/bin/python" "$(command -v python3 || :)"; do
      [[ -n "$python" ]] || continue
      if [[ "$python" != */* ]]; then python=$(command -v -- "$python") || continue; fi
      [[ -x "$python" ]] && "$python" -c 'import yaml, pydantic, avatar.core.config' 2>/dev/null || continue
      output=$(AVATAR_CONFIG_FILE="$cfg" PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}" \
        "$python" -m avatar.core.config --export-shell) || return 1
      while IFS= read -r line; do
        [[ -n "$line" ]] || continue
        name=${line%%=*}
        [[ "$name" =~ ^AVATAR_[A-Z0-9_]+$ ]] || return 1
        if [[ ! -v $name ]]; then export "$line"; fi
      done <<< "$output"
      export AVATAR_ENV_YAML_PENDING=0
      break
    done
  else
    cfg_digest=missing
  fi
  AVATAR_ENV_IMPORTED=''
  while IFS= read -r name; do
    if [[ ! -v 'supplied[$name]' ]]; then
      digest=$(printf '%s' "${!name}" | /usr/bin/sha256sum)
      AVATAR_ENV_IMPORTED+="$name=${digest%% *} "
    fi
  done < <(avatar_config_names)
  avatar_clean_path
  revision="$env_digest:$cfg:$cfg_digest:${AVATAR_CONFIG_FILE-<auto>}"
  export AVATAR_ENV_IMPORTED AVATAR_ENV_REVISION="$revision" AVATAR_ENV_ROOT="$PWD" AVATAR_ENV_CLEAN_PATH="$PATH"
}

avatar_require_yaml() {
  if [[ ${AVATAR_ENV_YAML_PENDING:-0} == 1 ]]; then
    echo '配置 YAML 需要平台 Python（PyYAML 和 Pydantic），请先安装发布 wheel 或执行 uv sync --locked。' >&2
    return 1
  fi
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

# Only built-in public images go through the mirror; both sources use the same index digest.
avatar_docker_image() {
  local image=$1 repository digest mirror ref platform
  case "$(uname -m)" in
    x86_64) platform=linux/amd64 ;;
    aarch64) platform=linux/arm64 ;;
    *) echo 'Docker 仅支持 Linux AMD64 和 ARM64' >&2; return 1 ;;
  esac
  [[ "$image" =~ ^(python|apache/kafka):[^@/]+@(sha256:[0-9a-f]{64})$ ]] || return 1
  repository=${BASH_REMATCH[1]}
  digest=${BASH_REMATCH[2]}
  [[ "$repository" != python ]] || repository=library/python
  mirror="m.daocloud.io/docker.io/$repository@$digest"
  for ref in "$image" "$mirror"; do
    if [[ "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$ref" 2>/dev/null)" == "$platform" ]]; then
      echo "$ref"
      return 0
    fi
  done
  for ref in "$mirror" "$image"; do
    if docker pull --platform "$platform" "$ref" >&2 &&
       [[ "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$ref")" == "$platform" ]]; then
      echo "$ref"
      return 0
    fi
  done
  echo "无法拉取匹配 $platform 的固定镜像 $image" >&2
  return 1
}

avatar_load_env || return $?
unset -f avatar_paths avatar_config_names avatar_load_env avatar_clean_path avatar_yaml_path avatar_imported_value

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
