# Testing ralphd: the layers, their recipes, and their budgets

A test is selected by its layer, its area or its lane. The layer (`unit`, `component`, `e2e`) is
the directory the module lives in; the area is the directory under `tests/component/`; a lane
marker (`docker`, `browser`, `nightly`) is applied by hand to the nodes of a lane tier. A lane
marker never takes a `unit` or `component` node out of its layer: such a node runs wherever its
module runs, in `ci/verify-task` and in the gate's unit and component shards (today the only lane
nodes below e2e are three `nightly` nodes in `tests/component/engine/`). An e2e lane node runs in
the full matrix unless it also carries the hand-set `gate` marker: the gate runs every
`e2e and gate` node whatever lane it is in ([the gate nodes](#scenarios-concurrency-and-the-gate-nodes)). No tier is derived from a module's source, and no list of node ids stands behind a selection.
The budgets (the [sweep timing targets and the collected-count ceilings](#budgets)) are checked by `tests/component/docs/test_tier_budgets.py`, which reads this file for the targets and the collection for the ceilings.

| selection | marker or path | who runs it | what it covers |
|---|---|---|---|
| unit | `unit`, `tests/unit/` | `ci/verify-task` on every task, and the gate's unit shards | modules that pass the [unit boundary](#the-unit-boundary): one function or class, no process, socket, real clock or docker |
| component | `component`, `tests/component/<area>/` | `ci/verify-task` for the areas a diff touches, and the gate's component shards | the in-process and stubbed-boundary tests of one area: a supervisor plus scripted attempts, in-process CLI, in-process hub, the docs and SPEC.md checks against the code |
| e2e | `e2e`, `tests/e2e/` | the gate runs the `gate` nodes of the e2e shards; the full matrix runs the rest | real processes, real docker, a real browser |
| lanes | `docker`, `browser`, `nightly` | a `unit` or `component` lane node runs with its layer and area: in `ci/verify-task` and in the gate's unit and component shards. An e2e lane node that also carries `gate` runs in the gate (the `e2e and gate` shards, and the browser gate's `e2e and browser and gate`); every other e2e lane node runs in the full matrix only (an `EXTENDED=true` build, and the sweep): its extended shards (`ci/extended-plan.json`: `e2e and not gate and not browser`, `browser and not gate`) in `ci/jenkins-tier.sh`, never in a per-task check | the docker-sibling tier (the L2 install-variant nodes are in it), the browser tier, and the individual nodes marked `nightly` for being inherently slow |

## Recipes

    # verify one task: `unit` plus the component shards of the areas the diff
    # touches (the one to reach for while working; never a whole tier)
    ci/verify-task

    # a single module or node id, while working on it -- seconds
    .venv/bin/python -m pytest -q tests/component/docs/test_tier_budgets.py

    # one layer, in parallel
    .venv/bin/python -m pytest -q -m unit -n 8 --dist loadfile

    # one area, in parallel
    .venv/bin/python -m pytest -q tests/component/spend -n 8 --dist loadfile

    # everything outside the lanes, in parallel (what the dev-layout script selects by default)
    .venv/bin/python -m pytest -q -m "not docker and not browser and not nightly" -n 8 --dist loadfile

`-n 8 --dist loadfile` is the parallel recipe: `loadfile` keeps a module's tests
on one worker, which is what the module-scoped fixtures in this suite assume.
The e2e lane nodes without `gate` are run by the full matrix's extended shards, which
`ci/jenkins-tier.sh` runs through pytest directly ([CI](ci.md#stages)). `scripts/host_like_pytest.sh` and
`scripts/host_like_dev_layout.sh` are a developer's own host-layout runs: no lane runs either.

## How a node is selected

`pytest_collection_modifyitems` in `tests/conftest.py` stamps every collected item with its layer
marker from the node id's directory. It does nothing else to the selection:

1. a `docker`, `browser` or `nightly` marker is applied by hand, to a node or a module, and only
   by hand. `nightly` is for a single node that is inherently slow (a real backoff or outage
   schedule under test, or a real nested-pytest-subset run) rather than merely unoptimised, so
   its module's other nodes stay in the default selection;
2. a node of a lane gets the lane's bound (`_apply_nightly_lane_timeout`) unless it states its own
   `pytest.mark.timeout`;
3. every item's Allure parent suite is its lane or its layer ([Allure](#allure-results---alluredir-one-directory-per-tier)).

A module that spawns a real engine, a real `ralphctl` or a real sleep is a component test when it
drives one area's behaviour with the process boundary stubbed, and an e2e test when the claim is
about the boundary itself ([where a new test goes](#where-a-new-test-goes-and-the-per-task-recipe)).

## The three layers

Every test module lives under exactly one of three directories, and the layer is
declared by the directory alone:

| layer | directory | marker | what lives there |
|---|---|---|---|
| unit | `tests/unit/` | `unit` | modules that pass the unit boundary |
| component | `tests/component/<area>/` | `component` | the in-process and stubbed-boundary tests of one area |
| e2e | `tests/e2e/` | `e2e` | real processes, real docker, a real browser (browser tests also carry `browser`) |

`<area>` is one of nine: `engine`, `judges` (review, verify, verdict gate,
petitions, amendments), `spend` (budget, pricing, provider caps), `cli`, `hub`,
`container` (privsep, uid isolation, run-secrets, the container entry),
`distributed`, `docs` (docs and spec conformance) and `install` (packaging,
skills install, bundles). A module that spans areas lives where most of what it
drives lives. `pytest_collection_modifyitems` in `tests/conftest.py` applies the
layer marker from the node id's directory (`tests.tier_layers.layer_of`), so no
module sets `unit`, `component` or `e2e` by hand. Shared data, fixtures and the
stub programs stay in non-test directories (`tests/data/`, `tests/fixtures/`).

### The area table

One checked-in table, `tests/data/layers/area-table.json`, maps `src/ralphd/` path
prefixes to the nine areas (`tests.tier_layers.area_for_path`): a key is a file or a
directory ending in `/`, and the longest matching key wins. The engine package is the
default (`engine`); the table carves out the files that belong elsewhere: the review,
verify, verdict-gate and plan-review prompts with `petitions.py` and `findings.py` go to
`judges`, `pricing.py`, `pricing_aws.py` and `spend_caps.py` to `spend`, `privsep.py` and
`siblings.py` to `container`, `cli/web/`, `cli/ui_server.py` and the run-index renderers to
`hub`, the image and version-pin code with the skills install to `install`, and the L2
harness package `testing/l2/` to `distributed`. The guard
(`tests/component/docs/test_area_table.py`) fails on a value that is not one of the nine
areas, on an area no key names, on a key that names no path, and on a source file of the
package the table does not resolve. A module is placed by the source it drives, never by
its name: a module that checks the hat prompts drives `src/ralphd/prompts/` and is an
`engine` test, and a run-directory compatibility module drives the engine's state loader
and is one too. A module that spans areas lives where most of what it
drives lives, counted in collected nodes: a `ralphctl fault` module whose nodes mostly call
`engine/state.py`'s fault shaping before a few CLI cases is an `engine` test, whatever its
name says. A module that starts a process, opens a socket, sleeps or reads the wall
clock is a component test even when it drives a pure function.

Every test module lives in a layer directory: there are no flat `tests/test_*.py`
modules and no `tests/flows/` directory. A module holding both `docker` or `browser`
nodes and others is split: those nodes live in `tests/e2e/` (in a module named
`test_<module>_docker.py` or `test_<module>_browser.py`, marked `e2e` by the directory) and
the rest stays below. New tests go straight into a layer directory.

### The layout guard

The **layout guard** (`tests/component/docs/test_test_layout_guard.py`,
`tests.tier_layers.layout_problems`) fails on:

* a test module outside `tests/unit/`, `tests/component/<area>/` and
  `tests/e2e/`, and on a `tests/component/` module outside the nine areas;
* a layer marker that contradicts its directory, applied in any file of a layer
  directory by a decorator, `pytestmark`, a parametrize `marks=`, a `Mark(...)` or an
  `add_marker` / `applymarker` call. The marker is judged by value, not spelling, with the
  same analysis the ambient marker's guard uses: `pytest.mark.e2e`, `from pytest import mark`
  then `mark.e2e`, an aliased module, `MARK_GEN.e2e`, `getattr(pytest.mark, "e2e")` and a name
  bound to any of them are the same marker. Reading a marker (`get_closest_marker`) is not
  applying it. This source check names the line;
* an item that carries, at the end of collection, a layer marker other than its directory's,
  however it got there. A real `pytest --collect-only` session of the layer directories
  (`tests.tier_layers.collected_layer_contradictions`, with the `tests/tier_dump.py` plugin)
  reads each item's markers with pytest's own `iter_markers()`, the markers `-m` selects on, so
  no spelling is involved: a conftest hook that applies the marker through a bound
  `add_marker` alias, `operator.methodcaller`, a name looked up in a dict, or a conftest
  outside the layer directories is named by node id. A collect-only session that fails is a
  problem too, because its items cannot be judged.
* a file outside `docs/prds/` that selects by the retired `smoke` or `fast` tier name through the
  `-m` flag, or declares either name as a marker (an entry in any position of a pyproject or ini
  `markers` list, bare or with a description, under a bare, quoted or dotted `markers` key, or a
  line of a TOML string value that pytest splits into lines; an `addinivalue_line`; an
  `-o markers=...` option; a `pytest.mark.<name>` use). `tests.tier_layers.retired_tier_problems`
  reads every first-party text file by the listing described below. It decodes first and matches
  second: no pattern is matched against the raw text of a line to decide whether it holds an
  option. A shell script (a `.sh` or `.bash` file, or one whose `#!` line names a shell) is read
  whole, as bash reads it: a quoted string runs over every line it spans, quoted fragments that
  touch are one word, an unquoted newline or control operator ends a command, and a comment, a
  here-document line and the script of `<shell> -c` or `eval` are read as commands too; a command
  is named at the line it starts on. A command substitution (`$(...)` or backticks, unquoted or
  inside double quotes, where an escaped `\$(` or backtick opens none and a quote or `)` inside
  the substitution's own script does not end it) whose script is one `printf` or `echo` of literal
  words is replaced by the output bash gives it, split into words when unquoted, so
  `pytest $(printf %s -m) <name>` selects `<name>` and `"docker(mode='$(printf %s -m <name>)')"` is a
  keyword value; any other substitution keeps its text in the word and its script is read as
  commands of its own. Any other file is
  read by logical lines: each is split into the words bash makes of it, and a command wrapped over
  backslash continuation lines (and an argv list wrapped between `-m` and its expression) is one
  line, named at its first. The join is read the way each tool reads it: the shell deletes a
  backslash-newline, so a word split over one is a single word; a make recipe also drops the next
  line's leading tab; an ini reader puts a space there. Quotes are resolved (`'fa'"st"` is one
  word, `$'...'` is decoded, so `$'-\x6d'` is `-m`), and outside a script the comma-separated
  quoted literals of an argv list (`["pytest", "-m", "<expr>"]`) are decoded as their own syntax;
  literals that touch without a comma are pieces of one bash word, not a list. Only then are the
  `-m` options looked for among the decoded words, as pytest's argument rules read them: `-m <expr>`,
  `-m<expr>`, `-m=<expr>`, `-m` after value-less short flags (`-qm <expr>`), and `--markers`,
  which the guard reads the same way. The value is read as the pytest mark expression it is
  (`and`, `or`, `not`, parentheses, marker names and `name(keyword=value)` matchers), and a retired
  name is a reference only where it names a marker: in `docker(mode='fast')` the marker is
  `docker`, and `mode` and `'fast'` are a keyword and its value. A TOML, ini/cfg or Python file is
  also parsed by its own parser (`tomllib`, `configparser`, `ast`), so a triple-quoted, escaped or
  inline-table string, an argv list of joined literals or an `addinivalue_line` reads as pytest
  receives it, and a `markers` entry names the marker pytest registers (`<name>`, `<name>: ...`,
  `<name>(args): ...`). `docker`, `browser`, `nightly` and the layer names are the selections that
  remain. `tests/retired_tier_cases.py` records the guard's cases as tracked files; what each
  expects is never written by hand: the e2e node
  `test_the_retired_tier_cases_match_real_bash_and_real_pytest` runs real bash over every recorded
  script and real `pytest --collect-only` (or `--markers`) over items that carry or lack each
  retired marker, and fails when a recorded word list or name list differs, and the component node
  `test_the_recorded_cases_are_decoded_as_bash_does_and_named_as_pytest_reads_them` holds the guard
  to the same record (`tests/component/docs/test_test_layout_guard.py` plants the remaining
  shapes).
* a `-m` selection annotated "everything outside the lanes", on its own line or in a comment on
  the line above, that does not exclude all three lanes (`not docker and not browser and not
  nightly`). The same function names the line and the lane it keeps.

The lint lane runs both checks, so a contradiction fails lint even when Ruff passes;

The guard's own scan of the whole checkout (`tests.tier_layers.list_test_modules`) defines the
module set and nothing first-party is exempt: a flat module, a module under a directory such as
`tests/flows/`, or a module in `src/`, `scripts/`, `tools/` or any other first-party directory
is named, by path, as outside the layer directories. The scan skips only generated and
third-party trees, told apart by what they are rather than by a name or a marker file a
first-party tree could also carry. In a git checkout, git decides what is first-party:

* a tracked file is first-party, so a tracked test module is named wherever it sits: a tracked
  `conda-meta/` or `pyvenv.cfg` fixture beside it, or a tracked path under `build/` or
  `node_modules/`, never hides it;
* a file git ignores is generated and skipped;
* an untracked file git does not ignore is scanned unless it sits in a generated tree by
  identity (below), and a directory git tracks any file under is never an environment.

The identity rules, which apply to every directory of a tree outside git:

* at any depth, a virtualenv or conda env whatever its name (a `pyvenv.cfg` with a `home` key,
  or a `conda-meta/history` file), another checkout (a nested directory holding `.git`, such as
  a git worktree or a Jenkins lane clone), and the names a tool reserves for its own output:
  `.git`, `__pycache__`, `node_modules`, `site-packages`, `dist-packages`, `*.egg-info`,
  `*.dist-info`;
* at the checkout root only, the outputs and tool state written there: `build`, `dist`,
  `artifacts`, coverage, junit and Allure output, `.lanes`, `.venv` and the tool caches.

So a package such as `src/ralphd/engine/env/`, `src/ralphd/build/` or `tools/venv/` is scanned
like any other directory, and only becomes a skipped tree once it is an uncommitted virtualenv.
The guard is shown on planted temp trees: a stray module (flat, under `tests/flows/` and in
first-party directories outside `tests/`, including ones named like generated trees), a
`tests/component/` module outside the nine areas, a layer marker that contradicts its
directory, virtualenvs, other checkouts and root-level outputs skipped by identity, and planted
git repositories where a tracked environment fixture never exempts a test module.

The lint lane runs the guard too, so a misplaced test module or a contradictory layer marker fails the
gate's lint even when ruff passes: `ci/jenkins-tier.sh lint` builds the lane's venv offline from the
wheelhouse (the project and its test dependencies, as a shard's), then runs `ruff check`,
`ci/check_layout.py` (the source check, standard library only) and `ci/check_layout.py --collect` (the
collect-only check). It runs all three even when one fails, and fails if any does. Their output is
appended to the lane's `ruff-report.txt`, which the CI summary shows.
`tests/component/docs/test_jenkinsfile_gate_guard.py` runs the real lint tier over planted trees with a
passing ruff and rejects a flat module, a module under an unknown area or an unlisted directory, a
decorator, `pytestmark` or parametrize `marks=` that contradicts the directory, and a conftest that
applies a contradictory marker at collection (through a bound `add_marker` alias,
`operator.methodcaller`, a dict lookup, or from `tests/conftest.py`). It fails when the lint tier stops
invoking either check or swallows its failure.

The Jenkinsfile structure guard `tests/unit/test_jenkinsfile_guard.py` also pins the bounded workspace and history
of the CI jobs (`test_the_images_job_cleans_its_workspace_and_every_job_bounds_its_history`, its rejection test over
mutated copies, and `test_the_workspace_and_history_check_fails_on_the_0_42_files`): `onNode` of
`ci/images.Jenkinsfile` removes only its own workspace and `@tmp` in a `finally`, the three jobs' discarders keep by
age (14 days), non-main branches of the root job keep at most 10 builds, and `publishHTML` uses `keepAll: false`.

### The unit boundary

A module goes to `tests/unit/` only if its tests stay inside their own process and their own
temp dir. `tests/unit_boundary.py` enforces that while the body of each `tests/unit/` test
runs (the `call` phase, in the test's own thread; `tests/conftest.py` registers its
`pytest_runtest_call` wrapper). Five breaches fail the test, each with a message that names
it (`unit boundary breach (<kind>): ...`):

| kind | what trips it |
|---|---|
| `subprocess` | `subprocess.Popen` (so `run`, `check_output`, asyncio subprocesses), `os.system`, `os.posix_spawn`, `os.fork` |
| `socket` | a `socket.socket` that is not the wrapper of an existing descriptor (`socket.socketpair()` and asyncio's self-pipe stay legal) |
| `sleep` | `time.sleep`, however the name was imported, and an `asyncio.sleep` that is not one of the two legal forms below (including one wrapped in a task by `gather` or `wait_for`) |
| `wall clock` | `time.time`, `time.time_ns`, `datetime.now`, `utcnow`, `today`, `date.today` |
| `write outside the temp dir` | `open` for writing, `os.open` with a write flag, `mkdir`, `remove`, `unlink`, `rmdir`, `rename`, `replace`, `symlink`, `link`, `truncate`, `chmod`, `chown`, `utime`, `setxattr`, `removexattr`, `mkfifo`, `mknod`, `lchown`, `ftruncate`, `fchmod`, `fchown`, `sqlite3.connect` (an in-memory database stays legal) on a path outside the session's pytest temp dir, or with an argument outside the accepted set below. Accepted forms keep the effective-path check: a relative path given with a `dir_fd` is resolved against that descriptor's directory (an unresolvable descriptor counts as outside), an absolute path is judged as given, a call that acts on the directory entry it names (`unlink`, `remove`, `rmdir`, `mkdir`, `rename` and `replace` on both names, the new name of `symlink` and `link`, `mkfifo`, `mknod`, `lchown`, and any call given `follow_symlinks=False`) is judged by that entry, never by the target a symlink there points at, a call that follows a final symlink is judged by the target, and an exact `int` given in place of a path (`os.utime(fd)`, `os.fchmod(fd)`, `open(fd, "w")`) is judged by the file it names (a pipe, a socket or an unlinked file is in no tree and stays legal, and so does a read-only wrap). The check does not depend on how the function was reached: the wrappers are installed when the plugin is imported, before any test module is collected, so a name bound at collection time (`from os import open`, `_open = os.open`) is the wrapper; an audit hook (`sys.addaudithook`) judges a write that reaches the C layer any other way (`posix.open`, `io.FileIO`, a name bound earlier, a C extension). The audit event does not carry `open`'s `dir_fd` or any call's `follow_symlinks`, so through that route a relative path opened by a call that passes `dir_fd` (or arguments the hook cannot read) counts as outside, and a call that may follow a symlink is judged by both the entry and its target. The import system caching bytecode in a `__pycache__` directory is not the test's write, and neither is coverage.py's own data file (the file `COVERAGE_FILE` names and the per-process files `<name>.<suffix>` beside it): a run with per-test contexts (the mutation test map) connects it from inside every test, and any other file next to it is still judged. Both act only while a test body is guarded |

The guarded call raises `UnitBoundaryBreach` at the call site; a test that swallows it still
fails when the body ends. `tempfile` is pointed at the pytest temp dir for the body, so
`tempfile.TemporaryDirectory()` stays legal. An `asyncio.sleep` is judged where the `sleep` coroutine starts, so how the loop schedules the timer (`call_later`, `call_at`, an override that delegates, a wrapper around either) does not matter. Other sleeps and clock reads are caught by a per-thread
profile hook on the C call, which sees a name imported before the test began. Only a call made
from Python source outside the standard library and installed packages counts, so asyncio's
monotonic clock and a logging record's timestamp are not the test's. The **clock adapter**,
`tests/event_wait.py` (`CLOCK_ADAPTER_MODULES` in the plugin), may sleep and read the real
clock on purpose, and a call made from it is allowed: that is where `wait_for_event` and
`settle` (a bounded pause for a test that must see something *not* happen) keep the real
clock. A test that needs a real process, socket or clock belongs in
`tests/component/<area>/`. `tests/component/docs/test_unit_boundary.py` proves each
breach kind with one `pytester` node that plants the breach in a temp module under
`tests/unit/`, and proves that the adapter, library clock reads, in-process sockets and writes
under the temp dir pass. One table-driven node per side (sleep, write) plants a unit test for each
form outside the accepted sets and asserts the breach, and a completeness node names the forms the
table must keep.

The boundary is fail closed. It accepts a small documented set of forms it can prove and
treats everything else as a breach: an unprovable sleep or write argument is a breach. It never
works out what Python would do with an unusual object to decide a call (no descriptor, `__index__`, `__fspath__`
or comparison protocol is run on an object of the test's own to judge it, and no clock is measured). Once a write is refused, the message names the resolved path the call would have written. `open` and `io.FileIO` take a descriptor before a path, so for them an object with `__index__` (a `str` subclass included) is asked once, after the breach is decided, and the message names the file that descriptor points to: a write-mode `open` or `io.FileIO` given an indexed `str` subclass fails naming `open` and the descriptor's file before any byte changes, whatever path its text spells. Any other call names the text a refused `str` or `bytes` subclass holds, read with the base type's own methods. A
type is matched against a listed type by identity (`type(x) is int`), never by `==` or a hash
lookup, so a metaclass that compares equal to a listed type does not make its instances listed.

**An `asyncio.sleep` of the test's own is legal in two cases only.**

1. The delay is zero and its type is exactly `int` or exactly `float`: `asyncio.sleep(0)` and
   `asyncio.sleep(0.0)`, a bare yield to the loop. A `bool`, a subclass of either, a `Decimal`, a
   `Fraction` or any object with its own comparison or `__bool__` is not provable.
2. The running loop is in the fake-clock registry in `tests/unit_boundary.py`: its exact type is
   listed in `FAKE_CLOCK_LOOP_TYPES` (`FakeClockLoop`, a virtual-time loop that jumps to its next
   timer, is the one entry), or the test registered that loop object by identity with
   `register_fake_clock_loop(loop)`. A loop is a fake clock because it is registered, never because
   of how its `time()` behaves: the stock clock, an offset, scaled or delegating override and a
   fixed-tick clock that is not registered are real. A subclass of a registered type is not
   matched.

Any other `asyncio.sleep` raises `UnitBoundaryBreach` naming `asyncio.sleep` (a positive sleep delegated through a coroutine on a loop whose clock ticks off `time.monotonic()` included), including a delay
whose comparison raises. A sleep awaited by the standard library or an installed package is not
the test's.

**A guarded write takes its path and descriptor arguments only from this set.** That covers
every path argument of the call: the source of a `symlink` (the text the link holds) and of a
`link` (with its `src_dir_fd`) as well as the new name, though only the new name is judged by its
effective path. `symlink` and `link` are wrapped on the `posix` module too, because their audit
event carries a source Python has already converted.

* an exact `str` or exact `bytes`,
* a standard-library pathlib path object (exactly `PurePath`, `PurePosixPath`, `PureWindowsPath`,
  `Path`, `PosixPath` or `WindowsPath`),
* an exact `int` descriptor, for a call that takes a path or a descriptor, and
* for `dir_fd`: absent, `None` or an exact `int`.

Outside that set the call raises `UnitBoundaryBreach` naming the operation, before the target
changes: a `str`, `bytes` or `int` subclass (a `bool` too), any other object with `__index__` or
`__fspath__` or both (a `py.path.local` among them: pass `str(path)`), a write-mode `open` or
`io.FileIO` given an `opener` (the opener decides the real open, so it cannot be proved; the
plain function `tempfile.TemporaryFile` defines for its own `O_TMPFILE` open is the one
exception, and its path is judged as usual), a `dir_fd` that is not an exact `int`, and a mode,
flags or `follow_symlinks` argument that is not an exact `str`, `int` or `bool`. Calling a write
with its path missing is unprovable as well. A call reached below the os module (`posix.truncate`)
shows the audit hook the descriptor Python already resolved, an exact `int`, and is judged by
the file that names.


### `covers`: which test owns a SPEC clause

`@covers("SPEC §4.2")` (`tests/covers.py`, also `pytest.mark.covers(...)`, `pytestmark`
and parametrize `marks=`) says the test owns that clause. It is registered and usable at
every layer. A clause is `SPEC §<number>`, the number of a numbered heading of `SPEC.md`
outside a code fence, or a PRD requirement id that SPEC absorbed (not checked against SPEC).
`reference=True` marks a test that only exercises a clause another layer owns, and a
reference is never an owner.

`tests/covers_ratchet.py` and `tests/component/docs/test_covers_guard.py` read the
`covers` calls from each test module's syntax tree and fail on:

* a SPEC clause no test owns that `tests/data/ratchets/covers-baseline.txt` does not list;
* a clause owned at two different layers (two owners in one layer are fine, and the
  layer is the one the module's directory gives);
* a `SPEC §` clause that no heading carries (a typo, or a removed section);
* a baseline entry that a test owns now, that SPEC no longer has, or that was not unowned at
  the launch tree;
* a baseline line whose `# area: <area>` tag names an area of the drained set
  (`tests/data/ratchets/drained-areas.txt`, below): a drained area's clauses all have an owner.

The baseline is the shrink-only list of clauses nothing owns yet: the frozen seed
`covers-launch.txt` (digest pinned) holds the clauses unowned at the launch tree, and the
baseline starts equal to it. So a SPEC clause added later is refused until a test owns it, and
owning an old one means deleting its baseline line in the same change. A T2a area's clauses are
drained by owning tests at the lowest layer that observes them; the entries left are the engine's
and the CLI's. The guard is shown on planted trees: a new unowned clause, a clause owned at two
layers, a higher-layer reference that passes, a typo'd clause, a stale entry and an entry tagged
with a drained area.

Every baseline line carries a trailing tag, `SPEC §4.4  # area: judges`, naming the one of the nine
areas of `tests/data/layers/area-table.json` whose source the clause describes. The readers of
`covers-baseline.txt` and of the three allowlists below take the text before the `#` as the entry, so
a tag never changes what an entry names. A tag is a comment of the data file, not a second
list: the frozen `*-launch.txt` seeds carry none.

### The area guards of the ratchet data

`tests/data/ratchets/drained-areas.txt` is the checked-in set of drained T2a areas (docs, judges,
spend, hub, install, container, distributed), one per line; it starts empty and the task that drains
an area adds the area, so the set only grows. `tests/ratchet_areas.py` holds two guards over it,
proven on planted trees with a fixture drained set in
`tests/component/docs/test_ratchet_area_guards.py`, and the module runs as
`python -m tests.ratchet_areas [--root DIR]`, which prints one `file:line: problem` per violation and
exits 1 when there is one:

* the **covers guard** fails on a `covers-baseline.txt` line with no `# area: <area>` tag, on a tag
  that names none of the nine areas, and on a line tagged with a drained area: by then every clause of
  that area has an owning test, so the entry is removed, and the entries left are the engine's and the
  CLI's;
* the **allowlist guard** fails on a `fake-clock`, `nested-pytest` or `stub-env` allowlist entry whose
  module is under `tests/component/<area>/` of a drained area and whose line does not end in
  `# needs: engine-clock`, the tag for an entry only an engine-side clock can drain.

A drained area's tests reach docker and "today" through fixtures, not the host. The hub's delete tests
serve the hub's own server from a thread (`tests/hub_inprocess.py`, fixture `make_hub`) over the same
`FakeDocker`, which answers `docker inspect <name>` and `docker ps -aq` from the records and ids a test
states, so the hub's removal sequence is asserted on the fake's recorded argv. The fake holds
containers (id, name, state, labels, image, binds): `docker run` creates one and writes `--cidfile`,
`docker rm -f` forgets it, `docker ps` answers label filters and `--format`, and `docker inspect`
answers by id or name. A test seeds containers with `add_container` or through the name sets `live`,
`exited` and `records` (`listed`, when set, is what every `ps` prints), and makes a listing, an
inspection or a removal fail with `ps_error`, `inspect_error` or `rm_error`. `InProcessCtl` drops the
containers a command launched once it returns, unless the test sets `keep_containers`. A hub test whose
subject is a payload or a proxied route serves the hub's server from a thread with
`tests/conftest.py`'s `hub_in_process`; `test_cli_ui.py`, whose subject is the `ralphctl ui` command
itself, runs it in process (fixture `hub_ui`, `tests/hub_inprocess.py`): the command line goes through
the CLI's own parser and `cmd_ui` serves from a thread, and the fixture returns on the event of the
command starting to serve (or ending without serving), never after a poll. A live-iteration test of
the runner answers its spawn with an in-process fake child whose stdout the test feeds, and awaits
the pump asking for the next line, so it reads no clock and starts no process. The real `ralphctl ui`
process (`UiServer`, fixture `ui`) lives in `tests/hub_process.py` for the e2e browser tests and the
modules that start it. The spend area's
`tests/component/spend/conftest.py` installs, for every test there, `tests/docker_boundary.py`'s
`FakeDocker` in place of the docker client (`ralphctl` calls docker through `cli.main.sh`; the fake
answers that argv in process and records it, and `InProcessCtl` is the CLI runner over it): no docker
process starts and no `STUB_*` variable is set. The install area's `tests/component/install/conftest.py` installs the
same fake for its tests with an honest image cache: `FakeDocker.images` is the set of refs the daemon has (`None`
means every image exists), `image_ids` states the content id of a ref, and a `docker build` the CLI streams is
answered through the `subprocess` seam of `cli.main` (the lines and status come from `build_lines` and
`build_fails`, the `-f` file's text is read as the build runs into `dockerfiles`, and a build that succeeds adds its
tag to `images`). The skills CRUD API over a live engine process is the install area's e2e module
(`tests/e2e/test_skills_api_engine.py`). Any other start of the client, from any module and
by any road (`subprocess` with an argv or a shell command line, `os.system`, `os.exec*`,
`os.posix_spawn`), is refused by a `sys.audit` hook with `DockerLaunched` and recorded. The hook
judges the program a start runs (an `executable=` or a spawn path, else the argv's first word) as
well as its argv words, and finds a relative program (or relative PATH entry) under the `cwd` the
start names, since that is where the child looks. A program counts as the client when it is named `docker`, or when it
resolves through PATH and symlinks to a file named `docker` or to the host's own client (the same
file or the same bytes) under any name. A child process that starts it runs a canary `docker` put
first on PATH, which only records that it ran. Either fails the test, even when the code under test
swallows the exception. The same conftest freezes the built-in AWS rate table's "today"
(`PRICING_TODAY`), so a pricing date check reads injected dates, never the host clock or the
checkout's file dates. The as-of test also checks the age at two more injected days, so a
host-clock read gives a different number for at least one of them. It runs every date check with
C-level calls watched (`sys.setprofile`), so a read of the `time` clock, a clock-reading `datetime`
constructor or a file's `stat` fails however it was reached (alias, `from time import`, `getattr`).
It also fails if the spend tests or `tests/docker_boundary.py` spell such a read in their source.
A child process's date is a host date too: `test_pricing_aws.py` starts no process (every start is
refused before it happens, and a swallowed refusal still fails the test), and the same source scan
rejects a host-clock command (`date`, `hwclock`, `timedatectl`, ...) spelt as an argv or a command line.

### The fake-clock and nested-pytest ratchets

Below e2e, a test should neither wait on the real clock nor start a second collection.
`tests/below_e2e_ratchets.py` scans the test modules under `tests/unit/` and
`tests/component/` (`tests/e2e/` is outside the scan) on the syntax tree, with imports
resolved (a name that two imports anywhere in the module bind stands for both, so an
unrelated local import never hides an alias):

* **fake clock**: `time.sleep`, a call of `asyncio.sleep` (or of a `functools.partial` of it,
  called straight away) whose delay the scan cannot prove zero, and a use of `time.time`,
  `time.monotonic`, `datetime.now` or `datetime.utcnow`, called or passed along. The scan is
  fail-closed: it does not evaluate the delay the way Python would, it accepts exactly three
  static forms, positionally or as `delay=`, and flags everything else (a call that gives no
  delay passes, since none is given):
  * form A: an int or float literal (a bool is not one), optionally behind one unary `+` or `-`;
  * form B: a module-level name in the same module, bound once to a form A literal and never
    rebound in that module (no second binding in any scope, no `global` or `nonlocal`, no
    `from x import *`);
  * form C: a plain name whose only binding in its own scope (a function, a lambda, a
    comprehension or the module) is one assignment to a form A literal or a form B name.

  A chained assignment (`d = e = 0`) is one assignment of the value to each plain-name target,
  for forms B and C alike. A name is looked up in the scope Python evaluates it in: a function's defaults, decorators
  and annotations, a lambda's defaults, a class's decorators, bases and keywords, and a
  comprehension's first iterable belong to the enclosing scope, not to the node's own. A class
  body is never a form C scope, and no name read in a class body is provable, since the
  metaclass supplies that namespace. A type parameter counts as a binding on both sides.
  Inside a class Python mangles a `__name` (not a `__dunder__`) to `_Class__name`, so a
  `__name` read there is never provable, and a binding of one there counts under both
  spellings.

  A nonzero delay in form A, B or C is flagged as a non-zero literal. An unprovable delay is
  flagged as one the scan cannot prove zero: a subscript, a call, an attribute read, `*` or `**`
  unpacking at the call site, a conditional, boolean, binary or comparison expression, a
  comprehension, a lambda, an f-string, a walrus, a function parameter, or a name with more than
  one binding. A use of `asyncio.sleep` that is not a call (bound to another name, passed along,
  or an uncalled partial) is flagged as well. Assigning to `asyncio.sleep`, or replacing it with
  `monkeypatch.setattr`, is not a use. A new spelling of an unprovable delay is handled by checking
  that it falls outside forms A to C, never by teaching the scan to resolve it, and
  `tests/component/docs/test_below_e2e_ratchets.py` holds a table with a row for every kind of
  expression outside the forms, plus an assertion that fails when an `ast.expr` subclass of the
  running Python is neither a form nor a row of that table. There is no per-line exemption
  marker: the shrink-only allowlist below is the only one;
* **nested pytest**: `pytest.main`, `pytester.runpytest_subprocess`, a subprocess call whose
  arguments name `pytest`, and a `"-m", "pytest"` command line. `pytester`'s in-process run is
  not nested pytest in this sense.

Each ratchet has a shrink-only allowlist of modules, `tests/data/ratchets/fake-clock-allowlist.txt`
and `tests/data/ratchets/nested-pytest-allowlist.txt`, seeded from the same scan at the launch
tree (the frozen `*-launch.txt`, digests pinned). The guards,
`tests/component/docs/test_below_e2e_ratchets.py`, fail on an offending module that is not listed
(a new module with the offence, in any layer below e2e), on a stale entry whose module left the scan
(moved to `tests/e2e/`, or deleted) or no longer offends, and on an entry that was not a launch
module. Entries are keyed by current module path: a `git mv` of a listed
offender into `tests/component/<area>/` renames its line in the allowlist and the seed in the same
commit, and a new module with the same offence still fails. A move to `tests/e2e/` deletes the entries in the same commit, and a
move never adds one. A T2a area's entries are drained by moving the test onto the injected clock,
into an in-process call or onto the hermetic fixture, and a test that needs a real process, a real
sleep or ambient state moves to `tests/e2e/` (a `STUB_*` entry that moves there is renamed in the
allowlist and the seed, since that ratchet scans every layer). The engine's and the CLI's entries are
left. Real-clock reads that a test needs on purpose go through the clock adapter
(`tests/event_wait.py`), which is not a test module and so is not scanned: `wait_for_event` and `settle`
for a sync test, and `EXPIRED_DEADLINE` and `EXPIRED_DEADLINE_EPOCH` for a test that hands the engine a
job deadline already spent (plain numbers below any real clock reading, so the test reads no clock), and
`wait_for_event_async` for an async test that polls the disk while the subject runs on its loop. A
drained module reads no real clock through the adapter either: an async test that drives the engine's
task and watches the run from outside awaits `StatusWatch` from the same module, which wakes on the
run's own `status.json` publications (every one, not a sample) and on the task's end, and reads no clock.

### The document conformance family

What a document says about the code is checked in one family,
`tests/component/docs/conformance/`. `tests/doc_corpus.py` holds its machinery: a
`Corpus` reads each checked document from disk once and runs each parse of it once
through `Corpus.parsed(rel, parse)`, which caches the result per document and
parse function. Its lines, its flattened and lower-cased text and its heading index
(behind `Corpus.section`) are such parses, and so is each surface's own extraction:
`_command_doc` (a document's code spans and flag claims) and `_tutorial` in
`test_command_surface.py`, `_name_doc` (its routes, fields, cited tests, dotted
paths and identifiers) in `test_name_claims.py` and the retired-name scan
`test_stop_states.py::retired_wording`. A document is split into lines once, by `Corpus.lines`, and
every extractor that reads a whole document line by line (the heading index,
`_command_doc` and its code spans, the sibling-cleanup scan) is a parse of that
one list, `Corpus.parsed_lines(rel, parse)`, never of the text, so a new
line-based extractor adds no split. What a clause reads out of one section is a
parse of that section, cached the same way through `Corpus.parsed_section(rel, heading, parse)`:
SPEC.md 10.1's, 10.2's and 6.2's table rows are one `_table_rows` parse each,
however many clauses read them. Checkers take the parsed record, never the raw
text. The session-scoped `corpus` fixture of `conformance/conftest.py` hands that
one `Corpus` to every test, so adding a check on a document that is already parsed
costs nothing to parse; a drifted copy (`Corpus.drifted`) reuses every parse of a
section its drift left unchanged. Each module's parse-once test
(`test_command_surface.py::test_each_document_is_read_and_parsed_once` and its
namesakes) runs its clauses twice on the session `Corpus` and fails, through
`repeated_work`, when any document is read or parsed by the same parse more than
once (`Corpus.reads`, `Corpus.parses`), when a whole document is split into lines
more than once (`Corpus.line_splits`), or when a document or section text the
corpus served, or a document's shared line list, reaches the same function more
than once. The watch is `doc_corpus.observing()`: while it runs, every served text
and line list is counted each time a function of the test tree is handed one, and
each time a library function or a `str` or `list` method runs on one in code that
was not itself handed it. A handoff is counted for every watched argument of the
call, whichever position it holds and whether it is passed by keyword or inside
`*args` or `**kwargs`, so two calls that share only their second line list hand
that list twice. `parsed_lines` handing the list to its parse is one such
handoff, so a direct call of a line-based extractor on `Corpus.lines(rel)` beside
its cached parse, or two such calls, is reported as the list handed twice. The family's
autouse fixture (`conformance/conftest.py`) holds every test under it except the
drift tests, whose drifted corpus no guard reads, and the counts accumulate on
the corpus, so the guard reports a repeat that two earlier calls made before it
ran, not only one made inside its own run. A parse that bypasses the cache, one
helper that two cached parses both run on the same section or line list, a
second line split of a document and a line-based extractor run twice on the
shared list are all reported. A document that a test of the family reads from
disk itself (`Path.read_text`, `read_bytes` or `open` on README.md, SPEC.md or a
docs/*.md, by anything but `Corpus.text`) is reported too: `repeated_work` names
the document and the count, and the autouse fixture fails the test that made the
read, so a document is only ever read through the session `corpus`. The
command-surface tests hold the guard to each of them on planted corpora, and to
the one split of SPEC.md and `docs/cli.md` across every clause of the surface. A statement a
document makes is a `Clause`: an id, the documents it reads, a check that returns
the ways the statement is false, and (where an edit can break it) the edit that
breaks it. Each module holds one parametrised test that runs every clause of one
surface against the real documents, and one test that plants each clause's
drift in an edited copy of its document (`Corpus.drifted`) and requires the
failure to be an `AssertionError` that begins `conformance clause [<id>]` and
names the documents, so a drifted sentence fails a test that names the clause it
broke. The tree is never edited.

* `test_command_surface.py`: the tutorial's steps and verbs, every `--flag` and
  `ralphctl <verb> <action>` in `docs/cli.md`, the README, the tutorial, the agent
  skill and the LLM-profile doc against the real argparse tree; SPEC 10.1's
  command and action table, 10.2's `start` flags, 10.6's and 11.2's sort keys, the
  preamble's module list and 6.2's `--model-for` row; the sibling-only cleanup
  rule in every document that teaches it; and the four detail commands answering
  from a run directory alone.
* `test_name_claims.py`: the routes of `docs/api.md` and `docs/cli.md`, the
  response fields of `docs/api.md`, every cited test file, every dotted
  `ralphd.` code path and every backticked identifier against the code.
* `test_stop_states.py`: the four stop states and the three status fields in the
  sections and user docs that describe stopping, and the retired pause reasons
  appearing only in SPEC 5.2's compatibility text.
* `test_spec_sections.py`: the SPEC sections that describe the stack (2), the module map (3.5),
  the test suite (14 and 14.1 to 14.4) and the decision records (1, 15, 16 and 17) against the
  tree: the names a section cites exist in the code, the project file, the container recipe or the
  test tree, every module the map lists exists and every module of the package is listed, the
  invariant table's guards exist, and the retired duration bound of section 17 is gone. Each clause
  is the owner (`covers`) of its section, so those sections have no entry in the covers baseline.

Each module also holds the table of planted texts that pin its checkers (a fake
flag is reported, another program's flag is not read as ralphctl's, a denied flag
is still checked where it is claimed), and each substantive clause fails an
extractor that matches nothing. A new document-against-code check is a clause in
the module of its surface; it is not a new module that parses the same document
again. The modules that quote the wrong wording they exist to catch are left out
of the identifier corpus by directory, so a quoted fake name is never read as a
real one.

### The coverage floor

`ci/coverage-floor.json` is the lowest line and branch coverage per area (the nine areas of the area
table) that a gate build may measure, one decimal each. The gate's controller measures coverage per
area (`coverage/areas.json`, `ci/coverage_areas.py`) and `ci/coverage_floor.py check` holds it to
the floor, allowing **0.1 pp** for rounding: a measurement up to 0.1 pp below the floor passes, a
measurement further below fails and names the area. The floor only rises. The check compares the
floor file with the copy on `origin/main` and fails when a number is lowered or an area dropped, so
a deleted or merged test that loses coverage cannot be paid for by editing the floor down. To raise
it after a green gate build, run `ci/coverage_floor.py raise --areas <that build's areas.json>`:
each number moves up to the measurement when that is higher and stays otherwise. In a build limited by
an `ONLY_STAGES` that names a stage the measurement is skipped, and the log says so; the comparison
with `origin/main`'s floor file still runs, so a limited build cannot lower a floor. `ONLY_STAGES` is
read as the Jenkinsfile reads it (split on commas and whitespace, empty pieces dropped), so a value
of separators only, such as `" , , "`, is a full gate. A full gate whose coverage step
produced no data fails (`FAIL no measurement`) rather than passing a floor nothing measured. The tool's own tests, and a run of the
gate's coverage step over a fixture `origin/main`, are `tests/component/docs/test_coverage_floor.py`.
See docs/ci.md "Coverage floor".

## Mutation testing

A mutant is a copy of an area's source with one small deliberate change (`==` to `!=`, a constant
shifted, a branch negated). The tests **kill** it when at least one of the tests that execute that
function fails against it, and the mutant **survives** when they all pass. An area's **mutation
score** is killed / (killed + survived), over the mutants that were run and decided. It measures what
line coverage cannot: whether the tests would notice the code being wrong. It is a standing guard
for deleting and merging tests (a consolidation that loses kills lowers the score), run on demand by
its own Jenkins job and never in the gate, the extended matrix or the nightly run, nor on the machine
that drives a ralphd run.

What is mutated and what counts:

- **The area.** The area of a source file is the longest key of `tests/data/layers/area-table.json`
  that is the path or a directory prefix of it, and an area's mutants are made from its own files only
  (`ci/mutation.py generate`): never a file of another area, because whole-file generation of the
  largest engine and cli files stalls for hours. A mutant's id is mutmut's mutant name
  (the dotted module, the mangled function name and the mutant's index in that function, such as `x_cost__mutmut_3`); the same source gives the same ids. `docs` has no source
  of its own to speak of, so it has no mutation guard; its guards are coverage, clause ownership and
  the all-area run.
- **The tests.** The unit and component layers, mapped to mutants by coverage: one clean run with a
  coverage context per test says which tests execute which function, and a mutant runs only against
  those tests, with the mutated tree first on `PYTHONPATH`. mutmut 3.8.1 does the mutating; its own
  statistics pass is not used (it hangs on test-order pollution). The tests that read `src/` by path
  are left out through `ci/mutation-exclude.txt`, a list guarded like the ratchets
  (`ci/mutation.py excludes`; regenerate it with `excludes --write`, never add an entry to hide a
  survivor).
- **The tree.** A shard runs its tests from the repository's checkout with `PYTHONPATH` at the area's
  mutants tree's `src`, the clean pass and every mutant alike, so `import ralphd` finds the mutated copies
  first. The tree is a whole checkout of the package (`complete_tree` in `ci/mutation.py`): the area's
  mutated files, every other file of `src/` unmutated, and next to `src` the checkout data the package
  reads from the checkout it finds itself in (`CHECKOUT_DATA`: `container/`, `skills/`, `pyproject.toml`,
  `README.md`, `LICENSE`), copied as they are and never mutated. The package locates its source checkout
  from its own file, so imported from the tree it hashes, derives and builds its job image and installs
  its skills from the tree, as it does from the repository in the gate. A test that compares what the
  package resolves with "this checkout" takes that checkout from `tests/checkout.py`
  (`PRODUCT_CHECKOUT`, the directory that holds the imported package's `src`), never from its own file.
  A mutant run starts in the checkout, so a test module that hashes the checkout does it on first use,
  never at import, and the install area's walker contract test runs first in any session that selects it
  (`tests/component/install/conftest.py`), from a fresh, empty working directory against an explicitly
  rooted context. A mutant that makes the image walker scan its working directory instead of the path it
  is given then fails that test by assertion, and `-x` ends the run before a test that hashes the whole
  checkout could rescan it without end.
  The tree's sources hold every mutant of an area's files, so one of them is large (the hub's `ui_server.py`
  is about 30 MB) and the interpreter takes more than a minute to compile it. The clean pass therefore
  compiles the whole tree once before its first test (`warm_bytecode`), and neither the clean pass nor a
  mutant run sets `PYTHONDONTWRITEBYTECODE` for its children (`keep_bytecode`, whatever the step that starts
  the shard exports): every process that imports the tree afterwards, a mutant's pytest or the `ralphctl` a
  test starts, reads the bytecode in the tree's own `__pycache__` instead of compiling the source again
  under the per-test bound.
- **The wait scale.** Every shard lane runs its tests at the shard wait scale, `RALPHD_TEST_WAIT_SCALE`
  4 (`SHARD_WAIT_SCALE` in `ci/mutation.Jenkinsfile`; Prepare's coverage run has its own,
  `PREPARE_WAIT_SCALE`, also 4). A shard sizes its children for the whole node, and on such a node a
  test's fixed wait (the hub's 60 s for `ralphctl ui` to print its port, or for a `ralphctl` subprocess
  to answer) runs out. The scale multiplies those waits ("Waiting for an event in a test", below) and
  every test's pytest-timeout bound, the mutants' computed per-test bound included; the clean pass and
  the mutants run at the same scale. At scale 1 every wait is the number it states.
- **The score.** String-literal-only mutants, mutants no test covers (`uncovered`) and mutants that
  drove a test into the run's per-test bound (`timeout`) are left out of the score; their counts are
  reported beside it. A timeout depends on the node's load, not on the tests, so it never counts as a
  kill.

### The two modes

`MODE=sample` (the default) takes every mutant of an area of at most 3,000 mutants, and otherwise a
file-stratified 20 % (every file with a mutant is represented, chosen by a generator seeded with
`SEED` and the file's path). The same seed over the same source gives the same ids. Over changed
source it is another draw (a file whose mutant count changed is sampled anew), so a paired build never
draws again: it takes the before build's own ids ("The paired check with `BEFORE`", below). `MODE=diff` takes no seed and no sample: it generates and scores only the mutants inside
the functions that `git diff BASE` changed in the area's files, which is the scoped check for a small
change (a function changed when a line added to it lies in its new span, or a line removed from it lay
in its span in the base).

### Triggering a build

The job is `ralphd/mutation` on the site's Jenkins. It reads `ci/mutation.Jenkinsfile` from the branch
`BRANCH` and is built only with parameters:

    curl -g -X POST -u "$JENKINS_USER:$JENKINS_TOKEN" \
      "$JENKINS_URL/job/ralphd/job/mutation/buildWithParameters?BRANCH=my-branch&SHA=&AREAS=spend,hub&MODE=sample&SEED=1"
    curl -g -X POST -u "$JENKINS_USER:$JENKINS_TOKEN" \
      "$JENKINS_URL/job/ralphd/job/mutation/buildWithParameters?BRANCH=my-branch&AREAS=judges&MODE=diff&BASE=origin/main"

| Parameter | Meaning |
|---|---|
| `BRANCH` | the branch whose `ci/mutation.Jenkinsfile` runs (default `main`) |
| `SHA` | the commit whose mutants are run; empty means the tip of `BRANCH` |
| `AREAS` | areas of the area table, space or comma separated, or `all`. Required |
| `MODE` | `sample` or `diff` |
| `SEED` | the sample seed (`sample`; default `1`) |
| `BASE` | the commit or branch the changed functions are measured from (`diff`; required there) |
| `BEFORE` | the build number of an earlier build of the job, for a paired check ("The paired check with `BEFORE`", below); empty means none |
| `SHARD_MINUTES` | the shard target; empty means the site's `RALPHD_CI_MUTATION_SHARD_MINUTES`, else 120 |
| `SLOWEST_NODE_FACTOR` | how many times as long as the plan's measured figures the slowest node of the mutation class runs a shard (at least 1); empty means the site's `RALPHD_CI_MUTATION_SLOWEST_FACTOR`, else 1 |

The first stage validates the parameters in seconds and fails the build naming the parameter (an unknown
area, `MODE=diff` with no `BASE`, a `SHARD_MINUTES` that is not positive, a `SLOWEST_NODE_FACTOR` under 1). The stage list is the same
for every build, whatever the parameters ([CI](ci.md#the-mutation-job)). A sample of an area takes
hours; an all-area build takes most of a day. Run one only through the job, never locally.

A shard first runs its setup, mutmut's clean pass: the covering tests of its own runnable mutants,
serially, once, unmutated. The planner (`ci/mutation.py plan`) charges each shard exactly that setup:
a shard is a contiguous slice of the area's manifest, and its setup is the seconds of those tests, not
the area's whole covering set. A test's seconds are the tree's own: its module's recorded seconds in
`ci/shard-plan.json` shared evenly over the module's tests in the junit of Prepare's coverage run (a count,
the same on every node), times `SETUP_CALIBRATION` (0.882 in `ci/mutation.py`). The recorded seconds are the
gate's, timed in parallel workers, and run longer than a shard's serial clean pass; the ratio is the largest
measured clean pass over recorded seconds among the shards the spend runs measured, rounded up, so no
measured shard's clean pass is above its estimate. It scales the setup only: seconds per mutant, `SHARD_MINUTES`, the
3x rule, the lane bound and the sample are as they are, and it is a ratio, not the speed of any node. `tests/component/docs/test_mutation_setup_estimate.py` plans the six T2a areas' seed-1 trees at the default target and pins what the ratio leaves alone: the constants above, the pipeline's `SEED` default of 1 as the seed the shard runner samples with, and each area's mutant count and sample-rule branch, stated as numbers rather than read from the trees it plans. The test map says only which tests cover which function; the seconds its run
timed are those of whichever node Prepare landed on, and the planner never reads them. So an area split into several shards pays, in each
of them, only for the tests of the functions it holds, and a slice of one file's functions pays for
that file's tests. The planner searches every cut of the manifest for the fewest shards that all fit
`SHARD_MINUTES` with a mutant phase of at least three times their own setup, so a target is refused
only when no split holds, and the refusal names the least target at which one does. The plan never
changes the manifest: the same sampled ids, in the same order and area, however the area is split.

A shard's mutant phase is its runnable mutants times the area's seconds per mutant. An area whose entry
in `ci/mutation-plan.json` has a measured `seconds_per_mutant` (written by `plan --from` from a build) is
charged that, and when the entry also has the measured `setup_seconds` the area is planned from those two
figures alone, each shard paying the entry's setup: the recorded seconds are the gate's, under its
workers and about twice a shard's own serial clean pass, so they never override a measurement. An area
without one is charged the figure its covering tests give: a mutant runs its function's
covering tests in one pytest process that stops at the first failure, so a survivor runs all of them and a
killed mutant fewer, but which mutants will be killed is not known before the run, so every mutant is
charged a survivor's run, the recorded seconds of all its covering tests plus 30 s for the process itself
(`RUN_OVERHEAD_SECONDS`: starting, importing the mutated tree, collecting). A shard runs six children at
most, so a mutant's share of the shard's wall time is that serial time over six, and the area's figure is
the mean over its runnable mutants (`seconds_per_mutant_source` `covering tests` in the plan). An area
that heavy functions dominate is therefore split into more shards than a light one of the same size.

Every one of those seconds is the rate of the node it was measured on (a measured entry's, the node of the
shard that measured it; a recorded one, the gate's), and a shard may land on any node of the mutation class. So the planner charges every setup, test and mutant second `SLOWEST_NODE_FACTOR` times
over (`plan --slowest-node-factor`; the plan records it as `slowest_node_factor`) and packs at that rate:
every shard fits `SHARD_MINUTES` on the slowest node, and a class with a slow node gets more, smaller
shards, never a plan that fits only on the fastest node. The factor is a setting, not a measurement of
the node Prepare runs on, and no second the planner reads was timed there, so the same tree and parameters
give the same plan whichever node prepared it. A factor
at which an area cannot be split under both rules is refused like any other target, with the least target
that would hold. The shards run one to a node at a time: a node runs at most one shard of the build, and a
shard waits in the queue, without failing and without its bound running, until a node of the class runs
none ([CI](ci.md#the-mutation-job)). The shards ask for a node one at a time, each after the one before has
claimed its node, and a node stays claimed after its shard ends until Jenkins has freed the executor it held,
so the build never takes a second executor of a node. The class is the set of nodes that carry the mutation label when the
build runs, whatever their number and names: every free one takes a shard, and nothing else bounds how many
run at once. One build of the job runs at a time, and a newer one waits in the queue, so two builds' shards
never share a node either. Every try of a shard ends by removing, on its node, what it left there: its lane
container and volumes, its lane workspace with the mutant tree and the bytecode compiled into it, the
unstashed trees, the result copy and the tries' logs. This happens after the result is stashed, after a
failed try's log has been classified, or after a checkout that failed or was interrupted. A line then names the node, its free disk and any mutation lane still
left in the job's workspaces there, and anything it could not remove, a container or volume docker still
lists under the lane's labels included.

### The paired check with `BEFORE`

A change to tests or to an area's source is judged by what it does to the kill rate, so a build can be
compared with an earlier one. Name the earlier build in `BEFORE` and give this build the same `AREAS`,
`MODE` and `SEED` (a different sample is a different set of mutants, and the build is refused in its first
stage, naming the file and the seed). The build then does four things beyond an ordinary one:

- **Validate** copies the `BEFORE` build's archived `mutation/<area>.json` of each area asked for, and
  `ci/mutation.py before` reads the commit those files record (`sha`). A `BEFORE` build that lacks one of the
  areas, records no commit (a build of before the pipeline wrote it), has files of two commits or took another
  sample fails the build here, in seconds, not after the hours of mutants.
- **Prepare** takes, for each area, exactly the mutant ids of the `BEFORE` build's file, never a sample
  drawn again (`generate --before <the file> --changed-since <that commit>`): a seeded sample of a file
  whose mutant count changed would take other mutants of the functions that did not change, and they could
  not be paired. To them it adds, generated in diff mode, the mutants of every function that changed between
  that commit and `SHA`, in full. They run in the same shards as the rest. The manifest's
  `changed_functions` names every function the diff touches, read from the diff and not from the mutants
  generated at `SHA`, so a function deleted, renamed or left with no mutant still takes its before mutants
  out of the pair. It also names the functions of a before file that left the area. The same build scores
  them. A before id outside those functions that `SHA` does not generate is refused there. The commit must be
  in the checkout: `BEFORE` names a build of an earlier commit of the branch.
- **Merge** runs `ci/mutation.py finalize` for each area: it merges the shard results into
  `mutation/<area>.json` and compares them with the `BEFORE` build's file of that area, then archives the file
  with the comparison under its key `comparison`. The pair is the mutants scored (killed or survived) on both
  sides, with the changed functions' mutants and every timeout left out, so `n` of the comparison counts only
  mutants whose function did not change.
- The build **fails** when any area fails (after every area is merged and archived, so the files are there to
  read), and a pair whose ids differ outside the changed functions is refused (exit 2) naming the first id on
  one side only.

The comparison holds, per area:

- `before` and `after` (`score`, `n`, `killed`) over the pair, `drop_pp` and the `threshold_pp` of the
  `BEFORE` file, and the `verdict`. The threshold is the before run's own `1.96 * sqrt(2 p (1 - p) / n)`
  percentage points (never under 1 pp, read from the file, never recomputed): the area fails only when the
  after score of the pair is lower by more than that. A drop equal to it passes.
- `lost_kills`: every mutant killed before and surviving now, with its id, file and line, whether the area
  passes or not. A pass with lost kills is a note for review, not a ground by itself; `lost_to_uncovered`
  lists the mutants killed before that no test covers any more.
- `changed`: the functions that changed (`functions`), and their mutants with their own `score`, `n`, `killed`,
  `timeout` and `uncovered` and each mutant's id, file, line and outcome. They are not part of the pair and
  never part of the verdict: a function that changed has other mutants, so a before score says nothing about
  it. Read this section to see whether the tests that cover the changed code kill its mutants.

    curl -g -s -u "$JENKINS_USER:$JENKINS_TOKEN" \
      "$JENKINS_URL/job/ralphd/job/mutation/<n>/artifact/mutation/spend.json" \
      | jq '.comparison | {verdict, drop_pp, threshold_pp, n, lost: (.lost_kills | length), changed: (.changed | {functions, score, n})}'

`ci/mutation.py compare BEFORE AFTER` makes the same comparison of two area files by hand.

### Reading the result

Each build archives `mutation/<area>.json` per area that had a mutant (an area with none, such as
`docs`, has no file) and `mutation-plan/plan.json`, the shard plan the build ran. Read a file with
`jq`, a field at a time, never whole:

    curl -g -s -u "$JENKINS_USER:$JENKINS_TOKEN" \
      "$JENKINS_URL/job/ralphd/job/mutation/<n>/artifact/mutation/spend.json" \
      | jq '{score, n, killed, survived, uncovered, timeout, threshold_pp}'

- `score` is the percentage killed over `n` = killed + survived. `uncovered`, `timeout`,
  `string_literal` and `suspicious` are the counts left out of it. A mutant run that failed only by
  an environment error (pytest's exit status included: a typed `ENOSPC` in a failure an `xfail` marker matches
  fails the run though pytest exits 0) says nothing about its mutant: it is `suspicious`, never killed or survived, and
  its shard prints a `mutation.py: infrastructure:` line for it. The machine's failure is read from the
  exceptions the run's pytest was handed, as the clean pass reads its own: an `OSError` whose errno is no space
  (`ENOSPC`), a quota (`EDQUOT`), an I/O error (`EIO`), a read-only file system (`EROFS`) or a full system file table
  (`ENFILE`) and whose `strerror` is the C library's own words, anywhere in a failure's exception or in the
  exceptions it chains to or groups, in setup, call or teardown. Two teardown fixtures that both write to a full
  device are one grouped error (pytest renders it as `| OSError:` lines), and a test that raises an
  `AssertionError` from the machine's own `OSError` is chained: both are the machine's, whatever the report
  says. So is a teardown fixture's own error raised from the machine's `OSError` when that error has a field
  named `exceptions` (`None`, a list of words): only an exception group's members are read as grouped, and the
  error's cause and context are followed either way. A program's diagnostic in pytest's captured output (`dd: error writing '...': No space left on device`)
  and a run that leaves less than 256 MiB free on its scratch's file system, whose log may not have been written
  at all, are the machine's too. A test whose assertion only quotes the words (its message, the later lines of a
  multi-line message or of pytest's `E` block, its diff, a source line of its traceback, any line of pytest's short
  test summary, a fake `OSError` with words of its own), or a mutant's own `OSError` such as a missing file, is
  still a kill: rendered report text is never the deciding evidence.
- `threshold_pp` is the drop between two runs that is more than noise: `1.96 * sqrt(2 p (1 - p) / n)`
  percentage points for this run's own kill ratio `p` and `n`, never under 1 pp. A paired comparison of
  an area at two commits (`ci/mutation.py compare BEFORE AFTER`) fails only when the score of the
  mutants scored in both runs falls by more than the before file's `threshold_pp`; it lists the
  mutants killed before and surviving after (the lost kills) whether or not the area passes, and it
  refuses two files whose mutant ids differ.
- `mutants` holds every mutant's id, file, line and outcome (`killed`, `survived`, `timeout`,
  `uncovered`, `suspicious`, `string-literal`); `measured` is the setup seconds, seconds per mutant and
  peak child memory the planner reads back (`ci/mutation.py plan --from <build directory>` rewrites
  `ci/mutation-plan.json` from an archived build); `shards` records each shard's children and per-test
  bound; a shard's own result also has `disk` (the budget it ran under, the floor, the most it held and
  the largest run's scratch) and `infrastructure` (the mutants whose run failed by an environment error).

A shard prints its own progress to the console of its `mutation-<area>-<n>` lane, so a running build
can be read without waiting for its results:

    mutation.py: progress: spend 1204/2547 mutants killed=1010 survived=170 timeout=9 uncovered=15 elapsed=0:41:07 phase=running

The line gives the mutants run so far of the mutants the shard will run (`done/total`), how they were
scored so far, the time since the shard started and its phase: `setup` (the clean pass, before the
first mutant), `running`, then `done` on the last line, where `done` equals `total`. A phase of `stopped`
on the last line means the shard ended before every mutant ran, for whatever reason, and wrote no
result: its memory-stall watchdog stopped it (the next line is the `mutation.py: infrastructure
failure: memory stall` marker), its disk watch did (`mutation.py: infrastructure failure: disk budget
exceeded: ...`, with the free space, the floor, what the shard held and its budget: the node's disk was
running out, which is not a verdict on the code, and the pipeline runs the shard again on another node),
or an error in the clean pass or a mutant run did (the error follows on
the console, for example a child process that could not be started). Read the lines after it for the
cause; `stopped` alone does not say which. The line
repeats every `PROGRESS_INTERVAL` seconds (60, in `ci/mutation.py`; never more than 300) whether or
not a mutant finished in between, so a count that does not move is a slow stretch but a console that
prints nothing for more than two intervals is hung, not slow: look at the shard's processes and the
node, not at its estimate. `seconds_per_mutant` in `measured` is the shard's wall time over its mutants.

A shard keeps what it writes in one directory, its scratch (`ms-<hash>` in the system's temporary directory, outside the checkout so the tests run where the gate runs them), and bounds it: each mutant run has
its own directory for its temporary files and log, removed the moment the run's outcome is recorded, and
runs pytest with `tmp_path_retention_policy=failed`, which removes a passing test's `tmp_path` when the test
ends (pytest's default keeps every one for the session and the last three sessions' besides, which for the tests that copy a
container build context into `tmp_path` was gigabytes per run). So a shard holds its prepared tree and at most
one test's files per child, however many mutants it runs; nothing is kept per mutant but its id and outcome.
The plan states the peak disk of a shard (`peak_disk_gb`): the node must have it, and the shard stops itself
with `disk budget exceeded` (exit 75, an infrastructure failure the pipeline runs again on another node,
never a verdict on the code) when the free space of the workspace's or the scratch's file system falls under 5 GiB or the shard
holds more than the plan says ([CI](ci.md#the-mutation-job)). It looks every 15 s and as each run ends, so a
run that filled the disk between two looks is never scored. A run whose own scratch passes 2 GiB is a
`timeout`, whether it was killed for it or exited first; its log is in its scratch until its outcome is
recorded, so a run that writes only to its output is measured the same. A mutant run whose tests failed by
running out of room says nothing about the mutant, so it is `suspicious`, never a kill, and never a
`timeout` either, even when it also passed its 2 GiB.

A surviving mutant is a statement: this change to the source passes every covering test. Read the
survivors of a file before concluding a test is redundant.

## Where a new test goes, and the per-task recipe

Place a new test by what it needs, from the cheapest layer up, and take the first that fits:

1. **`tests/unit/`** when it drives one function or class with no I/O beyond `tmp_path`: no
   subprocess, no socket, no real clock, no docker. The unit boundary guard
   (`tests/unit_boundary.py`) refuses a module that reaches past that, so a unit module stays
   fast enough to run on every task.
2. **`tests/component/<area>/`** when it drives engine behaviour in one process with the
   boundary faked: `mockagent` for the agent, `mockmodel` for the model endpoint, a fake clock, injected
   costs and a fake docker client. Pick the [area](#the-area-table) the module mostly drives.
3. **`tests/e2e/`** only when the claim is about a real process boundary: a real engine and CLI, real
   docker, the L2 harness or a browser. An e2e node is never the first place a behaviour is tested.

Why this order: the gate's speed comes from shards of unit and component modules, and e2e is the
slow, scarce layer. A behaviour proven below e2e stays proven on every task, and the layer is
declared by the directory alone, so there is no marker to forget. A test never sleeps out a real timeout
and never sets a `STUB_*` variable ([ratchets](#the-fake-clock-and-nested-pytest-ratchets)).

The distributed package (`src/ralphd/dist/`, specified in [distributed.md](distributed.md)) follows the same order.
Pure tests of its codec, records and ledger sit in `tests/unit/`; tests that drive its controller, worker and
launcher with the boundary faked sit in `tests/component/distributed/`; its container scenarios sit in `tests/e2e/`.
The e2e dist modules, which run in the full matrix, are `tests/e2e/test_dist_l2_docker.py` (the L2 stack),
`tests/e2e/test_dist_l2_tls_proxy_docker.py` (the TLS-terminating proxy), `tests/e2e/test_dist_suite_docker.py`
(the end-to-end suite in containers, below) and `tests/e2e/test_dist_drain_states_*.py`
(the exhaustive drain set, below). Test support (the fake engine, the frame fault proxy, the
schedule driver and what only the distributed stack asks of the fake docker daemon) lives only in
`src/ralphd/testing/distfake/`, never loose in `tests/`. The seeded schedule tests
read `RALPHD_DIST_SEED` and `RALPHD_DIST_SCHEDULE=<base>:<index>` at import, as `tests/event_wait.py` reads its scale:
a failure prints the base seed, the index and the replay command, and a replay skips only the quota check. One
exception to the layer order: kill-and-restart tests, the real-boundary tests and the loopback scenarios start only
this package's own child processes, its own client `python -m ralphd.dist.client` among them (no docker, no CLI: the
installed `ralphctl` is not started), so they stay in the component layer, as `tests/component/cli/`
does (Decision 4). The end-to-end suite of the distributed controller has its single-box setup there,
`tests/component/distributed/test_dist_single_box.py`: the controller, two nodes' workers and launchers, their fake
engines and the client on loopback under `auth: none` and `node_auth: none`, the nodes known through `register`. Its
four scenarios, which drive everything through the client and take how processes start and how nodes come to be known
from their setup, are `src/ralphd/testing/distfake/scenarios.py`.

The suite's distributed setup is `tests/e2e/test_dist_suite_docker.py`: the same four scenarios on a1's stack per
test, with its labels, teardown and markers. The controller, the two nodes and the two clients run the tree's wheel
in containers of their own, both listeners serve TLS from the stack's CA, `auth` is `token` and `node_auth` is `key`,
and each node is known by `join` with an enrolment token a client asked for. A client's container mounts nothing of
the controller's or a node's: it gets the CA's certificate, a token and a context. The same module holds what only
this setup has: a viewer's and an operator's refused actions, a revoked token cutting its follower, a revoked node
refused, a client with the wrong CA, a client given `http://` off loopback, and a client and a worker given a
redirect. Where one of them is to send nothing, the other end is a container that logs all it gets. A client that
goes on runs behind a few lines that say each answer it got, because under TLS nothing outside it sees that its
stream was answered. The other exception is the exhaustive drain set, `tests/e2e/test_dist_drain_states_*.py`:
it starts no real process and needs no docker, and it sits in `tests/e2e/` because only the extended build
can hold hours of drains ([distributed.md](distributed.md#the-exhaustive-drain-set)).

The 300 seeded schedules are drained in two sets. The gate, in `tests/component/distributed/test_dist_schedules_00.py` to `_49.py`,
drains each of them from its last state and two drawn earlier ones. The full matrix, the exhaustive drain set,
drains 20 fixed schedules from every state each visits: schedule 0 and the contradiction schedules of ordinals
0 to 18.

The per-task recipe:

1. Write the test in its layer's directory, then run it alone: `pytest -q <module>`.
2. Run `ci/verify-task` ([below](#verifying-a-task-civerify-task)): `unit` plus the component modules
   of the areas the diff touches, with the gate's flags.
3. A new, moved or removed test module needs the shard plan regenerated (`ci/shard_plan.py`, see
   [CI](ci.md#the-shard-plan)), or the Jenkinsfile guard fails on a node in no shard.
4. Push. The plain build runs the gate, and the last stage says whether the diff needs the full matrix
   ([`ci/risky-paths`](ci.md#the-risky-path-rule)).

### Property and stateful tests

Where a behaviour is a set of state transitions, one `hypothesis` state machine replaces the cases
that enumerated them one at a time: Hypothesis chooses the order and the arguments, and a model of
the state is the specification each step is checked against. `hypothesis` is pinned (`==`) in
`pyproject.toml`'s `dev` extra, so the wheelhouse holds exactly that version. The petition lifecycle
(`tests/component/judges/test_petition_lifecycle_machine.py`: file once per obligation, adjudicate at
most once, every reader agrees with the file) and the spend cap ladder
(`tests/component/spend/test_spend_cap_ladder_machine.py`: the layers resolve weakest first, a budget
request sets, tops up or removes a cap, the first spent cap follows the fixed order, a resume names every
spent cap, a cap warns once at 80 % per approach and per amount) and the engine's uid hand-off
(`tests/component/container/test_privsep_thread_race.py`: windows nest to any depth, only the
outermost one changes a uid, an exit that carries an exception still restores the agent uid, an engine with
no boundary changes none) are the three machines.

A property test is deterministic. Its `settings` set `derandomize=True`, so the seed derives from the
test's own source and is the same on every host and in every CI lane, and `database=None`, so no
counterexample hides in a per-host directory. A counterexample that shrinks out of a run is saved as an
explicit `@example` (or as a named sequence the machine replays) in the same commit that fixes it, and
each machine carries a test that plants one wrong transition (or rung) and expects the machine to fail.

## Verifying a task: `ci/verify-task`

A task is verified on `unit` plus the component shards of the areas its diff touches, never on a
whole tier (a whole tier is the gate's job in CI):

    ci/verify-task                    # this branch against main: committed, staged and untracked files
    ci/verify-task --list             # print the selection and stop
    ci/verify-task --base <ref>       # against another base
    ci/verify-task --paths-file <f>   # changed paths from a file, one per line ("-" is stdin)

The recipe maps each changed path to an area and runs the unit modules and the touched areas'
component modules in one `pytest -n 8 --dist loadfile` session with the gate's flags
(`--max-worker-restart=2 --timeout=120`). The 120 s is per test, and it covers the test's fixture setup too. The rules that hold it:

* The bound is pyproject's `timeout` times the wait scale (`RALPHD_TEST_WAIT_SCALE`, which `tests/conftest.py` multiplies into every test's bound, as CI sets it per agent class), read once when pytest configures. At scale 1 it is exactly 120 s. A slower agent gets its extra time from the scale, never from a larger absolute number.
* No module below `tests/e2e/` states a `pytest.mark.timeout` above the global bound, including a module that reaches a whole-tree `--collect-only` session in `tests/tier_layers.py` (`_collect_dump`, `collect_membership`, bounded by `COLLECT_TIMEOUT_S`) or scans large fixtures: a larger mark would raise the default agent's deadline.
* The early source check is `tests/component/docs/test_collection_timeout_guard.py`. It fails a module below e2e whose literal `pytest.mark.timeout(...)` (a module `pytestmark`, a decorator or an `add_marker` call) states a larger number or one it cannot read, and names the collection entry points (read from `tier_layers.py` itself) the module reaches. `tests/component/docs/test_scaled_timeouts.py` plants the spellings it cannot see.
* The authoritative check runs on every test and judges the deadline pytest-timeout enforces, not the marker as it reads later. `tests/conftest.py` observes the plugin's `pytest_timeout_set_timer` hook and records each timer armed for the item with the settings it was armed with: the closest `timeout` marker however it was spelt or applied, else `--timeout`, else pyproject. It arms once for setup, body and teardown, and again as the body starts when the settings then are `func_only=True`.
* Whether a timer still runs is read from the timer itself: a signal timer while its handler is installed, `SIGALRM` is unblocked on the main thread and the interval timer is counting; a thread timer while its thread waits. An interval re-armed to fire later than the armed bound is the longer deadline, counted from the arming.
* A phase (setup, body, teardown) is bounded only by a timer that ran when the phase began and still runs at its end. The deadline enforced in the phase is the shortest of the timers that ran through all of it, so a marker a fixture or the body rewrites afterwards neither hides a widened or missing bound nor condemns a bound within the limit.
* The guard also observes, as they happen, the calls that change the process's interval timer and `SIGALRM` slot: `signal.setitimer`, `signal.alarm`, `signal.signal`, `signal.pthread_sigmask` and the `_signal` functions of the same names (pytest-timeout's own arming is not counted). It records what the kernel enforces right after the call, never the arguments: the time the interval timer has left, the `SIGALRM` handler installed and whether the main thread blocks `SIGALRM`. So `signal.alarm(-1)` is a widening, and a call that leaves the timer stopped is a cancellation whatever it asked for.
* A phase in which a test or fixture cancels the item's signal timer, replaces its `SIGALRM` handler, blocks `SIGALRM` on the main thread or re-arms the interval timer beyond the limit fails, even when the original handler and a legal deadline are restored before the phase ends. A timer re-armed with what it had left, or narrowed, passes, as does a later, wider marker on its own (nothing enforced changed).
* The observed scope is the phase boundaries plus the wrappers where calls are recorded: the whole phase in setup and teardown (their wrappers enclose every fixture and finalizer), and only the innermost call wrapper around the test function in the body. A change a test makes and restores outside that wrapper, a nested pytest session and a `ctypes` call are not seen; the observers (`tests/timer_observers.py`, one set per process) are installed when pytest configures, so a `setitimer` bound earlier is outside them too. The residual work is tracked in https://github.com/n-orlov/ralphd/issues/345.
* The setup report hook fails a node below e2e, before its body runs and naming its module, when the deadline that ran through setup is above the limit, or when none did (`timeout(0)`, or `func_only=True` from a marker or `timeout_func_only`). A `func_only` timer armed as the body starts fails the body before it runs when the shortest deadline then running is above the limit. A body that passed is judged as it ends and fails its call report when no timer within the limit ran through it. The teardown hook fails a node with no such timer from the start of teardown to its end, unless the body already failed (the plugin cancels its own timer then).
* A node in `tests/e2e/` is not judged, and neither is a session run with `--timeout=0`. A node in the nightly lane (a `nightly`, `docker` or `browser` keyword) keeps the lane's 1200 s from `_apply_nightly_lane_timeout`.

The mapping itself: a `src/ralphd/` path reaches its area through the
[area table](#the-area-table). A `tests/component/<area>/` path is that area. The files outside the
package map by prefix (`ci/verify_task.py`'s `OTHER_PATHS`): docs, `SPEC.md`, `README.md`, `REMIX.md`, `examples/`,
`ci/`, `Jenkinsfile` and `scripts/` to `docs` (the guards over them live there), `container/` to
`container`, and `pyproject.toml`, `tests_package_pin.py` and `skills/` to `install`. A change to the
test support outside `tests/unit/`, `tests/component/<area>/` and `tests/e2e/` touches every area. A
diff that touches no area runs `unit` alone, and the e2e layer is never part of the recipe.

The modules come from the checkout on disk, never from the plan's lists: the unit modules are the test
modules under `tests/unit/`, and the component modules are those under the touched areas'
`tests/component/<area>/` directories. The shard plan (`ci/shard-plan.json`) only groups them by the
shard each one sits in, so a red `component-07` here is the CI stage of that name. A module on disk
that the plan does not hold yet (new or moved) is listed as `unplanned` and still runs, and a plan
module no longer on disk (moved or removed) is dropped. The recipe is read-only about the plan.
`tests/component/docs/test_verify_task.py` holds it over planted diffs, and
`tests/component/docs/test_area_table.py` fails on a `src/ralphd/` package path that no explicit table
key names (the default key `src/ralphd/` only makes a new path resolve, so a new package must be placed
on purpose). A change that [`ci/risky-paths`](ci.md#the-risky-path-rule) lists also needs the full
matrix, which no local recipe runs.

## A failing test fails once

Nothing reruns a failing test. There is no `--reruns` in `pyproject.toml` or in the `Jenkinsfile`,
the `dev` extra does not carry a rerun plugin, and `tests/conftest.py` adds no marker that changes
how often a node runs. A node that cannot pass on a host is fixed, moved or given a fake terminal,
never retried inside its session. CI's one retry is a different thing: a stage whose failed try was classed as an infrastructure failure runs its whole
session once more on another agent, so one bad agent does not fail the build (a failed test never runs again), and a stage that passes
only there is listed as retried in the CI summary and on the build page
([Retry](ci.md#placement-labels-lock-and-retry)). A test that fails on both agents fails the build. The two nodes that once needed a host (a real pty and a real signal) live in
`tests/e2e/`: `test_cli_logs_pty_termios.py::test_sigint_restores_termios_mode` and
`test_cli_logs_signal.py::test_sigint_during_follow_exits_clean_no_traceback`.
`tests/e2e/test_no_rerun_policy_child_pytest.py` pins that through pytester: a planted failing node
runs once and carries no `flaky` marker, whatever other markers it has, and
`tests/component/docs/test_no_rerun_policy.py` reads the config and the shared conftest for any
rerun setting. The mutation job's failing clean pass is held to the same rule by that module's plain unmarked row,
which is a `docker` node of the gate: the shard's real pytest fails a planted case, and the Jenkinsfile's own code
(`shardBranch`, so `twoTries` and `classifyFailure`, then `reportRetries`) runs as Groovy in a container of the pinned
Groovy image, with only Jenkins' steps stubbed (`tests/data/mutation_jenkinsfile/`) and the classifier step answered
by `ci/failure_class.py` itself. A failed case is class `test` with its case and reason in `retried.tsv`, in the log
and in the summary the build page shows, run once and keeping no node out; the machine's own failure is run again on
the other node; the tool's refusal (status 2) is `refused` and not run again. In Allure a node therefore has one result and none is
flaky (`tests/e2e/test_no_rerun_allure_results.py`, and its `docker` sibling
`tests/e2e/test_no_rerun_allure_report_docker.py` over the pinned report generator).

## Allure results: `--alluredir`, one directory per tier

`allure-pytest` is in the `dev` extra, so `pip install -e '.[dev]'` brings the
plugin. It writes nothing until you pass `--alluredir`:

```
.venv/bin/python -m pytest -q -m unit -n 4 --dist loadfile --alluredir=allure-results-unit
```

`tests/conftest.py` labels every result in the collection hook: its tier is the Allure parent
suite and its test module is the suite. The tier is `docker`, `browser` or `nightly` for a node
of one of those lanes, else the layer its directory names (`unit`, `component` or `e2e`), else
`other`. The labels only attach while the plugin is loaded, so a run without `allure-pytest` is
unchanged. `tests/e2e/test_allure_tier_labels.py` reads the labels back out of a child
run's result files, one node per tier.

Every shard stage and gate lane of the Jenkinsfile passes
`--alluredir=allure-results-<id>`, and the build's `post { always }` merges
every shard's and lane's directory into one Allure report on the
build page, so a red shard still keeps its results (`docs/ci.md`). The
directories are ignored by git. Write the flag as `--alluredir=<dir>`, one
token: pytest's early argument scan reads a bare `--alluredir <dir>` whose
directory already exists outside the repository as a path to collect, and the
run then loses the repository's `pyproject.toml` settings.

`scripts/allure_env.sh <results-dir>` describes the run to the report. It writes
`environment.properties` (`sha`, `branch`, `job`, `build`, `python` and
`runner_image`) and `executor.json` (the build URL, as `buildUrl` and `url`)
into the directory it is given, creating it if the tier left none. Each tier in
`ci/jenkins-tier.sh` runs it on exit, whatever the tier's result, so the report
shows the commit and the build beside the results. A variable Jenkins does not
set is written as `unknown`; `tests/component/docs/test_allure_env_script.py` pins both files'
exact contents. `runner_image` is the lane's container image, as
`ci/jenkins-lane.sh` started it.

## The hermetic environment

One autouse fixture in the root `tests/conftest.py`, `hermetic_environment`, gives every test its
own environment. It replaces three fixtures that each did a part of it (the in-process `$HOME`
isolation, the notifier scrub and the task-record redirect). Per test it creates one directory
below pytest's base temp and, for the whole test:

* sets `$HOME` to a fresh directory in it and pins `PYTHONUSERBASE` to the value derived from
  the real home at import, so a `pip install --user` layout keeps importing ralphd;
* removes every `RALPHD_*` variable from `os.environ`, the notifier URL included, so a spawned
  child inherits none of them either;
* points the three directories at its own tree: the registry is `~/.ralphd` and so lives in the
  temp home, the config directory is an empty directory (`$RALPHD_CONFIG_DIR`,
  `engine.config.CONFIG_DIR` and `engine.loop.CONFIG_DIR`, so no `job.yaml` or amendments mount of
  the container is read), and the task-record directory is a path that does not exist
  (`$RALPHD_TASK_RECORD_DIR`, see the next section).

**The docker client.** Below `tests/e2e/`, a test that names no docker client gets a fake one,
`tests/fake-docker/docker`, never the host's (`tests/docker_default.py`): a daemon that holds no
container and no image and starts nothing. `LiveRun.ralphctl` and `call_ralphctl_in_process` pass
it as `RALPHD_DOCKER`, and for a direct call of the CLI (`cmd_status`) the fixture points
`cli.main.DOCKER` at it. What a test sets itself is kept: a `RALPHD_DOCKER`, a patched
`cli.main.DOCKER` for a direct call, a `docker` of its own on PATH, or a missing client. On a host
with no docker client the fixture ends PATH with the fake one's directory, so that every host reads
the same. An engine a test spawns with docker access (`RALPHD_HOST_*`) reaps through
`RALPHD_DOCKER`: give it `stub_client_env(tmp_path)` and read `stub_client_calls(tmp_path)`.
`tests/component/cli/test_cli_docker_default.py` holds these rules.

The fixture returns a `HermeticEnv` (`root`, `home`, `registry`, `config`, `record`). It holds its
own `MonkeyPatch`, so a test body's `monkeypatch.undo()` cannot hand the ambient values back, and
a test that sets one of these names itself afterwards still wins. `tests.conftest.AMBIENT_ENVIRON`
is the environment pytest started with, for a node that proves the fixture hides it.

A test that needs the ambient environment says so with the one marker, `ambient`, and only an e2e
test may carry it: an e2e test that reads the lane's own `RALPHD_RUN_ID` or `RALPHD_HOST_WORKSPACE`,
the L2 placement or the real home. Below `tests/e2e/` the fixture ignores the marker, and the guard in
`tests/component/docs/test_hermetic_environment.py` (`tier_layers.ambient_marker_problems`) fails
the run naming the module and line. The guard reads every test module and conftest.py outside
`tests/e2e/` and does not match spellings: a small value analysis (`tier_layers._AmbientFlow`)
works out what each name may hold (pytest, `_pytest.mark`, the marker generator, `Mark` and
`MarkDecorator`, a string) through imports and aliases, assignments, defaults, `getattr`,
`__getattr__`, `import_module`, `__import__`, `sys.modules`, `vars()`, `operator.attrgetter`
and strings built from literals. It then flags any expression that may evaluate to a marker named
`ambient`, and `add_marker` / `applymarker` handed that name positionally or as `marker=`. The
source analysis is not the authority. The guard then runs a real `--collect-only` child session
over the same modules and asks pytest which collected items carry the marker
(`tier_layers.collected_ambient_carriers`). So a name the analysis cannot work out (looked up in a
dict, returned by a function, held in a helper module) still fails the guard, naming the module.
The child session writes its list of carriers at session finish, after every collection hook has
run, so a marker that a conftest or plugin adds in `pytest_collection_finish`, or in a hook
wrapper around `pytest_collection_modifyitems`, is read too. The session only collects, so no
test body runs. It is handed the modules' common directory, never each module (pytest lists a
directory again for every module named in it, which made the child's cost grow with the square of
a directory's module count), and the `tests/tier_dump.py` plugin restricts it to exactly the
listed modules (`RALPHD_COLLECT_MODULES`): an unlisted sibling is never imported, and a listed
module that a `collect_ignore` or a non-recursed directory would hide is collected as naming it
would. The layout guard's collection (`collected_layer_contradictions`) runs the same way.
A marker applied only at run time (from a fixture or the body) is caught by the backstop: when a
test outside `tests/e2e/` ends its run carrying the marker, however it got there, its teardown
report fails, naming the module (`pytest_runtest_makereport` in `tests/conftest.py`, through
`tier_layers.ambient_marker_runtime_problem`). That holds for a test skipped before its fixtures
ran (`skipif`, a platform skip) too. The `AMBIENT_HOME` value in a `stub_env` is a different thing:
it asks `LiveRun` to give a spawned child the test process's own `$HOME` instead of a fresh one.

`tests/component/docs/test_hermetic_environment.py` proves all of it from the outside with
`pytester`: a planted unit test and a planted component test run under an outer environment seeded
with a `RALPHD_*` variable and the notifier URL, a component test plants sentinel files in a fake
real home and the fixture hides them, a write to `~` lands in the temp home, and the marker is
honoured in a planted e2e module and is a guard failure in a planted component one.

## Running the suite inside a ralphd job container

This repository is developed by ralphd runs of its own, so the suite is often
collected *inside* a ralphd job container -- and such a container already has
`/var/lib/ralphd/record` (`privsep.DEFAULT_TASK_RECORD_DIR`) materialised
root-owned 0700, because the engine running that job put the authoritative
record for *its* run there. `privsep.task_record_dir()` answers truthfully
that the directory exists (`is_dir()` needs only `x` on the root-owned 0755
parent), so without isolation every in-process `RunDir.write_tasks()` in the
suite aims at that directory and dies at the agent uid with `PermissionError:
[Errno 13] ... '/var/lib/ralphd/record/.tasks-last-good.json'`, and every
spawned live engine dies the same way before it binds a port -- surfacing as
the misleading `TimeoutError: engine API never came up`.

The hermetic fixture below ("The hermetic environment") closes that ambient leak: it always
points `$RALPHD_TASK_RECORD_DIR` at a path inside the test's own directory that does not exist.
That is precisely the state a developer host or a CI runner is in, where nothing ever created
the directory: `task_record_dir()` returns `None` and the record falls back to the run-dir
location (`privsep.legacy_protected_tasks_dir`), the degrade privsep.py documents for "the test
suite's own unprivileged engine". `monkeypatch.setenv` reaches spawned children through
`_child_base_env()`, so the live-engine harness needs no second mechanism. No hand-exported
override is needed to run the suite from inside a job container -- which matters for
`scripts/host_like_pytest.sh`, whose whole job is to scrub every ambient `RALPHD_*` name and
which therefore cannot carry one. `ambient_task_record_dir_unusable` stays as the pure predicate
for the leaking-container shape, pinned in `tests/unit/test_ambient_task_record_dir.py`.

The key store (`petitions.key_store_dir()`, `/var/lib/ralphd/run-secrets`,
root-owned 0700 in the same container) has no counterpart fixture and needs
none: it resolves to that default only under a real uid boundary
(`privsep.separated()`), which this suite's agent-uid processes never have, so
an unusable ambient store is never consulted. Forcing an override there would
instead *create* a store where a developer host has none, changing the
memory-only-key degrade under test.

## The isolated docker daemon

A new or moved e2e test that starts, stops or reaps job containers runs on a docker daemon of its
own, never on the host's. Older docker-sibling modules still use the host's daemon, under a label
prefix of their own (below). `tests/e2e/isolated_docker.py` starts `dockerd` in one privileged
container, from docker's daemon image pinned by digest, and offers three fixtures:

| fixture | scope | what it gives |
|---|---|---|
| `isolated_daemon` | module | the daemon: `inner` (its docker client), `address` (the container's), `tmp`, `new_dir(prefix)` |
| `isolated_env` | test | points `RALPHD_DOCKER_SOCK`, `DOCKER_HOST` and `RALPHD_REGISTRY` at it, for `ralphctl` and the test |
| `isolated_job_image` | module | the job image built from the checkout inside it (on `RALPHD_TEST_JOB_BASE` when set), with the stub `pi` |

On the host's daemon it only reads the daemon's id, pulls or exports the images it needs, creates
that one container, reads its address, and removes it and its anonymous volume by exact name. One
client records those calls, and `tests/component/engine/test_isolated_docker_fixture.py` holds the
list. It compares the two daemons' ids and fails before anything uses the new one if one is empty or
they are equal. So a test never shows isolation by listing or inspecting the host's containers:
`assert_isolated(daemon, container_id)` checks that the two ids differ, that the inner daemon finds
the container by its id and that the record holds no other call (`unlisted_host_calls`, which the
`isolated_daemon` fixture checks again once the daemon is removed).

One temporary directory inside the checkout (`.idd-*`, short because a socket's path is limited)
holds the inner socket, the registries and the workspaces. It is mounted into the daemon's container
at the path the test sees, so every path handed to the inner daemon must be under it (`new_dir`).
Publish a run's API on the daemon container's address (`--api-bind`). Inside a ralphd job the fixture
needs `RALPHD_HOST_WORKSPACE`, as the other docker-sibling modules do. It needs a host daemon that
allows a privileged container; `tests/e2e/test_isolated_docker.py` is the module that shows it works.

An older docker-sibling e2e module that runs `ralphctl` on the host's daemon does it under the label
prefix of `tests/e2e/nested_prefix.py`, which is neither `ralphd` nor that of a job around the test:
its job containers are `<prefix>-<run-id>`, and a container it labels by hand for that `ralphctl`
carries `<prefix>.run` and `<prefix>.role`. `tests/component/docs/test_e2e_label_prefix.py` lists
those modules and reads each one for it; a new module of that kind joins the list.

## Waiting for an event in a test

A test that waits for something its subject produces (a marker file, a status
transition) waits on that event, not on a fixed deadline: `wait_for_event` in
`tests/event_wait.py` polls a check every 50 ms and returns the moment it
yields a value, so the wait costs what the event costs and a hung subject costs
only the outer bound. The bound is 60 s times `RALPHD_TEST_WAIT_SCALE`, the one
environment value CI sets per agent class (`1` on the dedicated, fast agent, so
a fast agent never waits longer than 60 s; an unset, unparsable or non-positive
value is `1`). The hermetic fixture removes every `RALPHD_*` name from a test's
environment, this one included, so the helper reads the process's value once at import
(`tests/conftest.py` imports it before any fixture runs) and the test's own environment
never carries it: the product environment stays hidden and the configured scale still
reaches the wait. A reload of `tests/event_wait.py` keeps the value its first import read, so
a reload under the fixture cannot drop it for the rest of the process. A value a test sets itself wins. The clock and the sleep are parameters; the helper's component
test (`tests/component/engine/test_event_wait.py`) drives it on a fake clock and
fails if it waits out a fixed deadline. The stub-supervisor wait
(`_wait_for_supervisor` in `tests/component/cli/test_cli_start_nodetach.py`, imported by the
resume and LLM-header modules) goes through it.

A test waits for a real engine to exit with `wait_engine_exit` in `tests/flowlib.py`, which
waits exactly the `timeout` it is given on every agent class. A scenario that outruns it (several
hung attempts, each waiting out a startup window) is not given a longer bound: it runs the job in
process with scripted hats and a controlled clock, under the same unscaled bound
(`tests/component/engine/test_flow_infra_ladder.py`).

A test that lets a runner's iteration cap (`timeout_s`) end an agent holds that cap with
`HeldCap` from the same module: the cap counts from an event the test names (the agent's
claim in the log, a stub that is up), not from the spawn, so an agent class that starts the
agent slower than the cap still reaches the behaviour under test.

The hub gives up on a run's engine after 5 s of real time. `hub_in_process`, `hub_ui` and
`make_hub` hold that at `wait_bound()` (`wait_for_the_engine` in `tests/hub_inprocess.py`), so an
engine in the test's process that a loaded agent slows down still gets to answer.

A `ralphctl` call that starts a real engine through the stub docker
(`STUB_DOCKER_LIVE_ENGINE`) gets its API port from `held_port` in
`tests/held_port.py`: one outside the range the kernel picks ports from, held by
a file lock against the other test processes. No parallel test can take it
between the call that picks it and the engine that binds it.

## mockagent: a scripted agent for tests

`python -m ralphd.testing.mockagent` (package `src/ralphd/testing/mockagent/`) is an agent
that answers the engine's hats from a scenario file instead of a model. It needs no network
and no credential, and it ships in the wheel so an installed worker can run it too. Nothing in
it delegates to a stub program: every hat is answered by mockagent itself.

### Front-ends

One scenario, three wire protocols. The front-end is `MOCKAGENT_FRONTEND` (`pi`, `claude` or
`codex`), else it is read off the agent argv (`exec` is `codex`, the stream-json flags are
`claude`, anything else is `pi`).

| front-end | speaks | how the engine reaches it |
|---|---|---|
| `pi` | `pi -p --mode json` NDJSON events | a `pi` launcher first on the engine's `PATH` |
| `claude` | Claude Code's stream-json control protocol, driven by the real `claude_agent_sdk` (the `dev` extra installs it) | `RALPHD_CLAUDE_CLI_PATH` names a launcher |
| `codex` | `codex exec --json` NDJSON events | `RALPHD_CODEX_CLI_PATH` names a launcher |

`python -m ralphd.testing.mockagent launchers DIR` writes executable `pi`, `claude` and `codex`
launchers into `DIR`. A job runs a hat on a front-end with the job's `harnesses` and `models`
entries for that hat; a test points the engine's `PATH` and the two CLI-path variables at
the launchers and names no stub directory. The `codex` wrapper refuses to start without a
gateway profile, so a test sets `AWS_BEARER_TOKEN_BEDROCK` and `AIGW_OPENAI_BASE_URL` to
placeholders that name nothing.

### Scenarios and the shared directory

A scenario is a YAML file. `MOCKAGENT_SCENARIO` is a path or a bare name from the one shared
directory, `src/ralphd/testing/scenarios/` (`python -m ralphd.testing.mockagent list` and
`path` show it). Component tests and the L2 harness read scenarios from that directory and
nowhere else. With no scenario every hat gives its contract's happy answer.

Top-level keys: `name`, `description`, `expect` (what the harness asserts: `state` is
`succeeded`, `failed` or `timeout`; mockagent never reads it), `model` (the model name reported
in usage), `legacy` (set only by the stub shims, see "The stub shims and the `STUB_*` ratchet")
and `phases`. `phases` maps a hat to its steps. The hats are `planning`, `worker`,
`verify`, `review`, `plan_review`, `verdict_gate`, `steer`, `reflect`, `router` and `brief`,
found by the role line the engine writes into each prompt (the router's two questions and the
PRD brief's summariser prompt carry none and are told apart by their first sentence). A hat's body is a step list that every visit runs, or
`{visits: [[steps], [steps]]}`: visit n runs entry n and the last entry repeats. Visits are
counted per hat in `.mockagent-visits.json` in the run directory. Strings in a step may use
`{run_id}`, `{task_id}`, `{visit}` and `{phase}`.

A step is a one-key mapping (`- think: text`) or a bare name. The eight steps:

- `think`: text, sent as a thinking block.
- `tool_call`: `{name, args, result?, run?, sleep?}`, a tool call and its result. With `run` the
  command really runs in the workspace (a string, or `true` for `args.command`) and its output
  is the result. A failing command reports an error result.
- `file_edit`: `{path, content, append?, commit?, push?}`, writes the file in the workspace,
  optionally commits it and pushes. Reported as a `write` tool call.
- `claim`: the hat's contract payload. The argument is a mapping merged over the hat's default
  payload (a string is its `verdict`). A planner's claim takes `tasks` and `goal` and writes
  `plan-proposal.json`. A rejecting `review` or `verdict_gate` claim takes `findings` and writes
  the findings files the payload points at. The `router` answers its edge question with the
  first legal option and its task question with the deterministic pick, unless the claim says
  otherwise. A `reflect` claim writes the report and the suggestions diff. A `brief` claim
  answers with a canned PRD brief of more than 100 words (a string replaces it), and
  `hat-brief.yaml` drives it.
- `fail`: `{exit?, text?}` or an exit code. Final text, then a non-zero exit.
- `hang`: `{after_text?}`. Sends some traffic first (unless `after_text: false`), then sleeps
  until a signal ends it (exit 130).
- `ignore_signal`: `true` or `false`. A later `hang` ignores SIGINT, SIGTERM and SIGHUP, so
  only SIGKILL of the tree or the engine's own deadline ends it.
- `emit_usage`: a mapping merged into the usage the turn reports, with the keys
  `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens` and `cost_usd`.
  Each front-end renders them in its own shape.

The shipped scenarios are one per hat (`hat-<hat>.yaml`), each shaped to take that hat's next
transition: a plan the engine ingests, an objection and a revision, a worker that edits the
workspace, a rejected then verified task, a verified review, an agreeing verdict gate, an
operator message settled by the steer hat, a reflection report, and a router that picks the
second task.

### The observation log

mockagent appends JSON lines to `$MOCKAGENT_OBSERVE`, else to `.mockagent-observed.jsonl` in
`$RALPHD_RUN_DIR` (the working directory when neither is set). A test asserts on it. There are
three kinds of line, joined by an `invocation` id:

- `invocation`: one per run, written first. The fields are `argv`, `env_names` (names only:
  the only values recorded are the `MOCKAGENT_*` settings), `cwd`, `uid` and `stdin_sha256`
  (the digest of the prompt the agent read: stdin for `pi` and `codex`, the first user message
  for `claude`), plus `frontend`, `hat`, `visit`, `task_id`, `scenario`, `pid` and `program`
  (the real path of the mockagent package that ran).
- `exec`: one per program that starts below the invocation, measured as it starts. A `spawn`
  line comes from an audit hook (`sys.addaudithook`) in the mockagent process and covers each
  subprocess it starts itself. A `python-startup` line comes from the start-up hook in
  `src/ralphd/testing/mockagent/exechook/`, which mockagent puts first on its children's
  `PYTHONPATH`. It covers Python programs started at any depth below the invocation, through
  shells or `env`, as long as they keep the environment (`env -i` and `python -I` opt out).
  The fields are `program` (the executable's real path), `argv`, `files` (the real paths of
  the argv entries that are files, so a script run by an interpreter is named), `pid` and
  `ppid`.
- `answer`: one per final reply that mockagent's own emitter wrote, with `pid`, `program` and
  `answer` (`claim`, `final` or `fail`).

`observe.read` returns the invocations, each with its `execs` and `answers`. The tests under
`tests/component/engine/` (`test_mockagent_hats.py`, `test_mockagent_dsl.py`) read the log.
For each front-end and hat they check that every reply came from the mockagent process its
invocation names, and that no measured `exec` line names a program or script under the
repository's stub directories. A further node runs the codex stub below mockagent and shows
that the same check catches it.

### The stub shims and the `STUB_*` ratchet

`tests/stub-pi/pi`, `tests/stub-claude/claude` and `tests/stub-codex/codex` are shims. Each
reads the `STUB_*` variables of its environment, writes them into a mockagent scenario (a JSON
file named for the SHA-256 of its content, in a per-user directory under the temp directory)
and replaces itself with `python -m ralphd.testing.mockagent`, so the process id, the pipes,
the signals and the exit code stay the caller's. The scenario has one top-level key beside
`name` and `description`:

```json
{"name": "stub-pi", "legacy": {"frontend": "pi", "env": {"STUB_TASKS": "3"}}}
```

mockagent's `legacy` front-end (`frontends/legacy.py`) drops every `STUB_*` variable from its
own environment, puts `legacy.env` back, and runs the scripted behaviour of the former stub,
now kept in `src/ralphd/testing/mockagent/legacy/` (`pi.py`, `claude.py`, `codex.py`). Every
`STUB_*` knob and scenario is documented in the docstring of that file. Because the scenario is
the only source of the knobs, a shim that fails to translate a variable loses its effect. The
observation log records the invocation, the programs started below it and one `answer` line of
kind `stub`. A shim is standard library only, so any `python3` can run it, and it falls back to
the checkout's `src/` when the package is not installed for that interpreter. `tests/stub-docker`
is not a shim and is unchanged.

`tests/component/engine/test_stub_shims.py` has one node per shim. It runs the shim with a
`STUB_*` setting and reads mockagent's observation log: one invocation of that front-end by the
mockagent package, whose scenario file carries exactly the setting, answered by the process that
started, with an `answer` line written by mockagent. The same check fails on a program that
answers without mockagent and on a shim whose scenario does not carry the setting.

The **ratchet** stops new tests from using the knobs. `tests/stub_env_ratchet.py` and
`tests/component/docs/test_stub_env_ratchet.py` fail on a test module that sets a `STUB_*`
variable (a string literal in its code that names one, except where it is only read) and is not
on `tests/data/ratchets/stub-env-allowlist.txt`, and on an allowlist entry whose module no longer
sets one. The allowlist is seeded from the modules that set a `STUB_*` variable at the launch
sha, frozen as `tests/data/ratchets/stub-env-launch.txt` (its digest is pinned), and only
shrinks: an entry must be a launch module. Both files are keyed by current module paths, so a
`git mv` of a listed module renames its line in the allowlist and the seed in the same commit
(the seed's digest is pinned and moves with it), while the same content under a name no list
carries is a new offender. The stub shims' own proof module is the one exemption besides the list.
New tests drive mockagent with a scenario instead. Migrating the listed modules and then
removing the shims is later work.

The listed modules run on the shims as one targeted run, by the list itself:
`pytest -q -n 8 --dist loadfile $(sed 's/ *#.*//' tests/data/ratchets/stub-env-allowlist.txt)`. The
docker-tier modules among them all use the module-scoped `test_image` fixture of
`tests/e2e/test_docker_sibling_e2e.py`, which `tests/docker_image_share.py` shares across the xdist
workers of one host. Under a file lock, the first live user builds the image and the last one
removes it, so no worker removes the image, or lets the daemon collect its layers, while
another worker builds or uses it. A serial run, as in the Jenkins docker lane, still builds and
removes it once per module. The fixture's `work_root` is built under a staging name and renamed
into place once its owner marker is written, so a concurrent module's stale-litter sweep never
reads a live registry as litter.

## The L2 harness: the real controller, CLI and workers in containers

`src/ralphd/testing/l2/` runs a stack of **controller, CLI, git and two workers** as containers on
one labelled network, so an L2 test drives the real `ralphd-engine` through the controller the way
an installed worker would. The images carry the wheel built from the tree (the worker runs
`ralphd-engine` with the `mockagent` launchers first on `PATH`), never a bind mount of the source,
so a remote endpoint needs no checkout.

| object | what it is |
|---|---|
| `Placement` | endpoints (name to docker URL), roles (role to endpoint name), `reach` (how a role on another endpoint is reached, site-provided: the harness reads the published port back and never computes an address) and an optional `registry`. Loaded from the file `RALPHD_L2_PLACEMENT` names; with it unset, or `all-local`, every role is on the local daemon and reaches the others by container name. |
| `ImageSet` | `ImageSet.plan(placement)` assembles one build context per role (controller, worker, cli, git) and tags each `<registry>/l2/<role>:<hash>` over the context's files, mode bits and the base image's digest, so the same inputs give the same tag on any host and one changed byte gives a new one. A wheel is hashed by its members' names and bytes, not its zip timestamps. `ensure()` per endpoint: the tag is in the daemon (`local`), else with a registry and the endpoint's platform in the registry's manifest list (of a tag that is one image manifest, in its config), pull (`pulled`), else build (`built`, for the union of the registry's platforms and the endpoint's, pushed with OCI media types when a registry is set). With no registry the image is built on the endpoint's own daemon, which is the default. |
| `Stack` | `Stack.up(placement, images, attempt=...)` is a context manager: a network per endpoint, a state volume per role, the containers (per-endpoint cpuset from `RALPHD_L2_CPUSET=<endpoint>=<cpus>,...`), then it waits for both workers to register (`deadline=`, 60 s by default, which the e2e `l2_stack` fixture scales by `RALPHD_TEST_WAIT_SCALE` like every other test-side bound; a controller reply that is not JSON yet counts as "not up", and a timeout reports what the controller last answered). `stack.get(path)` reads the controller from inside the CLI container. |
| `Scenario` | `with stack.scenario(deadline=60) as sc:` gives one test its own run id (`s-<attempt>-<n>`, also the job id), its own label namespace (`ns=<id>`, added to the worker chosen for it before the submit, required by its job, removed on exit), its own bare repo in the git container and its own deadline. `sc.submit("happy")` runs a mockagent scenario (a path, or a name in `src/ralphd/testing/scenarios/`, the same directory mockagent resolves from, so one definition serves both) and returns a `Run`, which ends in the job's terminal state or in `timeout` when the deadline sent the abort (the worker then kills the engine's tree). Everything is read back through the controller: `run.job()`, `run.tasks()`, `sc.events()`, `sc.observed()`. |
| fault proxy | `sc.fault("drop" / "stall" / "blackhole")` puts a fault on the scenario's own route. The CLI container runs one proxy process (`faultproxy.py`) with a named route per scenario to the controller, and the scenario's client goes through its route once it has one. A fault changes what that scenario's client sees (`RouteFault`) and nothing else: another scenario's route is not on it, and the workers' own connections to the controller do not go through it. `sc.clear_fault()` lifts it, and a route is back to `pass` when the scenario closes. |

Cleanup is by label. Every container, network and volume carries `ralphd.ci=<attempt id>`, a creator
(`ralphd.ci.owner`) and a creation time, and its id is recorded as it is created. Teardown runs on
success, failure and timeout alike: it removes by the recorded ids, then lists what still carries
the attempt's label and removes that by exact id, and a leftover is a `CleanupError`. A distributed
scenario's `DistStack` tries a removal or a listing that fails again while its teardown has time, until
every kind's listing is empty; after a create that was never answered it keeps looking for a few
seconds, because the daemon may still be making the object. The harness
never runs a filtered `prune` or a wildcard remove; a guard over its source fails on both. A session
that is SIGKILLed runs no teardown, so `Stack.up` starts every session with `reap_stale`, before it
creates anything: it removes an attempt whose creating process is gone (same machine) or that is older than three hours (created
elsewhere), and leaves a live sibling session's stack alone. The same reap is
`python -m ralphd.testing.l2 reap --stale`, or `--attempt <id>` for one attempt.

**Keys and TLS of a distributed scenario.** `DistStack` makes them when the scenario runs, on the
scenario's own volumes, so no key, certificate or token is in the tree or in an image, and teardown
removes them with the volumes. Each step runs in a helper or an `exec`: `make_ca(server)` makes a
throwaway CA and the server certificate it signs (the certificate and key stay on the controller's
volume, the CA's own key nowhere); `trust(name, ca)` gives a worker the CA's certificate;
`provision(name, configs, module, config)` closes the state volume to others, writes the configurations
and runs `--init`; and `register(name, token_file=FIRST_ADMIN)` enrols the worker's key by `register`
on the controller's admin socket. `tests/component/distributed/test_dist_l2_stack.py` runs these steps
without docker, as processes, up to a job run over `wss://`.

Both e2e scenario modules run with `auth: token` and node keys. In `test_dist_l2_docker.py` the worker listener
serves TLS from the scenario's certificate; in `test_dist_l2_tls_proxy_docker.py` it takes the proxy's plaintext
under `plaintext_behind_tls_proxy`, and the worker trusts the proxy's root certificate. Each reads what `identity`
prints before the worker starts, because `identity` takes the worker's lock, and registers the node from that. The
catalogue-loss scenario registers the same installation a second time, with its key, in a fresh catalogue that
writes its first admin's token to a path of its own.

Records name placement keys, never hosts. Logs (the `ralphd.l2` logger) and records
(`RALPHD_L2_RECORDS`, a JSON-lines file) map endpoint URLs to `endpoint:<name>`, published addresses to
`reach:<role>` and the registry to `<registry>`, in every command, event and error.

Tests: `tests/component/distributed/test_l2_*.py` drive the harness against a fake docker daemon
(`tests/l2_fakes.py`: tag stability, pull-versus-build, the label on everything asked for, the
guard, the reap, the records). `tests/e2e/test_l2_cleanup_docker.py` runs four nodes against the
host's daemon, one after teardown on success, failure and timeout and one after a SIGKILLed session
and the session-start reap, each asking plain `docker` for the attempt's label. Run them alone:

    python -m pytest -q tests/e2e/test_l2_cleanup_docker.py

The first run builds the four role images (a minute or two); later runs find them by tag.

### Scenarios, concurrency and the gate nodes

Scenarios share the session's stack, up to `RALPHD_L2_CONCURRENCY` open at once (default 8): a
scenario over the bound waits for a free slot instead of starting. Workers are chosen round-robin
unless a test names one. `stack.crosstalk([a, b])` takes the scenarios open together and returns a
problem for each foreign `ns` label held by a worker, foreign run id in a run's events, foreign
commit in a repo, and job that ran on a worker its label was not on. The fixtures are in
`tests/e2e/conftest.py`: `l2_stack` (one per session, from `RALPHD_L2_PLACEMENT`) and `scenario`
(one per test).

The `gate` marker names the e2e nodes that run in the pull-request gate (`-m "e2e and gate"`), the
others run in the full matrix. It is set by hand, together with the e2e layer, and these nodes carry it:

- `tests/e2e/test_l2_scenarios_docker.py`: a happy path ending `succeeded` and read back through
  the controller, an agent that exits nonzero ending `failed`, and an agent that hangs ending at the
  scenario's deadline (`timeout`, the job `aborted`), and two nodes that run scenarios at the
  same moment on the session's one stack, through `stack.overlapping(names, workers=...)`: a
  happy, an agent-fail and a second happy scenario submitted together (the call opens every
  scenario first and releases the submits through a barrier, so `in_flight_peak` and
  `stack.peak` both read the number of scenarios), each ending in the state its scenario file
  names with `crosstalk` empty and only its own repo commits and, for a happy run, only its own
  run id in its events; and two happy scenarios on `worker-1` that each hold their own `ns` label
  and see only their own run id in their events and their own commits in their repo.
  `overlapping` refuses more names than the bound and never starts a stack of its own. A scenario
  over `RALPHD_L2_CONCURRENCY` waiting for a free slot, with `stack.peak` never above the bound, is
  owned by `tests/component/distributed/test_l2_scenario.py` on a fake daemon, not by an e2e node;
- `tests/e2e/test_l2_install_variants_docker.py`: one worker per install variant, built from the
  tree's wheel, that signs up and finishes a stub job. `pipx` installs the wheel with pipx
  (`~/.local/pipx/venvs/ralphd`) and the engine and the mockagent launchers run from that venv.
  `pipuser` is `pip install --user` on Python 3.11 into a home populated before the install (an
  ambient `~/.pi/agent/models.json` naming a provider nothing in the run names), with no
  `PYTHONUSERBASE`, and the engine runs with that `$HOME` (`L2_ENGINE_HOME`). The node asserts the
  floor interpreter, ralphd imported from the home's user site, `ralphctl` resolved into the user
  base, no PEP 668 marker and the ambient file left as it was. The engine rebuilds
  `~/.pi/agent/skills` at startup by design, so no skill is placed there.
  `stack.variant_worker("pipx")` starts one such worker next to the stack's own and removes it by
  its recorded id on exit.

The other four variants run in the full matrix, in `tests/e2e/test_l2_install_variants_matrix_docker.py`
(docker, not `gate`). The six variants together run Python 3.11 through 3.14:

| variant | image | Python | install |
|---|---|---|---|
| `pipx` | `worker-pipx` | 3.12 | `pipx install` of the wheel |
| `pipuser` | `worker-pipuser` | 3.11 (the floor) | `pip install --user` under the hostile `$HOME` |
| `uvtool` | `worker-uvtool` | 3.14 (the newest supported) | `uv tool install` of the wheel from the image's own interpreter |
| `venv` | `worker-venv` | 3.13 | `python -m venv` and `pip install` of the wheel |
| `jobimage` | `worker-jobimage` | 3.12 | the job image's shape: system-wide `pip install` as root, the uid-1000 `agent` account, `HOME=/home/agent` |
| `selfdev` | `worker-selfdev` | 3.13 | the self-dev host: `pip install --user --break-system-packages` on the PEP 668 `/usr/bin/python3` with `PYTHONUSERBASE` exported, so `~/.local/bin/ralphctl` starts `#!/usr/bin/python3` |

What the dev-layout cells checked, and where each guarantee is checked now (the cells, their
Jenkinsfile stage and their test module are removed, and
`tests/unit/test_dev_layout_removal_guard.py` fails when one of the three files reappears or a
lane references one):

- ralphd imports from the user base that `$HOME` decides, with `PYTHONUSERBASE` unset: the
  `pipuser` node. With it exported: the `selfdev` node.
- the console scripts resolve into the user base's `bin`, never a system copy: the `selfdev` node
  (`command -v ralphctl`) and the `pipuser` node.
- a PEP 668 interpreter takes the install only with `--break-system-packages` and only into the
  user base: the `selfdev` node (the marker is present, ralphd is in the user site and nowhere
  else). An interpreter without the marker installs without the flag: the `pipuser` node.
- an ambient `~/.pi/agent/models.json` is left alone, and its provider is one no fixture names:
  the `pipuser` node, and `tests/component/distributed/test_l2_images.py`'s decoy-name node.
- a suite run does not delete a skill a developer placed (the #83 class): L1, because only the
  test suite's own `$HOME` can observe it, in `tests/component/docs/test_hermetic_environment.py`
  (`test_sentinel_files_in_a_fake_real_home_are_hidden_from_a_component_test`).
- what is about `scripts/host_like_dev_layout.sh` itself (it refuses a venv interpreter, the order
  of its population and install, the PEP 668 flag decision, the tier selection and its shape
  check, its exit status, its header's claims) stays L1 in
  `tests/component/docs/test_host_like_dev_layout_mechanics.py`, with the script's install
  recorded by a stub interpreter instead of performed.

The gate's two overlap nodes in `tests/e2e/test_l2_scenarios_docker.py` run scenarios at once, on
separate workers and on one, and check `crosstalk` and each scenario's own labels, events and repo.
`tests/e2e/test_l2_concurrency_docker.py` (full matrix) sets a fault on scenario A's route while
B's job runs and finds A faulted and B finished `succeeded`.
`tests/component/distributed/test_l2_scenario.py` covers the same objects against the fake daemon
and real loopback sockets: two routes of the proxy in each mode, the scenario's own id, label,
repo and deadline, the bound, `crosstalk` over planted foreign data, and `overlapping` (every submit
in flight together behind a barrier, the bound and the refusal past it, every label released after a
failed submit, and the gate-selected nodes above named in the plan's e2e-gate module).

Recipes. Run one node alone (each needs the daemon, and the first run builds the images):

    python -m pytest -q tests/e2e/test_l2_scenarios_docker.py -k happy
    python -m pytest -q tests/e2e/test_l2_install_variants_docker.py -k pipx
    python -m pytest -q tests/e2e/test_l2_install_variants_matrix_docker.py -k uv_tool
    python -m pytest -q tests/e2e/test_l2_concurrency_docker.py

The gate set is `python -m pytest -q -m "e2e and gate"`. Fewer scenarios at once:
`RALPHD_L2_CONCURRENCY=2`. A stack killed mid-run is reaped by `python -m ralphd.testing.l2 reap
--stale`.

## mockmodel: a scripted model endpoint for tests

`python -m ralphd.testing.mockmodel serve` (package `src/ralphd/testing/mockmodel/`) is an HTTP
server that answers the model APIs the engine's clients call, from the same scenario files
mockagent reads. It binds loopback only: `--host` takes a loopback address or `localhost`
(default `127.0.0.1`), and any other host, `0.0.0.0` and `::` included, is refused with exit
status 2 before a socket is made (`MockModel` raises `ValueError` for one). An IPv6 loopback
(`::1`) is served over an IPv6 socket and printed bracketed (`http://[::1]:PORT`), and
`localhost` binds `127.0.0.1`. A bind the host itself refuses (a port in use, `::1` where IPv6
is switched off) exits 1 with a `cannot bind` message and writes no port file. `--port 0` picks a
free port, `--port-file FILE` writes it, and the first line on stdout is `mockmodel listening on
http://HOST:PORT`. It needs no credential and makes no outbound call. In a test,
`MockModel(scenario)` from `ralphd.testing.mockmodel.server` is the same server in-process
(`.url`, `.requests`, `.add_fault`). `list` and `path` print the shared scenarios, as for
mockagent. It ships in the wheel.

### Shapes

| shape | routes | stream | the engine's client that speaks it |
|---|---|---|---|
| OpenAI responses | `POST /v1/responses` (also `/responses`) | SSE: `response.created` to `response.completed`, with usage | `ralphd.harness.codex` over the `codex` CLI |
| Anthropic messages | `POST /v1/messages` | SSE: `message_start` to `message_stop`, thinking then text blocks | `ralphd.harness.claude_code` over the Claude CLI |
| Bedrock runtime (the gateway shape) | `POST /model/<id>/converse`, `/converse-stream`, `/invoke`, `/invoke-with-response-stream` | AWS event stream (length and CRC32 framed); `invoke-with-response-stream` carries Anthropic events in `chunk` frames | the same Claude wrapper with the CLI set to Bedrock |

The reply is the scenario's answer for the hat the request's text addresses (hats are found as
mockagent finds them). `claim` becomes the reply text (the contract JSON after the claim's
line), `think` a reasoning block, `emit_usage` the reported usage, and `fail` a 500. Steps that
are an agent's own side effects (`tool_call`, `file_edit`, `hang`, `ignore_signal`) are not a
model's and are skipped. Visits are counted per hat in the server. A structured-output side
request (Claude Code asks one to name its session) is answered from its schema and is neither
a visit nor a target of a fault. `GET /_mockmodel/requests` (or `.requests`) lists every model
call: shape, path, hat, fault, whether the whole reply was `delivered`, `frames` written and
`elapsed_s`.

The shape nodes (`tests/component/engine/test_mockmodel_shapes.py`) run the wrapper the engine
spawns against a live server and check that the reply the engine's own router validator
accepts is the scenario's. The Claude CLI ships in the `claude-agent-sdk` wheel (the `dev`
extra). The wrapper scrubs the routing variables from its own environment, so the node hands
it a launcher as `RALPHD_CLAUDE_CLI_PATH` that sets them for the CLI alone
(`tests/mockmodel_clients.py`). The `codex` node needs the `codex` executable, which the job
image and the browser lane image (`ci/browser/Dockerfile`) install. Where the executable is absent
the node skips, and the wire node beside it still reads the responses stream event by event. A
lane that carries the client by design sets `RALPHD_REQUIRE_CODEX=1` (the Browser gate lane does,
`docs/ci.md`): there a missing executable fails the node, and `ci/junit_require.py` fails the lane
on any skipped node of the module, so the engine-client proof of the Responses shape never turns
into a silent skip in CI. The value is the one the pytest process started with:
`tests/mockmodel_clients.py` reads it at import, and the root conftest imports it before any test
runs, because the hermetic fixture hides every `RALPHD_*` name from the test body. A value a test
sets itself still wins, so `RALPHD_REQUIRE_CODEX=1 pytest <the codex node>` on a host without
`codex` fails, and with the variable unset (or `0`) it skips.

### Faults

A fault is queued with `POST /_mockmodel/fault` (`{"fault": KIND, "count": N or null,
"status": 5xx, "delay_s": S, "retry": bool}`), with `--fault KIND[:COUNT]` on the command line,
or for one request with the `X-Mockmodel-Fault` header. Queued faults are taken in order, one
per model call, each lasting `count` calls (default 1, `null` until `POST /_mockmodel/reset`).

| fault | what the client sees |
|---|---|
| `429` | status 429 in the shape's own error body (`rate_limit_error`, `ThrottlingException`) |
| `5xx` | status 503 (or `status`), the shape's server-error body (`ServiceUnavailableException` for Bedrock) |
| `truncated` | the reply cut in half and the connection dropped with no closing frame |
| `slow` | each frame (or the whole reply) held back `delay_s` (default 0.2 s) |

An error reply carries `x-should-retry: false` (the header the SDKs obey) unless `retry` is
true, so one instructed fault is not turned into minutes of client backoff. The fault nodes
(`tests/component/engine/test_mockmodel_faults.py`) instruct each fault over the wire, run the
claude-code wrapper against it and read the result: the 429 and 5xx end the stream with an
error the engine's `faults.classify_fault` calls `infra` (families `backpressure` and
`http-5xx`), the truncated stream is cut and the CLI's own retry completes, and the slow
stream completes paced by its pauses.

### No route out, no credential

`tests/component/engine/test_mockmodel_offline.py` runs mockagent (two front-ends) and
mockmodel (three shapes) as real processes with no variable named like a credential, each
started through `tests/no_route.py`. That launcher installs a seccomp filter before it execs the
program. The kernel applies it to the program and to every process below it (a shell, a
`run_shell` step's children, `python -I`, `env -i`, a native binary): `connect` to any address,
`sendto` with a destination, `sendmsg`, `sendmmsg` and `io_uring_setup` fail with EPERM, while
binding, accepting and answering on loopback still work. A start-up guard (`sitecustomize`, an
audit hook) also records any connect or name lookup a Python process tries outside loopback. The
proof nodes run first: a Python connect and lookup are refused and recorded, and a mockagent
scenario whose `run_shell` step probes a listener the test owns (on the host's non-loopback
address, where it has one) through `bash`'s `/dev/tcp`, `python -I` and `env -i` reaches it
unguarded and does not reach it guarded. A last node shows that mockmodel refuses to bind outside
loopback. The credential check reads the running server's own
`/proc/<pid>/environ`. The clients the shape nodes drive do need a placeholder token in their
own environment (the harness wrappers insist on one), which mockmodel never reads.

`tests/component/install/test_wheel_ships_mocks.py` builds a wheel from the tree
(`python -m build --wheel --no-isolation`) and fails unless it holds `ralphd.testing.mockagent`,
`ralphd.testing.mockmodel` and every file of the shared scenario directory, then runs both
entry points from the unpacked wheel alone.

## Loop-driving tests must be bounded

A test that drives the engine loop through `run_job`, `_run_job_core` or
`_step_review` must never do so with a bare `asyncio.run(...)`: two states in
the loop can wait forever -- the operator-gated `paused` ending (`_step_
paused`'s `await self._gate()`, cleared only by `POST /pause`'s
`loop.pause()`) and a `_ScriptedRunner` script whose repeating last step never
reaches a terminal phase -- and a bare `asyncio.run(...)` over either one hangs
the test process, and with it whichever lane collected that test. Bound the
await instead: `asyncio.run(asyncio.wait_for(coro, timeout))`, or a per-module
`_bounded(coro, timeout=30.0)` helper when several call sites in one module
need the same wrapping (`tests/component/judges/test_peer_verdict_gate.py` and `tests/test_
peer_plan_review_gate.py` both added one for task 072). A bound written in the
module that only *imports* a loop-driving helper from elsewhere does not reach
an `asyncio.run(...)` inside that helper's own module -- the helper's own
module needs its own bound, which is exactly what task 072's second commit
had to add after its first missed it.

`tests/unit/test_loop_driving_await_guard.py` (task 073, steer 001 §2) enforces
this for the three named calls: it fails on a NEW bare `asyncio.run(...)` over
any of them, in any module under `tests/`, against a per-file allowlist of the
pre-existing occurrences it grandfathers (`LOOP_DRIVING_AWAIT_ALLOWLIST`,
each entry naming the file, its permitted count and a reason). A call the
guard does not already permit needs either the bound above or a new,
reasoned allowlist entry -- never a widened timeout on an existing bound, and
never a deleted assertion, to make the guard pass.

## Budgets

Two different things are called a budget, and they are checked differently.

* **Sweep timing targets (measured at the sweep, recorded outside the repository).** Measuring a
  lane's wall clock means *running* it, which no per-task check can afford, so no document and no
  test carries a wall-clock number. Two targets stand:
  * the plain Jenkins gate (`EXTENDED=false`) finishes within 30 minutes, measured with no
    `ralphd/mutation` build running at the same time;
  * `ci/verify-task` finishes within 2 minutes for a diff that touches one area, measured on the job
    container.

  Both timings are recorded in the run's artifacts when the sweep takes them, never in a commit. A
  timing that misses its target is not a finding by itself: the same measurement is taken at the
  launch SHA of the wave under the same conditions and the two numbers are compared side by side, and
  only a head that is slower than the launch SHA is a finding, fixed at its root.
* **Collected count (live, in code).** How many tests and modules each of the three layers (`unit`,
  `component`, `e2e`) and each component area collects is asked of pytest itself at check time and
  compared against a ratcheting ceiling, `TIER_CEILINGS` in
  `tests/component/docs/test_tier_budgets.py` -- a code constant, so it cannot go stale silently when
  this file is edited. A ceiling only moves down, to the measured count; neither the count nor its
  history is written into this doc or into a code comment.

`tests/component/docs/test_tier_budgets.py` checks the live half against the collection, proves with a
planted module that an overage goes red, and checks that this section still states the sweep targets
and carries no recorded wall-clock table. `scripts/host_like_dev_layout.sh` is a developer's own
host-layout run that no CI lane runs, and no timing guard rests on it; what it does is checked at L1 by
`tests/component/docs/test_host_like_dev_layout_mechanics.py` and
`tests/component/docs/test_host_like_dev_layout_supplemental_run.py`.

## When a tier goes over budget

The failure names the lane, the measurement and the ceiling. Three honest
answers, in order of preference:

1. make the new tests cheaper (stub the backoff, drop the real sleep, keep the
   module in-process) so the tier stays inside its ceiling;
2. move the expensive coverage to the layer that can afford it -- a claim about a
   real process boundary belongs in `tests/e2e/`, a docker-dependent one in a lane;
3. raise the ceiling -- `TIER_CEILINGS` in `tests/component/docs/test_tier_budgets.py` -- and name
   the measurement that earned the raise in the raising commit's OWN message, never as a
   number written into a document: a committed measurement whose subject is this wave's own work is
   exactly the class of record the PRD prohibits (requirement N.4). A sweep timing target is never
   raised to make a lane pass. The commit message is the visible, reviewable act; no doc is where a
   future raise's evidence lives.

Deleting or loosening the assertion is not on that list.

### The stub-`pi` flow lane (the `test_flow_*.py` modules)

The flow modules requirement G.5 asks for are `test_flow_*.py` modules, spawn a real engine, and each has to
stay under 20 s serial. The ones the area table places in `engine` live under
`tests/component/engine/` and ask for the stub-`pi` precondition
(`require_stub_pi` in `tests/conftest.py`) through `pytestmark`; the
flows of the judges, the spend area and the hub (`tests/e2e/test_flow_hub_live.py`) live under `tests/e2e/`, where a module that needs a real engine process and the
stub-`pi` binary belongs, and carry `gate` besides, so the gate runs them. The spend area's other tests that
start a real engine or a stub CLI (the cost, pricing and usage runs, the refund-across-a-resume run) live in
`tests/e2e/` modules named for their subject, as do the hub's tests that drive a real engine
(`tests/e2e/test_hub_live_engine.py` and the steer and rule round trips). The reading and assertion helpers
are `tests/flowlib.py`.

### The stub Claude Code CLI (`tests/stub-claude/claude`)

Beside stub-`pi`, `tests/stub-claude/claude` is a fake Claude Code CLI that the
real `claude_agent_sdk.query()` drives over the stream-json control protocol
(`cli_path` or `RALPHD_CLAUDE_CLI_PATH`). It is a shim over mockagent (see "The stub shims and the `STUB_*`
ratchet"). Its scenarios and every `STUB_CLAUDE_*` knob are documented in the docstring of
`src/ralphd/testing/mockagent/legacy/claude.py`, and
`tests/e2e/test_stub_claude.py` covers each scenario.

### The stub Codex CLI (`tests/stub-codex/codex`)

`tests/stub-codex/codex` is a fake `codex` CLI for the codex harness
(`RALPHD_CODEX_CLI_PATH`), a shim over mockagent whose behaviour lives in
`src/ralphd/testing/mockagent/legacy/codex.py`. It answers `--version` with `codex-cli
$STUB_CODEX_VERSION` (default `0.156.1`), reads the prompt from stdin, writes
its observations (argv, env, cwd, uid, pid, stdin, the `$CODEX_HOME/config.toml`
text) as JSON to `$STUB_CODEX_OBSERVE`, and replays the `codex exec --json`
event stream of the scenario `$STUB_CODEX_SCENARIO` selects: `text` (default),
`tools` (command execution, file change and MCP call items), `failed` (a
`turn.failed` carrying `$STUB_CODEX_FAILED_MESSAGE`), `incomplete` (a partial
`agent_message`, then a `turn.failed` citing `max_output_tokens`),
`no_terminal` (exit 0 without `turn.completed`), `hang`, `ignore_sigint`,
`unknown_items` (item and event types no normaliser knows) and `echo_token`
(prints `$AWS_BEARER_TOKEN_BEDROCK` on stdout and stderr). The other knobs
(`STUB_CODEX_TEXT`, `STUB_CODEX_USAGE`, `STUB_CODEX_SILENT`,
`STUB_CODEX_SLEEP_BEFORE`, `STUB_CODEX_CHILD_PIDFILE`, `STUB_CODEX_WRITE_FILE`,
`STUB_CODEX_HANG_CLAIM`, `STUB_RUN_DIR`) are documented in the script's module docstring, and
`tests/e2e/test_stub_codex.py` covers each scenario and the observation file. The
stub touches no network and needs no credential.
