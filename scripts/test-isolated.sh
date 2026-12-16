#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd -P)
adapter=${QQ_ADAPTER:-$root/../astrbot_plugin_qq_official_v2adapter}
host=${ASTRBOT_SOURCE:-$adapter/.host-source}
venv=${PYTHON_ENV:-$host/.venv}
plugin=astrbot_plugin_qq_official_v2panels
archive=$(mktemp --suffix=.zip)
trap 'rm -- "$archive"' EXIT
"$venv/bin/python" "$adapter/scripts/package-plugin.py" "$archive"
args=(--unshare-all --die-with-parent --new-session --cap-drop ALL --uid 65534 --gid 65534
  --ro-bind /usr /usr --ro-bind /bin /bin --ro-bind /lib /lib --ro-bind /lib64 /lib64
  --proc /proc --dev /dev --size 536870912 --tmpfs /tmp --size 536870912 --tmpfs /work
  --ro-bind "$host/astrbot" /opt/astrbot/astrbot --ro-bind "$venv" /opt/venv
  --ro-bind "$archive" /opt/adapter.zip --ro-bind "$root/tests" /tests
  --clearenv --setenv PATH /opt/venv/bin:/usr/bin:/bin --setenv HOME /work
  --setenv ASTRBOT_ROOT /work --setenv PYTHONPATH /opt/astrbot:/plugins:/work
  --setenv TESTING true --setenv ASTRBOT_TEST_MODE true --setenv PYTHONDONTWRITEBYTECODE 1
  --setenv V2_TEST_SANDBOX 1 --chdir /work)
for file in "$root"/*.py "$root"/{metadata.yaml,_conf_schema.json,pages}; do
  args+=(--ro-bind "$file" "/plugins/$plugin/${file##*/}")
done
if [[ -n ${BROWSER_RESULTS:-} ]]; then
  args+=(--ro-bind "${NODE_BIN:?}" /opt/node --ro-bind "${PLAYWRIGHT_CORE:?}" /opt/playwright-core
    --ro-bind "${CHROMIUM_DIR:?}" /opt/chrome --ro-bind /etc/fonts /etc/fonts
    --bind "$BROWSER_RESULTS" /results --setenv PANEL_BROWSER 1)
fi
ulimit -c 0
ulimit -n 512
timeout --kill-after=10s 180s bwrap "${args[@]}" -- /opt/venv/bin/python -m pytest /tests \
  -p no:cacheprovider -o asyncio_mode=auto -o asyncio_default_fixture_loop_scope=function \
  --basetemp=/work/pytest-tmp "$@"
