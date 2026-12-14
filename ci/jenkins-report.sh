#!/bin/sh
# ci/jenkins-report.sh [<previous allure-history dir>] -- the Jenkins build's
# reports, built after every build (the Jenkinsfile's `post { always }`)
# from whatever the lanes left in .lanes/:
#
#   allure-results/        every lane's and nightly cell's Allure results, merged
#   allure-report/         the Allure report (scripts/allure_report.sh), published
#                          as the build's "Allure" HTML report
#   allure-history/        that report's history/, archived so the next build of
#                          the same branch carries the trend on
#   junit/junit-merged.xml every lane's and shard's JUnit XML merged into one file
#                          (ci/merge_junit.py), for Jenkins' Test Result page
#   ci-summary/index.html  the lint verdict (LINT_RESULT, set by the
#                          Jenkinsfile) with ruff's output, the per-tier table
#                          and rerun list (scripts/allure_summary.py) and any
#                          lane that ran out of its bound (scripts/run_bounded.sh's
#                          evidence), published as the build's "CI summary"
#   ci-summary/counts.txt  pass=, fail=, skip=, flaky= lines the Jenkinsfile
#                          reads for the build page and the README badges
#   ci-summary/retried.tsv every failed try of a node block (the Jenkinsfile's twoTries), with
#                          the class ci/failure_class.py gave it, copied from
#                          $RETRIED_FILE (default retried.tsv, tab-separated: stage, failed
#                          node, node it then passed on or empty, error, class, reason, try,
#                          `excluded` when the node joined the build's exclusion list)
#                          and listed on the summary page, with the excluded nodes and their
#                          reasons; the retried tile counts the tries that passed on another node
#
# Needs nothing of the agent but docker and a POSIX sh with the few file tools it uses (cp, mv,
# mkdir, rm, chmod, ls, sed, awk, grep, cat, dirname): no bash, no python3, no java. Every tool
# runs through ci/jenkins-step.sh, in a throwaway container as the lane uid (1000:1000). The
# merge, the summary and the counts run in "$PY_IMAGE" (the Jenkinsfile's pinned python, which
# carries no dependency these scripts do not already have). Allure's Java runs in $ALLURE_IMAGE,
# a digest-pinned multi-arch JRE image (amd64 and arm64), so the agent needs no java and no JRE
# is picked by architecture here. The Allure CLI archive is fetched into $ALLURE_TOOL_CACHE (a
# host directory, default .allure-tool-cache in the workspace) and checked against
# scripts/allure_report.sh's pinned checksum. The directories a container writes into (junit/,
# allure-results/, the report's staging directory and the tool cache) are made writable for the
# lane uid first; nothing else in the workspace is.
#
# Never fails because a lane left nothing: whatever exists is reported. A sub-step that fails
# is named, with its exit code, on one console line by ci/jenkins-step.sh; the others still
# run so the page carries what could be built, and the script then exits 1.
set -eu

history_dir=${1:-}
retried_file=${RETRIED_FILE:-retried.tsv}
here=$(cd "$(dirname "$0")/.." && pwd)
: "${PY_IMAGE:?ci/jenkins-report.sh: PY_IMAGE (the pinned python image the merge, summary and counts run in) is not set}"
ALLURE_IMAGE=${ALLURE_IMAGE:-eclipse-temurin:21.0.8_9-jre-jammy@sha256:db1689535962d757a5adabf57387584ed543d38c0b9d1fe870123ea362ad73b0}
allure_cache=${ALLURE_TOOL_CACHE:-$PWD/.allure-tool-cache}
stage=.allure-report-stage
failed=
# step <sub-step> <image> [docker options] -- <command...>: one containerised tool. A failure is
# recorded (the wrapper has already named it) and the report goes on.
step() {
  "$here/ci/jenkins-step.sh" "$@" || failed="${failed:+$failed }$1"
}

