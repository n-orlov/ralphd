"""The scripted behaviours of the former ``tests/stub-pi``, ``tests/stub-claude`` and
``tests/stub-codex`` programs, kept here as scripts that mockagent's ``legacy`` front-end runs.

They read their knobs through ``os.environ`` and are never started directly: the three shims
under ``tests/`` translate their ``STUB_*`` environment into a scenario whose ``legacy.env``
mapping carries it, and mockagent (``frontends/legacy.py``) puts exactly that mapping back
into the environment before running the script. Migrating their users onto native scenarios
removes them."""
