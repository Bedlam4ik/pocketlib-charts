set -eu
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
if [ "$#" -eq 1 ] && [ "$1" = proxy-candidates.json ]; then
  exec python3 "$(dirname "$0")/publish_proxy_feed.py"
fi
# Shared catalogue jobs may publish only against the inputs they built from.
case "${CHECK_CHART_INPUTS:-}" in
  weekly) inputs=(mood-menu.json hardcover-mood.json.gz mood-sync/index.json) ;;
  hardcover) inputs=() ;;
  menu) inputs=(mood-menu.json hardcover-mood.json.gz) ;;
  "") inputs=() ;;
  *) echo "Unknown catalogue publication guard" >&2; exit 1 ;;
esac
base=$(git rev-parse HEAD)
git add -- "$@"
if git diff --cached --quiet; then exit 0; fi
git commit -m "Update prepared book charts"
for attempt in 1 2 3; do
  if git fetch origin "refs/heads/$GITHUB_REF_NAME"; then
    if [ -n "${CHECK_CHART_INPUTS:-}" ] &&
       ! git diff --quiet "$base" FETCH_HEAD -- "${inputs[@]}" "$@"; then
      echo "Catalogue inputs or outputs changed on the target branch. Rebuild from the current branch before publishing." >&2
      exit 75
    fi
    if ! git rebase FETCH_HEAD; then
      git rebase --abort
      exit 1
    fi
    if git push origin "HEAD:refs/heads/$GITHUB_REF_NAME"; then exit 0; fi
  fi
  if [ "$attempt" -lt 3 ]; then sleep "$attempt"; fi
done
exit 1