rm -rf allure-results allure-report allure-history junit ci-summary "$stage"
mkdir -p allure-results junit ci-summary "$stage"
# the containers run as the lane uid: these are the only directories they write into
chmod a+rwx allure-results junit "$stage"

for d in .lanes/*/src/allure-results-*; do
  if [ -d "$d" ]; then cp -r "$d"/. allure-results/; fi
done
set --
for f in .lanes/*/src/junit-*.xml; do
  if [ -f "$f" ]; then set -- "$@" "$f"; fi
done
# what the lane uid reads: the merged results and the junit files (the agent's own after reap)
chmod -R a+rX allure-results 2>/dev/null || true
if [ "$#" -gt 0 ]; then
  chmod a+r "$@" 2>/dev/null || true
  step merge-junit "$PY_IMAGE" -- python "$here/ci/merge_junit.py" junit/junit-merged.xml "$@"
fi

have_results=0
if [ -n "$(ls -A allure-results)" ]; then
  have_results=1
  mkdir -p "$allure_cache"
  chmod a+rwx "$allure_cache" 2>/dev/null || true
  step allure "$ALLURE_IMAGE" -v "$allure_cache:$allure_cache" -e "ALLURE_TOOL_CACHE=$allure_cache" -- \
    bash "$here/scripts/allure_report.sh" allure-results "$stage/allure-report" "$history_dir"
  if [ -d "$stage/allure-report" ]; then
    mv "$stage/allure-report" allure-report
  fi
  if [ -d allure-report/history ]; then
    cp -r allure-report/history allure-history
  fi
fi
rm -rf "$stage"

summary=ci-summary/summary.md
if [ "$have_results" -eq 1 ]; then
  step summary "$PY_IMAGE" -- python "$here/scripts/allure_summary.py" allure-results > "$summary"
else
  echo "(no test results: the build stopped before any tier wrote them)" > "$summary"
fi

