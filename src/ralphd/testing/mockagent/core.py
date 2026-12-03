"""One invocation's context: the prompt, the hat it names, the visit number, the dirs, and the
``{run_id}``/``{task_id}``/``{visit}``/``{phase}`` substitution scenario strings use."""
from __future__ import annotations

import fcntl
import json
import os
import re

from . import hats

_TEMPLATE = re.compile(r"\{(run_id|task_id|visit|phase)\}")


class Context:
    def __init__(self, prompt: str, argv: list[str], frontend: str, run_dir: str | None = None,
                 count_visit: bool = True):
        self.prompt = prompt
        self.argv = argv
        self.frontend = frontend
        self.run_dir = run_dir or os.environ.get("RALPHD_RUN_DIR") or os.getcwd()
        self.config_dir = os.environ.get("RALPHD_CONFIG_DIR", "")
        self.workspace = os.environ.get("RALPHD_WORKSPACE_DIR") or os.getcwd()
        self.hat = hats.detect_hat(prompt)
        self.task_id = hats.assigned_task_id(prompt)
        self.run_id = self._run_id()
        self.visit = self._bump_visit() if count_visit else 1

    def _run_id(self) -> str:
        try:
            with open(os.path.join(self.config_dir, "job.yaml")) as fh:
                text = fh.read()
        except OSError:
            return ""
        try:
            import yaml
        except ImportError:      # a bare interpreter (a shim's): the one key, read by hand
            m = re.search(r"^run_id:\s*['\"]?([^'\"\s#]+)", text, re.M)
            return m.group(1) if m else ""
        try:
            return str((yaml.safe_load(text) or {}).get("run_id", ""))
        except (yaml.YAMLError, AttributeError):
            return ""

    def _bump_visit(self) -> int:
        """Visits per hat, counted in the run dir so each invocation (a fresh process) sees the
        count of the ones before it."""
        path = os.path.join(self.run_dir, ".mockagent-visits.json")
        try:
            fd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        except OSError:
            return 1
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                with open(path) as fh:
                    counts = json.load(fh)
            except (OSError, ValueError):
                counts = {}
            key = str(self.hat)
            counts[key] = counts.get(key, 0) + 1
            with open(path, "w") as fh:
                json.dump(counts, fh)
            return counts[key]
        except OSError:
            return 1
        finally:
            os.close(fd)

    def fmt(self, value):
        if isinstance(value, str):
            subs = {"run_id": self.run_id, "task_id": self.task_id or "",
                    "visit": str(self.visit), "phase": self.hat or ""}
            return _TEMPLATE.sub(lambda m: subs[m.group(1)], value)
        if isinstance(value, list):
            return [self.fmt(v) for v in value]
        if isinstance(value, dict):
            return {k: self.fmt(v) for k, v in value.items()}
        return value

    def tasks(self) -> list[dict]:
        try:
            with open(os.path.join(self.run_dir, "tasks.json")) as fh:
                return json.load(fh).get("tasks", [])
        except (OSError, ValueError):
            return []
