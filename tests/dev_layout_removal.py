"""The guard core for the removed dev-layout cells (PRD E.2): the three files the cells were made
of must stay absent, and no lane (the ``Jenkinsfile``, anything under ``ci/``) may reference them
or name the cells' stage. ``removed_problems(root)`` returns one problem per departure; the guard's
tests (tests/unit/test_dev_layout_removal_guard.py) run it over the real tree and over planted
trees where a file comes back or a lane names one."""
from __future__ import annotations

from pathlib import Path

# the three removed files, by repository path. The test module had two homes in its life: the flat
# one it was written in and the layer path the move gave it.
REMOVED_FILES = (
    "ci/jenkins-devlayout.sh",
    "tests/test_host_like_dev_layout_script.py",
    "tests/component/docs/test_host_like_dev_layout_script.py",
)
# what a lane must not carry: the removed script and test module by name, and the stage
REFERENCES = (
    "jenkins-devlayout",
    "test_host_like_dev_layout_script",
    "Dev-layout cells",
)


def lane_files(root: Path) -> list[Path]:
    """The files a lane is made of: the Jenkinsfile and every file under ci/."""
    files = [root / "Jenkinsfile"]
    ci = root / "ci"
    if ci.is_dir():
        files += sorted(p for p in ci.rglob("*") if p.is_file())
    return [p for p in files if p.is_file()]


def removed_problems(root: Path) -> list[str]:
    root = Path(root)
    problems = [f"{rel} is back: the dev-layout cells were removed (PRD E.2)"
                for rel in REMOVED_FILES if (root / rel).exists()]
    for path in lane_files(root):
        text = path.read_text(encoding="utf-8", errors="replace")
        for ref in REFERENCES:
            if ref in text:
                problems.append(f"{path.relative_to(root).as_posix()} references {ref!r}, "
                                "a removed dev-layout cell file or stage")
    return problems