html_escape() {
  sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

if [ "$have_results" -eq 1 ]; then
  step counts "$PY_IMAGE" -- python "$here/scripts/allure_summary.py" --counts allure-results > ci-summary/counts.txt
else
  : > ci-summary/counts.txt
fi
# markdown_html renders the Markdown subset scripts/allure_summary.py writes:
# headings, pipe tables (first row the header), "- " lists and `code` spans.
# A Failed or Flaky cell with a non-zero count is marked.
markdown_html() {
  awk '
  function esc(s) { gsub(/&/, "\\&amp;", s); gsub(/</, "\\&lt;", s); gsub(/>/, "\\&gt;", s); return s }
  function inline(s) {
    s = esc(s)
    while (match(s, /`[^`]*`/)) s = substr(s, 1, RSTART - 1) "<code>" substr(s, RSTART + 1, RLENGTH - 2) "</code>" substr(s, RSTART + RLENGTH)
    return s
  }
  function trim(s) { sub(/^[ \t]+/, "", s); sub(/[ \t]+$/, "", s); return s }
  function close_blocks() {
    if (table) { print "</tbody></table>"; table = 0 }
    if (list) { print "</ul>"; list = 0 }
  }
  /^#+ / {
    close_blocks()
    level = index($0, " ") - 1; if (level < 2) level = 2; if (level > 4) level = 4
    text = $0; sub(/^#+ /, "", text)
    printf "<h%d>%s</h%d>\n", level, inline(text), level
    next
  }
  /^\|[ |:-]*$/ { next }
  /^\|/ {
    n = split($0, f, "|")
    if (!table) {
      close_blocks(); print "<table><thead><tr>"
      for (i = 2; i < n; i++) { hdr[i] = trim(f[i]); print "<th>" inline(hdr[i]) "</th>" }
      print "</tr></thead><tbody>"; table = 1; next
    }
    print "<tr>"
    for (i = 2; i < n; i++) {
      v = trim(f[i]); cls = ""
      if (v ~ /^[0-9]+$/) {
        cls = "num"
        if (v + 0 > 0 && hdr[i] == "Failed") cls = "num bad"
        if (v + 0 > 0 && hdr[i] == "Flaky") cls = "num warn"
      }
      printf "<td%s>%s</td>\n", cls == "" ? "" : " class=\"" cls "\"", inline(v)
    }
    print "</tr>"
    next
  }
  /^- / { if (table) close_blocks(); if (!list) { print "<ul>"; list = 1 }; print "<li>" inline(substr($0, 3)) "</li>"; next }
  /^[ \t]*$/ { close_blocks(); next }
  { close_blocks(); print "<p>" inline($0) "</p>" }
  END { close_blocks() }
  '
}

tile() { # tile <label> <value> <ok|bad|warn|"">
  printf '<div class="tile %s"><div class="v">%s</div><div class="k">%s</div></div>\n' "$3" "${2:--}" "$1"
}

count() { sed -n "s/^$1=//p" ci-summary/counts.txt; }

lint=${LINT_RESULT:-not run}
case "$lint" in
  *[Ff]ail*) lint_cls=bad; lint_open=" open" ;;
  *[Pp]ass*|*[Oo][Kk]*) lint_cls=ok; lint_open="" ;;
  *) lint_cls=""; lint_open="" ;;
esac
fail=$(count fail)
flaky=$(count flaky)
retried=0
if [ -s "$retried_file" ]; then
  cp "$retried_file" ci-summary/retried.tsv
  # A line per failed try; the third field names the node a stage then passed on, empty for a try that was not
  # run again (a test failure, or a second try that failed too).
  retried=$(awk -F '\t' '$3 != ""' ci-summary/retried.tsv | grep -c . || true)
fi
{
  cat <<'EOF'
<!doctype html><html><head><meta charset="utf-8"><title>ralphd CI summary</title>
<style>
:root{--fg:#1f2328;--muted:#59636e;--bg:#fff;--panel:#f6f8fa;--line:#d1d9e0;--ok:#1a7f37;--bad:#cf222e;--warn:#9a6700}
@media (prefers-color-scheme:dark){:root{--fg:#e6edf3;--muted:#9198a1;--bg:#0d1117;--panel:#151b23;--line:#3d444d;--ok:#3fb950;--bad:#f85149;--warn:#d29922}}
body{font:14px/1.5 system-ui,sans-serif;color:var(--fg);background:var(--bg);margin:1.5em;max-width:72em}
h1{font-size:1.5em;margin:0 0 .6em}h2{font-size:1.2em;margin:1.6em 0 .5em;padding-bottom:.25em;border-bottom:1px solid var(--line)}h3,h4{font-size:1em;margin:1.2em 0 .4em}
.tiles{display:flex;flex-wrap:wrap;gap:.6em;margin-bottom:1em}
.tile{border:1px solid var(--line);border-radius:6px;padding:.5em .9em;min-width:6em;background:var(--panel)}
.tile .v{font-size:1.4em;font-weight:600;font-variant-numeric:tabular-nums}.tile .k{color:var(--muted);font-size:.85em}
.tile.ok .v{color:var(--ok)}.tile.bad{border-color:var(--bad)}.tile.bad .v{color:var(--bad)}.tile.warn .v{color:var(--warn)}
table{border-collapse:collapse;margin:.4em 0 1em}th,td{border:1px solid var(--line);padding:.25em .7em;text-align:left}th{background:var(--panel)}
td.num{text-align:right;font-variant-numeric:tabular-nums}td.bad{color:var(--bad);font-weight:600}td.warn{color:var(--warn);font-weight:600}
pre{background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:.8em 1em;overflow-x:auto;font-size:12.5px;line-height:1.4}
code{background:var(--panel);border-radius:4px;padding:0 .3em}
details{border:1px solid var(--line);border-radius:6px;margin:.5em 0;padding:.3em .8em}details pre{margin:.5em 0}
summary{cursor:pointer;font-weight:600}
.badge{display:inline-block;border-radius:2em;padding:0 .6em;font-size:.8em;font-weight:600;color:#fff}.badge.ok{background:var(--ok)}.badge.bad{background:var(--bad)}.badge.none{background:var(--muted)}
.muted{color:var(--muted)}
</style></head><body>
<h1>ralphd CI summary</h1>
EOF
  echo '<div class="tiles">'
  tile pass "$(count pass)" ok
  tile fail "$fail" "$([ "${fail:-0}" -gt 0 ] && echo bad || echo ok)"
  tile skip "$(count skip)" ""
  tile flaky "$flaky" "$([ "${flaky:-0}" -gt 0 ] && echo warn)"
  tile lint "$lint" "$lint_cls"
  tile retried "$retried" "$([ "$retried" -gt 0 ] && echo warn)"
  echo '</div>'
  echo '<h2>Tests by tier</h2>'
  # The summary's own title is replaced by the page's.
  grep -v '^## Test results by tier$' "$summary" | markdown_html
  echo '<h2>Lint</h2>'
  printf '<details%s><summary><span class="badge %s">%s</span> ruff</summary><pre>' \
    "$lint_open" "${lint_cls:-none}" "$(printf '%s' "$lint" | html_escape)"
  if [ -s .lanes/lint/src/ruff-report.txt ]; then
    html_escape < .lanes/lint/src/ruff-report.txt
  else
    echo '(no ruff output: the lint lane did not reach ruff)'
  fi
  echo '</pre></details>'
  echo '<h2>Retried stages</h2>'
  if [ -s ci-summary/retried.tsv ]; then
    echo '<p>Every failed try, with its class (ci/failure_class.py). An infrastructure failure ran once more on another agent (Passed on names it); a test failure did not run again.</p>'
    echo '<table><thead><tr><th>Stage</th><th>Failed on</th><th>Passed on</th><th>Class</th><th>Reason</th><th>Try</th><th>Excluded</th><th>Error</th></tr></thead><tbody>'
    html_escape < ci-summary/retried.tsv | awk -F '\t' '{ printf "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td><code>%s</code></td><td>%s</td><td>%s</td><td><code>%s</code></td></tr>\n", $1, $2, $3, $5, $6, $7, $8, $4 }'
    echo '</tbody></table>'
    # The nodes the build kept out of its later node requests (a failed health check or a lost agent), once each.
    if awk -F '\t' '$8 == "excluded"' ci-summary/retried.tsv | grep -q .; then
      echo '<p>Excluded from the rest of the build (it failed ci/node-health or lost its agent):</p><ul>'
      html_escape < ci-summary/retried.tsv | awk -F '\t' '$8 == "excluded" && !seen[$2]++ { printf "<li><code>%s</code>: %s</li>\n", $2, $6 }'
      echo '</ul>'
    fi
  else
    echo '<p class="muted">None: no try failed.</p>'
  fi
  echo '<h2>Inner bounds that ran out</h2>'
  any_expired=0
  for e in .lanes/*/evidence/*.expired; do
    [ -f "$e" ] || continue
    [ "$any_expired" -eq 1 ] || echo '<ul>'
    any_expired=1
    lane=${e#.lanes/}; lane=${lane%%/*}
    printf '<li><span class="badge bad">%s</span> %s</li>\n' "$lane" "$(html_escape < "$e")"
  done
  if [ "$any_expired" -eq 0 ]; then
    echo '<p class="muted">None: no lane hit a scripts/run_bounded.sh bound.</p>'
  else
    echo '</ul>'
  fi
  echo '</body></html>'
} > ci-summary/index.html

cat ci-summary/counts.txt
if [ -n "$failed" ]; then
  echo "ci/jenkins-report.sh: the report is incomplete, failed sub-steps: $failed" >&2
  exit 1
fi
