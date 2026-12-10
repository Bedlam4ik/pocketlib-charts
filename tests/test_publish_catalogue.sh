set -eu
driver="$PWD/scripts/publish-catalogue.sh"
temp=$(mktemp -d)
trap 'rm -rf "$temp"' EXIT
cd "$temp"
mkdir scripts
cat >scripts/publish-charts.sh <<'SH'
printf 'publish %s\n' "$CHECK_CHART_INPUTS" >> "$TRACE"
if [ -f fresh ]; then exit "$SECOND"; fi
exit "$FIRST"
SH
export TRACE="$PWD/trace" MOOD_RESULT=success
python3() { printf 'build %s\n' "$*" >> "$TRACE"; }
git() {
  case "$1 $2" in
    'fetch origin') printf 'fetch %s\n' "$3" >> "$TRACE" ;;
    'worktree add')
      mkdir -p "$4/scripts" "$4/data"
      cp scripts/publish-charts.sh "$4/scripts/"
      touch "$4/fresh"
      ;;
    'worktree remove') rm -r "$4" ;;
    *) return 98 ;;
  esac
}
export -f git python3

for mode in menu hardcover weekly; do
  for scenario in '75 75 75 2' '75 0 0 2' '1 0 1 1' '0 0 0 1'; do
    read -r FIRST SECOND expected attempts <<< "$scenario"
    export FIRST SECOND
    : > "$TRACE"
    actual=0
    bash "$driver" "$mode" output.json || actual=$?
    test "$actual" -eq "$expected"
    test "$(grep -c "^publish $mode$" "$TRACE" || true)" -eq "$attempts"
    test "$(grep -c '^fetch refs/heads/main$' "$TRACE" || true)" -eq "$((attempts - 1))"
    case "$mode" in
      menu) builds=$attempts ;;
      hardcover) builds=$((attempts - 1)) ;;
      weekly) builds=$((2 * (attempts - 1))) ;;
    esac
    test "$(grep -c '^build ' "$TRACE" || true)" -eq "$builds"
  done
done
