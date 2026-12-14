"""The mutation pipeline's BEFORE wiring (`ci/mutation.Jenkinsfile`, docs/testing.md "Mutation testing"):
what Prepare asks of `generate --before`, what `before` checks of the earlier build's files, and what
the Merge step's `finalize` archives and exits with. Everything runs over a small fixture repository under
tmp_path (a before commit with functions `f` and `g`, an after working tree that changes only `g`) and
recorded shard results: no mutant is run, no Jenkins is asked. The area is taken whole (`full`) or, with the
sampling cutoff lowered to one mutant, as a seeded sample (`sampled`): there g's change moves the file's
mutant count, so a sample drawn again at the after commit would take other mutants of f.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
JENKINSFILE = (REPO / "ci" / "mutation.Jenkinsfile").read_text()
PREPARE_SCRIPT = (REPO / "ci" / "jenkins-mutation.sh").read_text()


def _load():
    spec = importlib.util.spec_from_file_location("mutation", REPO / "ci" / "mutation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mutation = _load()

AREA_FILE = "src/ralphd/engine/pricing.py"
BEFORE_SOURCE = '''\
def f(a, b):
    if a > b:
        return a - b
    return b + 1


def g(a, b):
    return a * b
'''
# g changes (and so does its set of mutants); f does not.
AFTER_SOURCE = BEFORE_SOURCE.replace("    return a * b\n", "    if a:\n        return a * b + 2\n    return b - 3\n")
F, G = "ralphd.engine.pricing.x_f", "ralphd.engine.pricing.x_g"


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   cwd=root, check=True, capture_output=True)


@pytest.fixture(params=["full", "sampled"])
def sampling(request, monkeypatch):
    """`sampled` lowers the cutoff so the fixture's one file is sampled (half of its mutants, rounded up)."""
    if request.param == "sampled":
        _lower_the_cutoff(monkeypatch)
    return request.param


def _lower_the_cutoff(monkeypatch) -> None:
    real = mutation.sample_ids
    monkeypatch.setattr(mutation, "FULL_LIMIT", 1)
    monkeypatch.setattr(mutation, "sample_ids", lambda per_file, seed: real(per_file, seed, limit=1, fraction=0.5))


@pytest.fixture
def repo(tmp_path):
    """The before commit; the working tree holds the after source."""
    root = tmp_path / "repo"
    (root / "tests" / "data" / "layers").mkdir(parents=True)
    (root / "tests" / "data" / "layers" / "area-table.json").write_text(
        json.dumps({"src/ralphd/": "engine", AREA_FILE: "spend"}))
    (root / "src" / "ralphd" / "engine").mkdir(parents=True)
    (root / AREA_FILE).write_text(BEFORE_SOURCE)
    (root / "src" / "ralphd" / "__init__.py").write_text("")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "before")
    return root


def _function(mutant_id: str) -> str:
    return mutant_id.rpartition("__mutmut_")[0]


def _shard(manifest: dict, outcome_of) -> dict:
    """One shard result that ran every mutant of the manifest, `outcome_of(id)` each."""
    return {"schema": 1, "area": manifest["area"], "start": 0, "count": len(manifest["mutants"]),
            "mutants": [{"id": m["id"], "file": m["file"], "line": m["line"], "outcome": outcome_of(m["id"])}
                        for m in manifest["mutants"]]}


def _head(repo: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True,
                          text=True).stdout.strip()


def _before_file(repo: Path, tmp_path: Path) -> Path:
    """The before build's mutation/spend.json at the before commit: its mutants, all killed."""
    sha = _head(repo)
    at_before = tmp_path / "before-tree"
    subprocess.run(["git", "worktree", "add", "-q", str(at_before), "HEAD"], cwd=repo, check=True,
                   capture_output=True)
    manifest = mutation.generate(at_before, "spend", tmp_path / "before-out", sample=1)
    result = mutation.merge_results([_shard(manifest, lambda _id: "killed")], manifest, sha)
    path = tmp_path / "before" / "mutation" / "spend.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(result))
    return path


