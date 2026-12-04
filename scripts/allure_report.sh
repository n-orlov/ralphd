#!/usr/bin/env bash
# Generate an Allure report from a directory of Allure results.
#
#   scripts/allure_report.sh <results-dir> <report-dir> [<history-dir>]
#
# History: when a <history-dir> is given and exists, its contents are copied
# into <results-dir>/history before the report is generated, which is where
# Allure reads the previous report's trend data from. A missing, empty or
# absent history (the first run on a branch) is not an error: the report is
# generated without a trend and the script still exits 0.
#
# The Allure CLI is a pinned download. Its archive is checked against a pinned
# SHA-256 BEFORE anything in it is unpacked or run; a mismatch exits non-zero
# (exit status 3) and no report is written. A verified, unpacked copy is kept
# in the runner tool cache ($RUNNER_TOOL_CACHE, else ~/.cache) and reused by
# the next run without downloading again.
#
# The CLI is a Java program. A `java` already on PATH is used as it is; when
# there is none, a pinned Temurin JRE is fetched and verified the same way, so
# the script needs nothing but bash, curl, tar and a SHA-256 tool.
#
# Environment (the pins themselves are not overridable):
#   ALLURE_TOOL_CACHE  directory holding the verified copies
#   ALLURE_CLI_URL     where to fetch the Allure archive from (default: Maven
#                      Central). A file:// URL works; the pinned checksum still
#                      applies to whatever it serves.
#   ALLURE_JRE_URL     the same for the JRE archive
set -euo pipefail

ALLURE_VERSION="2.34.1"
ALLURE_SHA256="df13c5883429edd5041a24d6d072a8944e65274d1d76a441fd45d2585511349a"
JRE_VERSION="21.0.8+9"
# One pinned JRE per architecture the fleet runs (sha256 as published beside each Temurin archive).
JRE_SHA256_X64="968c283e104059dae86ea1d670672a80170f27a39529d815843ec9c1f0fa2a03"
JRE_SHA256_ARM64="f54f6e2a907c4aef95ce6d7388474c6d5d87ae87899dd309561672bcfda9121e"

ALLURE_DEFAULT_URL="https://repo.maven.apache.org/maven2/io/qameta/allure/allure-commandline/${ALLURE_VERSION}/allure-commandline-${ALLURE_VERSION}.tgz"
JRE_URL_BASE="https://github.com/adoptium/temurin21-binaries/releases/download/jdk-21.0.8%2B9"

die() { echo "allure_report.sh: $1" >&2; exit "${2:-1}"; }

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

SCRATCH=()
cleanup() { [ "${#SCRATCH[@]}" -eq 0 ] || rm -rf "${SCRATCH[@]}"; }
trap cleanup EXIT

{ [ "$#" -eq 2 ] || [ "$#" -eq 3 ]; } \
  || die "usage: allure_report.sh <results-dir> <report-dir> [<history-dir>]" 2
RESULTS="$1"
REPORT="$2"
HISTORY="${3:-}"
[ -d "$RESULTS" ] || die "results directory not found: $RESULTS" 2
[ -n "$(ls -A "$RESULTS")" ] || die "results directory is empty: $RESULTS" 2

CACHE_BASE="${ALLURE_TOOL_CACHE:-${RUNNER_TOOL_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}}}"
mkdir -p "$CACHE_BASE"

# fetch_verified <name> <url> <sha256> <dest>: download, verify, unpack, then
# publish <dest> atomically. A <dest> carrying a `.verified` marker for this
# exact checksum is reused untouched.
fetch_verified() {
  local name="$1" url="$2" want="$3" dest="$4" tmp got
  if [ "$(cat "$dest/.verified" 2>/dev/null || true)" = "$want" ]; then
    echo "allure_report.sh: reusing verified $name from $dest" >&2
    return 0
  fi
  tmp="$(mktemp -d "$CACHE_BASE/.allure-fetch.XXXXXX")"
  SCRATCH+=("$tmp")
  echo "allure_report.sh: fetching $name" >&2
  curl -fsSL --retry 3 --retry-delay 5 --connect-timeout 30 --max-time 600 \
    -o "$tmp/archive" "$url" || die "could not download $name" 4
  got="$(sha256_of "$tmp/archive")"
  if [ "$got" != "$want" ]; then
    die "checksum mismatch for $name: expected $want, got $got; nothing was unpacked" 3
  fi
  mkdir "$tmp/unpacked"
  tar -xzf "$tmp/archive" -C "$tmp/unpacked" --strip-components=1
  printf '%s' "$want" > "$tmp/unpacked/.verified"
  mkdir -p "$(dirname "$dest")"
  rm -rf "$dest"
  mv "$tmp/unpacked" "$dest"
}

fetch_verified "Allure CLI ${ALLURE_VERSION}" "${ALLURE_CLI_URL:-$ALLURE_DEFAULT_URL}" \
  "$ALLURE_SHA256" "$CACHE_BASE/allure/${ALLURE_VERSION}/x64"

if ! command -v java >/dev/null 2>&1; then
  case "$(uname -s)-$(uname -m)" in
    Linux-x86_64) jre_arch=x64; jre_sha=$JRE_SHA256_X64 ;;
    Linux-aarch64|Linux-arm64) jre_arch=aarch64; jre_sha=$JRE_SHA256_ARM64 ;;
    *) die "no java on PATH and no pinned JRE for $(uname -s)-$(uname -m)" 5 ;;
  esac
  jre_url="$JRE_URL_BASE/OpenJDK21U-jre_${jre_arch}_linux_hotspot_21.0.8_9.tar.gz"
  fetch_verified "Temurin JRE ${JRE_VERSION}" "${ALLURE_JRE_URL:-$jre_url}" \
    "$jre_sha" "$CACHE_BASE/temurin-jre/${JRE_VERSION}/$jre_arch"
  export JAVA_HOME="$CACHE_BASE/temurin-jre/${JRE_VERSION}/$jre_arch"
  export PATH="$JAVA_HOME/bin:$PATH"
fi

if [ -n "$HISTORY" ] && [ -d "$HISTORY" ] && [ -n "$(ls -A "$HISTORY")" ]; then
  mkdir -p "$RESULTS/history"
  cp -R "$HISTORY"/. "$RESULTS/history/"
  echo "allure_report.sh: carried history forward from $HISTORY" >&2
else
  echo "allure_report.sh: no history to carry forward (${HISTORY:-none given})" >&2
fi

"$CACHE_BASE/allure/${ALLURE_VERSION}/x64/bin/allure" generate "$RESULTS" -o "$REPORT" --clean
echo "allure_report.sh: report written to $REPORT" >&2
