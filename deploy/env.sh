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
