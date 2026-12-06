#!/usr/bin/env python3
"""ci/py_image_index.py <image-ref> -- fail unless the pinned python image is a multi-architecture index.

The unit, component and lint stages run in $PY_IMAGE on agents of more than one architecture, so
the reference must resolve there to that architecture's own image. A digest of one
architecture's manifest pulls on that architecture only (an arm64 agent fails with an exec format
error deep inside a stage). This asks the registry for the reference's manifest
(`docker manifest inspect`) and requires an index (a manifest list) that serves linux/amd64 and
linux/arm64. Anything else, including a reference the registry cannot answer for, is an offence:
unproven means failed.

Stdlib only; it runs in the Prepare stage's image step (ci/jenkins-images.sh), beside ImageSet,
where the docker CLI and its registry credentials already are.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time

INDEX_TYPES = ("application/vnd.docker.distribution.manifest.list.v2+json",
               "application/vnd.oci.image.index.v1+json")
REQUIRED = ("linux/amd64", "linux/arm64")
TRIES = 3


def problems(doc: object, required: tuple[str, ...] = REQUIRED) -> list[str]:
    """What is wrong with a `docker manifest inspect` document as the pinned multi-arch image."""
    if not isinstance(doc, dict):
        return ["the registry answer is not a JSON object"]
    manifests = doc.get("manifests")
    if doc.get("mediaType") not in INDEX_TYPES or not isinstance(manifests, list):
        return ["the reference resolves to a single manifest, not a multi-architecture index "
                f"(mediaType {doc.get('mediaType')!r}): pin the index digest"]
    served = set()
    for entry in manifests:
        platform = entry.get("platform") if isinstance(entry, dict) else None
        if isinstance(platform, dict):
            served.add(f"{platform.get('os')}/{platform.get('architecture')}")
    return [f"the index does not serve {want}" for want in required if want not in served]


def inspect(ref: str) -> object:
    last = ""
    for attempt in range(TRIES):
        done = subprocess.run(["docker", "manifest", "inspect", ref], capture_output=True, text=True)
        if done.returncode == 0:
            return json.loads(done.stdout)
        last = (done.stderr or done.stdout).strip()
        time.sleep(2 * attempt)
    raise SystemExit(f"ci/py_image_index.py: docker manifest inspect {ref} failed {TRIES} times: {last}")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: ci/py_image_index.py <image-ref>", file=sys.stderr)
        return 2
    found = problems(inspect(argv[1]))
    for line in found:
        print(f"ci/py_image_index.py: {argv[1]}: {line}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
