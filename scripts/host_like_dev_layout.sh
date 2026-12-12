#!/usr/bin/env bash
# Task 008 (v0.12 requirement D, #84): a THIRD host-shape layout, sibling to
# scripts/host_like_pytest.sh, not a mode of it.
#
# host_like_pytest.sh (see its own header) reproduces a developer host's
# *environment* -- stray RALPHD_* vars, a shadowing `tests` package, a fresh
# $HOME -- but never its *install layout and dotfiles*. The v0.12 PRD's
# "read this before anything else" section names exactly the two blind spots
# that leaves:
#
#   1. This job container installs ralphd system-wide
#      (`container/Dockerfile:42`: `pip install --no-cache-dir /opt/ralphd`),
#      so $HOME never decides whether `ralphd` imports. On a real developer
#      host's `pip install --user -e .` it does.
#   2. host_like_pytest.sh's own $HOME is a fresh, EMPTY directory. An empty
#      home has no ~/.pi/agent/models.json, and `check_hat_routes` documents
#      an empty provider list as "this profile hasn't declared anything yet"
#      and skips the whole check -- so that script's green is silent about
#      the exact ambient-$HOME read this wave is about (#85).
#
# SIBLING SCRIPT, not a new host_like_pytest.sh mode, because the two have
# different lifecycles and different failure surfaces. A `pip install --user
# -e .` is a mutating, first-run setup step (needs `pip`, a working build
# backend, and -- the one time per cache miss -- network to fetch it) that
# every host_like_pytest.sh invocation would otherwise pay for even when the
# thing THIS script exists to prove ("the import path moves with $HOME") is
# not what that invocation is testing. Keeping them separate also keeps
# host_like_pytest.sh's own header, already dense, about one subject.
#
# What this script builds, and why each piece:
#
#   (a) User-base editable install, wired through PYTHONUSERBASE explicitly
#       rather than left to each platform's own $HOME-derived default (which
#       differs: `<home>/.local` on Linux, `<home>/Library/Python/X.Y` on
#       macOS) -- so "HOME moves where ralphd is imported from" is a literal,
#       portable claim: PYTHONUSERBASE is computed FROM the new $HOME once
#       (`site.getuserbase()` under that $HOME), then exported for the
#       install and every subsequent invocation, so moving $HOME again would
#       move it again.
#
#       This requires a NON-venv interpreter: a virtualenv disables user-site
#       packages outright (`site.ENABLE_USER_SITE` is False inside one --
#       verified live in this repo's own .venv), which would make PYTHONUSERBASE
#       inert and the whole layout's claim (a) vacuous. So, unlike
#       host_like_pytest.sh (which prefers this repo's own .venv), this script
#       defaults to the bare `python3` on PATH and refuses to run under a
#       PYTHON= override that turns out to be a venv.
#
#   (b) A *populated, hostile* $HOME, built before the install: a
#       ~/.pi/agent/models.json declaring a provider no fixture in this repo
#       ever names (grep tells you so -- see the check below), and a skill
#       placed under ~/.pi/agent/skills/ the way `ralphctl start --skills`
#       would mount one.
#
#   (c) After the pytest run, re-read ~/.pi/agent/skills/<name>/SKILL.md and
#       report (stdout, one greppable line) whether the placed skill
#       survived -- the #83 class this whole wave is about is exactly a
#       suite run silently deleting it.
#
# Usage: scripts/host_like_dev_layout.sh [pytest args...]
#
# Selection is by layer directory plus lane marker: every run collects from
# the layer directories (tests/unit, tests/component/<area>, tests/e2e; see
# HOST_LIKE_DEV_LAYOUT_LAYERS below) and filters them with the marker
# expression described next.
#
# Task 076 (steer 008): this is the mechanism the nightly `dev-layout`
# container matrix (task 077) runs per cell, six times over per push -- so
# the ONE mechanism this script uses to decide what pytest selects, unless
# a caller says otherwise, defaults to the lane-marker selection
# `not docker and not browser and not nightly` rather than the whole suite. The unfiltered whole-suite invocation this script ran through
# task 075 measured 2047.32 s / 2146.54 s per mode (docs/testing.md); six
# cells of that would be ~5 h of agent time. The content a
# default selection drops relative to unfiltered -- the `docker` and
# `browser` nodes -- is already run on every build by the
# Jenkinsfile's own lanes and does not vary with the interpreter or
# libc a dev-layout cell is exercising, so the matrix loses no coverage that
# varies with the axis under test by dropping it here. That is REASON ONE the
# default leaves them out.
#
# REASON TWO (steer 009): the default selection EXCLUDES `-m browser` (the
# expression names it), so no matrix cell ever
# drives a browser -- the Jenkinsfile's `Browser` lane stays the ONLY
# browser-bearing lane of a build. Two concurrent browser runs collapse each
# other's `playwright-cli` sessions against real Chrome on a 4-core
# allowance, and the nightly cells run three at a time; a dev-layout cell
# that ran the suite unfiltered would drive browsers from `nightly` too and
# bring exactly that collision back.
#
# A caller that wants a
# different selection -- including the retired unfiltered form -- overrides
# it through ONE env var, HOST_LIKE_DEV_LAYOUT_TIER (see below); nothing else
# decides tier selection.
#
# The sweep-sha carve-out is retired (task 053, #113 step 4): the guard
# module now runs exactly one lint ("every record names some sha"), which
# holds on any checkout regardless of how stale or arbitrary it is, so
# there is nothing left for a caller of this script to deselect for that
# reason. A caller that still wants to deselect something else passes it
# through `"$@"` like any other pytest argument, exactly as before.
#
# Exit code is pytest's own, UNLESS the install/import-path setup itself
# fails, in which case it is 2 (venv interpreter refused, an invalid
# HOST_LIKE_DEV_LAYOUT_PYTHONUSERBASE_MODE, or a HOST_LIKE_DEV_LAYOUT_TIER
# that is not even marker-expression SHAPED -- blank, unbalanced
# parentheses, or a character no marker expression uses; see that entry
# below for what this script does and does not judge; or a
# HOST_LIKE_DEV_LAYOUT_LAYERS naming anything but layer directories) or 3 (import did not
# actually move with $HOME -- the setup did not take). When the supplemental
# default run described next also executes, the exit code is nonzero if
# EITHER pytest invocation is nonzero (the primary's own code, unless the
# primary succeeded and the supplemental did not, in which case the
# supplemental's).
#
# Task cure-01-01-2 (Task 018 criterion 3): nightly calls this script with no
# HOST_LIKE_DEV_LAYOUT_TIER override and no pytest args of its own -- the
# exact shape task 018 found leaving the `nightly`-marked nodes and the 27
# dev-layout nodes in `tests/component/docs/test_host_like_dev_layout_mechanics.py` (both
# outside the then-default selection, and neither `docker` nor `browser`, so
# neither one is covered by the Jenkinsfile's lanes either) uncovered by every CI
# lane. THIS EXACT invocation shape -- no HOST_LIKE_DEV_LAYOUT_TIER override
# AND no pytest args of its own ($# -eq 0) -- now also runs a SECOND pytest
# invocation, in the same already-built $HOME/user base, selecting every
# collected node the primary run left out AND that is not `docker`
# or `browser` either: `-m "nightly and not docker and not browser"`. The
# primary expression and this one, with `docker` and `browser`, partition the
# collected nodes (tests/component/docs/test_host_like_dev_layout_supplemental_run.py
# collects the tree and proves it), so this one supplemental pass is what makes
# nightly's own dev-layout cells the sole remaining coverage for the
# `nightly`-marked nodes, alongside the
# Jenkinsfile's `-m docker` and `-m browser` lanes for the other two. A caller that
# supplies EITHER an explicit HOST_LIKE_DEV_LAYOUT_TIER OR any pytest
# argument of its own (a node id, a path, `--collect-only`, ...) gets its
# requested selection alone, with no second pass added -- the addition is
# for the one default, no-argument shape nightly actually calls, never a
# recursive whole-suite expansion bolted onto a caller's own narrower ask.
#
# Env overrides:
#   PYTHON              interpreter to use instead of the bare `python3` on
#                        PATH. Must NOT be a virtualenv interpreter (checked).
#   HOST_LIKE_DEV_LAYOUT_PIP_CACHE_DIR
#                        pip cache dir to reuse across invocations (each
#                        invocation's $HOME is a fresh scratch dir, so pip's
#                        own default `$HOME/.cache/pip` would never be
#                        reused otherwise). Defaults to
#                        /tmp/host-like-dev-layout-pip-cache.
#   HOST_LIKE_DEV_LAYOUT_PYTHONUSERBASE_MODE
#                        Task 019 (#93): which of two modes decides the
#                        pytest *subprocess*'s import path. The install step
#                        above always exports PYTHONUSERBASE explicitly (it
#                        has to land packages at a known, reused location);
#                        this only controls what the `pytest` invocation
#                        itself sees.
#
#                          exported (default) -- PYTHONUSERBASE=$DEV_USERBASE
#                          is exported to the pytest process, same as every
#                          prior version of this script. This is the mode
#                          that let task 008's own sweep go green without
#                          ever noticing whether tests/conftest.py's autouse
#                          HOME-isolation fixture pins PYTHONUSERBASE itself
#                          (task 018, #67/#83): with this mode, the *outer*
#                          pytest process already has the right value before
#                          any fixture runs, so a fixture that pins nothing
#                          is indistinguishable from one that pins correctly
#                          -- os.environ's PYTHONUSERBASE never leaves the
#                          correct value, fixture or no fixture.
#
#                          unset -- PYTHONUSERBASE is *not* set for the
#                          pytest process at all (`env -u PYTHONUSERBASE`,
#                          which strips it even if some ambient caller
#                          exported one). The interpreter still resolves its
#                          *own* startup user-site correctly, because
#                          `site.getuserbase()` derives the same value from
#                          $HOME alone when PYTHONUSERBASE is unset -- so
#                          collection and ordinary imports are unaffected.
#                          What changes is every test that overrides HOME
#                          in-process and then spawns a child inheriting
#                          `os.environ` as-is: with task 018's fixture fix
#                          reverted, PYTHONUSERBASE is not in os.environ to
#                          begin with, so nothing pins it, and a child that
#                          inherits the fixture's *new*, isolated HOME with
#                          no PYTHONUSERBASE resolves its own user-site
#                          under that empty isolated dir -- the #67 defect,
#                          reproduced in-process. This is the mode that
#                          actually exercises whether the fixture's own pin
#                          matters; "exported" cannot, by construction.
#
#                        See artifacts/reports/task-019-dev-layout-unset-mode.md
#                        for the mutation evidence (fails without task 018's
#                        fixture fix, passes with it) that only the `unset`
#                        mode can produce.
#
#   HOST_LIKE_DEV_LAYOUT_ALLURE_DIR
#                        Optional. A directory every pytest invocation of this
#                        script (the primary pass and the supplemental pass)
#                        writes its Allure result files into, via one
#                        `--alluredir=<dir>` argument. The Jenkinsfile's
#                        nightly dev-layout cells mount a workspace directory
#                        here so each cell's results survive the cell
#                        container and reach the build's Allure report.
#                        Unset (the default) adds no argument.
#
#   HOST_LIKE_DEV_LAYOUT_LAYERS
#                        Task 019: the layer directories every pytest
#                        invocation of this script (the primary pass and the
#                        supplemental pass) collects from. Defaults to
#                        `tests/unit`, every area directory
#                        `tests/component/<area>` and `tests/e2e`: the three
#                        layers of docs/testing.md, the component layer by
#                        area. A module outside every layer (directly under
#                        tests/ or tests/component/, say) is therefore never
#                        collected, the way pyproject's own
#                        `testpaths = ["tests"]` would collect it. A narrower
#                        value selects by layer or by area (`tests/unit`,
#                        `tests/component/hub`).
#                        The directories reach pytest as one
#                        `-o testpaths=<dirs>` argument, so a path or node id
#                        the caller passes still replaces them. Each word
#                        must be `tests/unit`, `tests/component`,
#                        `tests/component/<area>` or `tests/e2e` and an
#                        existing directory; anything else (or a blank value)
#                        is refused with exit 2 before the install. The
#                        applied value is echoed on a line starting
#                        `host_like_dev_layout.sh: pytest layer selection:`.
#
#   HOST_LIKE_DEV_LAYOUT_TIER
#                        Task 076 (steer 008): which pytest marker selection
#                        this script's own `pytest` invocation carries, ADDED
#                        to (never instead of) whatever selection the
#                        caller's own pytest args already request. Defaults
#                        to `not docker and not browser and not nightly` (see
#                        the rationale above the Usage line).
#                        Any other marker expression pytest's own `-m`
#                        accepts is honoured verbatim (e.g. `docker`,
#                        `component and not docker`).
#
#                        This script judges only the value's SHAPE, and it
#                        does so before the (slow) install step so a typo
#                        costs milliseconds instead of surfacing minutes
#                        later: a blank value, unbalanced parentheses, or a
#                        character outside a marker expression's alphabet
#                        (letters, digits, `_`, whitespace, parentheses, `-`)
#                        is refused with exit 2 and a message naming the
#                        value. It deliberately does NOT judge the
#                        expression's meaning -- it cannot, since pytest's
#                        `-m` grammar and the set of registered markers live
#                        in the interpreter being set up, not in this shell
#                        -- so a value that is shaped like a marker
#                        expression but that pytest rejects anyway (an
#                        unknown operator, a dangling `and`) reaches pytest
#                        and surfaces as pytest's OWN usage error, exit 4.
#
#                        The one explicit "no filter" form is the
#                        literal value `unfiltered`: no `-m` flag is added at
#                        all, reproducing the whole-suite invocation every
#                        version of this script ran before task 076 (the two
#                        measurements in docs/testing.md's dev-layout rows).
#                        Before running pytest, this script echoes exactly
#                        which selection it applied, on its own stdout line
#                        starting `host_like_dev_layout.sh: pytest tier
#                        selection:` -- the same greppable-report convention
#                        as the PYTHONUSERBASE_MODE line above.
#
#                        Task cure-01-01-2: when this variable is left
#                        UNSET entirely (not even set to the literal value
#                        default) AND this invocation carries no pytest
#                        argument of its own -- the exact shape
#                        the Jenkinsfile's nightly dev-layout cell
#                        calls this script with -- a SECOND pytest
#                        invocation runs afterwards, in the same already-
#                        built $HOME/user base, selecting
#                        `-m "nightly and not docker and not browser"`: every
#                        collected node the primary run left out that the
#                        Jenkinsfile's `docker`/`browser` lanes do not cover
#                        either (the `nightly`-marked nodes). It is echoed
#                        the same way, on a line
#                        starting `host_like_dev_layout.sh: default
#                        invocation -- also running every collected node
#                        outside the primary selection and docker/browser
#                        (supplemental pass):`. Naming an explicit tier --
#                        including the literal value of the default -- or passing any pytest
#                        argument of this script's own (a node id, a path,
#                        `--collect-only`, `unfiltered`) disables the
#                        supplemental pass: the caller's own narrower
#                        request is never expanded back out to the whole
#                        suite behind its back.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRATCH="$(mktemp -d)"
trap 'rm -rf "$SCRATCH"' EXIT

