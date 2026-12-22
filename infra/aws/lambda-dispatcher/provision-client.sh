# shellcheck shell=bash
# Sourced by infra/provision.sh on a disposable benchmark host.

prepare_release_client() {
  local client="${RESP_BENCH_CLIENT}" version="${RESP_BENCH_CLIENT_VERSION:-}" resolved
  local module="github.com/valkey-io/valkey-glide/go/v2"
  local dispatcher_dir="${REPO_DIR}/infra/aws/lambda-dispatcher"
  PYTHONPATH="${dispatcher_dir}" python -c \
    'import sys; from release_config import split_version; split_version(*sys.argv[1:])' "$client" "$version"

  case "$client" in
    ruby)
      env_add "export VALKEY_GLIDE_RUBY_VERSION=$version"
      ;;
    go)
      pkg_install golang -- golang-go
      (cd "${REPO_DIR}/go" && go get "${module}@${version}")
      ;;
    java)
      env_add "export VALKEY_GLIDE_JAVA_VERSION=$version"
      ;;
    node)
      (cd "${REPO_DIR}/node" && npm install --package-lock-only --save-exact --ignore-scripts "@valkey/valkey-glide@${version}")
      ;;
    python)
      sed -i -E "s/\"valkey-glide==[^\"]+\"/\"valkey-glide==${version}\"/" "${REPO_DIR}/python/pyproject.toml"
      ;;
    csharp)
      sed -i -E "s/(<PackageReference Include=\"Valkey.Glide\" Version=\")[^\"]+\"/\1[${version}]\"/" \
        "${REPO_DIR}/csharp/src/RespBench/RespBench.csproj"
      ;;
    php)
      pkg_install php8.4-cli php8.4-devel php8.4-bcmath php8.4-mbstring php8.4-xml php8.4-process \
        autoconf automake libtool unzip libffi-devel protobuf-c-devel protobuf-c-compiler -- \
        php-cli php-dev php-bcmath php-mbstring php-xml autoconf automake libtool unzip \
        libffi-dev libprotobuf-c-dev protobuf-c-compiler
      php -r 'if (!function_exists("pcntl_fork")) { fwrite(STDERR, "PHP process control is required for the benchmark\n"); exit(1); }'
      rustup default stable
      cargo install --locked cbindgen
      curl -fsSL https://github.com/php/pie/releases/latest/download/pie.phar -o "${REPO_DIR}/pie.phar"
      php "${REPO_DIR}/pie.phar" install --no-interaction "valkey-io/valkey-glide-php:${version}"
      ;;
  esac

  make -C "${REPO_DIR}" "${client}-build"
  case "$client" in
    ruby)
      resolved=$(cd "${REPO_DIR}/ruby" && bundle exec ruby -e 'puts Gem.loaded_specs.fetch("valkey-glide-rb").version')
      ;;
    go)
      resolved=$(go version -m "${REPO_DIR}/go/bin/resp-bench" | awk -v module="$module" '$1 == "dep" && $2 == module { print $3 }')
      ;;
    java)
      local dependencies
      dependencies=$(mktemp)
      (cd "${REPO_DIR}/java" && mvn -B -q "-Dvalkey-glide.version=${version}" dependency:list \
        -DincludeGroupIds=io.valkey -DincludeArtifactIds=valkey-glide "-DoutputFile=${dependencies}")
      resolved=$(awk -F: '$1 ~ /^[[:space:]]*io\.valkey$/ && $2 == "valkey-glide" {print $(NF-1)}' "$dependencies")
      rm -f "$dependencies"
      ;;
    node)
      resolved=$(node -p 'require(process.argv[1]).version' "${REPO_DIR}/node/node_modules/@valkey/valkey-glide/package.json")
      ;;
    python)
      resolved=$(python -c 'from importlib.metadata import version; print(version("valkey-glide"))')
      ;;
    csharp)
      resolved=$(jq -r '.libraries | keys[] | select(ascii_downcase | startswith("valkey.glide/")) | split("/")[1]' \
        "${REPO_DIR}/csharp/src/RespBench/obj/project.assets.json")
      ;;
    php)
      resolved=$(php -r 'echo phpversion("valkey_glide");')
      ;;
  esac

  if [ "$resolved" != "$version" ]; then
    err "${client} resolved '${resolved:-missing}', expected ${version}"
    return 1
  fi
  printf '%s\n' "$resolved" > "${REPO_DIR}/.resp-bench-client-version"
  log "verified ${client} package version ${resolved}"
}
