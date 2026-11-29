#!/bin/bash
# P4 step 1: the arm's environment, outside the operator's home (senior review 28 Nov, change 7).
#   /opt/provrca-arm/python   relocatable CPython 3.12 (copied from uv's managed install)
#   /opt/provrca-arm/venv     the package (non-editable) + RCAEval 1.12.0 from uv.lock
#   /opt/provrca-arm/config   ProvRCA's locked table (track-a.json) + its sha256
#   /srv/provrca/{cases,runs} 0711 (traversable, not listable); /srv/provrca/sealed 0700 sealer
#   /srv/provrca/secrets      0700 provrca-arm; gemini.key 0400 (the key never enters an argv)
# Everything under /opt is root-owned and world-readable: the arm can run it, not change it.
# Re-running rebuilds /opt/provrca-arm from scratch (the package version is the current checkout).
set -euo pipefail
REPO=$(cd "$(dirname "$0")/.." && pwd)
ARM=${PROVRCA_ARM_USER:-provrca-arm}
SEALER=${PROVRCA_SEALER_USER:-provrca-sealer}
PY_SRC=$(dirname "$(dirname "$(readlink -f "$REPO/.venv/bin/python")")")
cd "$REPO"

sudo rm -rf /opt/provrca-arm
sudo mkdir -p /opt/provrca-arm
sudo chown "$(id -un)" /opt/provrca-arm
cp -a "$PY_SRC" /opt/provrca-arm/python
uv venv --python /opt/provrca-arm/python/bin/python3.12 /opt/provrca-arm/venv
uv export --frozen --no-dev --extra agent --no-hashes --no-emit-project > /opt/provrca-arm/requirements.txt
uv pip install --python /opt/provrca-arm/venv/bin/python -r /opt/provrca-arm/requirements.txt
uv pip install --python /opt/provrca-arm/venv/bin/python --no-deps --reinstall "$REPO"
mkdir -p /opt/provrca-arm/config
cp config/provrca/track-a.json config/provrca/track-a.lock /opt/provrca-arm/config/ 2>/dev/null \
  || cp config/provrca/track-a.json /opt/provrca-arm/config/
sha256sum /opt/provrca-arm/config/track-a.json > /opt/provrca-arm/config/track-a.json.sha256
cp config/comparators/d2.json /opt/provrca-arm/config/d2.json
sha256sum /opt/provrca-arm/config/d2.json > /opt/provrca-arm/config/d2.json.sha256
git rev-parse HEAD > /opt/provrca-arm/code_commit
sudo chown -R root:root /opt/provrca-arm
sudo chmod -R a+rX,go-w /opt/provrca-arm

sudo mkdir -p /srv/provrca/cases /srv/provrca/runs /srv/provrca/secrets
sudo chown "$(id -un)" /srv/provrca                  # the operator creates the sealed store here
sudo chmod 0711 /srv/provrca /srv/provrca/cases /srv/provrca/runs
sudo chown "$(id -un)" /srv/provrca/cases            # the runner lays out variants
sudo chown "$ARM:$ARM" /srv/provrca/runs /srv/provrca/secrets
sudo chmod 0711 /srv/provrca/runs
sudo chmod 0700 /srv/provrca/secrets
if [ -n "${GEMINI_API_KEY:-}" ]; then
  # the key goes through stdin, never an argv
  printf '%s' "$GEMINI_API_KEY" | sudo -n -u "$ARM" -- sh -c 'umask 077; cat > /srv/provrca/secrets/gemini.key'
fi
echo "arm env ready: $(cat /opt/provrca-arm/code_commit)"
