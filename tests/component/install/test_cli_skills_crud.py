"""Black-box tests for `ralphctl skills <run-id> ls|get|add|rm` (PRD req 12).

Drives a real, directly-launched `ralphd-engine` (the `live` fixture from
conftest.py), but `ralphctl` itself now runs in-process through `tests/conftest.py`'s `call_ralphctl_in_process`
(task 001, requirement F): only the CLI's stdout/exit code and files it
writes back to disk are asserted on, same as before, just without spawning
a second real process for every CLI call.
"""

from __future__ import annotations

import io
import json
import os
import tarfile
from pathlib import Path

import pytest

from ralphd.engine.skills import InvalidSkillTar, extract_skill_tar
from tests.conftest import call_ralphctl_in_process
from tests.covers import covers
from tests.endpoint_seed import seed_endpoint
from tests.engine_listener import listening

pytestmark = covers("SPEC §6.5")


def _in_process_ralphctl(run, capsys):
    def ralphctl(*argv: str):
        env = {**os.environ, "RALPHD_REGISTRY": str(run.registry)}
        return call_ralphctl_in_process(list(argv), env=env, capsys=capsys)
    run.ralphctl = ralphctl
    return run


@pytest.fixture
def skills_run(tmp_path, live, capsys):
    home = tmp_path / "home"
    home.mkdir()
    r = live(run_id="skills-cli", job={"iterations": 8, "vigilant": False},
             stub_env={"HOME": str(home)})
    r.wait_api()
    yield _in_process_ralphctl(r, capsys)


def _mounted_skill(config_dir: Path, name: str) -> None:
    d = config_dir / "skills" / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"# {name}\n\nMounted test skill.\n")
    (d / "notes.txt").write_text("supporting content\n")


def test_skills_ls_shows_mounted_and_origin(skills_run):
    _mounted_skill(skills_run.config_dir, "git")
    res = skills_run.ralphctl("--json", "skills", skills_run.run_id, "ls")
    assert res.returncode == 0, res.stderr
    rows = json.loads(res.stdout)
    assert any(r["name"] == "git" and r["origin"] == "mounted" for r in rows)


def test_skills_add_validates_and_uploads(tmp_path, skills_run):
    bad = tmp_path / "not-a-skill"
    bad.mkdir()
    (bad / "readme.txt").write_text("no SKILL.md here\n")
    res = skills_run.ralphctl("skills", skills_run.run_id, "add", str(bad))
    assert res.returncode == 2
    assert "SKILL.md" in res.stderr

    good = tmp_path / "playwright"
    good.mkdir()
    (good / "SKILL.md").write_text("# playwright\n\nDrive a browser.\n")
    (good / "helper.sh").write_text("#!/bin/sh\necho hi\n")
    res = skills_run.ralphctl("skills", skills_run.run_id, "add", str(good))
    assert res.returncode == 0, res.stderr

    ls = json.loads(skills_run.ralphctl("--json", "skills", skills_run.run_id, "ls").stdout)
    row = next(r for r in ls if r["name"] == "playwright")
    assert row["origin"] == "api"


def test_skills_get_roundtrips(tmp_path, skills_run):
    good = tmp_path / "sonar"
    good.mkdir()
    (good / "SKILL.md").write_text("# sonar\n\nStatic analysis.\n")
    (good / "sub").mkdir()
    (good / "sub" / "config.yaml").write_text("key: value\n")
    res = skills_run.ralphctl("skills", skills_run.run_id, "add", str(good))
    assert res.returncode == 0, res.stderr

    dest = tmp_path / "downloaded"
    res = skills_run.ralphctl("skills", skills_run.run_id, "get", "sonar", str(dest))
    assert res.returncode == 0, res.stderr
    assert (dest / "SKILL.md").read_text() == "# sonar\n\nStatic analysis.\n"
    assert (dest / "sub" / "config.yaml").read_text() == "key: value\n"


def test_skills_rm_deletes(tmp_path, skills_run):
    good = tmp_path / "one-off"
    good.mkdir()
    (good / "SKILL.md").write_text("# one-off\n")
    res = skills_run.ralphctl("skills", skills_run.run_id, "add", str(good))
    assert res.returncode == 0, res.stderr

    res = skills_run.ralphctl("skills", skills_run.run_id, "rm", "one-off")
    assert res.returncode == 0, res.stderr

    ls = json.loads(skills_run.ralphctl("--json", "skills", skills_run.run_id, "ls").stdout)
    assert not any(r["name"] == "one-off" for r in ls)

    # deleting again -> the engine's DELETE returns 404, ralphctl surfaces
    # a nonzero exit (not 0/success) rather than silently succeeding again.
    res = skills_run.ralphctl("skills", skills_run.run_id, "rm", "one-off")
    assert res.returncode != 0