def _after(repo: Path, tmp_path: Path, outcome_of, *, before: Path | None) -> tuple[Path, Path, dict]:
    """The after tree's manifest and its one shard result. With the before file, as Prepare asks for it:
    that file's ids plus the functions changed since its commit (its sha, the default of --changed-since)."""
    (repo / AREA_FILE).write_text(AFTER_SOURCE)
    out = tmp_path / "after-out"
    extra = ["--before", str(before)] if before is not None else []
    assert mutation.main(["generate", "--area", "spend", "--sample", "1", *extra,
                          "--root", str(repo), "--out", str(out)]) == 0
    manifest = json.loads((out / "manifest.json").read_text())
    shard = tmp_path / "shard.json"
    shard.write_text(json.dumps(_shard(manifest, outcome_of)))
    return out / "manifest.json", shard, manifest


def _finalize(tmp_path: Path, manifest: Path, shard: Path, before: Path | None, sha: str = "a" * 40):
    out = tmp_path / "archive" / "spend.json"
    args = ["finalize", "--manifest", str(manifest), "--sha", sha, "--out", str(out)]
    if before is not None:
        args += ["--before", str(before)]
    return mutation.main([*args, str(shard)]), out


# --- Merge: the paired comparison and the changed functions' own section ---------------------------


def test_finalize_pairs_only_the_unchanged_function_and_scores_the_changed_one_apart(
        sampling, repo, tmp_path, capsys):
    before = _before_file(repo, tmp_path)
    before_ids = {m["id"] for m in json.loads(before.read_text())["mutants"]}
    manifest, shard, after = _after(repo, tmp_path, lambda i: "killed" if _function(i) == F else "survived",
                                    before=before)
    f_ids = {m["id"] for m in after["mutants"] if _function(m["id"]) == F}
    g_ids = {m["id"] for m in after["mutants"] if _function(m["id"]) == G}
    assert f_ids and g_ids and f_ids == {i for i in before_ids if _function(i) == F}, \
        "f's mutants are exactly the before build's"
    assert after["mode"] == ("sample" if sampling == "sampled" else "full")
    if sampling == "sampled":  # a new draw over the after source would take other mutants of the unchanged f
        redrawn = mutation.generate(repo, "spend", tmp_path / "redrawn", sample=1)
        assert redrawn["mode"] == "sample" and after["seed"] == 1
        assert {m["id"] for m in redrawn["mutants"] if _function(m["id"]) == F} != f_ids
    assert {m["id"] for m in after["mutants"] if _function(m["id"]) == G} != \
        {i for i in before_ids if _function(i) == G}, "the fixture's diff must change g's own mutants"
    assert after["changed_functions"] == [G], "the diff changes only g"

    code, out = _finalize(tmp_path, manifest, shard, before)
    written = json.loads(out.read_text())
    comparison = written["comparison"]

    assert code == 0, capsys.readouterr().out
    assert written["sha"] == "a" * 40 and written["changed_functions"] == [G]
    assert (comparison["verdict"], comparison["n"]) == ("pass", len(f_ids)), "n counts f's mutants and no g mutant"
    assert comparison["before"] == {"score": 100.0, "n": len(f_ids), "killed": len(f_ids)}
    assert comparison["after"] == {"score": 100.0, "n": len(f_ids), "killed": len(f_ids)}
    changed = comparison["changed"]
    assert changed["functions"] == [G]
    assert {m["id"] for m in changed["mutants"]} == g_ids, "g's mutants are in the changed-functions section only"
    assert (changed["n"], changed["killed"], changed["score"]) == (len(g_ids), 0, 0.0), "with their own score"
    assert comparison["lost_kills"] == []
    printed = capsys.readouterr().out
    assert "verdict pass" in printed and "changed functions (1" in printed


def test_finalize_exits_nonzero_and_archives_the_comparison_when_the_unchanged_function_loses_kills(
        sampling, repo, tmp_path, capsys):
    before = _before_file(repo, tmp_path)
    threshold = json.loads(before.read_text())["threshold_pp"]
    manifest, shard, after = _after(repo, tmp_path, lambda i: "survived", before=before)
    f_ids = sorted(m["id"] for m in after["mutants"] if _function(m["id"]) == F)
    assert 100.0 > threshold, "every f mutant lost is a drop of 100 pp: far beyond the before's threshold"

    code, out = _finalize(tmp_path, manifest, shard, before)
    comparison = json.loads(out.read_text())["comparison"]

    assert code == 1, "the area fails, so the step exits non-zero"
    assert comparison["verdict"] == "fail" and comparison["threshold_pp"] == threshold
    assert comparison["drop_pp"] == 100.0
    assert sorted(m["id"] for m in comparison["lost_kills"]) == f_ids, "the lost kills are listed"
    assert comparison["changed"]["functions"] == [G] and comparison["changed"]["n"] > 0
    printed = capsys.readouterr().out
    assert "verdict fail" in printed
    assert all(f"lost kill {i}" in printed for i in f_ids)


