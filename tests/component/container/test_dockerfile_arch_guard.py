"""Guard: the two Dockerfiles that fetch an architecture-specific binary pick it
by `TARGETARCH`, never by a hard-coded amd64 form.

container/Dockerfile maps `TARGETARCH` to the docker static archive's arch name
(x86_64 / aarch64). ci/browser/Dockerfile installs Google Chrome on amd64 and
Playwright's Chromium on arm64 (Google ships no Linux arm64 Chrome), by the same
variable. Each check returns a list of problems; it is run against the real
files (none) and against a planted hard-coded form (some).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
PRODUCT_DOCKERFILE = REPO / "container" / "Dockerfile"
BROWSER_DOCKERFILE = REPO / "ci" / "browser" / "Dockerfile"


def _instructions(text: str) -> list[str]:
    """The Dockerfile's instructions with continuation lines joined and comment
    lines dropped."""
    out: list[str] = []
    cur = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not cur and (not line or line.startswith("#")):
            continue
        if line.startswith("#"):
            continue
        if line.endswith("\\"):
            cur += line[:-1].strip() + " "
            continue
        out.append((cur + line).strip())
        cur = ""
    if cur:
        out.append(cur.strip())
    return out


def _case_arms(instruction: str) -> dict[str, str]:
    """`case "${TARGETARCH...}" in a) ...;; b) ...;; esac` -> {pattern: body}."""
    m = re.search(r'case "\$\{TARGETARCH[^"]*"\s+in\s+(.*?)\s+esac', instruction)
    if not m:
        return {}
    arms: dict[str, str] = {}
    for arm in re.split(r";;\s*", m.group(1)):
        if ")" in arm:
            pattern, body = arm.split(")", 1)
            arms[pattern.strip()] = body.strip()
    return arms


def product_dockerfile_problems(path: Path) -> list[str]:
    problems: list[str] = []
    ins = _instructions(path.read_text())
    fetches = [i for i in ins if "download.docker.com/linux/static" in i]
    if len(fetches) != 1:
        return [f"{path.name}: expected one docker static fetch, found {len(fetches)}"]
    fetch = fetches[0]
    if re.search(r"/static/stable/(x86_64|aarch64)/", fetch):
        problems.append(f"{path.name}: the docker static URL hard-codes its architecture")
    if "/static/stable/${docker_arch}/" not in fetch:
        problems.append(f"{path.name}: the docker static URL does not use the mapped arch")
    arms = _case_arms(fetch)
    if "docker_arch=x86_64" not in arms.get("amd64", ""):
        problems.append(f"{path.name}: TARGETARCH amd64 does not map to x86_64")
    if "docker_arch=aarch64" not in arms.get("arm64", ""):
        problems.append(f"{path.name}: TARGETARCH arm64 does not map to aarch64")
    return problems


def browser_install_problems(path: Path) -> list[str]:
    """Every `playwright install chrome` sits inside the amd64 arm of a
    TARGETARCH case, and the arm64 arm installs chromium."""
    problems: list[str] = []
    installs = [i for i in _instructions(path.read_text())
                if "playwright install" in i]
    if not installs:
        return [f"{path}: no playwright browser install found"]
    for ins in installs:
        arms = _case_arms(ins)
        if not arms:
            problems.append(f"{path.name}: a browser install is not selected by TARGETARCH")
            continue
        if not re.search(r"playwright install chrome(\s|;|$)", arms.get("amd64", "")):
            problems.append(f"{path.name}: amd64 does not install Google Chrome")
        if "playwright install chromium" not in arms.get("arm64", ""):
            problems.append(f"{path.name}: arm64 does not install Playwright's Chromium")
        outside = re.sub(r'case "\$\{TARGETARCH.*?esac', "", ins)
        if re.search(r"playwright install chrome(\s|;|$)", outside):
            problems.append(f"{path.name}: Google Chrome is installed outside the amd64 arm")
    return problems


@pytest.mark.parametrize(("guard", "dockerfile"), [
    pytest.param(product_dockerfile_problems, PRODUCT_DOCKERFILE,
                 id="the product dockerfile maps TARGETARCH to the docker static arch"),
    pytest.param(browser_install_problems, BROWSER_DOCKERFILE,
                 id="the browser dockerfile installs chrome on amd64 and chromium on arm64"),
    # The product image's browser install is the same shape (its arm64 build would otherwise fail
    # at `install chrome`).
    pytest.param(browser_install_problems, PRODUCT_DOCKERFILE,
                 id="the product dockerfile installs chrome by TARGETARCH too"),
])
def test_every_dockerfile_selects_its_architecture_dependent_install_by_targetarch(guard, dockerfile):
    assert guard(dockerfile) == []


def test_the_guard_rejects_a_planted_hard_coded_docker_arch(tmp_path):
    planted = tmp_path / "Dockerfile"
    planted.write_text(PRODUCT_DOCKERFILE.read_text().replace(
        "/static/stable/${docker_arch}/", "/static/stable/x86_64/"))
    problems = product_dockerfile_problems(planted)
    assert any("hard-codes" in p for p in problems), problems


def test_the_guard_rejects_a_planted_hard_coded_chrome_install(tmp_path):
    text = BROWSER_DOCKERFILE.read_text()
    start = text.index("    && case ")
    end = text.index("    esac \\\n") + len("    esac \\\n")
    planted = tmp_path / "Dockerfile"
    planted.write_text(text[:start] + "    && npx playwright install chrome \\\n" + text[end:])
    problems = browser_install_problems(planted)
    assert any("not selected by TARGETARCH" in p for p in problems), problems