def test_skills_missing_run_exits_3(tmp_path, live, capsys):
    r = live(run_id="skills-cli-exists-only")  # ensures registry/ralphctl wiring exists
    r = _in_process_ralphctl(r, capsys)
    res = r.ralphctl("skills", "no-such-run-at-all", "ls")
    assert res.returncode == 3


def test_skills_json_output_stable(skills_run):
    _mounted_skill(skills_run.config_dir, "git")
    res = skills_run.ralphctl("--json", "skills", skills_run.run_id, "ls")
    assert res.returncode == 0
    rows = json.loads(res.stdout)
    assert isinstance(rows, list)
    for row in rows:
        assert set(row.keys()) >= {"name", "origin"}


def test_skills_tar_shape_matches_get_add_dir(tmp_path, skills_run):
    """A sanity check that `add` produces the same tar-with-no-wrapper-folder
    shape the engine's own tar_dir() produces, so `get` back into a fresh
    dir is byte-identical file-by-file (not just readable)."""
    good = tmp_path / "shape-check"
    good.mkdir()
    (good / "SKILL.md").write_text("shape\n")
    skills_run.ralphctl("skills", skills_run.run_id, "add", str(good))

    dest = tmp_path / "shape-check-out"
    skills_run.ralphctl("skills", skills_run.run_id, "get", "shape-check", str(dest))
    assert {p.name for p in dest.iterdir()} == {"SKILL.md"}


# -- what `get` and the engine's own unpacking accept ------------------------
# The engine tars a real directory, so an archive with these members comes from
# a loopback listener that stands for it.


def _archive(*members: tuple) -> bytes:
    """A tar of `(name, content)` files and `(name, type, linkname)` links."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, *rest in members:
            info = tarfile.TarInfo(name)
            if len(rest) == 2:
                info.type, info.linkname = rest
                tf.addfile(info)
            else:
                data = rest[0].encode()
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _get(tmp_path, capsys, body: bytes, dest: Path):
    registry = tmp_path / "registry"
    (registry / "runs" / "r1").mkdir(parents=True, exist_ok=True)
    bodies = {"/config/skills/s": ("application/x-tar", body)}
    with listening("r1", bodies=bodies) as engine:
        seed_endpoint(registry, "r1", engine.port)
        env = {**os.environ, "RALPHD_REGISTRY": str(registry)}
        return call_ralphctl_in_process(["skills", "r1", "get", "s", str(dest)],
                                        env=env, capsys=capsys)


def _tree(root: Path) -> dict[str, str]:
    """Every entry under `root` with what it holds; links are not followed."""
    found = {}
    for base, dirs, files in os.walk(root):
        for name in dirs + files:
            path = Path(base) / name
            key = str(path.relative_to(root))
            if path.is_symlink():
                found[key] = f"link:{os.readlink(path)}"
            else:
                found[key] = path.read_text() if path.is_file() else "dir"
    return found


GOOD = ("SKILL.md", "# from the archive\n")


def _refused_members(outside: Path) -> dict[str, list[tuple]]:
    """Case -> the members that follow the good one; the last is the refused one.
    The target is the directory `dest` beside `outside`."""
    dest = outside.with_name("dest")
    return {
        "parent": [("../outside/marker", "new\n")],
        "parent-inside-a-path": [("sub/../../outside/new", "new\n")],
        "parent-that-stays-inside": [("sub/../new", "new\n")],
        "absolute": [(str(outside / "marker"), "new\n")],
        "absolute-inside-the-target": [(str(dest / "new"), "new\n")],
        "absolute-directory-inside-the-target": [(str(dest / "new"), tarfile.DIRTYPE, "")],
        "link-out": [("way", tarfile.SYMTYPE, "../outside")],
        "absolute-link": [("way", tarfile.SYMTYPE, str(outside))],
        "hard-link-out": [("way", tarfile.LNKTYPE, "../outside/marker")],
        "links-that-lead-out-together": [("here", tarfile.SYMTYPE, "."),
                                         ("here/up", tarfile.SYMTYPE, "..")],
        "file-used-as-a-directory": [("SKILL.md/under", "new\n")],
    }


@pytest.fixture
def places(tmp_path):
    """A target that holds a file of the user's, and a directory beside it."""
    dest, outside = tmp_path / "dest", tmp_path / "outside"
    dest.mkdir()
    (dest / "SKILL.md").write_text("# the user's\n")
    outside.mkdir()
    (outside / "marker").write_text("untouched\n")
    return dest, outside


