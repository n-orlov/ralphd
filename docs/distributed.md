# Distributed runs (v1.0): controller, workers, launcher and catalogue

This page is the specification of the `ralphd.dist` package (`src/ralphd/dist/`), the v1.0
distributed-run foundation: a controller that owns a durable SQLite catalogue, workers that connect
outward to it, and a launcher that starts and watches one engine per run on a worker's node. Test
support lives in `src/ralphd/testing/distfake/`. Nothing in 0.x imports the package and nothing in it
imports the 0.x engine, CLI or harness; `websockets` is its only third-party dependency.

The page is written in the present tense and describes what the code defines. Each task that changes
behaviour updates the section it changes. A docs test (`tests/component/docs/test_dist_docs.py`)
reads the code's registries and fails when a name the code defines is missing from this page: a frame
type, an admin verb, a refusal reason, a hold cause, a stop cause or a catalogue table is named here
in backticks, once per registry member, under the heading that owns it.

The guarantee in one paragraph: across disconnects, restarts and uncertain evidence the system keeps
one event stream per run, applies each command once, and never lets a run execute in two places. When
it cannot prove agreement it holds the run, or stops the controller, and records why; it never guesses,
replaces an uncertain execution or changes a committed verdict.

## Frames and versioning

The worker connects to the controller over a websocket (`ws://` on loopback, `wss://` with a verified
certificate otherwise). Every frame is one text message holding one canonical JSON object. The
`hello` frame carries the protocol version; an unsupported version, a binary message and the reserved
`log` and `service` frame types are refused. Frame types, their schemas and which of them are numbered
on a link are listed here as the frames module defines them.

## The admin interface

The controller serves a local admin socket. Its verbs, their arguments and the shape of an answer
(a refusal is `{"ok": false, "status": <code>, "reason": "<word>"}`) are listed here as the admin
module defines them.

## The catalogue schema and migrations

The catalogue is one SQLite file, created only by the controller's explicit `--init`. The tables, the
numbered migrations that build them and the start consistency check are listed here as the store
defines them. The controller's ledger is the only code that mutates the catalogue.

## The protocol P

The sections of the protocol: records and fields, durable writes, the ledger and the codec,
installations and ownership, the launcher, the scan and the hello, the manifest transition, the
compatibility table, completion and the verdict, history and ingestion, links, commands, the stop and
holds, and process start. Each is described here as the code implements it.

## The refusal and hold matrix (D.3)

Each start refusal, wire refusal, hold cause and stop cause is named here with the evidence that
raises it and what it leaves unchanged. A stop is catalogue-wide and terminal; a hold is per-run and
permanent; nothing in the package clears either. A stop takes precedence over holds.

## Known limits (F.3)

The limits of the guarantee are stated here, one sentence each. The package does not recover or roll
back a catalogue, detect node loss, clear a hold or a stop, authenticate clients, serve an HTTP API or
run a real engine; an absent node may leave a run waiting indefinitely, and a held or ambiguous
execution is never replaced.