def test_finalize_passes_a_drop_that_the_before_threshold_covers_and_fails_one_that_it_does_not(
        repo, tmp_path, capsys):
    before = _before_file(repo, tmp_path)
    data = json.loads(before.read_text())
    f_scored = [m for m in data["mutants"] if _function(m["id"]) == F]
    assert len(f_scored) >= 2
    manifest, shard, _ = _after(repo, tmp_path, lambda i: "killed", before=before)
    result = json.loads(shard.read_text())
    lost = min(m["id"] for m in result["mutants"] if _function(m["id"]) == F)
    for m in result["mutants"]:
        if m["id"] == lost:
            m["outcome"] = "survived"
    shard.write_text(json.dumps(result))
    paired = len(f_scored)
    drop = round(100.0 / paired, 6)

    data["threshold_pp"] = drop  # exactly the drop: a drop equal to the threshold passes
    before.write_text(json.dumps(data))
    code, out = _finalize(tmp_path, manifest, shard, before)
    assert code == 0, capsys.readouterr().out
    assert [m["id"] for m in json.loads(out.read_text())["comparison"]["lost_kills"]] == [lost], \
        "a passing area still lists its lost kills"

    data["threshold_pp"] = drop - 0.01
    before.write_text(json.dumps(data))
    code, out = _finalize(tmp_path, manifest, shard, before)
    assert code == 1
    assert json.loads(out.read_text())["comparison"]["verdict"] == "fail"


def test_finalize_without_a_before_is_a_merge_and_refuses_a_before_whose_ids_differ(repo, tmp_path, capsys):
    before = _before_file(repo, tmp_path)
    # no --before for generate: a plain sample, g's ids differ between the two sources and nothing says g changed
    manifest, shard, _ = _after(repo, tmp_path, lambda i: "killed", before=None)
    code, out = _finalize(tmp_path, manifest, shard, None)
    written = json.loads(out.read_text())
    assert code == 0 and "comparison" not in written and "changed_functions" not in written
    assert written["sha"] == "a" * 40

    code, out = _finalize(tmp_path, manifest, shard, before)
    assert code == 2
    assert "the mutant ids differ" in capsys.readouterr().err
    assert "comparison" not in json.loads(out.read_text()), "the area's own result is archived, without a verdict"


# --- Prepare: the before build's ids, and the changed functions in full -----------------------------


def test_generate_refuses_a_pair_it_cannot_make_from_the_before_file(repo, tmp_path, capsys):
    before = _before_file(repo, tmp_path)
    (repo / AREA_FILE).write_text(AFTER_SOURCE)
    # changed functions without the before file's ids: the sample would be drawn again
    assert mutation.main(["generate", "--area", "spend", "--sample", "1", "--changed-since", "HEAD",
                          "--root", str(repo), "--out", str(tmp_path / "o")]) == 2
    assert "--changed-since needs --before" in capsys.readouterr().err
    # a before id of the unchanged f that this commit does not make
    data = json.loads(before.read_text())
    f_one = next(m for m in data["mutants"] if _function(m["id"]) == F)
    data["mutants"].append({**f_one, "id": F + "__mutmut_99"})
    before.write_text(json.dumps(data))
    assert mutation.main(["generate", "--area", "spend", "--before", str(before),
                          "--root", str(repo), "--out", str(tmp_path / "o")]) == 2
    err = capsys.readouterr().err
    assert F + "__mutmut_99" in err and "cannot be paired" in err