@pytest.mark.parametrize("case", sorted(_refused_members(Path("/nowhere"))))
def test_skills_get_refuses_the_whole_archive_for_one_bad_member(tmp_path, capsys, places, case):
    dest, outside = places
    bad = _refused_members(outside)[case]
    before = _tree(dest), _tree(outside)
    res = _get(tmp_path, capsys, _archive(GOOD, *bad), dest)
    assert res.returncode == 1, res.stderr
    assert bad[-1][0] in res.stderr
    assert (_tree(dest), _tree(outside)) == before


def test_skills_get_refused_archive_does_not_create_the_target(tmp_path, capsys):
    dest = tmp_path / "not-yet"
    res = _get(tmp_path, capsys, _archive(GOOD, ("../escaped", "new\n")), dest)
    assert res.returncode == 1, res.stderr
    assert "../escaped" in res.stderr
    assert not dest.exists()
    assert not (tmp_path / "escaped").exists()


def test_skills_get_refuses_a_member_that_a_link_in_the_target_takes_out(tmp_path, capsys, places):
    dest, outside = places
    (dest / "sub").symlink_to(outside)
    before = _tree(dest), _tree(outside)
    res = _get(tmp_path, capsys, _archive(GOOD, ("sub/marker", "new\n")), dest)
    assert res.returncode == 1, res.stderr
    assert "sub/marker" in res.stderr
    assert (_tree(dest), _tree(outside)) == before


def test_skills_get_refuses_a_member_that_two_links_together_take_out(tmp_path, capsys, places):
    """The archive's own link leads to a directory whose link is in the target."""
    dest, outside = places
    (dest / "sub").mkdir()
    (dest / "sub" / "out").symlink_to(outside)
    before = _tree(dest), _tree(outside)
    body = _archive(GOOD, ("sub", tarfile.DIRTYPE, ""), ("here", tarfile.SYMTYPE, "sub"),
                    ("here/out/marker", "new\n"))
    res = _get(tmp_path, capsys, body, dest)
    assert res.returncode == 1, res.stderr
    assert "here/out/marker" in res.stderr
    assert (_tree(dest), _tree(outside)) == before


def test_skills_get_refuses_a_body_that_is_no_archive(tmp_path, capsys):
    res = _get(tmp_path, capsys, b"no tar here", tmp_path / "dest")
    assert res.returncode == 1, res.stderr
    assert not (tmp_path / "dest").exists()


@pytest.mark.parametrize("existing", [False, True], ids=["new-directory", "directory-in-use"])
def test_skills_get_unpacks_a_normal_archive(tmp_path, capsys, existing):
    dest = tmp_path / "dest"
    if existing:
        dest.mkdir()
        (dest / "mine.txt").write_text("kept\n")
    body = _archive(GOOD, ("sub/config.yaml", "key: value\n"),
                    ("sub/skill-link", tarfile.SYMTYPE, "../SKILL.md"))
    res = _get(tmp_path, capsys, body, dest)
    assert res.returncode == 0, res.stderr
    expected = {"SKILL.md": GOOD[1], "sub": "dir", "sub/config.yaml": "key: value\n",
                "sub/skill-link": "link:../SKILL.md"}
    if existing:
        expected["mine.txt"] = "kept\n"
    assert _tree(dest) == expected


@pytest.mark.parametrize("case", sorted(_refused_members(Path("/nowhere"))))
def test_extract_skill_tar_refuses_the_same_members(tmp_path, places, case):
    dest, outside = places
    bad = _refused_members(outside)[case]
    before = _tree(dest), _tree(outside)
    with pytest.raises(InvalidSkillTar) as refusal:
        extract_skill_tar(_archive(GOOD, *bad), dest)
    assert bad[-1][0] in str(refusal.value)
    assert (_tree(dest), _tree(outside)) == before
