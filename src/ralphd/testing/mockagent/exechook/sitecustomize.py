"""mockagent's start-up hook. mockagent puts this directory first on its children's
PYTHONPATH, so every Python program started below a mockagent invocation (directly or through
a shell, however deep) appends one ``exec`` line to the observation log naming itself. It then
hands over to the ``sitecustomize`` it shadows, if there is one. Written for any Python 3."""
import json
import os
import sys
import time


def _mockagent_observe():
    log = os.environ.get("MOCKAGENT_OBSERVE")
    inv = os.environ.get("MOCKAGENT_INVOCATION")
    if not log or not inv:
        return
    argv = list(getattr(sys, "orig_argv", None) or [sys.executable] + list(sys.argv))
    files = []
    for a in argv:
        try:
            if os.path.isfile(a):
                files.append(os.path.realpath(a))
        except (TypeError, ValueError):
            pass
    rec = {"kind": "exec", "via": "python-startup", "invocation": inv, "ts": time.time(),
           "program": os.path.realpath(sys.executable), "argv": argv, "files": files,
           "pid": os.getpid(), "ppid": os.getppid()}
    try:
        with open(log, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def _chain():
    here = os.path.dirname(os.path.abspath(__file__))
    mod = sys.modules.pop("sitecustomize", None)
    saved = list(sys.path)
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != here]
    try:
        import sitecustomize  # noqa: F401  (the one this hook shadows)
    except ImportError:
        if mod is not None:
            sys.modules["sitecustomize"] = mod
    except Exception:  # noqa: S110  (a broken shadowed hook must not stop the program)
        pass
    finally:
        sys.path[:] = saved


try:
    _mockagent_observe()
except Exception:  # noqa: S110  (observing must never stop the observed program)
    pass
_chain()