def test_the_changed_functions_are_those_of_the_diff_and_those_of_a_before_file_that_left_the_area(
        repo, tmp_path):
    before = json.loads(_before_file(repo, tmp_path).read_text())
    (repo / AREA_FILE).write_text(AFTER_SOURCE)
    text = subprocess.run(["git", "diff", "-U0", "HEAD"], cwd=repo, check=True, capture_output=True,
                          text=True).stdout
    manifest = mutation.generate(repo, "spend", tmp_path / "o", sample=1, changed_since_text=text, before=before)
    assert manifest["changed_functions"] == [G]

    gone = "ralphd.engine.gone.x_h"
    before["mutants"].append({"id": gone + "__mutmut_1", "file": "src/ralphd/engine/gone.py", "line": 1,
                              "outcome": "killed"})
    manifest = mutation.generate(repo, "spend", tmp_path / "o", before=before)
    assert manifest["changed_functions"] == [gone, G], "the before id's function left the area with its file"
    assert all(_function(m["id"]) != gone for m in manifest["mutants"])

    # The list is the diff's, not the after mutants': a commit that leaves g without a mutant (its body
    # becomes `pass`) or deletes it still names g, so its before mutants stay out of the pair.
    before_path = _before_file(repo, tmp_path / "second")
    f_before = sorted(m["id"] for m in json.loads(before_path.read_text())["mutants"] if _function(m["id"]) == F)
    for n, after_source in enumerate([BEFORE_SOURCE.replace("    return a * b\n", "    pass\n"),
                                      BEFORE_SOURCE.split("\n\n\ndef g")[0] + "\n"]):
        (repo / AREA_FILE).write_text(after_source)
        _git(repo, "commit", "-q", "-am", f"g changes {n}")  # the after build's own commit; nothing uncommitted
        out = tmp_path / f"after-{n}"
        assert mutation.main(["generate", "--area", "spend", "--before", str(before_path),
                              "--root", str(repo), "--out", str(out)]) == 0
        manifest = json.loads((out / "manifest.json").read_text())
        assert manifest["changed_functions"] == [G] and manifest["changed_since"] == json.loads(
            before_path.read_text())["sha"]
        assert sorted(m["id"] for m in manifest["mutants"]) == f_before, "g has no mutant left; f keeps its ids"
        shard = tmp_path / f"shard-{n}.json"
        shard.write_text(json.dumps(_shard(manifest, lambda _id: "killed")))
        code, archived = _finalize(tmp_path, out / "manifest.json", shard, before_path)
        comparison = json.loads(archived.read_text())["comparison"]
        assert code == 0 and (comparison["verdict"], comparison["n"]) == ("pass", len(f_before))
        assert (comparison["changed"]["functions"], comparison["changed"]["n"]) == ([G], 0)
        _git(repo, "reset", "-q", "--hard", "HEAD~1")


