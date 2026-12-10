#!/usr/bin/env bash
# Add the report to the existing KFC application, preserving production overlays.
set -euo pipefail
stage=${1:?Missing release directory}
root=/var/www/vhosts/misiva.com.ec/api-dasboard-KFC.misiva.com.ec/dasboard_KFC
[[ "$stage" =~ ^/tmp/mkp-jv-release-[0-9]+-[0-9]+$ ]] || { echo 'Invalid release directory'; exit 1; }
cd "$root"
test -s .env && test -f docker-compose.yml
test -f "$stage/app/juan_valdez_entrypoint.py"
test -f "$stage/app/data/juan_valdez_datasets.json"
test -f "$stage/docker-compose.juan-valdez.yml"
mkdir -p "$stage/backup/app/data"
previous_image=$(docker inspect -f '{{.Image}}' kfc-dasboard-installs-api)
previous_tag=$(docker inspect -f '{{.Config.Image}}' kfc-dasboard-installs-api)
had_override=0
if test -f docker-compose.juan-valdez.yml; then
  had_override=1
  cp -p docker-compose.juan-valdez.yml "$stage/backup/"
fi
for name in juan_valdez_entrypoint.py juan_valdez_report.py juan_valdez_report_models.py juan_valdez_report_router.py juan_valdez_report_analysis.py; do
  if test -f "app/$name"; then cp -p "app/$name" "$stage/backup/app/"; fi
done
if test -f app/data/juan_valdez_datasets.json; then cp -p app/data/juan_valdez_datasets.json "$stage/backup/app/data/"; fi
if test -f app/data/juan_valdez_campaigns.json; then cp -p app/data/juan_valdez_campaigns.json "$stage/backup/app/data/"; fi
for name in .dockerignore .gitignore; do
  if test -f "$name"; then cp -p "$name" "$stage/backup/"; fi
done
changed=0
rollback() {
  status=$?
  if [ "$status" -ne 0 ] && [ "$changed" -eq 1 ]; then
    echo 'Restoring the previous KFC API image and report files.' >&2
    cp -a "$stage/backup/app/." app/
    for name in .dockerignore .gitignore; do
      if test -f "$stage/backup/$name"; then cp -p "$stage/backup/$name" .; fi
    done
    docker image tag "$previous_image" "$previous_tag"
    if [ "$had_override" -eq 1 ]; then
      cp -p "$stage/backup/docker-compose.juan-valdez.yml" .
      docker compose -f docker-compose.yml -f docker-compose.juan-valdez.yml up -d --no-build --no-deps api
    else
      rm -f docker-compose.juan-valdez.yml
      docker compose up -d --no-build --no-deps api
    fi
  fi
  exit "$status"
}
trap rollback EXIT
changed=1
mkdir -p app/data
for name in juan_valdez_entrypoint.py juan_valdez_report.py juan_valdez_report_models.py juan_valdez_report_router.py juan_valdez_report_analysis.py; do
  cp -p "$stage/app/$name" "app/$name"
done
cp -p "$stage/app/data/juan_valdez_datasets.json" app/data/
cp -p "$stage/app/data/juan_valdez_campaigns.json" app/data/
cp -p "$stage/docker-compose.juan-valdez.yml" .
python3 - <<'EXCLUDE_AI_ENV'
from pathlib import Path
for name, pattern in [('.dockerignore', '.env.*'), ('.gitignore', '.env.juan-valdez-ai')]:
    path = Path(name)
    text = path.read_text(encoding='utf-8') if path.exists() else ''
    if pattern not in text.splitlines():
        path.write_text(text.rstrip() + '\n' + pattern + '\n', encoding='utf-8')
EXCLUDE_AI_ENV
compose=(docker compose -f docker-compose.yml -f docker-compose.juan-valdez.yml)
"${compose[@]}" config --quiet
"${compose[@]}" build api
"${compose[@]}" up -d --no-deps --no-build api
ready=0
for attempt in $(seq 1 30); do
  if curl -fsS --max-time 5 -o /dev/null http://127.0.0.1:8030/health \
    && [ "$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8030/api/juan-valdez/report)" = 401 ]; then
    ready=1; break
  fi
  sleep 2
done
[ "$ready" -eq 1 ]
changed=0
echo 'Juan Valdez backend deployed; KFC healthy and report authentication verified.'
