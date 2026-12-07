set -eu
git add -- "$@"
if git diff --cached --quiet; then exit 0; fi
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git commit -m "Update prepared book charts"
for attempt in 1 2 3; do
  git pull --rebase origin "$GITHUB_REF_NAME"
  if git push origin "HEAD:refs/heads/$GITHUB_REF_NAME"; then exit 0; fi
done
exit 1