DEV_HOME="$SCRATCH/home"
mkdir -p "$DEV_HOME"

# --- interpreter selection: must have user-site enabled ---------------------
if [ -n "${PYTHON:-}" ] && [ -x "${PYTHON:-}" ]; then
  PY="$PYTHON"
else
  PY="$(command -v python3)"
fi

PYTHONUSERBASE_MODE="${HOST_LIKE_DEV_LAYOUT_PYTHONUSERBASE_MODE:-exported}"
case "$PYTHONUSERBASE_MODE" in
  exported|unset) ;;
  *)
    echo "host_like_dev_layout.sh: HOST_LIKE_DEV_LAYOUT_PYTHONUSERBASE_MODE" \
         "must be 'exported' or 'unset', got '$PYTHONUSERBASE_MODE'" >&2
    exit 2
    ;;
esac

if ! "$PY" -c "import site,sys; sys.exit(0 if site.ENABLE_USER_SITE else 1)"; then
  echo "host_like_dev_layout.sh: '$PY' has user-site packages disabled (a" \
       "virtualenv?) -- this layout's whole point is a --user editable" \
       "install, so pass PYTHON=<a non-venv interpreter> or leave PYTHON" \
       "unset to use the bare python3 on PATH" >&2
  exit 2
fi

# --- tier selection (task 076, steer 008): one documented mechanism --------
# Defaults to `not docker and not browser and not nightly`; the literal value `unfiltered` is the explicit
# "no filter" form. See the header's Usage section and
# HOST_LIKE_DEV_LAYOUT_TIER entry for the rationale.
#
# Task cure-01-01-2: recorded BEFORE the default substitution below, since
# that substitution is exactly what erases the difference between "caller
# left this unset" and "caller explicitly asked for the default" -- only the former
# is the default shape the supplemental pass (see the header) is for.
DEV_LAYOUT_TIER_WAS_UNSET=0
if [ -z "${HOST_LIKE_DEV_LAYOUT_TIER+x}" ]; then
  DEV_LAYOUT_TIER_WAS_UNSET=1