def test_a_before_in_diff_mode_keeps_its_ids_and_adds_the_functions_changed_since_its_commit(
        repo, tmp_path):
    (repo / AREA_FILE).write_text(AFTER_SOURCE.replace("return a - b", "return a - b - 1"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "second")
    at_before = tmp_path / "before-tree"
    subprocess.run(["git", "worktree", "add", "-q", str(at_before), "HEAD"], cwd=repo, check=True,
                   capture_output=True)
    first = mutation.generate(at_before, "spend", tmp_path / "before-out", diff="HEAD~1")
    assert {_function(m["id"]) for m in first["mutants"]} == {F, G}
    before = mutation.merge_results([_shard(first, lambda _id: "killed")], first, _head(repo))
    (repo / AREA_FILE).write_text(AFTER_SOURCE.replace("return a - b", "return a - b - 1").replace("b - 3", "b - 4"))
    manifest = mutation.generate(repo, "spend", tmp_path / "o", diff="HEAD~1", before=before)
    f_before = {m["id"] for m in first["mutants"] if _function(m["id"]) == F}
    assert {m["id"] for m in manifest["mutants"] if _function(m["id"]) == F} == f_before
    assert manifest["changed_functions"] == [G]
    assert manifest["mode"] == "diff"


# --- Validate: the before build's files -----------------------------------------------------------


def _archive(tmp_path: Path, **areas: dict) -> Path:
    directory = tmp_path / "mutation"
    directory.mkdir()
    for name, data in areas.items():
        (directory / f"{name}.json").write_text(json.dumps(data))
    return directory


def test_before_names_the_one_commit_the_before_build_ran_at(tmp_path, monkeypatch, capsys):
    directory = _archive(tmp_path, spend={"sha": "c" * 40, "mode": "sample", "seed": 1},
                         hub={"sha": "c" * 40, "mode": "full", "seed": 1})
    monkeypatch.setenv("AREAS", "spend,hub")
    monkeypatch.setenv("MODE", "sample")
    monkeypatch.setenv("SEED", "1")
    assert mutation.main(["before", "--dir", str(directory)]) == 0
    assert capsys.readouterr().out.strip() == "c" * 40


@pytest.mark.parametrize(
    ("archived", "env", "named"),
    [
        ({"spend": {"sha": "c" * 40, "mode": "full", "seed": 1}}, {"AREAS": "spend,hub"}, "hub"),
        ({"spend": {"mode": "full", "seed": 1}}, {"AREAS": "spend"}, "records no sha"),
        ({"spend": {"sha": "c" * 40}, "hub": {"sha": "d" * 40}}, {"AREAS": "spend,hub"}, "2 different shas"),
        ({"spend": {"sha": "c" * 40, "mode": "sample", "seed": 1}}, {"AREAS": "spend", "SEED": "2"}, "seed 1"),
        ({"spend": {"sha": "c" * 40, "mode": "sample", "seed": 1}}, {"AREAS": "spend", "MODE": "diff"}, "MODE=diff"),
        ({"spend": {"sha": "c" * 40, "mode": "diff", "base": "x"}}, {"AREAS": "spend"}, "diff run"),
    ],
    ids=["an-area-with-no-file", "no-sha", "two-shas", "other-seed", "sample-then-diff", "diff-then-sample"],
)
def test_before_refuses_a_build_whose_files_cannot_be_the_other_side_of_the_pair(
        tmp_path, monkeypatch, capsys, archived, env, named):
    directory = _archive(tmp_path, **archived)
    monkeypatch.setenv("MODE", "sample")
    monkeypatch.setenv("SEED", "1")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert mutation.main(["before", "--dir", str(directory)]) == 2
    captured = capsys.readouterr()
    assert named in captured.err and captured.out == ""


# --- the pipeline's text ---------------------------------------------------------------------------


def _code(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("//", "#")))


def test_the_pipeline_fetches_the_before_files_hands_them_to_prepare_and_fails_only_after_archiving():
    code = _code(JENKINSFILE)
    assert re.search(r"copyArtifacts projectName: env\.JOB_NAME, selector: specific\(\(params\.BEFORE", code)
    assert "mutation/*.json" in code
    assert "copyArtifactPermission('/ralphd/mutation')" in code[code.index("options {"):code.index("parameters {")], \
        "without the permission property Copy Artifact finds no project and a BEFORE build stops in Validate"
    validate = code[code.index("def validateParameters()"):code.index("def mutationLane(")]
    assert "recordedBeforeSha()" in validate and "MUTATION_BEFORE_RECORDED" in validate
    prepare = code[code.index("def prepareAreas()"):code.index("def shardBound()")]
    assert "beforeShaInCheckout()" in prepare
    assert "fetchBefore()" in prepare and "MUTATION_BEFORE_DIR=' + beforeDir" in prepare
    assert "mutationLane(lane, PREPARE_MINUTES, beforeMount, 'prepare')" in prepare, \
        "the lane reads the before files from a read-only mount"
    lane = code[code.index("def mutationLane("):code.index("def readPlanLines(")]
    assert "MUTATION_BEFORE_SHA" in lane and "-e MUTATION_BEFORE_SHA" in lane and "-e MUTATION_BEFORE_DIR" in lane
    script = _code(PREPARE_SCRIPT)
    assert '--before "${MUTATION_BEFORE_DIR:?BEFORE has no fetched files}/$area.json"' in script
    assert '--changed-since "$MUTATION_BEFORE_SHA"' in script

    merge = code[code.index("def mergeAreas()"):code.index("def reportRetries()")]
    assert "ci/mutation.py finalize" in merge and "--before mutation-before/mutation/" in merge
    assert "--sha ' + env.MUTATION_SHA" in merge
    assert "returnStatus: true" in merge, "a failed area does not stop the other areas' files"
    assert merge.index("archiveArtifacts") < merge.index("error('the mutation comparison failed for: '"), \
        "the files are archived before the build fails"
    assert "allowEmptyArchive: failedAreas.size() > 0" in merge
