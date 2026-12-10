set -eu

mode=$1
shift
export CHECK_CHART_INPUTS="$mode"

build_menu() {
  PYTHONPATH=scripts python3 - <<'PY'
import gzip, json
from mood_sync import publish_mood

with gzip.open("hardcover-mood.json.gz", "rt") as stream:
    publish_mood(json.load(stream)["books"])
PY
}

if [ "$mode" = menu ]; then build_menu; fi
if bash scripts/publish-charts.sh "$@"; then
  exit 0
else
  status=$?
fi
if [ "$status" -ne 75 ]; then exit "$status"; fi
echo "Catalogue changed during the first build. Rebuilding once from the latest main."

git fetch origin refs/heads/main
temp=$(mktemp -d)
checkout="$temp/main"
trap 'git worktree remove --force "$checkout" 2>/dev/null || true; rmdir "$temp"' EXIT
git worktree add --detach "$checkout" FETCH_HEAD

(
  cd "$checkout"
  case "$mode" in
    menu) build_menu ;;
    hardcover) python3 scripts/update.py ;;
    weekly)
      python3 scripts/update.py
      if [ "${MOOD_RESULT:-}" = success ]; then
        python3 scripts/update_mood.py
        date +%s > data/.mood-last-refresh
      fi
      ;;
  esac
  # Call the publisher directly so a second conflict ends the job.
  bash scripts/publish-charts.sh "$@"
)