fi
DEV_LAYOUT_TIER="${HOST_LIKE_DEV_LAYOUT_TIER:-not docker and not browser and not nightly}"

# Shape check only, and only what this shell can honestly judge (the header's
# HOST_LIKE_DEV_LAYOUT_TIER entry says so in as many words): a blank value, a
# character no marker expression uses, or unbalanced parentheses is refused
# here -- before the install step below, so a typo fails in milliseconds --
# while an expression that merely MEANS nothing to pytest is left for pytest
# itself to reject with its own usage error.
TIER_INVALID=""
case "$DEV_LAYOUT_TIER" in
  *[![:alnum:][:space:]_\(\)-]*)
    TIER_INVALID="it contains a character no pytest marker expression uses"
    ;;
esac
if [ -z "${DEV_LAYOUT_TIER//[[:space:]]/}" ]; then
  TIER_INVALID="it is blank"
fi
if [ -z "$TIER_INVALID" ]; then
  PAREN_DEPTH=0
  for (( TIER_I = 0; TIER_I < ${#DEV_LAYOUT_TIER}; TIER_I++ )); do
    case "${DEV_LAYOUT_TIER:$TIER_I:1}" in
      "(") PAREN_DEPTH=$((PAREN_DEPTH + 1)) ;;
      ")") PAREN_DEPTH=$((PAREN_DEPTH - 1)) ;;
    esac
    if [ "$PAREN_DEPTH" -lt 0 ]; then break; fi
  done
  if [ "$PAREN_DEPTH" -ne 0 ]; then
    TIER_INVALID="its parentheses are unbalanced"
  fi
fi
if [ -n "$TIER_INVALID" ]; then
  echo "host_like_dev_layout.sh: HOST_LIKE_DEV_LAYOUT_TIER" \
       "'$DEV_LAYOUT_TIER' is not shaped like a pytest marker expression:" \
       "$TIER_INVALID. Pass an expression built from marker names, 'not'," \
       "'and', 'or' and parentheses (e.g. 'docker'," \
       "'component and not docker'), or the literal 'unfiltered' to add no -m" \
       "flag at all." >&2
  exit 2
fi

PYTEST_TIER_ARGS=()
if [ "$DEV_LAYOUT_TIER" = "unfiltered" ]; then
  echo "host_like_dev_layout.sh: pytest tier selection: no marker filter" \
       "(unfiltered) -- HOST_LIKE_DEV_LAYOUT_TIER=unfiltered"
else
  PYTEST_TIER_ARGS=(-m "$DEV_LAYOUT_TIER")
  echo "host_like_dev_layout.sh: pytest tier selection: -m $DEV_LAYOUT_TIER"
fi

# --- layer selection (task 019): collect from the layer directories only -----
# pyproject's `testpaths = ["tests"]` would also collect a module that sits
# outside every layer (directly under tests/, say); this script's runs collect
# from the layer directories alone. The directories reach pytest as a
# `testpaths` override, so a path or node id the caller names still replaces
# them, exactly as it replaces pyproject's own testpaths.
# The default names the unit layer, each component area's directory and the
# e2e layer: a component module belongs to an area, so one placed directly
# in tests/component/ is outside every layer and is not collected either.
DEFAULT_LAYERS="tests/unit"
for AREA_DIR in "$REPO_ROOT"/tests/component/*/; do
  AREA_NAME="$(basename "$AREA_DIR")"
  case "$AREA_NAME" in _*|.*) continue ;; esac
  DEFAULT_LAYERS="$DEFAULT_LAYERS tests/component/$AREA_NAME"
done
DEFAULT_LAYERS="$DEFAULT_LAYERS tests/e2e"
DEV_LAYOUT_LAYERS="${HOST_LIKE_DEV_LAYOUT_LAYERS:-$DEFAULT_LAYERS}"
LAYERS_INVALID=""
if [ -z "${DEV_LAYOUT_LAYERS//[[:space:]]/}" ]; then
  LAYERS_INVALID="it is blank"
else
  read -r -a LAYER_DIRS <<< "$DEV_LAYOUT_LAYERS"
  for LAYER_DIR in "${LAYER_DIRS[@]}"; do
    case "$LAYER_DIR" in
      tests/unit|tests/component|tests/e2e) ;;
      tests/component/*[!/[:alnum:]_-]*) LAYERS_INVALID="'$LAYER_DIR' is not a layer directory"; break ;;
      tests/component/?*) ;;
      *)
        LAYERS_INVALID="'$LAYER_DIR' is not a layer directory (tests/unit, tests/component, tests/component/<area> or tests/e2e)"
        break
        ;;
    esac
    if [ ! -d "$REPO_ROOT/$LAYER_DIR" ]; then
      LAYERS_INVALID="'$LAYER_DIR' is not a directory of this checkout"
      break
    fi
  done
fi
if [ -n "$LAYERS_INVALID" ]; then
  echo "host_like_dev_layout.sh: HOST_LIKE_DEV_LAYOUT_LAYERS" \
       "'$DEV_LAYOUT_LAYERS' does not name layer directories: $LAYERS_INVALID." >&2
  exit 2
fi
DEV_LAYOUT_LAYERS="${LAYER_DIRS[*]}"
PYTEST_LAYER_ARGS=(-o "testpaths=$DEV_LAYOUT_LAYERS")
echo "host_like_dev_layout.sh: pytest layer selection: $DEV_LAYOUT_LAYERS"

# --- supplemental default run (task cure-01-01-2, task 018 criterion 3) ----
# Fires ONLY for the exact shape the nightly cells call this script with: no
# HOST_LIKE_DEV_LAYOUT_TIER override at all AND no pytest args of its own
# ($# -eq 0 -- a targeted node id, a path, or a flag like --collect-only all
# count as "args of its own" and disable it, per the header). An explicit
# tier (even the literal value of the default) also disables it: this is a
# default, not a property of the expression.
SUPPLEMENTAL_TIER_MARKER="nightly and not docker and not browser"
RUN_SUPPLEMENTAL_TIER=0
if [ "$DEV_LAYOUT_TIER_WAS_UNSET" -eq 1 ] && [ "$#" -eq 0 ]; then
  RUN_SUPPLEMENTAL_TIER=1
fi

# --- (b) populate the hostile $HOME BEFORE the install ----------------------
mkdir -p "$DEV_HOME/.pi/agent/skills"
cat >"$DEV_HOME/.pi/agent/models.json" <<'JSON'
{
  "providers": {
    "host-layout-decoy-provider-no-fixture-uses": {
      "baseUrl": "https://example.invalid/decoy",
      "apiKey": "no-fixture-should-ever-read-this-value"
    }
  }
}
JSON

SKILL_NAME="host-layout-smoke-skill"
mkdir -p "$DEV_HOME/.pi/agent/skills/$SKILL_NAME"
cat >"$DEV_HOME/.pi/agent/skills/$SKILL_NAME/SKILL.md" <<MD
# $SKILL_NAME

Placed by scripts/host_like_dev_layout.sh (task 008, v0.12 requirement D)
before the pytest run, to prove a skill placed the way \`ralphctl start
--skills\` mounts one survives a full suite run under a populated,
non-isolating \$HOME (the #83 class).
MD

# --- (a) PYTHONUSERBASE computed FROM the new $HOME, once -------------------
# `env -u PYTHONUSERBASE` here matters even in the default "exported" mode:
# without it, a caller of THIS script that already has PYTHONUSERBASE set
# ambiently (any nested invocation -- e.g. a test that shells out to this
# script while running under this repo's own conftest.py autouse fixture,
# task 018 -- or simply an operator's shell with one exported) would make
# `site.getuserbase()` return that inherited value verbatim, ignoring
# $DEV_HOME entirely (PYTHONUSERBASE always wins over HOME when set). That
# silently derives DEV_USERBASE from the wrong home and is invisible in
# "exported" mode (install and run both use the same, wrongly-derived
# value, so they still agree) -- exactly the failure the `unset` mode
# exists to expose (see tests/component/docs/test_host_like_dev_layout_mechanics.py, which
# invokes this script from inside a pytest process where task 018's fixture
# has already pinned an ambient PYTHONUSERBASE).
DEV_USERBASE="$(env -u PYTHONUSERBASE HOME="$DEV_HOME" "$PY" -c 'import site; print(site.getuserbase())')"

PIP_CACHE_DIR="${HOST_LIKE_DEV_LAYOUT_PIP_CACHE_DIR:-/tmp/host-like-dev-layout-pip-cache}"
mkdir -p "$PIP_CACHE_DIR"

# Task 066: a developer host's system python3 is frequently PEP 668
# "externally managed" (Debian/Ubuntu ship an EXTERNALLY-MANAGED marker file
# in the stdlib dir since python3.11), which makes a bare `pip install --user`
# against it fail outright with "externally-managed-environment" -- the
# nightly dev-layout lane's own host hits exactly this. Detect the marker on
# the SELECTED interpreter ($PY, already checked above to be a non-venv
# interpreter with user-site enabled) rather than assuming either way, and
# pass --break-system-packages ONLY when it is present; an interpreter with
# no marker is invoked exactly as before, with no extra flag.
#
# Task 076 pins this branch with named nodes in
# tests/component/docs/test_host_like_dev_layout_mechanics.py:
# test_break_system_packages_is_passed_exactly_when_the_marker_is_present
# (both directions), test_the_pep668_install_targets_only_the_throwaway_user_base
# and test_the_marker_probe_reads_the_selected_interpreters_own_stdlib. They
# drive this script under a stub interpreter with a synthetic marker, since
# whether the ambient python3 carries one is not something a test can choose;
# a genuinely externally-managed interpreter is the `ubuntu:24.04` cell of
# task 077's matrix.
EXTERNALLY_MANAGED_MARKER="$("$PY" -c \
  'import os, sysconfig; print(os.path.join(sysconfig.get_path("stdlib"), "EXTERNALLY-MANAGED"))')"
PIP_EXTRA_ARGS=()
if [ -f "$EXTERNALLY_MANAGED_MARKER" ]; then
  # PEP 668's marker refuses the pip install *action* for this interpreter
  # no matter what target it is pointed at -- it has no notion of "this
  # target is a throwaway dir, not the system site-packages", so it blocks
  # `--user` here exactly as it would block a plain, unqualified install.
  # --break-system-packages' name describes what it does to the SYSTEM
  # python (nothing stops you clobbering /usr/lib/python3/dist-packages);
  # it does the opposite of its name in this script specifically, because
  # this install's *target* is never the system site-packages: $DEV_USERBASE
  # was computed above from `site.getuserbase()` evaluated under $DEV_HOME,
  # and $DEV_HOME is this script's own `mktemp -d` scratch dir (`$SCRATCH`,
  # removed by the `trap ... EXIT` at the top) -- never `/usr`, and never the
  # invoking user's real $HOME. So the flag only lifts a blanket refusal that
  # was never protecting anything reachable from that throwaway path.
  PIP_EXTRA_ARGS+=(--break-system-packages)
  echo "host_like_dev_layout.sh: '$PY' is externally managed" \
       "($EXTERNALLY_MANAGED_MARKER exists) -- installing with" \
       "--break-system-packages into the throwaway user base" \
       "$DEV_USERBASE (never the system site-packages)"
fi

# `.[dev]` pulls in ralphd's own runtime deps (fastapi/uvicorn/pyyaml) AND
# the test-time deps (pytest, pytest-asyncio, httpx, ...) in one step -- a
# real developer host's `pip install --user -e ".[dev]"`, not a hand-picked
# subset that could quietly drift from pyproject.toml's own `dev` extra.
HOME="$DEV_HOME" PYTHONUSERBASE="$DEV_USERBASE" PIP_CACHE_DIR="$PIP_CACHE_DIR" \
  "$PY" -m pip install --user -q --no-warn-script-location "${PIP_EXTRA_ARGS[@]}" -e "$REPO_ROOT[dev]"

# Verify the install actually did what (a) claims: `ralphd` must now import
# from under $DEV_HOME's user base, not from wherever this container's own
# system-wide install lives.
#
# Task 068 (steer 005 defect 1): `pip install --user` writes its console
# scripts (ralphctl, ralphd-engine) into $DEV_USERBASE/bin, a directory that
# is on no process's PATH by default -- a real developer host gets it onto
# PATH via ~/.profile (Debian's stock one appends ~/.local/bin), which this
# throwaway, non-interactive $HOME never sources. Every invocation below that
# is meant to resolve those console scripts (this import-path check included,
# since it shares $DEV_HOME/$DEV_USERBASE with both pytest modes and is the
# cheapest place to prove the directory is findable) must therefore put
# $DEV_USERBASE/bin first on PATH itself, exactly once, computed here and
# reused below.
DEV_USERBASE_BIN_PATH="$DEV_USERBASE/bin:$PATH"
IMPORT_PATH="$(HOME="$DEV_HOME" PYTHONUSERBASE="$DEV_USERBASE" PATH="$DEV_USERBASE_BIN_PATH" \
  "$PY" -c 'import ralphd; print(ralphd.__file__)')"
case "$IMPORT_PATH" in
  "$REPO_ROOT"/*) ;; # editable install resolves into this checkout's src/
  *)
    echo "host_like_dev_layout.sh: ralphd imported from '$IMPORT_PATH'," \
         "not from this checkout ($REPO_ROOT) -- the PYTHONUSERBASE/\$HOME" \
         "wiring did not take" >&2
    exit 3
    ;;
esac

# --- run the pytest selection under the hostile, populated $HOME ---------
# Mode decides whether the pytest *invocation itself* sees PYTHONUSERBASE.
# The install above always needed it explicit; this is deliberately a
# separate decision (see HOST_LIKE_DEV_LAYOUT_PYTHONUSERBASE_MODE above).
#
# Task cure-01-01-2: factored into a function so the supplemental pass below
# reuses the EXACT same $HOME/$DEV_USERBASE/PATH wiring and MODE branching as
# the primary run, rather than a second, driftable copy of it -- both calls
# below share the same two branches this function's own text carries once.
_run_pytest_tier() {
  # HOST_LIKE_DEV_LAYOUT_ALLURE_DIR (see the header): when set, EVERY pytest
  # invocation of this script -- the primary pass and the supplemental pass --
  # writes its Allure result files into that directory, as ONE token
  # (`--alluredir=<dir>`; a two-token form with an out-of-tree dir is read by
  # pytest's early scan as a path argument and drops the pyproject settings).
  # A per-invocation argument, never PYTEST_ADDOPTS, which would leak into the
  # nested pytest runs this suite's own tests start.
  local allure_args=()
  if [ -n "${HOST_LIKE_DEV_LAYOUT_ALLURE_DIR:-}" ]; then
    allure_args=("--alluredir=$HOST_LIKE_DEV_LAYOUT_ALLURE_DIR")
  fi
  set -- "$@" "${PYTEST_LAYER_ARGS[@]}" "${allure_args[@]}"
  if [ "$PYTHONUSERBASE_MODE" = "unset" ]; then
    # `unset` mode is ONLY about which env var decides the pytest
    # subprocess's own IMPORT path ($HOME alone, via env -u PYTHONUSERBASE,
    # per the header above) -- it says nothing about where `pip install
    # --user` put the console scripts this suite shells out to. Those
    # landed in the SAME $DEV_USERBASE/bin in both modes (the install step
    # above always exports PYTHONUSERBASE explicitly), so both modes need
    # that directory on PATH; putting it on PATH here does not re-introduce
    # PYTHONUSERBASE into the subprocess's environment and does not weaken
    # this mode's own claim.
    HOME="$DEV_HOME" PIP_CACHE_DIR="$PIP_CACHE_DIR" PATH="$DEV_USERBASE_BIN_PATH" \
      env -u PYTHONUSERBASE "$PY" -m pytest -q "$@"
  else
    HOME="$DEV_HOME" PYTHONUSERBASE="$DEV_USERBASE" PIP_CACHE_DIR="$PIP_CACHE_DIR" \
      PATH="$DEV_USERBASE_BIN_PATH" "$PY" -m pytest -q "$@"
  fi
}

cd "$REPO_ROOT"
set +e
if [ "$PYTHONUSERBASE_MODE" = "unset" ]; then
  echo "host_like_dev_layout.sh: PYTHONUSERBASE_MODE=unset -- running pytest" \
       "with PYTHONUSERBASE unset; \$HOME alone decides the import path"
fi
_run_pytest_tier "${PYTEST_TIER_ARGS[@]}" "$@"
STATUS=$?

# Task cure-01-01-2: the supplemental default run (see the header's exit-code
# paragraph and its own entry above). Same $HOME/user base/PATH as the
# primary run above -- no re-install, no re-derivation -- just a second
# selection over the same already-built environment.
if [ "$RUN_SUPPLEMENTAL_TIER" -eq 1 ]; then
  echo "host_like_dev_layout.sh: default invocation -- also running every" \
       "collected node outside the primary selection and docker/browser (supplemental" \
       "pass): -m $SUPPLEMENTAL_TIER_MARKER"
  _run_pytest_tier -m "$SUPPLEMENTAL_TIER_MARKER"
  SUPPLEMENTAL_STATUS=$?
  if [ "$STATUS" -eq 0 ] && [ "$SUPPLEMENTAL_STATUS" -ne 0 ]; then
    STATUS="$SUPPLEMENTAL_STATUS"
  fi
fi
set -e

# --- (c) re-check the placed skill's survival, and report it ----------------
if [ -f "$DEV_HOME/.pi/agent/skills/$SKILL_NAME/SKILL.md" ]; then
  echo "host_like_dev_layout.sh: placed skill '$SKILL_NAME' SURVIVED the run"
else
  echo "host_like_dev_layout.sh: placed skill '$SKILL_NAME' DID NOT SURVIVE" \
       "the run (lost under ~/.pi/agent/skills)"
fi

exit "$STATUS"
