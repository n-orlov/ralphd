# Distributed runs (v1.0): controller, workers, launcher and catalogue

This page is the specification of the `ralphd.dist` package (`src/ralphd/dist/`), the v1.0
distributed-run foundation: a controller that owns a durable SQLite catalogue, workers that connect
outward to it, and a launcher that starts and watches one engine per run on a worker's node. Test
support lives in `src/ralphd/testing/distfake/`. Nothing in 0.x imports the package and nothing in it
imports the 0.x engine, CLI or harness. Its third-party dependencies are `websockets` and `cryptography`,
the second imported under `controller/` and `worker/` alone. The `dist` extra brings both
(`pip install 'ralphd[dist]'`) and the core install carries neither; a controller or worker process that
cannot import one of them exits 1, naming the missing module and the `dist` extra. The API listener uses
`fastapi` and `uvicorn`, which the core install carries, under `controller/` alone.

The page is written in the present tense and describes what the code defines. A docs test
(`tests/component/docs/test_dist_docs.py`) reads the code's registries and fails when a name the code
defines is missing from the place that owns it. On this page: a frame type from the table of "Frame
types", an admin verb from the verb table of "The admin interface", a refusal reason from the tables of
that section and of the D.3 matrix, a hold or stop cause from the tables of the D.3 matrix, a
catalogue table from "Tables", a key of the controller's configuration from the tables of its section, one
of the worker's from "Installations and provisioning" and one of the launcher's from "The launcher". On
[the API's page](controller-api.md): a route from the table of "Routes", an action from the table of
"Roles" and a verb of the client from the table of "The client".

The guarantee in one paragraph: across disconnects, restarts and uncertain evidence the system keeps
one event stream per run, applies each command once, and never lets a run execute in two places. When
it cannot prove agreement it holds the run, or stops the controller, and records why; it never guesses,
replaces an uncertain execution or changes a committed verdict.

## Frames and versioning

The worker connects to the controller over a websocket (`ws://` on loopback, `wss://` with a verified
certificate otherwise). Every frame is one text message holding one canonical JSON object, but for
the data frames of [the run service](#the-run-services-frames), which are binary. A
connection begins with [the opening](#the-opening). The
`connect`, `join` and `hello` frames carry the protocol version; an unsupported version, any other binary
message and a frame of a type not listed here are refused. Frame types, their schemas and which of them
are numbered on a link are listed here as the frames module defines them.

### The codec

`ralphd.dist.protocol.codec` decodes every frame and every command's canonical arguments before
anything is compared. Canonical JSON has sorted keys, no whitespace and UTF-8 text, so equal values
have equal bytes, and a stored binding must equal its own canonical form byte for byte. Every number is
a JSON integer in [0, 2^53): a float form (`2.0`), a string, a boolean or `null` where a number is
required, a negative value, 2^53 or more, `NaN` and the infinities are refused. So are duplicate object
keys, invalid UTF-8 (a lone surrogate escape too), unknown fields and missing fields. Epoch, seq,
generation, link number and attempt must be at least 1; positions, offsets and counts at least 0, with
`0` meaning no event. A numeric `null` is allowed only where a schema declares the field nullable (an
unbound worker's hello). Nesting is never a refusal: a value of any depth decodes and encodes, whatever
the interpreter's recursion limit, so a judged field reaches its own rule however deep it is. The same
refusals apply inside canonical command arguments.

### Frame types

`ralphd.dist.protocol.frames` defines every frame type, its schema and whether it is numbered, and
decodes only through the codec. Every frame carries `type`. The frames of the opening and a `hello` carry no link id; every other
frame carries the controller-chosen `link` id and the connection `attempt`, each at least 1. A
**numbered** frame, one that changes durable state at its receiver, also carries `number`, the link
number from 1 after `welcome`, in the order of the sender's durable changes.

| Type | Sender | Numbered | Carries |
|---|---|---|---|
| `connect` | worker | no | protocol `version`, `name`, `identity`, `key`, the id of the node key it will prove, or `null` |
| `join` | worker | no | the same fields as `connect` |
| `challenge` | controller | no | `catalogue` id, 32 `random` bytes as hexadecimal |
| `proof` | worker | no | `signature` |
| `proceed` | controller | no | `catalogue` id |
| `enrol` | worker | no | `public_key`, `signature`, `token` |
| `enrolled` | controller | no | nothing |
| `hello` | worker | no | protocol `version`, `attempt`, `name`, `identity`, bound `catalogue` id and highest `generation` (both `null` while unbound), `scan` result, `watermarks`, unacked `evidence`, manifest `entries`, `digest`. In its place, when it would be over the limit, [a notice](#the-manifests-limit) |
| `welcome` | controller | no | `version`, `catalogue` id, `generation`, committed `positions` |
| `assignment` | controller | yes | run, assignment id, job, epoch, node, installation, catalogue id, issue generation, payload and its `sha256`, and the controller's `stop_timeout_seconds` |
| `resend` | controller | yes | the same fields as `assignment`, for a launch resend |
| `command` | controller | yes | command id, run, epoch, assignment, kind, canonical `arguments`, `principal`, the binding commit's `generation` |
| `lookup` | controller | yes | the same fields as `command`, for a binding whose authority ended |
| `accepted` | worker | yes | run, epoch, assignment |
| `live` | worker | yes | run, epoch, assignment |
| `events` | worker | yes | run, epoch, assignment, events as (`seq`, `content`) |
| `finished` | worker | yes | run, the completion `tuple` (assignment, epoch, outcome, evidence, final) and the launcher's own state, outcome, evidence and final `mark` |
| `result` | worker | yes | command id, run, epoch, assignment, `answer`, `result`, evidence `source` |
| `evidence` | worker | yes | evidence entry `id`, `kind`, `body` |
| `evidence_ack` | controller | yes | the acknowledged evidence `id`, the recording commit's `generation` |
| `link_ack` | either | no | each acknowledged number's disposition, `applied` or `refused` |
| `event_ack` | controller | no | run, epoch, the committed position and its commit's `generation` |
| `nack` | either | no | the first `missing` number |
| `position_query` | worker | no | run and epoch |
| `heartbeat` | either | no | nothing |
| `open` | controller | no | `call` id, `operation`, its `arguments`, the disk `budget` in milliseconds |
| `grant` | controller | no | `call` id, the `credit` added, in data frames |
| `cancel` | controller | no | `call` id |
| `head` | worker | no | `call` id, the exact `length` of the body (`null` for a follower's), `about`, the operation's own facts |
| `mark` | worker | no | `call` id, `cursor`, `complete` (`null`, or the epoch whose log is complete) |
| `end` | worker | no | `call` id |
| `error` | worker | no | `call` id, `reason` |

Link acks, event acks, nacks, position queries, heartbeats and the frames of
[the run service](#the-run-services-frames) carry no number and are never
acknowledged. Every frame a commit causes carries that commit's `generation` (`welcome`,
`assignment` and `resend` the issue generation, `command` and `lookup` the binding commit's, however
late they are sent, `evidence_ack` and `event_ack` the recording commit's). A command's `arguments`
are the binding's canonical bytes as text and pass the same codec in the frame as in the store: a float form, a duplicate key, a
non-finite number or bytes that are not their own canonical form fail the codec. A field a schema
types as nullable (a tuple's `evidence`, the launcher's outcome, evidence and mark) decodes whatever
its value, present but `null`, a number or an unknown word, and is judged by its own rule, never as
a codec failure; a missing one is a codec failure. A tuple's own rule (`tuple_form_cause`) holds
`completion_unproven` unless it is an `exited` tuple (evidence `child` or `record`, outcome
`succeeded`, `failed` or `aborted`) or a never-started one (`cancelled` with `aborted`, or `refused`
with `failed`, final 0). The only numeric `null` is the catalogue id and generation of an unbound worker's `hello`,
which are `null` together or not at all.

### Versioning and unknown types

`connect`, `join` and `hello` carry the protocol version, 3; a controller speaks no other. One that cannot drive it
refuses the frame with the reason `unsupported_version`, before judging any other field, and the worker retries at
its backoff. A worker of version 1 begins with its `hello`, which is refused so at any size the transport takes.
A frame of a type that is not listed under "Frame types" is refused with the reason `unknown_frame_type`,
whatever else it carries. `log` and `service` are such types: version 1 reserved the two names, never used
them, and version 2 reserves no name. A type sent by the wrong side is refused as `wrong_sender`. A refusal of
a connection's opening or `hello` is the close reason of the websocket.

After the welcome two things are called a refusal, and only the first ends the link:

- **A protocol error.** A frame of the link that is binary (but for
  [the run service's data frames](#the-run-services-frames), at the controller), or that the codec, its schema or the rules
  above refuse, is not applied or acknowledged, and its receiver ends the link. Two kinds are dropped
  instead and the link goes on: a superseded link's frame, and, at the controller while the stop stands,
  a frame whose link id and attempt can be read ("Frame classification").
- **The disposition `refused`.** A numbered frame that decodes, but that the controller disposes under a
  hold or the stop or that raises either, is acknowledged `refused` in a `link_ack`. The link goes on, and
  the frames behind it are judged in their turn, so another run's still commit ("Links").

### The opening

Authentication comes before the manifest (`ralphd.dist.controller.opening`,
`ralphd.dist.worker.link`):

| Stage | Worker sends | Controller answers |
|---|---|---|
| 1 | `connect` or `join` | `challenge`, `proceed`, or a refusal |
| 2 | `proof`; after `join`: `enrol` | `proceed` or a refusal; after `enrol`: `enrolled` or a refusal, and the link closes |
| 3 | `hello` | `welcome` |
| 4 | the link's frames | the same |

A `connect` is judged by the node's state:

| State of the node | Answer |
|---|---|
| no node of that name | `node_unknown` |
| registered with another identity | `identity_mismatch` |
| never had a key | `proceed` under `node_auth` `none`; else `node_key_missing` |
| has a key, and `connect` names it | `challenge`, under either mode |
| has a key, and `connect` names another or none | `node_key_not_current` |
| revoked | `node_revoked`, under either mode |

A `join` is always challenged, whatever the node's state, and is judged at its `enrol`
([enrolment](#enrolment)). The connection ends there, with `enrolled` or a refusal.

The `proof` is an Ed25519 signature over a domain label, the version, the catalogue id, the random
bytes and the SHA-256 of the exact text of stage 1 ([node keys](#node-keys)); one that does not verify
is refused `bad_proof`. The `hello` must name the node and identity of stage 1, else it is refused
`identity_mismatch`. A refusal is the close of the connection with the reason as close reason. It is
[counted](#counted-refusals) and changes no registration, key, attempt number, link, eligibility or
run; only `node_unknown` on a `connect` also leaves
[a row of the disconnect history](#the-disconnect-history-of-refused-dials). Any other frame at a stage
ends the link with no reason, counted as `unreadable`.

A frame of stages 1 and 2 is at most 4,096 bytes, white space included, judged on the frame received at
both ends [`opening_always_fits`]; a longer one ends the link, at the controller with
`opening_too_long`. Every frame the package makes fits, the longest name and identity with every
character escaped too.

**What was proven must still hold at the `hello`** [`key_current_at_admission`]. The admission of the
`hello` asks, in its own ledger transition, that the key proven is still the node's current one, or, for
a link without a key, that the node still never had one and the mode is still `none`. A key given,
replaced or revoked in between refuses the `hello` `node_key_not_current`: nothing is superseded and no
attempt is counted.

**A worker bound to another catalogue still reaches the stop** [`mismatch_reaches_the_stop`]. `challenge`
and `proceed` name the controller's catalogue. When it is another than the worker is bound to, the
worker logs both ids and goes on: challenged, it proves its key all the same, for the id it was
challenged with. It sends its `hello`, on which the controller commits `catalogue_mismatch`.

Who can cause that stop is who gets past stage 2. For a node with a key, under either mode, that is an
installation that proves this key; one with no key, with another key or with only the key's id is
refused and changes nothing. A node that never had a key is refused under `node_auth` `key`. Under
`none`, which asks a keyless node for no proof, its registered name and identity are enough.

A worker dials with its current key, or with its candidate if it has no current one. After a dial that
ends before its `welcome`, refused or lost, the next takes the other key if it has two, and so on in
turn at its backoff. It deletes no key for a refusal.

**The worker's keys.** Its state directory holds at most one current key (`node_key.json`) and one
candidate (`node_key_candidate.json`), each a `0600` file replaced whole, and the private key never
leaves it. Every key is made as a candidate. **It becomes the current key only when the controller has
shown that it accepts it** [`promote_only_proven`]: by the `welcome` of a link that this key's `proof`
opened, or by `enrolled` for it. A `welcome` of a link without a proof, which a keyless node gets under
`node_auth` `none`, promotes nothing. The promotion is one rename over the current key.

An upgrade that carries an `Origin` header is answered `403` and counted as `browser_request_refused`:
a browser is no worker. One deadline of `heartbeat_deadline` seconds covers the whole opening at each
end (under "Heartbeats and the handshake timeout"). No more than `max_unwelcomed_connections`
connections without a `welcome` exist at once; one more is closed at once and counted as
`too_many_unwelcomed`. A connection is one of them, and its deadline runs, from its TCP accept: on a
listener with TLS the handshake is inside both, and a handshake that fails ends the connection with
nothing counted or recorded.

### Enrolment

An enrolment token lets one node name take a key over the worker listener. Its issue is a write of the
controller's ledger (`ralphd.dist.controller.enrolment`) that an admin asks over the API; its shape, life
and retry are in [controller-api.md](controller-api.md#enrolment-tokens). **A name has at most one open
token** [`one_open_token`]: issuing one closes the one before. **Every change of a node's key, by any
path, closes the name's open token in the same transition** [`key_change_closes_tokens`], so a token
issued before a change is worth nothing after it. An `enrol` leaves its token `used`, naming the key; a
`register` that gives a key leaves it `closed`, and one without a key changes no key and leaves it open.

**An `enrol` is one ledger transition** [`enrol_atomic`], so of two that present one token at once, one
takes a new key. It is judged in this order, the first refusal winning:

| # | What is judged | Refusal |
|---|---|---|
| 1 | the public key is a valid one, it is the one the `join` named, and the signature is its own | `bad_proof` |
| 2 | the token is one this controller issued for the `join`'s node name, and not a [void](#the-ledger) one | `enrolment_token_invalid` |
| 3 | the stop does not stand | `stopped` |
| 4 | the name is not registered with another identity | `node_registered` |
| 5 | the identity is not registered under another name | `identity_registered` |
| 6 | the token and the key, by the table below | |

| Token | Key offered | Answer |
|---|---|---|
| used, by this very key, which is still current | the same | `enrolled`; nothing changes, so a lost answer is repeated |
| used | any other case | `enrolment_token_used` |
| closed | any | `enrolment_token_revoked` |
| open, expired | any | `enrolment_token_expired` |
| open | dead, or another installation's, which may have had the same node name | `key_not_acceptable`; the token stays open |
| open | the node's current key | `enrolled`; the token is used |
| open | new | `enrolled`; the token is used; the name and identity are registered if new; a revoked node is revoked no more; the key becomes current and the one before is dead |

A token's expiry is judged by the clock as it stands within the transition, not as it stood when the
`enrol` came.

**A dead key**, one that stopped being current, opens no link and is never enrolled again
[`dead_key_stays_dead`]. **A change of a node's key ends the node's link in the same step**
[`key_change_ends_link`]: a replacement, a first key for a node that had none, and a
[revocation](#revocation). Every frame of that
link not yet applied is stale, nothing more is sent on it, and an admission still waiting for the ledger
fails ("What was proven must still hold" above).

An accepted `enrol` has an audit row on the interface `worker`, of the principal `node:<name>`, whose
target is the token's id; the repeat of one is marked `replayed`. It has no request id. A refused one is
[counted](#counted-refusals), as every refused opening is, and writes nothing else; under the stop the
token stays open.

**At the worker: `join`.** `python -m ralphd.dist.worker join [--rotate] <config>` enrols this
installation with an enrolment token, read from `--token-file <file>` or from standard input. A token is
never an argument: one given as such is refused as usage. It passes the checks of an ordinary start
under the worker's lock, as [`identity`](#installations-and-provisioning) does, so only one of `join`,
`identity` and the worker runs at a time, while engines and the launcher run on. It does these steps
(`ralphd.dist.worker.join`):

1. If there is no candidate key, and there is no current key or `--rotate` was given, it writes a
   candidate. One already there is kept, never made anew.
2. It sends `join`. The catalogue the `challenge` names must be the token's and, for a bound worker,
   the worker's own; else it stops and no frame with the token is sent
   [`token_withheld_on_mismatch`].
3. It sends `enrol` with the candidate if there is one, else with the current key.
4. On `enrolled`, a candidate that was sent becomes the current key. On `key_not_acceptable` the key sent
   is dead: it writes a new candidate, over the dead one if that was one [`dead_candidate_replaced`],
   and goes to step 2 with the same token, once. Any other refusal or a lost link exits 1 and names it
   (`link_lost` for a link that ended without one), and every key is kept.

So `join --rotate` with a candidate left from an interrupted rotation finishes that rotation, and says
so; a later call starts a new one. An `enrolled` that was lost is repeated by running `join` again with
the same token. After a revocation the way back is a new token and `join`, with or without `--rotate`.
`join` leaves the identity, the bound catalogue and the records as they were, and it is no connection
attempt. The worker's deadline of `heartbeat_deadline` seconds covers its whole exchange.

### Revocation

A node's revocation is a write of the controller's ledger (`ralphd.dist.controller.enrolment`) that an
admin asks over [the API](controller-api.md#node-revocation); it has a request id, a request binding and an audit row, whose target is the
node name, and it works under the stop. In one transition it makes a node with a key, or one that never
had one, `revoked`: its current key is dead and the name's open [enrolment token](#enrolment) is
closed, so an `enrol` with it is `enrolment_token_revoked`. Its link ends as for any change of its key.
Of a node that is revoked already, and of a name that has only an open token, it closes the token and
registers nothing. A name with no node and no open token is `node_not_found` (`404`).

**Its runs are not settled, moved or held.** No row of a run changes: they wait, as for any absent
node, and an engine that is running there runs on. The node is refused `node_revoked` at its `connect`,
and `nodes` shows it `revoked`. The way back is a new token and an enrolment of a new key, after which
the node's link is admitted as before and its runs go on: what its worker had not had acknowledged is
sent again.

### The transport

The adapter `ralphd.dist.protocol.transport` is the only module that names the `websockets` library for
the wire. A worker dials one outbound `ws://` or `wss://` websocket (any other URL is refused as
`bad_url`) and every frame is a JSON text frame. Compression is off on both sides, so the extension is
never offered or accepted. The library's keepalive pings and close timeouts are off: liveness is the
application heartbeat, and a transport that must end is aborted without a close handshake. A binary frame aborts the transport and is refused as `binary_frame`, but at the controller from the
welcome on, where [the run service's data frames](#the-run-services-frames) are binary. The
controller receives frames of at most 1 MiB, and a longer one ends the link; a worker receives frames of
any size, since an assignment carries its payload whole.

A worker sends nothing in clear off loopback ([`no_plaintext_off_loopback`]). A `ws://` URL is dialled
only if its host is a loopback address literal (inside `127.0.0.0/8`, or `::1`) or the name `localhost`;
any other host, one that resolves to loopback too, is refused before a connection is made, as
`plaintext_off_loopback`. The address the connection was made to must be a loopback one as well, so a
`localhost` that leads elsewhere gets a connection that is ended before its first byte. This holds for
the first dial and for every one after it. No redirect is followed: an answer 301, 302, 307, 308 or any
other that names another place is a failed dial, and nothing connects to that place. Proxies set in the
environment are ignored.

[The client](controller-api.md#the-client) holds its `http://` requests to the same rule.

A `wss://` link always verifies the certificate chain and the hostname. With the worker's `ca_file` set,
the certificates in that file are the only ones trusted; without it the system store is used. No setting
turns verification off: the configuration refuses any key it does not name, and the adapter accepts a TLS
context only for `wss://` and only if it verifies both, refusing any other as `unverified_tls`. A link
that fails verification, like any failed dial, is printed and redialled after the backoff; nothing is sent
on it. The controller's own listener is `wss://` when its configuration names a certificate and `ws://`
when it names none. It leaves loopback, or has a TLS proxy declared in front of it, only with node keys
(see [The worker listener](#the-worker-listener)).

## The admin interface

The controller serves a Unix socket, `admin_socket` in its configuration (put it beside the catalogue),
mode `0600`, set before it listens. There is no TCP listener. The socket is closed: its file mode is no
authority. With `auth: token` every line carries a token, which gives the principal, judged as [a
credential is](controller-api.md#the-judgement-of-a-credential) and again at the commit, and a line
without one is `credential_required` (`socket_needs_principal`). The policy and the audit are those of
every interface. A line with two `token` members is refused by the codec (`bad_request`). With `auth:
none` there is no authentication: whoever can open the socket is the principal `local`, role admin.

A request is one line holding one JSON
object, `{"token", "id", "verb", "args"}`, decoded by the codec (`ralphd.dist.protocol.line`): `verb` and
the object `args` of the verb's arguments are always there, `id` is the request id, which every write
needs, and `token` is the line's one credential. An `id` that holds what could be a token (`rdc_t_` or
`rdc_n_`) is `bad_request`, as on the API: an id is kept, logged and sent to the worker. With `auth: none` no credential is accepted: a line with a
`token` is refused `bad_credential_shape`. A line is then judged in [the order of
judgement](controller-api.md#the-order-of-judgement): the policy on its action, its shape, its id, its
target, the stop and the run's hold, and the verb's own rules; the first refusal wins. A line with any other member, a flat line among them, is
`bad_request`. Each line gets one line back, in order, and a connection takes any number of
them. A line with no end is no request. A line longer than SQLite can store in one row (10^9 bytes, less
1 MiB for the row's other columns) is refused `bad_request` and ends the connection.

`python -m ralphd.dist.admin [--token-file <file>] <socket> <verb> [json]` sends one request, `json`
being the object of the verb's arguments, and prints the reply line. The line's `token` is what the file of
`--token-file` holds, else what `RALPHD_TOKEN` holds if it is set, else none; no argument takes the token
itself, and a file or a set variable that holds no token, a blank or empty one too, is exit 2 with nothing
sent. A member `id` of `json` is the request id, and a write without one is given a new id, printed to
stderr so that the request can be asked again. It exits 0 on an answer, 1 on a refusal and 2 when it could
not ask (bad usage, no token where one is given, or no reply). `json` is one argument of a process, which Linux bounds at 128 KiB; a
longer request is written to the socket.

An answer is `{"ok": true, ...}`. A refusal is `{"ok": false, "status": <code>, "reason": "<word>"}`
and has no effect but the audit row it has, its own or a counted one. A verb that mutates runs as one ledger transition,
which commits its effect, its request binding and its audit row together (`audit_with_write`), and answers
after its commit, so a lost reply leaves it done or not done, never part done: ask again with the same id.

The writes are `register`, `submit`, `resume`, `command`, `abort` and `backup`. An accepted one binds its
id to the principal, the action, the target and the digest of its canonical arguments. A retry with the
same id and content answers the recorded outcome, has no effect but an audit row marked `replayed`, and is
answered so under the stop too. An id used for any other request is refused `command_id_reused`
(`request_bound_once`), as is every id of a command bound before the upgrade. A retry by another principal
is such a reuse, whatever that principal may do itself: it is refused before the request's other fields are
compared, and the refusal says nothing about the original (`retry_same_principal`). Between two requests of
a `command` or an `abort` by one principal the command's binding alone decides ("Commands" below). A retry
is judged in the order of any other request, so a principal that has lost the right to the action gets that
refusal and not the outcome, and what it had bound is still delivered. A refused write binds
nothing and commits one audit row, one whose line is refused `bad_request` as a whole too: its row holds
the action, the target and the id as far as the line gives each once and readably, and a command's
argument digest as far as it gives the arguments once. A refused line that
names a read, and one with a `token`, whose sender is not `local`, are counted ("Counted refusals"
below). One that names no verb of the interface and has no `token` asks neither a read nor a write and is
not recorded, nor is one over the length above, which is not read.

| Verb | Arguments (`?` optional) | Answer |
|---|---|---|
| `register` | `node`, `identity`, `public_key?` | `node` |
| `submit` | `run`, `payload` (an object), `node?` | `job` (the new job's id), `run` |
| `resume` | `run`, `payload?` (an object) | `run`, `assignment` (the new one's id), `epoch` |
| `command` | `run`, `kind`, `arguments` (an object) | `id`, `state` (`answered` or `pending`), and when answered `answer`, `result` |
| `abort` | `run` | as `command` |
| `runs` | `limit?`, `cursor?` | `items`, `cursor` |
| `jobs` | `run?`, `limit?`, `cursor?` | `items`, `cursor` |
| `assignments` | `run?`, `limit?`, `cursor?` | `items`, `cursor` |
| `events` | `run`, `limit?`, `cursor?` | `items`, `cursor` |
| `commands` | `run`, `limit?`, `cursor?` | `items`, `cursor` |
| `nodes` | none | `items` |
| `catalogue` | none | `id`, `generation`, `stop`, `holds`, `assignments`, `completion_pending` |
| `backup` | `path` | `path`, or for a retry `state` (`pending` or `indeterminate`) |

`register` commits a node name's installation identity and its [public key](#node-keys). A name that has
an identity is refused `node_registered`, and an identity another name holds is `identity_registered`:
one name per identity, and a registration is never replaced. The one thing a registered name takes is
its first key: a node that never had one, registered with that same identity, gets it, and its link ends
in the same step. A node with a key, or a revoked one, is `node_registered`; a retry with the same
request id gets the first answer. Without `public_key` a new name is registered only under `node_auth`
`none` (else `node_key_missing`). A key that a `register` gives closes the name's open
[enrolment token](#enrolment). A `public_key` that is no valid one is `bad_request`, and one that any
node holds or has held is `key_not_acceptable`. A `node` or `identity` over the bound of
[names](#closed-directories-and-bounded-names) is `bad_request`, and so is such a `node` of a `submit`.

`submit` commits a job and queues it, for any node or for the named one; a node that is not connected, or
not yet registered, leaves it queued. The run id is one directory name under a run root (else `bad_run`).
A payload is not judged by its size: it is queued and assigned whole, and one too long to start an engine
with is refused by the launcher (`invalid_payload`), which settles the run as never started. A run
belongs to the job that first named it: a second submission of a run, or one of a run a non-owner row
names, is refused `run_owned` (`owner_check`). A held run takes no submission (`held`).

`resume` assigns a run its next epoch, on the node and installation that have had it, to the job that owns
it ("Resume" below). `payload` replaces the current epoch's; without it the same one is given again.

`runs`, `jobs`, `assignments`, `events` and `commands` are the paged listings below, `items` being rows by
column name (a command binding as [the API shows it](controller-api.md#catalogue-reads)) and `cursor` the
next page's token, `null` on the last page. An event's `content` is its canonical JSON text. A submitted job
has no run row until its first assignment. A run or job that waits for a node refused
`manifest_too_large` has `waiting_on` too. A run says whether it is `stale`, and under a hold or the stop
why ([when the worker is not there](controller-api.md#when-the-worker-is-not-there)).

`nodes` lists each registered name, by name, with its `identity`, whether it is `revoked`
([revocation](#revocation)), `eligible`, its current `link` (`null`
when it has none), `manifest_bytes`, `manifest_limit`, `manifest_warning` and `refused`
([the manifest's limit](#the-manifests-limit); the size is `null` before a first one) and `disconnects`, the last 64 links' `link`, `cause` (`heartbeat_timeout`, `closed`,
`error` or `handshake_timeout`) and `at`, the controller's clock time, oldest first. A name that has only
a disconnect history is listed with a `null` identity.

`catalogue` is the catalogue as one read: its `id` and `generation`; `stop`, `null` or its `causes`,
`evidence` and `generation`; `holds` (`run`, `cause`, `installation`, `evidence`, `generation`);
`assignments` (`assignment`, `run`, `epoch`, `node`, `delivery`); and `completion_pending`
(`assignment`, `run`, `epoch`, `tuple`), every tuple the catalogue committed, those whose verdict followed
too.

`backup` takes the online backup below to the new absolute path, while the controller goes on committing.
It is journalled: its binding and an audit row `started` commit first, then the file is made, then its
outcome and a second row. A target that the path alone rules out is `backup_target` and binds nothing;
every later failure, a file already there included, is the bound outcome (`backup_target` or
`backup_failed`), which a retry of the id is answered with, and only a new id tries again. A retry makes no
file: while the backup runs it answers `pending`. A start that finds one unfinished records it
`indeterminate`, and a retry answers so. The outcome is recorded even if the stop committed or the asking
token was revoked meanwhile; a retry with that token is then `401` `revoked`.

`command` sends a command to a run's engine under the request's id ("Commands" below). The kinds are
`note`, `release`, `steer`, `budget`, `answer`, `rule` and `amend`; any other is `unknown_command_kind`, before the
shape is judged or the id looked up. An empty
`id` or `kind`, the kind `abort`, arguments that are not an object, or an id, kind and canonical
arguments of over 256 KiB together are `bad_request`. A write with no `id` is `request_id_required`. A new id of a run with no assignment is
`not_assigned`, one whose node has no welcomed link `node_unreachable`, and a bound id asked for
anything else `command_id_reused`. The reply waits for the answer up to the controller's request timeout,
30 seconds; other connections are served meanwhile. A reply that has no answer by then is `state`
`pending`. However the wait ends, the token is judged once more in the read that takes the answer: revoked
or expired by then is `revoked` or `expired` (status 401), and the binding stands.

`abort` ends a run's current assignment, under an id of the same kind ("Commands" below), and answers as
`command` does. An empty `id` is `bad_request`. A new id is refused `already_finished` when that
assignment has a verdict, `abort_not_accepted` when its worker has not accepted it or the run has no
assignment, and `abort_unavailable_offline` when its node has no welcomed link; nothing is bound.

Every verb, command kind and route of the API names one action of the policy, and an ordinary start with one
that names none is refused `unlisted_route` (`unlisted_route_refused`).

A run exists if a job or a run row of the catalogue names it: a submitted run has only its job until it is
assigned, and a run known only from a hold has only its row. A `resume`, `command` or `abort` with a new id
of any other run is refused `run_not_found`, before the stop is asked; a listing filtered by such a run is
an empty page. `not_allowed` is the refusal of a principal whose role lacks the line's action, which
`local`, an admin, never meets.

While the stop stands a `register`, `submit`, `resume`, `command` or `abort` with a new id is refused
`stopped` (`stop_admission`); a retry and every other verb are answered. No verb clears a stop or a hold.
The stop governs runs, not security: audit rows, counted ones included, and the rows of a `backup` commit
under it, and nothing that the stop bars becomes possible through them.

| Status | Reasons |
|---|---|
| 400 | `bad_request`, `unknown_verb`, `request_id_required`, `unknown_command_kind`, `bad_credential_shape`, `bad_run`, `bad_cursor`, `bad_limit`, `run_required`, `backup_target`, `node_key_missing` |
| 401 | `credential_required`, `invalid`, `expired`, `revoked`, `wrong_controller` |
| 403 | `not_allowed`, `browser_request_refused` |
| 404 | `run_not_found`, `token_not_found`, `node_not_found`, `not_found`, `not_recorded` |
| 409 | `node_registered`, `identity_registered`, `key_not_acceptable`, `run_owned`, `held`, `command_id_reused`, `not_assigned`, `abort_not_accepted`, `already_finished`, `not_settled`, `succeeded`, `token_name_taken` |
| 413 | `body_too_large` |
| 415 | `content_type_not_json` |
| 416 | `range_not_satisfiable` |
| 500 | `backup_failed` |
| 502 | `history_incomplete`, `history_unreadable` |
| 503 | `stopped`, `node_absent`, `node_unreachable`, `abort_unavailable_offline`, `busy`, `worker_silent`, `link_lost` |

`token_not_found` and `token_name_taken` are refusals of the writes of [API
tokens](controller-api.md#api-tokens), and `node_not_found` of a [revocation](#revocation), which no verb
of this socket makes. `browser_request_refused`, `body_too_large` and `content_type_not_json` are refusals
of [the API's judgement](controller-api.md#refusals), which no line of this socket meets. `busy` is the
refusal of [the run service's limits](#the-run-services-credit), and `worker_silent` of
[a call no worker took up](#the-run-services-calls). `not_found`, `not_recorded`, `history_incomplete`,
`history_unreadable`, `link_lost` and `range_not_satisfiable` are refusals of
[the history reads](controller-api.md#history-reads), which answer `not_assigned` `404`.

### Counted refusals

A refusal of a read, and a failure to authenticate on either listener, is counted and not written one by
one. On the admin socket that is a refused `runs`, `jobs`, `assignments`, `events`, `commands`, `nodes` or
`catalogue`, a line refused whole that names one of them, and every line with a `token`. On the worker listener it is every websocket connection refused before it is a link: a message
that cannot be read (`unreadable`), an [opening](#the-opening) or a `hello` refused (its reason; a
`hello` that is dropped as superseded is not counted), a connection that had no `welcome` within the heartbeat deadline and said no `hello`
(`handshake_timeout`), and an upgrade with `Origin` (`browser_request_refused`). Any other request that never
becomes a websocket offers no identity: the transport answers it and it is not counted.

The first refusal of a (principal or peer address, action, reason) in a minute of the controller's clock
(UTC) is written at once, as an audit row with the count 1. The rest of that minute is one row with their
count, written when the minute ends, or when the controller is stopped. It has no target and no request
id. Beyond 1,000 distinct keys in a minute one row, `refusal_keys_exceeded`, counts the remainder. So a
caller without a credential grows the catalogue by at most 1,000 first rows and 1,001 counts a minute.
The counts are in memory: a crash may lose a count, never a first row, and a restart within a minute
writes a key's first row again.

The row of a caller who was not authenticated has no principal. It holds the interface, the peer address
(a Unix socket has none), the action (on the worker listener `connect`, or `enrol` for a refused `enrol`), the reason and, of the worker
listener, the node name the `connect` or the `hello` said, if that is at most 255 bytes and not shaped like one of our
tokens (`rdc_t_...`, `rdc_n_...`). It holds nothing else the caller claimed. No log holds a request's
query string or headers. Counted rows commit in a transition of their own, under the stop too, and that
transition, the one a caller without a principal reaches, writes nothing but audit rows of refusals.

### The disconnect history of refused dials

`nodes` shows a name that was refused `node_unknown` by a row of the disconnect history. It is the one
refused opening that leaves such a row: a message that cannot be read, a `hello` of a version this build
cannot drive and every other refusal are only counted. Whoever dials chooses the name, so the row is
bounded (`refused_dials_are_bounded`). It is written only if the name has no row from the same minute of
the controller's clock (UTC), and a name with no row at all gets one only while the history holds fewer
than 100 unregistered names. The names counted are the distinct ones of the history that are not
registered: registering a name takes it out of the count and keeps its rows. Both limits are read from
the catalogue in the transition that inserts the row, so a restart changes nothing. Rows written before
an upgrade are all kept, however many names they have, and count towards the 100. A name that is over 255
bytes or shaped like one of our tokens gets no row. The end of a link that was admitted, superseded and
withdrawn ones and one whose `hello` proves a stop included, is always written ("Links").

## The catalogue schema and migrations

The catalogue is one SQLite file, created only by the controller's explicit `--init`. The controller's
ledger is the only code that mutates it. `ralphd.dist.store.catalogue` owns the connection factory, the
schema and the numbered migrations.

### Connections

Every connection the factory opens is in WAL mode, has `synchronous=FULL` set by the factory itself (never
left to the build's default) and read back, and has foreign keys on. The factory opens the path read-write
without creating it: a missing file is refused, never created. `catalogue_unsupported` refuses a file that is
not in WAL mode, a `synchronous` that does not read back as FULL, a pragma that reads back no value, a
handle that cannot write the file, and any error while opening or setting up the connection (a file that
is not a database). SQLite opens a file this user cannot write read-only even when asked for read-write,
and such a handle still reads back WAL and FULL, so the factory proves every connection writable with a
write probe inside `BEGIN IMMEDIATE` that it always rolls back: nothing reaches the file, and the open
waits out the busy timeout behind another writer. An ordinary open also refuses
a database without the `catalogue_meta` row, so a WAL file holding only other tables is not taken for a
catalogue. Only `--init` sets WAL, on the fresh empty file: an ordinary open reads the journal mode and
never repairs it. The start path's classification (below) runs before the first ordinary open. Connections are in autocommit mode and the caller runs explicit transactions.

### Tables

One SQLite table per P.1 record: `catalogue_meta` (the one row holding the catalogue id chosen at
`--init`, the schema version and the generation, +1 per commit), `runs`, `jobs`, `queue`, `nodes`,
`assignments`, `command_bindings` (each with the generation of the commit that made it), `events`,
`event_cursors` (each (run, epoch)'s committed position),
`advertised_seqs` (the highest buffered seq a manifest listed per (run, epoch)), `completion_pending`,
`verdicts`, `holds`, `stop`, `connection_attempts` (the highest accepted attempt per
installation), `run_summaries` and `node_disconnects` (the per-node disconnect history).

Migration 2 adds `api_tokens`, `enrolment_tokens`, `node_keys`, `request_bindings` (each request id with
its principal, action, target, argument digest, state and recorded outcome) and `audit_log` (numbered
rows, which triggers keep from being updated, deleted or replaced). It gives `command_bindings` the
columns `principal`, `principal_name` and `legacy`: only the migration sets `legacy`, on every row it
finds, and a row has a principal exactly when it is not legacy. It gives `catalogue_meta`
`first_admin_generation` and `upgraded_generation`, the generation a catalogue with any history was
migrated at: a run created no later is a1's. It gives `nodes` the columns
`revoked_generation`, `manifest_bytes`, `manifest_limit` and `manifest_refused`, the generation of the
refusal the node stands under ([the manifest's limit](#the-manifests-limit)), and `contact_at`, the time of
[the last contact](#links) with the node, in whole seconds. It indexes `node_disconnects` by node
and time. An audit row holds its time, principal,
name and role, interface, peer, action, target, request id, outcome, reason, state and, for a command, its
kind and the digest and length of its canonical arguments; it never holds a credential or an argument's
text. A refused command has them too, whatever it is refused for: of the bytes as they were given when the
codec does not take the arguments, and none when it gave no arguments. An id
or a target over 255 bytes, or shaped like one of our tokens, is held as its SHA-256.

#### Schema 3

Migration 3 makes schema 3, the catalogue this build keeps: `--init` makes it, and
[the upgrade from b1](#the-upgrade-from-b1) brings b1's catalogue to it.

`catalogue_meta` gains the `position` and `digest` of the last [journal](#the-journal-and-the-mark) entry
that the catalogue holds, and the `journal_id` that an upgrade records.

A row that means a machine refers to its installation. `nodes` is keyed by it: a name may have had several
installations over time, at most one of them current, and a removed one has `removed_generation`.
`assignments`, `node_keys` and `holds` refer to the installation, and `node_disconnects`,
`request_bindings` and `audit_log` gain it (unknown in the rows of before). A name stays where a person or
a pin gave it: `jobs`, `queue`, the pin of `runs`, and the name an enrolment token was issued for.

| Table | What schema 3 changes |
|---|---|
| `verdicts` | gains `cause` and `clock`. A cause is `node_lost`, `duplicate_copy`, `indeterminate` or a hold cause; only a holder's own outcome (no cause, or `indeterminate`) has a completion tuple, and only a verdict without one may not know its final position |
| `holds` | keyed by run, cause, installation and evidence, so two machines' reports of one cause both stand |
| `api_tokens`, `enrolment_tokens` | gain the void form: `void`, without a hash. A void enrolment token is never open |
| `command_bindings` | without assignment and epoch only for an abort of a queued run, answered `aborted` |
| `runs` | gains `ended` and `ended_generation`: a run that was aborted while queued, with its job as owner and no node, ends without an epoch |

Its new tables are:

| Table | One row for |
|---|---|
| `outages` | an outage of an installation: start, expiry and end; at most one is open |
| `outage_epochs` | a live epoch that an outage covers, with its own expiry; its verdict takes it out of every outage |
| `intents` | a durable abort, and whether the verdict `honoured` or `superseded` it |
| `restrictions` | a copy of a run and one occurrence of it: the journal positions that opened it, saw it live last and accounted for it, and how |
| `orphans` | an assignment a machine reports and the controller's journal does not know |
| `hold_resolutions` | the evidence of a hold that was resolved |

The migration keeps every row's rowid. It rebuilds tables that others refer to, so it runs with foreign
keys off and commits only when every reference resolves; otherwise the catalogue stays at version 2.

### Migrations

Migrations are numbered 1 to N and forward only. `--init` creates `catalogue_meta` at version 0 and runs
every migration; an ordinary start runs the ones above the file's version, before the ledger exists. Each
migration runs in its own `BEGIN IMMEDIATE` transaction together with its version bump: one that fails
part-way is rolled back whole, the catalogue stays at the previous version with none of its changes, and
the earlier migrations stay applied. On an ordinary start the last one commits only when its result passes
[the consistency check](#the-consistency-check). A file at a version newer than the build knows is
`catalogue_unsupported` and untouched.

### The controller's configuration

The configuration is one JSON object (`ralphd.dist.controller.config`). It holds these keys:

| Key | Value |
|---|---|
| `listen_host`, `listen_port` | the worker listener: where workers connect |
| `catalogue` | the catalogue file |
| `admin_socket` | the admin socket, an absolute path |
| `journal_dir` | the directory of [the journal](#the-journal-and-the-mark), an absolute path |
| `marks_dir` | the directory of the mark, an absolute path outside the journal's and the catalogue's directories, so that no copy of either takes it along |
| `heartbeat_interval`, `heartbeat_deadline` | whole seconds, the deadline longer than the interval (here and in the worker's) |

It may hold these. A path is absolute, a number is a whole number of at least 1 unless the table says
otherwise, and a key left out takes its default.

| Key | Value | Default |
|---|---|---|
| `api_host`, `api_port` | the API listener's address and port, both or neither | no API listener |
| `api_host_names` | a list of further host names and address literals, none with a port, that a request of the API may name the listener by ([browsers](controller-api.md#browsers)) | empty |
| `tls_cert_file`, `tls_key_file` | the worker listener's certificate and key, both or neither | none |
| `api_tls_cert_file`, `api_tls_key_file` | the API listener's certificate and key, both or neither | none |
| `plaintext_behind_tls_proxy` | `true` or `false`: a proxy terminates TLS before the worker listener | `false` |
| `api_plaintext_behind_tls_proxy` | the same for the API listener | `false` |
| `auth` | `token` or `none`: how a client proves who it is | `token` |
| `node_auth` | `key` or `none`: how a worker proves which node it is | `key` |
| `first_admin_file` | where the first admin's token is written | none |
| `node_grace_seconds` | the seconds a node may be away before its runs are given up, at least 60 | 1800 |
| `node_grace_seconds_per_node` | an object of node names, each with its own grace, at least 60 | empty |
| `stop_timeout_seconds` | the seconds an engine is given to end before it is killed; every `assignment` and `resend` says it | 30 |
| `orphans` | `hold` or `stop`: what happens to an assignment that a machine reports and the journal does not know; `adopt` is refused | `hold` |
| `max_body_bytes` | the largest body of an API request | 524288 |
| `token_default_days`, `token_max_days` | the days an API token created without a life has, and the longest one it may be given, at most 36500 | 90 (`token_max_days` when that is less), 365 |
| `max_unwelcomed_connections` | worker connections without a `welcome` | 64 |
| `request_timeout` | seconds a `command` or `abort` waits for its answer | 30 |
| `call_limit` | seconds of each [deadline of a run service call](#the-run-services-calls), at least `heartbeat_deadline` | the longer of 10 and `heartbeat_deadline` |
| `link_max_calls`, `link_credit_frames` | the [run service's calls, and its pool of data frames](#the-run-services-credit), on one link; the pool at least twice the calls | 32, 64 |
| `max_clients` | the run service's clients and the event streams on one controller | 256 |
| `download_stall_timeout`, `viewer_stall_timeout` | seconds a download's or a stream's client may take nothing | 30, 5 |

A listener's address (`listen_host`, `api_host`) is an IP literal; a host name is refused. Loopback means
inside `127.0.0.0/8` or `::1`, decided from the literal, never by resolving a name. Before anything else is
opened, an unknown key, a missing one, a value of another type, half of a pair and these combinations are
refused, the message naming the key:

- `auth` `none` with any listener off loopback;
- `node_auth` `none` with the worker listener off loopback;
- a proxy option with `none` on the same listener (`auth` for the API's, `node_auth` for the worker's),
  since a proxy would make a loopback listener public;
- a listener off loopback without its certificate and key, unless its proxy option is set.

A `token_default_days` over `token_max_days`, a `token_max_days` over 36500, a `link_credit_frames`
under twice `link_max_calls`, and a `call_limit` shorter than `heartbeat_deadline`, are refused the same
way. So is a call limit whose half, [the disk budget](#the-workers-reading), is less than 1 ms or too large
for a frame (2^53 ms or more); the message names `call_limit`, or `heartbeat_deadline` when the limit
comes from it.

#### Closed directories and bounded names

The directories a service keeps its data and its sockets in are its own user's and closed to group and
others [`private_directories`]:

| Process | Directories |
|---|---|
| controller | the one of `catalogue`, the one of `admin_socket`, the journal's (`journal_dir`), the mark's (`marks_dir`) |
| worker | `state_dir` itself, `run_root` itself, `<run root>/.launcher/authority`, the one of `launcher_socket` |
| launcher | the one of `socket`, `run_root` itself, `<run root>/.launcher/authority` |

A start that finds one of them open to group or others (any of the mode bits `077`), or owned by another
user, is refused `directory_not_private`, naming it, before it opens anything: no lock file, catalogue,
listener or socket. `--init` of the controller and of the worker checks the same directories first, and
so does [the offline recovery](#recovering-an-admin-token). A
directory that is not there is left to whatever needs it, which refuses or creates it: the controller's
`--init` creates a missing journal's or mark's directory mode `0700` whatever the umask, every missing
level of it, each durable in its parent before a file in it is used, and no other form creates one. The
worker's
`--init` creates the state directory, the run root and every missing parent of either mode `0700`
whatever the umask, and so does a launcher that has to make its run root. The files the controller's
`--init` creates, and the admin and launcher sockets, are mode `0600`. To close a directory:
`chmod 700 <directory>`.

A node name and an installation identity are at most 255 bytes each as UTF-8
[`node_names_are_bounded`]; a1 bounds neither. A longer one is refused wherever one is taken: a `node` in
the worker's configuration exits 2 (at `--init` too), `register` and the `node` of a `submit` are `400`
`bad_request`, and a worker whose recorded identity is longer is refused `installation_missing`. The
bound is one check (`ralphd.dist.protocol.names`), for whatever else comes to take a name.

Either `auth` mode and either `node_auth` mode start. A configuration that leaves `auth` out means `token`,
whose start needs `first_admin_file` until the catalogue has [the first-admin mark](#the-first-admins-token).
The worker listener serves TLS from
`tls_cert_file` and `tls_key_file` ([its section](#the-worker-listener)).

### Creating the catalogue and starting on it

`python -m ralphd.dist.controller [--init] <config>` reads [the configuration](#the-controllers-configuration).
A configuration that cannot be used exits 2. A refusal prints `controller: <reason>: <detail>` on standard
error and exits 1.

Every form of the command, [the offline recovery](#recovering-an-admin-token) included, first takes the
controller lock, a `flock` on `<catalogue>.lock` that the process holds for its life; the kernel drops it
when the process dies. Before that one, every form takes a `flock` on the journal's directory itself
[`journal_lock`], which makes no file in it, and holds it as long. A second controller, and an `--init`
or a recovery beside a running one, is refused `controller_locked` before it looks at the catalogue, also
where it names another catalogue beside the same journal, and then it writes nothing. The catalogue's
lock file is the one thing a refused command leaves behind; the directories of the journal and of the
mark stay as they were found. Where the journal's is missing, `--init` and the upgrade of b1's catalogue
read the stores under the catalogue's lock alone, refuse what there is to refuse, and only then make the
directory, as `.<name>.tmp` beside it, take the lock on it and give it its name. If another controller
has made it first, both locks are taken as above and everything is read again. When a lock cannot be
opened at all (no such directory), nothing starts and no file is created; where it is the catalogue's, an
ordinary start gives the file's own reason from the classification below, `--init` and a recovery
`catalogue_unreadable`.

`--init` is the only path that creates the stores: the journal, the mark and the catalogue. It refuses a
path that is not the one allowed form (`catalogue_path_unsupported`), makes them by the steps of
[how the stores are made](#how-the-stores-are-made) and prints the catalogue's id. Over stores that are
there it is `already_initialised`, with the message a start would refuse them with where it would refuse
them. One that was cut short is `init_unfinished` to a start, and the next `--init` finishes it.

Every form of the command reads the journal, the mark and the catalogue and judges them by
[the start table](#the-start-table) before it writes anything, [the offline recovery](#recovering-an-admin-token)
as a start does [`offline_same_table`]. An ordinary start never creates, recreates or repairs a store,
except as that table says: it applies the journal's last entry to a catalogue that a crash left one behind,
and it [upgrades b1's](#the-upgrade-from-b1). It classifies a private copy of the catalogue (below) and
runs the consistency check on it; only a file that passes both is then opened. What a migration made passes
the check of its new version before it commits, and only after that does the controller open its worker listener, its API listener when the configuration names one and its admin
socket (above), and print the address the worker listener is on, then the API listener's. Nothing is sent
to a worker before its `hello`.

A listener that cannot open, or an open one that stops serving (the admin socket too), ends the controller
with status 1, naming it on standard error. It does not wait then for a client or a worker to close its
connection.

### The first admin's token

With `auth` `token`, the first admin has to get a token from somewhere. A start that finds no
first-admin mark in the catalogue makes one admin token with a life of 7 days, writes it to
`first_admin_file` and then, in one commit, stores its SHA-256, an audit row (principal `bootstrap`,
action `first_admin`, the token id as its target) and the mark. The token is named `first-admin`; the file
holds it and a newline, mode `0600`. Keep the file's directory closed to other users.

The file is published so that a crash at any point leaves no half-written one: a temporary file beside it
(`O_EXCL`, `0600`) is written and synced, given the final name by a rename that replaces nothing; the
directory is synced, and only then does the commit happen. The file never has two names. A temporary file
such a crash left is removed by the next attempt. The filesystem has to support such a rename
(`renameat2` with `RENAME_NOREPLACE`); on one that does not, the start fails and commits nothing.

A file already at the path is used only as what a crash leaves. It has to be a regular file, not a
symlink, with one link (a second hard link is refused under any name), owned by the service's user, mode
`0600`, holding a token of this catalogue. A token whose id the catalogue does not know, left by a crash
between publishing and committing, is adopted. A file that holds the token id of a
[void](#the-ledger) first-admin token, left by a crash between the journal's mark and the catalogue, is
replaced: a new token is published by the same steps, its temporary file renamed over the old one. Anything
else is refused `first_admin_file_unsafe` with nothing changed, judged by the catalogue as the start will
have it, its last journal entry applied, and before the catalogue is migrated when a migration is due. A start that has to write the file and has no
`first_admin_file` is a configuration that cannot be used (exit 2), the message naming the key.

Once the mark is committed no start ever makes a token [`no_token_per_restart`], whether the file is
still there or not, and whether the token is revoked, expired or in use. The file is not read again, so
its operator may remove it.

### Recovering an admin token

When no admin token is left to use (the file is lost, the token revoked or expired), recovery is explicit
and offline:

```
python -m ralphd.dist.controller --new-admin-token <config> --token-file <new path>
```

Stop the controller first: the command takes [the controller lock](#creating-the-catalogue-and-starting-on-it),
so beside a running one it is refused `controller_locked`. It reads the same configuration, refuses the
same forbidden combinations and open directories as `--init`, and does not use `first_admin_file`. It
makes one more admin token with a life of 7 days, publishes it to `--token-file` by the steps above, and
then, in one commit, stores its SHA-256 and an audit row (principal `offline`, action `new_admin_token`,
the token id as its target). The token is named `offline-admin-` and its id. It prints the token id,
never the token, and exits 0. Earlier tokens stay as they are; revoke those that are not wanted.

It works under a hold and under the stop, which govern runs and not security. Run before the first start
with `auth` `token`, it sets the first-admin mark too, so that start makes no token.

A catalogue of another schema version is refused and left unchanged (`catalogue_unsupported`,
`catalogue_too_new` or what [the start table](#the-start-table) says of it): the recovery migrates nothing,
so an older catalogue has to be upgraded by a start first. Every other state of the stores is judged as on
a start, by the table, the classification and the consistency check, and the recovery writes nothing while
an upgrade is unfinished.

The file at `--token-file` is judged as `first_admin_file` is: it has to be new, or what an interrupted
recovery left. A token that the catalogue does not know yet is adopted. A [void](#the-ledger) token that a
recovery made, left by a crash between the journal's mark and the catalogue, is replaced; a void first-admin
token is not, nor is a recovery's void token a file that a start replaces. So after an interrupted recovery,
run the same command again. It is refused `first_admin_file_unsafe` when the earlier run had committed: the
token in the file is then usable as it is. A new path always makes another token. A catalogue that is one
entry behind the journal gets that entry applied first, and any other refusal of the start leaves the
recovery writing nothing.

### The worker listener

A node that never had a key proves nothing about which node it is: under `node_auth` `none` the
controller believes the node name and the installation identity it says. No other machine may reach such a
listener [`offloopback_needs_node_key`]. Under `node_auth` `key` the listener may leave loopback, with
`auth` `token` and either its certificate and key or `plaintext_behind_tls_proxy`; a node without a key is
then refused at its [opening](#the-opening). An ordinary start is refused
`worker_listener_needs_keys` when:

- `listen_host` lies outside `127.0.0.0/8` and `::1`, the wildcard addresses included, and `node_auth` or
  `auth` is `none`, or there is neither a certificate and key nor the proxy option;
- `plaintext_behind_tls_proxy` is `true` and `node_auth` is `none`, at any address, since a proxy would let
  other machines reach a loopback listener.

The refusal names the key that makes [the configuration](#the-controllers-configuration) a forbidden one.
It comes before anything else the start does: no lock file, catalogue, listener or admin socket is opened.
With `plaintext_behind_tls_proxy` every start warns on standard error, naming the key, the worker listener
and its address. The path from the proxy to the listener must be one that no untrusted process can read,
change or inject into, because a worker's frames after its opening are protected by the transport alone.
The controller cannot see a forwarder that nobody declared, so none may carry other machines' connections
to a `node_auth` `none` listener.

With `tls_cert_file` and `tls_key_file` the listener serves TLS with that certificate and key, its own,
apart from the API listener's, and a worker dials it as `wss://`; without them it is plain `ws://`. The
files are loaded before anything is opened: ones that cannot be loaded, a key that asks for a passphrase
among them, exit 2 as a bad configuration naming both keys. A certificate alone does not take the
listener off loopback: that needs node keys, as above. A worker is verified by no client certificate, only
by [its node key](#the-opening).

### Classifying a supplied file

`ralphd.dist.store.classify` classifies the file an ordinary start was given, before any ordinary open,
listener or admin socket exists. The caller holds the controller lock, so the file is quiescent. The
classifier reads a **private copy** of the file and its `-wal` in an owner-only scratch directory it
removes afterwards, opened read-only (`mode=ro`, `query_only`); it only reads the original. The
catalogue, its `-wal` and its `-shm` stay byte for byte as they were (the `-shm` is never opened, the
copy rebuilds its own wal-index from the copied `-wal`), and nothing is created beside them. The first
matching reason wins:

| Reason | Evidence |
|---|---|
| `catalogue_path_unsupported` | the path is relative, its final component is a symlink, the file has more than one hard link or is not a regular file, the path as supplied differs from its `realpath` (a symlinked, `.` or `..` directory, a doubled or trailing separator), or the `-wal` is a symlink or hard-linked |
| `catalogue_missing` | nothing at the path (an orphan `-wal` alone is the same) |
| `catalogue_unreadable` | an I/O error reading the file or its `-wal`, a "not found" for one that a look has found too, a `-wal` that is not a regular file, or an I/O-class error from the driver |
| `catalogue_empty` | zero length, or SQLite without the `catalogue_meta` table or its row |
| `catalogue_corrupt` | not SQLite or a truncated header, a file shorter than its header's page count, a 32-byte-or-longer `-wal` that is not a WAL, a driver corruption error, invalid `catalogue_meta` (an id that is empty or not text, a version or generation that is not a non-negative integer, other than one row), or a failing `integrity_check` |
| `catalogue_too_new` | a schema version above this build's newest migration, whether written in the main file or only in the `-wal` |
| `catalogue_unsupported` | a journal mode (read from the file header) that is not WAL, or a schema older than the oldest migration |

The version is read before the journal mode and before `integrity_check`, so a newer catalogue is
`catalogue_too_new` even when its header says a journal mode this build does not use. A `-wal` shorter
than its 32-byte header is a torn first write, which committed nothing, and is not corruption. A
catalogue that passes is returned with its id, schema version and generation; the migrations are a
separate step.

### The consistency check

`ralphd.dist.store.consistency` runs after the classification, on the same private copy, and only ever
reads it (a start asks `ralphd.dist.store.upgrading.inspect_upgrade`, which adds the refusal to migrate an
undrained version 1 catalogue; `inspect` also returns every
finding). A catalogue that passes every earlier row but fails a relation below is refused
`catalogue_inconsistent`, and the catalogue, its `-wal` and its `-shm` stay byte for byte as they were.
The refusal's detail names the failing relations; the check finds every violation up to a bound, not
only the first. A file that failed an earlier row keeps that row's reason.

| Relation | Holds when |
|---|---|
| `schema_tables` | every table of the schema exists |
| `types` | every table has its columns and every column its declared type and range, every stored text is valid UTF-8 (read as bytes and decoded by the check, so bad bytes are this finding and never `catalogue_corrupt`), and stored JSON (event content, a tuple, command arguments) decodes through the codec and is its own canonical form |
| `references` | every foreign key resolves, and an event, cursor or advertised seq names the (run, epoch) of an assignment |
| `generations` | no row carries a generation above the catalogue's; a run is created no earlier than its owner job was submitted, an assignment is issued no earlier than its run was created and its job submitted, and a hold is no older than its run |
| `catalogue_id` | every assignment is stamped with this catalogue's id |
| `event_seqs` | per (run, epoch) the committed seqs are exactly 1 to c, each once |
| `event_cursors` | per (run, epoch) the cursor is c (a missing cursor row means 0) |
| `assignment_ids` | assignment ids are unique, and so is each (run, epoch) |
| `epoch_sequence` | a run's epochs are exactly 1 to k |
| `epoch_after_verdict` | every epoch below the highest has a committed `failed` or `aborted` verdict, committed before the next epoch's assignment was issued; only the highest may be unsettled |
| `payload_digests` | every job and assignment payload matches its SHA-256 |
| `completion_pending_tuple` | a `completion_pending` row holds a valid tuple of its own assignment (the codec's form rule), its columns equal the tuple, its final is not below the committed position, and a never-started tuple has no events |
| `verdict_tuple` | the same for a verdict, equal to the assignment's pending tuple when both exist, committed after the assignment was issued |
| `verdict_history_final` | a verdict's committed events and cursor both equal its final |
| `bindings` | a command binding is on an existing assignment of its own run and epoch, was made after that was issued, has a kind and canonical arguments, and its answer is none or non-empty |
| `pins` | a run's node and installation are set together, registered together, and are those of every assignment of the run and of its job's requested node (a run never moves) |
| `registrations` | one name per identity; each assignment's node is registered with its installation and before the assignment was issued; each connection attempt and hold installation is registered |
| `owners` | a run's owner is the job of every assignment of the run, that job names the run, and no second job names it |
| `stop_cause` | the stop, if any, has evidence and lists only distinct stop causes, comma separated |
| `hold_cause` | every hold has evidence and a hold cause |
| `held_run_frozen` | no assignment of a held run is issued, no command bound to it and no verdict of it committed, at or after the generation of any of its holds (a hold blocks its run for good) |
| `stopped_catalogue_frozen` | no job, run, node registration, assignment, command binding or verdict carries a generation at or above the stop's (from the stop on, the ledger records evidence only; holds may still be raised, and a hold of an unknown run commits an ownerless, unpinned run row in its own generation; any other run row is refused) |

A file is checked by the schema version it stores, before it is migrated, and a migrated one again as
version 2, inside the migration's transaction and before the ledger exists. A result that fails is
`catalogue_inconsistent` and rolled back. A version 2 catalogue is checked
against its tables and types, the relations above and these:

| Relation | Holds when |
|---|---|
| `node_keys` | a key belongs to a registered node, at most one per node is current, and a revoked node has none |
| `enrolment_tokens` | at most one token per node name is open; a used one, and no other, names a key, of its own node |
| `command_requests` | command bindings that are not legacy and request bindings of commands and aborts match one to one, with the same id, principal, run, kind and digest of the canonical arguments |
| `request_states` | a request binding is pending exactly while its command is unanswered or its backup unfinished; a command's answer is stored once, and a finished backup's journal holds one outcome, the binding's |
| `legacy_ids` | a command binding has a principal exactly when it is not legacy, and no request id is a legacy command id |
| `acceptances` | request bindings and acceptance rows of the audit log match one to one, with the same id, principal, action and target; the writes that have no request id are excepted by name |
| `principals` | every principal is a known token or a fixed name, and a row for a caller who was not authenticated has none |
| `audit_numbers` | audit numbers are exactly 1 to n |

A [version 3](#schema-3) catalogue is checked against its tables and types and the relations of both
tables above, of which these hold in another form, since a machine is its installation there:

| Relation | In a version 3 catalogue |
|---|---|
| `references` | a covered epoch of an outage and a restriction name the (run, epoch) of an assignment too |
| `generations` | also for the generations in which a run ended while queued and an installation was removed, neither earlier than the run or the installation was made; a run whose hold was resolved may be older than its job |
| `pins`, `registrations`, `node_keys` | the pin, the assignment and the key are those of an installation, registered under the name they give; several installations may have had one name |
| `bindings` | an abort's intent has its binding's run, assignment and epoch; a command without an assignment is `queued_abort`'s |
| `completion_pending_tuple`, `verdict_tuple` | the `uncertain` form is valid, with outcome `failed` and a final that may be below the committed position, and a verdict has it exactly with the cause `indeterminate`; a verdict without a tuple is of its assignment's run and epoch and was committed after the assignment was issued |
| `verdict_history_final` | not for the `uncertain` form, nor where the final position is not known |
| `held_run_frozen` | under a hold an abort may still be bound, and a verdict committed that is `node_lost` or `duplicate_copy`, has the cause of a hold of the run, or is `aborted` for an epoch that never started (evidence `cancelled`), with an abort's intent that was answered `aborted`; never an assignment, nor a holder's own outcome, `aborted` included |

and these:

| Relation | Holds when |
|---|---|
| `queued_abort` | a run that ended while queued has a job that is no longer queued and exactly one command without an assignment, an abort made in the generation the run ended in, with its intent; no other run has such a command. This is the one command, and the one ended run, that refers to no assignment |
| `outage_cover` | an outage, open or ended, covers only live epochs of its installation |
| `settled_intent` | the intent of a settled epoch has a disposition and that of a live one none; `honoured` goes with `aborted`, and `superseded` names the verdict's outcome |
| `restricted_run` | a run with an open restriction has no live epoch |

`outage_cover`, `settled_intent` and `restricted_run` are not checked yet: each is checked from when the
controller writes what it is about. That a live epoch without a link has an outage is no relation of the
store: after an ordinary crash a start finds none and opens it.

The stop causes are `gen_ahead`, `unknown_assignment`, `watermark_ahead`, `unknown_binding` and
`catalogue_mismatch`. The hold causes are `unknown_run`, `conflicting_copy`, `unexplained_lock`,
`execution_mismatch`, `holder_record_missing`, `history_conflict`, `completion_conflict`,
`completion_unproven`, `live_after_verdict`, `stale_epoch_live`, `launch_ambiguous`,
`history_unavailable`, `command_unproven` and `command_conflict`; both lists are
`ralphd.dist.protocol.causes`. Row 6 of the matrix below is this check.

### The online backup

`ralphd.dist.store.backup` takes an online backup: the SQLite backup API in one step (`pages=-1`) on its own
connection, so the copy is that connection's single read snapshot while the controller keeps writing. The
connection comes from the factory like every other. The target must be an absolute path that does not exist
yet, in an existing directory, and must not be the catalogue, its `-wal`, its `-shm`, its lock
(`<catalogue>.lock`), [the journal or the mark](#the-journal-and-the-mark), however it is spelled or linked:
anything else is refused `backup_target` before a byte is written. The target is created exclusively (mode
`0600`), fsynced after the copy and removed again if the copy fails. This module is what the admin `backup`
verb runs.

### Backups, and putting one back

A backup of the controller is a copy of the catalogue and a copy of the journal, and **never of the mark**:

- the catalogue is copied with the `backup` verb;
- the journal is copied as a file, `journal.jsonl` in `journal_dir`, with any tool and also while the
  controller runs, since a serving controller only appends to it;
- the mark, `mark.json` in `marks_dir`, is what tells a start that a journal is older than what the controller
  committed, so it is no part of a backup and no copy of it is ever put back.

A copy is put back under the file's own name while no controller runs; for a catalogue, the `-wal` and `-shm`
files of the one it replaces are removed. The next start judges it by [the start table](#the-start-table). A
refusal changes nothing, so the right file can still be put in its place.

**A copy of the journal** is accepted exactly if it holds everything that the mark counts. A copy that lacks
an entry that the mark counts is refused `journal_rolled_back`, and one that ends inside such a line, as a copy
taken during an append can, is refused `journal_unreadable`. What a copy holds past the mark is taken as after a crash: a
piece of a line is cut, and one whole entry counts. The controller tells nobody of a change before the mark
counts it, so a revocation that anybody was told of can't be undone by an older journal.

**A catalogue** is judged by the same table. One that is exactly one entry behind is brought up to date with
that entry, a revocation included, if the entry applies to it. One that is more than one entry behind, or one
entry behind and lacking history that the entry builds on, is refused `catalogue_old`: this version rebuilds
no catalogue, so keep such a copy for a later one. One at the journal's position starts, though it may lack
history that no entry counts (some audit rows, and events before a run's last one): the start does not notice,
and the machines' next inventories give the events again or raise [the catalogue stop](#the-stop-and-holds).

A journal and a mark that are put back together to an earlier state, as by a snapshot of the whole disk, are
not noticed at the start: the controller has forgotten what came after, authority it gave out and revocations
included. Account for the old engines on the machines themselves, and revoke again.

### Listings

`ralphd.dist.store.listing` pages the read listings behind the admin verbs `runs`, `jobs`, `assignments`,
`events` and `commands`, which [the API](controller-api.md#routes) answers too, and the API's listings of
[API tokens](controller-api.md#api-tokens), which holds every column of a token but its digest, and of the
audit log. A page holds at most 100 rows (the default too); a limit that is not an integer from 1 to 100 is
refused `bad_limit`. Each listing is ordered by a unique key that only grows as the ledger inserts: runs by
creation generation and run id, jobs by submission generation and job id, assignments by issue generation
and assignment id, tokens by creation generation and token id, commands by the generation that bound them
and command id, the audit log by row number, and the events of one run by epoch and seq. `jobs` and
`assignments` may be narrowed to one run; the API also narrows `runs` to one node, which is the machine
registered under that name now, and the audit log by principal, action and target, and walks that log
newest first. `events` and `commands` are always one run's
and are refused `run_required` without one: across runs no key of events only grows, since an earlier run
gains events after a later one.

The cursor is an opaque token holding the last key returned, the listing it belongs to, and its filters and
order. A row inserted after it never moves or hides a row already listed, and the same cursor names the same
position however many rows arrive later, across a controller restart too. A token that does not decode, or
that was made for another listing, filter or order, is refused `bad_cursor`. The last page carries no
cursor. A page is one read snapshot, and listing never writes.

## The journal and the mark

`ralphd.dist.store.journal` and `ralphd.dist.store.mark` hold the two stores that record what the
controller has decided, beside the catalogue: the journal, an append-only file of every catalogue change,
and the mark, which says how much of it counts. The controller keeps both
([the ledger](#the-ledger)). All their file work goes through the seam of [durable writes](#durable-writes).

### The journal's entry

The journal is one file, `journal.jsonl`, of JSON lines that can be read without this program. A line is
one entry, which is all or nothing: a canonical JSON object, ended by a newline, with these members.

| Member | Value |
|---|---|
| `position` | 1, 2, 3 …: the journal's only counter, which never restarts |
| `previous` | the digest of the line before, `null` in the first |
| `digest` | the SHA-256 (hex) of the canonical JSON of the object without `digest` |
| `format` | the journal's format, 1 |
| `clock` | the clock reading, in whole microseconds |
| `statements` | the statements of one catalogue change, each `{"sql", "params", "counted"}`; `counted` is `false` for one that writes what is not a counted change. A parameter of bytes is `{"bytes": <base64>}` |
| `facts` | what the change means, each an object with its name in `fact` |

The first entry holds the one fact `init`, with the journal id (`journal`), the catalogue id (`catalogue`)
and the format version (`version`), and no other entry holds it. A position is a positive integer. So is an
epoch: a fact names it in its member `epoch` or lists several in `epochs`. A boolean or a string is neither.
`reserve`, `verdict` and `orphan` always have `epoch`, and `hold` always has `epochs`, empty where it holds no
assignment. `null` stands for the epoch only in `command`, `command_answer`, `abort_intent` and
`abort_disposition`: a run that is aborted while it is queued has none. A change that no fact describes has
statements and no fact.

### The facts

The facts say in words what the statements do, so that a later version can read old entries without
knowing the old tables. The list is closed (`journal.FACTS`): `init`, `schema`, `node`, `reserve`,
`accept`, `verdict`, `outage`, `outage_end`, `command`, `command_answer`, `abort_intent`,
`abort_disposition`, `hold`, `hold_end`, `hold_resolved`, `restriction`, `restriction_cleared`,
`gone_confirmed`, `gone_refuted`, `remove_node`, `orphan`, `orphan_stop`, `orphan_gone`.

The controller's statements carry their facts (`ralphd.dist.controller.facts`): one that writes
`assignments`, `verdicts`, `nodes`, `node_keys`, `holds` or `command_bindings` says what it means,
unless it writes only the excepted columns of `nodes`. An entry says each fact once. A ledger without a
journal ignores them.

| Fact | Said by | Members beside `fact` |
|---|---|---|
| `node` | a registration, an enrolment and a revocation. A first key is `registered`, a later one `rotated` and the one it replaces `dead`, said before it; `revoked` is the revoked registration | `installation`, `name`, `public_key` (hex, `null` for a registration without a key) and its `state` |
| `reserve` | dispatch and `resume` | `assignment`, `job`, `run`, `epoch`, `owner` (the node's name), `installation`, `payload` (as text) and `payload_sha256`, the `catalogue` and `generation` it is issued under, and the `request` id and the `principal` of the `submit` or `resume` that it goes back to (both `null` where none is recorded) |
| `accept` | the first acceptance of an assignment, from an `accepted` frame or an inventory | `assignment`, `run`, `epoch` |
| `verdict` | a holder's own outcome | `run`, `epoch`, `outcome`, `cause` (`null`), `clock` (the clock reading, which the row keeps too), `tuple` (the completion tuple) |
| `command` | the binding of a command or an abort | `command`, `run`, `epoch`, `kind`, `assignment`, `arguments` (their canonical text), `principal` |
| `command_answer` | the answer that a binding stores | `command`, `run`, `epoch`, `answer` |
| `hold` | a new hold of a run | `run`, `cause`, `installation` (`null` where none reported it), `evidence` (its canonical text), `epochs` (those of the run's assignments) |
| `hold_end` | the removal of a hold's row, which happens only with the guard `holds_never_lift` disabled | `run`, `cause` |

### Reading the journal

`journal.scan` takes the lines in order. An entry is a line that is canonical, carries its own digest,
stands at the next position, chains to the digest before it and holds only what is described above. The
first line that is none ends the reading and is reported with the entry it stands at. A whole line with an
unknown fact or a greater format or version is one of a newer version of the journal; every format keeps a
line a canonical object with `format` and `digest`, so that an older version can tell it from damage.

What follows the last entry is a **torn tail**, which counts as never written, only if the mark does not
count it and no whole line (canonical, with its own digest) is in it: a piece of a line, a line without its
newline, a line of rubbish. A whole line is never part of a torn tail, whatever else is wrong with it.

A writer appends one line and fsyncs it. When the write or the fsync fails, that writer takes no further
entry: what reached the file is for the next reading to judge. An entry that no reading would take is
refused before anything is written.

### The mark and its three states

The mark is one file, `mark.json`, replaced whole by a [durable write](#durable-writes): that replacement
is what commits an entry. It holds `format` (1), `state`, the journal id (`journal`), the number of
committed entries (`entries`) and the digest at that number (`digest`).

| `state` | `entries`, `digest` | `catalogue` |
|---|---|---|
| `ready` | at least 1, and that entry's digest | absent |
| `initialising` | 0, `null` | the catalogue id, so that every retry of an initialisation uses the same two ids |
| `upgrading` | 0, `null` | absent |

A temporary file of a replacement is never read as the mark. A replacement that fails before the rename
leaves the old mark. One whose directory sync fails after the rename has failed too, and nothing rests on
it: a power loss may leave the old mark or the new one, each of them whole. "No mark" means that nothing is
at the path. A mark that may be there and cannot be looked at, opened, read or closed, or whose content is
not one of the three forms, is refused `mark_unreadable`, naming the file; a greater `format` is refused
`mark_newer_schema`.

### The start table

`ralphd.dist.store.startup` says what a start does with the journal, the mark and the catalogue it found,
and every form of the controller's command asks it. `decide` is a pure function over what was read, all of it before anything is
written: the first row that matches decides. The **torn tail** of the journal (what follows its last entry,
if the mark doesn't count it and no whole line comes after it) is left out of the count, and one whole
entry past the mark counts as if the mark were on it.

| # | Found | Action | Refusal |
|---|---|---|---|
| 0 | a mark that is there, or may be, and can't be read or is damaged, or has a newer format; also for `--init` and an upgrade | none | `mark_unreadable`, `mark_newer_schema` |
| 1 | the mark says `initialising` | `--init` begins again (`begin_again`), if the journal is missing or has the mark's journal id and no entry but `init`, and the catalogue is missing or exactly the initial one with the mark's catalogue id and no later change (what is only in a `-wal` counts as there, a `-wal` without its catalogue as a later change) | `init_unfinished` |
| 2 | the mark says `upgrading` | `continue_upgrade`, if the journal is missing or is the upgrade's two entries with the mark's journal id, and the catalogue passes a1's checks and is b1's or carries that id, a position it holds being that journal's | `upgrade_unfinished`, `upgrade_needs_drain` (b1's catalogue, no longer drained) |
| 3 | no mark and no journal | `upgrade` for a catalogue of b1's version (2) that passes a1's checks and is drained | `not_initialised` with no catalogue, `upgrade_needs_drain` for b1's that is not drained, `mark_missing` with any other (a version 1 catalogue is said to be upgraded by b1's version first) |
| 4 | no journal | none | `journal_missing` |
| 5 | a journal whose first bad line has a newer format or an unknown fact, or that can't be read, breaks the chain of digests or has no `init` where it must be | none | `journal_newer_schema`, `journal_unreadable` |
| 6 | no mark, or one of another journal id | none | `mark_missing` |
| 7 | fewer entries than the mark counts, or another digest at that count | none | `journal_rolled_back` |
| 8 | more than one entry past the mark | none | `mark_behind` |
| 9 | no catalogue, or an empty one (a1's `catalogue_empty`) | none | `catalogue_missing` |
| 10 | a catalogue that a1's checks refuse for another reason | none | `catalogue_unusable` |
| 11 | another catalogue id, or a position the journal has with another digest | none | `catalogue_foreign` |
| 12 | a position past the journal's end | none | `catalogue_ahead` |
| 13 | an earlier version, or more than one entry behind | none | `catalogue_old` |
| 14 | exactly one entry behind | `apply_last_entry`, if every statement of that entry applies to a private copy that then passes the consistency check | `catalogue_old` |
| 15 | anything else | `start` | |

A refusal names the case, both positions where it compares them and that nothing was changed; where a1's
checks refused the catalogue, their reason stands underneath. Past rows 0 to 2, `--init` makes the stores
(`initialise`) where no mark, journal, catalogue or `-wal` is; over finished stores that match and hold
nothing but `init`, in the catalogue's rows too, it answers with their catalogue id (`keep`) and changes
nothing; over anything else it refuses `already_initialised`, and says what a start would do there: the
reason it refuses with and all that it compared, both positions included, or that it would take or upgrade
the stores.

Before `start` or `apply_last_entry` acts, the torn tail is cut, the journal is synced again and the mark
is moved to its end. Row 14 then applies all statements of the entry, the excepted ones too, and the
catalogue's new position in one transaction.

### The upgrade from b1

`ralphd.dist.store.from_b1` upgrades the catalogue that b1 leaves, of version 2. A controller's start does
it, and then serves what it upgraded.

b1's catalogue is upgraded only when it is drained by b1's own check, the one that version 1 is held to:
no stop, no hold, no run in the queue, no assignment without its verdict, no unanswered command and no node
name or identity that is too long. An undrained one is refused `upgrade_needs_drain` and nothing is
changed. The refusal names each run that is still to drain, apart from them the causes that can't be
drained on b1 either (a stop, a hold, a name or identity too long), so that such a catalogue stays on b1,
and gives the order of the upgrade, which a worker's and a launcher's refusal give too:

1. Submit nothing more and drain with b1 running, since only its processes can finish their work.
2. Stop all of b1's processes, controller, workers and launchers, keep them from starting again and see
   that none is left.
3. Upgrade the controller first, with every worker and launcher still stopped. Its configuration now names
   [`journal_dir` and `marks_dir`](#the-controllers-configuration).
4. Upgrade no state directory or run root until the controller has passed its drain check and finished the
   upgrade, and until then run no new worker's `identity`, `join` or `join --rotate` over an existing state
   directory.

The upgrade makes the journal's and the mark's directories where they are missing, closed, once nothing is
left to refuse, and then:

1. writes the mark as `upgrading` with a new journal id;
2. migrates the catalogue in one transaction, which records that id;
3. writes the journal under the temporary name `.journal-upgrade.<journal id>.tmp`: `init`, then one entry
   that inserts every row of every counted table as it is, credentials in their void form (the catalogue
   keeps them, so tokens go on working), with the facts of every registration and its current, dead and
   revoked keys, every reservation, acceptance and verdict, every command with its answer, a1's included,
   and every hold. What b1 never recorded, a request id, a principal or a clock reading, is `null`;
4. syncs that file, names it and syncs its directory, then stores position 2 and its digest in the
   catalogue;
5. writes the mark as `ready`.

A kill, a power loss or a failed step leaves what the next start finishes with the same journal id (row 2),
or, before the first mark, b1's stores. A journal that an earlier try named is taken only if it is the one
that the catalogue gives; another catalogue in its place is refused `upgrade_unfinished`, and so is a
catalogue that was lost in between: nothing is initialised in its place. The offline tool writes nothing
while the mark says `upgrading`.

### How the stores are made

`ralphd.dist.store.initialise` makes the stores for the controller's `--init`. It writes
the mark as `initialising` with two new ids, then the journal with its `init` entry, then the catalogue
with all its migrations at position 1, then the mark as `ready`. The journal and the catalogue are each
made whole under a temporary name in their own directory, `.journal-init.<journal id>.tmp` and
`.catalogue-init.<catalogue id>.tmp`, synced (the catalogue closed and without a `-wal`), and only then
named, never over a file. The name is synced before the next step, so under its name a store is finished
or not there.

A retry of an unfinished one keeps the mark's two ids. It first writes the mark again and syncs the
stores' directories. After row 1 has accepted both stores it removes what the earlier try left: the
temporary files, then the catalogue's side files, then the catalogue, then the journal, each removal
synced before the next, and it makes both stores anew. The mark stays `initialising` until both are
there. Over finished stores that hold nothing it changes nothing and syncs the three directories before
it answers. A step that fails ends the `--init`, and the next one finishes.

## The protocol P

The sections of the protocol: records and fields, durable writes, the ledger and the codec,
installations and ownership, the launcher, the scan and the hello, the manifest transition, the
compatibility table, completion and the verdict, history and ingestion, links, commands, the stop and
holds, and process start. Each is described here as the code implements it.

### The ledger

`ralphd.dist.controller.ledger` is the only path that mutates a catalogue table. A transition is a
synchronous function of a read-only view of the live catalogue that returns the writes to make and the
effects they cause. The ledger runs it and its writes in one SQLite transaction under one
controller-wide lock (`ledger_atomic`), so no other transition or read through the ledger falls between
a precondition and its commit. It raises the generation by one for each commit and hands the effects
back only after that commit has returned. A transition with nothing to write commits nothing and keeps
the generation, and one that refuses leaves the catalogue as it was. A client's write is judged
and committed by one such transition: its request id, its target, the stop, the hold, the verb's own rules,
then its effect, its request binding and its audit row (`judged_in_one_step`). The transition takes the one
request the admin socket made of the line (principal, action, target, canonical arguments, request id), so
what is performed is what was authorized (`authorized_is_performed`).

The ledger owns the catalogue's one writing connection. Outside a transition's writes SQLite refuses
every statement on it but a read.

The ledger keeps the [journal and the mark](#the-journal-and-the-mark) too, over a catalogue of
schema 3. Its entries follow these rules.

A change is counted when it writes anything but what is excepted: the history tables (`events`,
`event_cursors`, `advertised_seqs`, `node_disconnects`), `connection_attempts`, and the columns
`contact_at`, `manifest_bytes`, `manifest_limit` and `manifest_refused` of `nodes`. Every counted change
is one journal entry that holds all its statements, the new generation's among them, each marked as
counted or excepted, the facts that the transition and its statements name, and the clock reading that the transition saw
([controller time](#controller-time)). A change of excepted things alone makes no entry. The audit rows
of [counted refusals](#counted-refusals) are excepted too, and only those: they are known by the writer
that makes them, since an ordinary refused write makes rows of the same form.

The journal repeats the catalogue: running the counted statements of all entries, from the first, into an
empty catalogue of the same schema gives the counted tables as they are, except that tokens are void and
the first admin's mark, which a void token doesn't set, is unset. The tests replay every journal they
leave; the controller replays none. So no statement leaves a number to SQLite. The controller chooses
`queue.position`, the rowid of `command_bindings` and of `request_bindings`, `node_disconnects.id`, the
epoch of an assignment and `audit_log.number` before it writes the row [`journal_repeats_catalogue`]. The
audit numbers that counted refusals took are gaps in a replay.

A credential is never journalled. A statement that stores a token's SHA-256, in `api_tokens` or
`enrolment_tokens`, is journalled in a second form: the same row with no hash and `void`, and a void
enrolment token is `closed`. The statement that sets the first admin's mark is journalled so that it sets
none. So the journal, the mark and their temporary files hold no token, no private key and no hash of
either [`no_credential_journalled`].

A crash between the mark and the catalogue leaves a token void: the start that applies the entry writes the
row, with its audit row, but no hash. A void token is closed. It never authenticates, and presented it is an
unknown token, an enrolment token `enrolment_token_invalid`. It occupies no name: the next creation under
an API token's name is accepted, and a void enrolment token is not the open one of its node. Its request's
retry answers as any retry does, without a token, so the caller asks again under a new request id. It stays
listed like any token and may be revoked. The two files that hold a token are replaced
([the first admin's](#the-first-admins-token), [the recovery's](#recovering-an-admin-token)).

A key has no second form: a registration, a rotation, a revocation and a key's death count from their
entry. After a crash that the entry survived, the next start refuses the old key; after one that it did not,
the keys are as before and the request, asked again, is carried out.

A counted change goes in this order, under the one lock:

1. Decide: read the catalogue and the clock, choose the facts and the statements.
2. Run the statements in the open catalogue transaction, with every constraint checked, so that a change
   the catalogue refuses never reaches the journal [`tried_before_journal`].
3. Append the entry and fsync the journal [`journal_first`].
4. Replace the mark. This is the commit point [`mark_before_effect`].
5. Commit the catalogue transaction, which also stores the entry's position and digest.
6. Only then hand back the effects.

A failure from step 2 on ends the controller, and no append is tried again in the same process. A
decision that raises in step 1 leaves the journal, the mark and the catalogue as they were. A kill
between steps leaves what the next start recovers by [the start table](#the-start-table): before the
whole entry is on the disk the change never happened; from then on it counts, and a catalogue one entry
behind gets it applied.

A decision may ask for a second one, which starts once the first is committed, reads the catalogue anew
and gets a clock reading of its own. The effects of both are handed back after the second commit.
Any failure in the second, a refusal of its own decision included, ends the controller
[`second_change_fatal`]. A second change asks for no third.

A commit that fails, or a catalogue that cannot be read inside a transition, ends the controller at
once with exit status 3 and `controller: commit_failed: <detail>` on standard error. Whether the commit
reached the disk is then unknown, so nothing it would have caused is sent; the next start reads what is
there.

### Frame classification

A `hello` is admitted by the manifest transition. Every other frame a worker sends, but for those of
[the run service](#the-run-services-frames), is judged by one
function, `ralphd.dist.controller.classification.classify`, inside a ledger transition and in one
order; the first class that matches decides, and the decision is recorded once that transition has
committed.

| Class | Matches | What happens |
|---|---|---|
| `framing` | not a text frame, or no decodable link id and attempt | the link ends |
| `stale` | a frame of a superseded link | dropped, contents unread |
| `stop` | the stop stands | judged for evidence only, then disposed (`stop_admission`) |
| `codec` | the codec or the frame's schema refuses it | the link ends |
| `stop_evidence` | it proves a stop cause | the stop commits with every cause found, and nothing else |
| `contradiction` | it proves a hold cause | the holds commit; nothing ordinary applies |
| `duplicate` | an exact duplicate | acknowledged, nothing changes |
| `held` | its run is held | disposed (`hold_admission`) |
| `ordinary` | everything else | it applies, in the same transition |

The first two classes read only the `link` and `attempt` members of the object, each whole and present
once. Nothing else is read, so a frame of a superseded link, or one arriving under the stop, does not end
the link for what the codec would refuse elsewhere in it: an invalid escape in another member, say, or
text cut short after both. A frame's run is the one it names and the one its assignment belongs to. A held run's
frames are still judged for stop and hold evidence, and what they prove is recorded
(`held_evidence_still_judged`), before they are disposed. The link ack of a numbered frame says
`applied` for an ordinary or duplicate frame and `refused` for one disposed under the stop or a hold or
one that raised either.

### Durable writes

`ralphd.dist.protocol.durable` replaces a durable record whole: it writes a temporary file in the
record's directory, fsyncs it, renames it over the old one and fsyncs the directory, and returns only
after all four. A failure before the rename leaves the old record and removes the temporary file; a
failed directory fsync is raised to the caller. A crash can leave a temporary file behind, named
`.<record>.<random>.tmp`, which is never read as a record. A record is one canonical JSON object whose
arrays and objects nest at most 100 deep, itself included. That bound is the record's, not the codec's:
a deeper value is refused before any file is touched, and a deeper file is unreadable. A
missing path reads as no record. "Not found" from a look, a listing or an opening says that nothing is
there. Every other error of a look or a read is a failure, and so is any error once the file was opened,
whatever it says, that of closing it after a good read included. Where the opening finds nothing and a look
then a file, another process has just made it: it is opened once more. Anything else that cannot be read as that record is unreadable and is never
replaced by a default: a torn, empty, non-canonical, too deeply nested or wrongly typed file, a directory,
FIFO or dangling symlink at the path, or an I/O error. Each file operation goes through a filesystem seam,
as do taking and releasing a run's lock, making a directory and creating a file that must be new, so a
test can record the order of the steps or make one fail.

### The clock

The controller (`ralphd.dist.controller.controller.Controller`) and the worker
(`ralphd.dist.worker.worker.Worker`) take their clock as a constructor argument, by name and with no
default, so a composition that leaves it out fails instead of running on real time.
`ralphd.dist.protocol.clock` defines it: monotonic seconds for every deadline and interval, wall-clock
seconds for a time an operator reads, one-shot timers that can be cancelled and a sleep. `SystemClock`
is the real one. The test support's `ralphd.testing.distfake.clock` stands still until a test moves it,
by a number of seconds or to the next armed deadline, and runs timers in deadline order only then. It can
also be suspended: its boot-time reading and wall clock move on while its monotonic seconds and timers
stand still.

#### Controller time

Every reading the journal keeps, and every deadline that outlives a process, is in **controller time**:
`ralphd.dist.protocol.clock.ControllerTime`, in whole microseconds since the Unix epoch. No controller
takes it yet. At its start the wall clock is read once, and the later of that and the journal's last
reading is taken. From then on the time that has passed is added by a clock that also counts suspension
(`CLOCK_BOOTTIME` on Linux, the `boottime_ns` of `Clock`; the monotonic clock leaves suspension out). So
controller time never goes back, survives a restart and a reboot, and compares with a stored expiry; a
wall clock that is set while the process runs does not move it [`controller_time`]. A controller machine
whose wall clock is wrong at a start is outside this guarantee.

A timer for an expiry is set to the difference and reads controller time again when it fires, so it never
runs before the expiry. The loop's timers stand still while the machine is suspended and nothing tells a
process that it woke, so the timer is set to at most 5 seconds at a time: an expiry that passed during a
suspension is seen within 5 seconds after the wake.

Intervals inside one process (heartbeats, backoff, retransmission) stay on the monotonic seconds. No
other module of `ralphd.dist` reads a clock that did not already before the journal, which
`tests/unit/test_dist_clock_readers.py` holds.

### The authority directory

`<run root>/.launcher/authority/` is what a node's worker and launcher both decide a launch by
(`ralphd.dist.protocol.authority_dir`). It is closed like the other directories a service keeps, and
nothing of it is in a run's directory, which the run itself can write: a file there decides nothing here
[`authority_outside_run`]. Each file is one canonical record, replaced whole and durably. `<r>` is the
SHA-256 of the run id and `<a>` that of the assignment id.

| File | Holds |
|---|---|
| `lock` | the authority lock, a `flock` |
| `assignments/<r>/<a>.json` | an assignment: its run, id, job, epoch, node, installation, catalogue, generation, payload and digest, and the stop timeout its frame came with |
| `permits/<a>.json` | the permit of an assignment: run, epoch, id, request number, state (`asked`, `committed`, `consumed`, `revoked`) and the reason of `revoked` |
| `refusals/<r>/<a>.json` | a refusal of one assignment: run, epoch, id, kind (`verdict`, `abort`, `stop`) and reason; of an abort also its command id and binding, of a verdict what is owed after it (`stop` or `finished`) |
| `refusals/<r>/<a>.<n>.json` | another refusal of that assignment, beside the first (`<n>` = 1, 2, ...) |
| `fences/<r>.json` | the highest epoch of the run that a verdict or an abort ended |
| `floors/<r>.json` | the lowest epoch that may still write into the run's directory |
| `retirement.json` | the retirement of the installation: its reason and the list of stops, run, epoch and id of each |
| `retirement.<n>.json` | another retirement, beside the first (`<n>` = 1, 2, ...) |

A record says the names that its place is made of, and one that says others is damaged. Only "not found"
is an absence: a file that cannot be read, or that its fields refuse, is never taken for none
[`unread_authority_bars`]. While it is there, nothing that it could bar is asked for or accepted, and no
write replaces it. A refusal that is given again is still stored, beside it.

No refusal replaces a file, and neither does a retirement. It is written to a temporary file, which is then given its name by a rename that
fails where the name is taken; the directory is synced after it. Where the rename says that the name is
taken, the next number is tried. A name whose look fails is passed over, since something may be there, and
after 16 such names the refusal is published at the later ones without a look, so that failing looks do not
keep it from being stored. Any other failure of a write or a sync is a failed write, and the refusal is not
taken. The file system of the run root has to offer that rename (`renameat2` with `RENAME_NOREPLACE`).

What is read is made durable before anything rests on it, so a file whose directory sync failed after the
rename decides nothing until a sync succeeds. The same holds of an absence: the directory that lacks the
file, or the nearest one above it that is there, is synced with each entry up to it, and while that fails
the look fails and says no absence.

The authority lock is held from the check that decides until the write in this directory that rests on
it [`authority_lock`], and every creation and replacement of a file here but a floor takes it. Only a
listing under that lock shows that a file is absent, since a listing beside a replacement can miss the
file [`listing_never_proves_absence`]; a file whose name is known, an assignment's first refusal
`<a>.json` among them, is looked at by its name, whatever a listing says. The floor is
written under the run's lock and is looked at by its name.

The **fence** of a run is the highest epoch of it that is known to be over: the highest of its stored
fence, one below the epoch of each assignment stored for it and the epoch of each refusal of it by a
verdict or an abort. So the one atomic write of an assignment of epoch n raises the fence to n-1. An
assignment that is stored already is answered again and left as it is; a new one is refused, with nothing
written, on a retired installation, where a refusal of it is stored and at or below the fence
[`epoch_floor`]. A worker that keeps this directory stores an assignment there before its own record,
needs no record of the epoch before, and owes a stop to every lower epoch of the run whose record holds no
completion tuple, from that write on.

A worker asks for a start with a **request number**. For a granted assignment it takes the authority lock,
looks at the permit and at what else can bar the start (the retirement, the assignment's refusals, the
fence, the floor), writes the next number and the permit, state `asked`, in one atomic write, and only then
sends the request. The number is one above the permit's, so none is used twice, also after a restart
[`request_number`]. No request follows where the permit is `consumed` or `revoked`, which it then stays,
where something bars the start, or where something that decides it cannot be read. The permit tells three
things apart [`unread_permit_never_unconsumed`]:

| The permit | The worker |
|---|---|
| absent: the look says "not found" | asks |
| a read error: a look or an opening that fails otherwise, or any error once the file is open | decides nothing, and looks again once per stop timeout |
| damaged: read, and refused by its rules, one of another assignment, run or epoch or a newer format included | takes it for `consumed`: it asks for nothing, and the file stays |

#### Refusals and owed stops

A **refusal** is a verdict, an abort, a stop of one named assignment, or the retirement of the
installation. The worker takes it under the authority lock by one atomic durable write that names the
assignment, or, for a retirement, lists each one to stop, and that holds what the later records are made
from [`refusal_one_write`]. For an abort that write is its `begin`: the command log's `begin` follows it.
Before the write the refusal is not received, and a write that fails is given again; where its file stands
all the same, which a failed sync of the directory leaves open, the worker finds it at its next look at what
is owed, makes it durable and follows it. From the write on no permit of a named assignment counts,
whatever the permit file still says: the retirement, a refusal of the assignment and the fence each bar a
request. Nothing else needs to be read or written for that, so a
worker that cannot read its own records takes a refusal all the same.

What follows can each be done again. The permit is marked `revoked`, with the refusal's reason, where it
was read and is not `consumed`; a read error is tried again, and holds no stop up. The start is withdrawn,
and the launcher is told to stop: `cancel`, or `stop` for a `live` record, under the abort's command id or
else `refusal:<assignment id>`. A stop that did nothing because the assignment was `starting` is sent under
a new id, since an id repeats its effect. Every stop but an abort's is of a fenced copy and says
`stop_timeout_seconds` ([the kill](#the-stop-of-a-fenced-copy)): the value that its assignment's frame came
with, as the authority directory keeps it. While that cannot be read, or is not there, the stop is sent all
the same, without it: the engine gets `SIGTERM`, and no other value takes its place. The worker reads it
again at each look, and tells the stop anew once it has it. An abort's stop says it too once a verdict, a
stop, a retirement or a later epoch has fenced the copy.

The **stop stays owed** until the assignment's record holds its completion tuple [`stop_owed`]. Owed are
the assignments that a refusal or a retirement names (not those of a verdict whose record was finished,
which owes its report alone) and each lower epoch of a run that a higher one was assigned. The launcher
is told at once and again once per stop timeout, so that a new launcher incarnation has it. Which stops are
owed is held in memory. A worker that starts reads the stored refusals and retirements, and the stored
assignments of each run that has an unfinished record, or that has more than one of them and not all are
known to be finished. It reads none of its own records of an assignment for this: one that is missing or
cannot be read is not known to be finished, so what the authority directory says is owed of it is owed, and
the launcher is told. Once is enough where all of it, and every record, could be read. While some of it
cannot, what was read is owed all the same, and the worker looks again once per stop timeout, also when
nothing it knows of is owed.

#### Records completed from the directory

At a worker's start, before its handling of unfinished commands, and again before each inventory, its
records are completed from the directory [`authority_completes_records`], and doing it again changes
nothing. It needs no launcher: an inventory that fails because the launcher cannot be reached, or is on
another run root, completes them too.
An assignment stored there without a record of the worker's gets its `pending` record, from the payload, digest, issue stamp and identity that the one write holds. An abort's refusal whose permit was
never consumed (the permit was read or is really absent, and is not `consumed`) is answered `aborted`: the
command's log becomes `done` with that answer, its `begin` written or not, also of an assignment that the
worker never received or whose record the refusal's own stop has finished, and no `begin` of it is marked
`unfinished`. The running worker answers such an abort `aborted` too, whatever the launcher says of it.
Where the permit is `consumed`, which a damaged one counts as, or the record says that an engine ran, the
abort is decided as any other. A read error decides nothing: the command is neither answered nor marked
`unfinished`. What a refusal still owes is then taken up again: its permit is marked and its stop told,
also to the launcher that had it.

The inventory fails (`scan` is `failed`) while a file of the directory that it **needs** cannot be read, and
names that file in the worker's log [`needed_file_fails_scan`]:

* a permit with a read error, of an unfinished assignment;
* a file, or a directory, that cannot be read or is damaged, and that is needed to complete a record, to
  decide a start or to take a refusal's stop: an assignment, its refusals, the fence and floor of its run,
  the retirement, and for a start that is still to be decided every assignment and refusal of the run;
* a file whose assignment cannot be told.

A damaged permit alone fails no inventory. **What is needed ends** [`need_ends`]: for an unfinished record
when the record is finished, so no file of a finished one fails an inventory: an abort of it that is still
to be answered is answered before the first inventory that can read its refusal and its permit. A file
whose failed check barred the acceptance of an assignment is needed as well, also where every record is
finished [`barred_acceptance_needs_file`], until an inventory reads it as good or finds it gone, the worker
restarts or the installation is retired. A restart ends only the need, never the bar: the check before each
acceptance is made anew. Which files are needed is kept in the worker's memory and nowhere else.

No process of the product keeps this directory's assignments, permits or refusals yet: a worker still checks a
resumed assignment's predecessor as [below](#the-workers-records), starts an engine without a request,
and nothing is launched by these files. The launcher's start, the worker's start and its `--init` each make
the directory where it is missing, the worker's start only after all its checks.

### The run-dir lock

`ralphd.dist.lock` is the run's lock: a kernel `flock` on `<run dir>/.lock`. The kernel drops it when
its holder dies, so the file's existence means nothing. Taking it is exclusive and never waits; it
creates the run directory and the file when absent. Reading whether it is free or held takes only a
momentary shared lock, never the exclusive one a decision holds, so two readings never see each other
as a holder and a reading creates nothing. An exclusive take that meets only readings tries again, so
a reading does not turn an engine away from a free lock; it gives up only on a shared holder that
stays. The launcher reads under the same per-run serialization as its decisions. An error other than
"another holder has it" is raised: it reads as neither free nor held.

Whose lock it is, `/proc` shows: a process holds it when one of its own descriptors carries the
exclusive lock on that file. The launcher and its engines run as the same user. A process whose
descriptors cannot be looked at is not shown to hold the lock, and an adopted engine is then
`ambiguous`. The one exception is a process on its way out: it shows no descriptor any more before the
kernel has released the lock, so the run's identified process, while it exits, is taken to hold a lock
that reads held, and is looked at again.

### The engine's records

`ralphd.dist.protocol.engine_records` defines what an engine keeps in its run dir. The launcher starts
an engine as its engine command with one argument appended: a canonical JSON object of the run dir,
assignment id, epoch, run-root marker and payload.

| File | Holds |
|---|---|
| `.lock` | the run-dir lock, held for the engine's life |
| `identity.json` | the identity record: pid, `/proc` start time, argv, assignment id, epoch, run-root marker and `exit`, `null` until the engine exits and then its exit record (assignment id, outcome `succeeded`, `failed` or `aborted`, final mark) |
| `events/<epoch>.jsonl` | the source: one canonical JSON value per line; an event's seq is its line number |
| `events/<epoch>.mark` | the mark: the source's device and inode (decimal strings), byte length, event count and chained SHA-256 |
| `inbox/<epoch>/<name>.json` | one command for that epoch's engine: its id, the assignment id and epoch it is bound to, kind, arguments and `principal` (an entry a1 wrote has none, and is read as legacy with `null`); `<name>` is the SHA-256 of the command id |
| `replies/<epoch>/<name>.json` | the engine's reply to the command of that name: its id, the engine's assignment id and epoch, answer (`ok` or `refused`) and result |

The chain of an empty source is the SHA-256 of nothing; each line, its newline included, extends it to
the SHA-256 of the previous digest's bytes followed by the line. The engine takes the lock, creates the
source and makes it durable, writes a zero mark and only then its identity record. The identity record
is what makes the two readable, so they count together or not at all: an engine that dies between them
leaves what one that died before both leaves, no history. For each event it makes the line durable
before it replaces the mark. Its exit record, with the final mark, is durable before it releases the
lock. An engine is never restarted: one that finds its epoch's source already there stops without
writing a mark or an identity record.

An engine takes commands only from its epoch's inbox and only until its exit record. It refuses one
bound to another assignment or epoch (`epoch_check` for the epoch), and one of a kind it does not know. A command with no reply may
or may not have been applied.

The engine of this package is the test support's `ralphd.testing.distfake.engine`, driven by a JSON
script in its payload: the number of events, an optional hold point with an optional number of events
emitted while holding, an optional timeout on its clock that releases the hold, an optional response
barrier and the outcome its exit record gives. It applies `steer`, `budget`, `answer`, `rule` and `amend` once
each: one durable line holds the command's id, kind, arguments and principal, and the reply's result is `null`.
Every engine that takes its inbox entries with a principal knows these five, one started before the controller
offered them included, so offering them restarts no engine. A `release` command ends the hold. A `note` command
adds one to a durable counter in the run dir and replies with the new count; one durable line holds the
count and the command's id, so a kill never leaves one without the other. With the barrier set, the
engine writes a durable reached marker once a `note` has taken effect, and does nothing further, the
reply included, until the scenario releases it through a file in the run dir. It runs one step at a
time in process or as a child process, and keeps a separate append-only record for test oracles: each
event per epoch, each command it applied with its id, and its start, lock, exit and kill times.

An engine that records its run's history writes it beside those records, in 0.x's run-directory layout:

| path | content |
|---|---|
| `status.json` | the run's state, latest iteration and epoch |
| `tasks.json` | its one task |
| `notes.md`, `review-findings.md`, `composite-prd.md`, `debt.md` | the state documents |
| `iterations/NNNN/output.jsonl` | the iteration's log |
| `iterations/NNNN/meta.json` | the iteration's number, epoch, assignment, start and end times and recorded usage |
| `artifacts/` | the run's artifacts |

The script may also say how many iterations the engine writes (`iterations`), the size of each one's log
(`log_bytes`) and the length or lengths of its lines (`line_bytes`), the artifacts (`artifacts`) and
state documents (`documents`) by name and size, and a `seed`. The bytes of sized logs, artifacts and
documents depend only on the script, the seed and the iteration's number. Without these fields there is
one iteration with one log line per event, the artifact `summary.txt` and the document `notes.md`. The
events are shared out over the iterations in order, and a sized log grows as its iteration's events are
emitted. An engine's iterations are numbered on from the highest already there, so numbers only grow
across resumes, and a finished iteration's files are not written again. Every log is durable before the
exit record. With or without a history, `event_bytes` fills each event's content with that many bytes.

### The observation tap and the oracles

The test support's `ralphd.testing.distfake.tap` is an append-only record the composition's seams write:
each start request, grant, command admission, spawn, send, retransmission, delivery, disposition, link
acceptance and end, evidence-log write, launcher state write, run-lock take and release, and each process start
and death, every one with the stop, the holds, the abort bindings, the generation and the number of ledger
transactions committed as it was written. The
package never imports it and never reads it.
`ralphd.testing.distfake.observer` reads the catalogue over a read-only connection, reopened after each
controller death, and gathers the engines' records, sources and marks and the launcher's state and effect
records, those of an assignment only from the run root of its own installation.
`ralphd.testing.distfake.oracles` and, for J5, `ralphd.testing.distfake.causes` judge those and the tap
alone, never a worker's buffer or memory:

- **J1, one launch.** No assignment is spawned twice and no two engines of a run are on its lock at once;
  no worker asks for a start without authority delivered since it started; no new assignment or resend is
  sent for a held run or under the stop. The spawn of an injected copy is counted apart.
- **J2, one stream.** Each committed history is a prefix of the engine's events, in content and order,
  within its mark, and all of them where there is a verdict. A mark covers a position only if its length,
  count and chain are those of the events the engine wrote up to it and it names their source. No verdict
  stands over an uncertain tail: a source that is missing, has no mark that verifies it, or is longer than
  its mark. The look that first sees a position or a verdict committed judges it by the mark and source of
  that moment: one changed later, or a source cut short, is a later fault.
- **J3, commands once.** One binding, one answer and one effect per command id, begun and admitted once
  and only while its assignment may run and its worker is bound to a catalogue, a non-abort applied at
  most once, and each answer the one the evidence gives: of a refused id, that of its frame and record; of an abort, that of its own effect
  record and the assignment's end, so `stopped` only where its own signal left the assignment `exited`
  with outcome `aborted`. An application counts for its command only at the command's binding: in the
  bound run, at the bound epoch, by the bound assignment's engine, under a run root of the installation
  that assignment was issued to. One that differs in any of the four, a root with no installation
  included, is a violation and no evidence for `ok`. The assignment's start and end count for an answer
  only as its own engine's, at those four. The oracles are asked after every transition: an answer given
  too early reads as right once its evidence is there.
- **J4, epochs.** Epochs run 1, 2, …, each after a `failed` or `aborted` verdict of the one before, and
  no issued assignment or command binding changes.
- **J5, exact causes.** Each delivery to the controller commits every cause it requires and no cause it
  does not permit, and none committed is lost. The prediction repeats the protocol's rules apart from the
  controller's code, but for the frame and manifest schemas, which are the protocol's own; a numbered
  frame is judged when its link reaches its number. What the controller reads nothing of requires and
  permits nothing: a message the codec or its schema refuses, a frame of a link that is not its node's
  now, a repeated number, a `hello` refused or dropped at admission. `launch_ambiguous` and
  `execution_mismatch` of a run an admitted manifest lists are permitted once its node's launcher or the
  listed engine has died, and the missing record of a running assignment and the hold of a position
  given above the engine's events are owed by the drain's end. A delivery the controller dies in has each
  of its commits whole or not at all, one for each frame it released. How many were made is read from the
  number of transactions, never from the causes that are judged: a cause that a made commit lacks is a
  violation, and nothing is owed of a commit that was not made. The controller's connection counts
  each transaction as part of its commit (`observer.counted`), one that writes nothing included: the
  schedule driver counts its own wherever it is composed, the distributed component tests every other
  controller's in their own process, and a commit is counted once where both would. Of a tap without
  that count the generation tells, and a commit that wrote nothing is not seen. J5 judges every
  delivery the distributed component tests make to a controller in their own process. Of the events and
  the bindings it reads there the rows that the delivery and the frames kept behind it name, with the last
  event of their epochs, and of the rest everything; what it says is what it says over the whole
  catalogue. No `cancelled` or
  `refused` is written while the run lock has another holder, no resumed grant is given while another
  than its own engine holds it, and no accepted link's attempt is at or below an earlier accepted or
  failed one.
- **J6, verdicts.** Each verdict is what the engine did: an exit needs an engine that ran and its
  outcome, after all the events it wrote, a never-started form the launcher's never-started state and no
  engine. None stands while its engine lives, and a committed one never changes.
- **J7, stop and holds.** Neither is lifted. A held or stopped run gains no assignment, tuple, verdict,
  position, event, command, answer or acceptance, judged by the generation of each commit that has one
  and by the run before and after each transition. A worker with no authority since it started asks for
  no start of it.
- **J8, the abort gate.** No assignment or resend of an assignment is sent or retransmitted once an abort
  is bound to it.

### The schedule driver

`ralphd.testing.distfake.driver` runs fault schedules on the real parts, which the test that composes it
hands over: the controller with its store and ledger, and two nodes, each the worker's own start and a
launcher on its run root, in one process. Each process has a fake clock of its own, all reading the same
time. The links are in memory, through the frame fault proxy, and each engine is a fake engine beside a
stand-in process that shares its run lock, so a launcher sees a pid, a lock holder and a signal of its
own. A process death discards that process's objects and opens new ones from what is on disk. A step
with nothing to act on does nothing.

A step is one of `ralphd.testing.distfake.schedule.STEPS`: cut, stall, black-hole, half-close or restore a
link and reconnect the nodes in a chosen order; kill the controller between steps or around one of its
commits (submission, assignment, acceptance, event, binding, completion, verdict, hold, stop); kill a
worker or a launcher, between steps or at a named point; kill or detach an engine; take and release a run
lock as an unrelated holder; truncate a source; duplicate, reorder, delay past a reconnect or drop a
frame or an ack; submit (with or without its dispatch), dispatch, resume, abort, `note`, retry once or
twice at once, finish an engine, advance the clock and inject a contradiction.

`inject` takes one of 19 kinds, one for each row of the refusal and hold matrix from 11 to 30 but 16
(`schedule.INJECTIONS`): the five that stop the controller and the fourteen that hold a run. The evidence
is the real parts' own report where they can give one (an unrelated holder takes a run lock, an engine is
detached, a source truncated, or a worker's record removed or its command log damaged before the worker
starts again; a refused position, an unavailable history and a refused resume are logged in the worker's
evidence log when planted beside another kind). Otherwise it is forged, as one frame on the node's current
link or as a change to the manifest of its next `hello` (`ralphd.testing.distfake.injections`). A second
kind goes into the same manifest, two that are both told by an entry in the order named. A kind the state
does not allow injects nothing. When the controller dies before it commits the cause of what it was handed,
the driver has the evidence told to the next controller in the same step: the node dials again, and what
was forged is forged anew.

**The mix is stratified.** A fixed table from the index gives max(⌈N/4⌉, 100) of N schedules as
contradiction schedules, spread evenly over the indexes, the kinds going round-robin, so that each comes
at least five times from N = 300 on. N is 300 (`schedule.SCHEDULE_COUNT`), so 100 of them are contradiction
schedules, every third index. Two in every twenty of them plant a second kind in one manifest. The
pair is of kinds whose evidence is a manifest entry (`schedule.ENTRY_KINDS`), stops beside holds among
them, and is taken in one order and then in the other: the entries the controller receives carry the
evidence of the first kind before that of the second. A contradiction schedule
begins with a reachable prefix for its kinds, which leaves no launch authority for their runs
outstanding, and the injection; its remaining steps are drawn as any schedule's.

The quotas below are not met in every window by drawn steps alone, so a second part of the table
(`schedule.coverage`) begins seven of the other schedules of each 20 consecutive indexes, every second one
from the first, with a scenario, the four in turn: a long cut with two deaths of a worker and one of its
launcher, and an engine that ends while its node is cut off; a controller's death, a duplicated command, two
commands retried at once and reordered frames; a long cut, a lost last frame, an abort and a resume; and
three runs at once with a worker's death between a command's `begin` and its engine, then the
controller's. The rest of their steps are drawn too.

After each step the driver delivers, steps engines and polls launchers one transition at a time until
nothing is left to do, going on by itself to a timer due within a second, and asks J1 to J8 after every
transition. It asks J7 after each of the controller's commits too: one delivery can release several
frames, and the events one of them commits before the next holds the run are not committed under the
hold. An unrelated holder's take and release are on the tap as every other process's are, and after every
transition the run locks the tap has held must be those the kernel has held. The seed of a schedule is the first 8 bytes, big-endian, of the SHA-256 of `<base>:<index>`;
the same seed gives the same ids, transitions and catalogue. A failed schedule prints its base seed, its
index, the steps run and the command that replays it.

Two forms of a rule are kept as controls, each rejected because a correct run breaks it
(`test_dist_guards_oracle.py`): that no engine starts for a run once a contradiction about it is
committed (authority already delivered is not recalled; J1 bars only a new one), and that the drain
counts a dial the stop refuses as work (a stopped state would then never be quiescent).

### The drain

`ralphd.testing.distfake.drain` runs a reachable state of a schedule to quiescence. A state is what the
driver stands at after one of its transitions; a copy of it is made by replaying the schedule up to that
transition (`reach`). The drain lifts every fault (what a fault kept is delivered), starts a process that
is down, never an engine, and takes no operator command and no injection. It moves in this order, a move
only when none before it is left: the frames that wait at the controller, each `hello`, the frames that
wait at a worker, each link in send order; the controller's sends (a welcome with the resends, commands
and assignments that follow it at once, a retransmission, the dispatch of queued jobs); a worker's step on
a command, which handles one that arrived or looks for the answer of one it carries out, when that is due
or anything was written since its last look; a worker's other steps (an ingestion, the events a frame made
room for, a retransmission) and its dial; a launcher's answer to a worker, or its look; an engine's step;
the scan of a new link; and last the clocks, on to the next deadline that does anything. A delivered frame
is judged, recorded and acknowledged with its delivery; what else follows from it, or from a deadline,
waits for its place in the order. Every node the controller does not refuse is let through. Each move is a transition,
and J1 to J8 are asked after it.

The drain's controller records a node's [last contact](#links) only as a `hello` is admitted and as a link
ends. A heartbeat is no transition, nor is a timer, a worker's step or an answer that changes nothing, a reconnect
under the stop, or a reconnect of a refused installation whose run root holds what it did when it last
said `hello`. A retry the protocol has enabled counts. An engine that holds ends its hold when the clocks
reach the time its script gives. A state in which no such hold is left and a minute of the clocks does
nothing is quiescent. Quiescence at transition 400 passes, and a 401st transition fails the drain.

A quiescent state must be settled. Without a stop: every submitted run has a verdict of its latest epoch
or a hold, every bound command of an unheld run has its answer, every history, predecessor, position or
lock report a worker logged has its run held, no stop evidence was delivered and every node the
controller does not refuse has a welcomed link. A refused installation is owed no link and no first
assignment, and its worker's logged reports are not asked for; each assignment it has must have its
verdict or its run a hold. Under the stop: every worker and launcher is up and no engine its launcher
controls is alive; a detached one is not waited for, and commands may stay unanswered. Every cause J5
holds due by the drain's end must be committed.

### The schedule suite

`tests/component/distributed/test_dist_schedules_00.py` to `_49.py` run 300 schedules of 30 steps over the
two nodes and three runs, 6 schedules to a module (`ralphd.testing.distfake.batches`). Each drain of a schedule is
its own test item, 900 in all, named `test_drain[sNNN-last]`, `test_drain[sNNN-drawn1]` and
`test_drain[sNNN-drawn2]` for the schedule of index `NNN`. Each schedule asks J1 and J3 to J8 after every
transition, and J2 of the history as far as it goes after every transition and in full at each verdict.
An item records the CPU seconds of its run in the junit report (the property `cpu_seconds`), beside the
report's wall time.

It meets the drain contract three times: from its last state, and from two different earlier ones, drawn
from its initial state on, the states inside a step included. The two are drawn by the first 8 bytes,
big-endian, of the SHA-256 of `drains:<base>:<index>`, a stream apart from the one that draws the steps.

The `last` item runs the schedule, asking the oracles after every transition, and drains it where it
stands. A `drawn` item first runs the schedule without the oracles, to count its states (the `last` item
judges that run), then reaches its drawn state by a replay that asks them after every transition, and drains
it there. No drain stands for another.

A failure prints the base seed, the index, the state it was drained from, the states drawn, the steps run
and the command that replays it. The test id in that command names the schedule and the drain, and runs
that one item; `RALPHD_DIST_SCHEDULE=<base>:<index>` in front of it gives the item the base seed it failed
at. `RALPHD_DIST_SEED=<base>` runs the whole suite from another base seed.

### The exhaustive drain set

`tests/e2e/test_dist_drain_states_*.py`, which only the full matrix's extended shards run, drain 20 of the 300
schedules from every state each visits: schedule 0 and the contradiction schedules of ordinals 0 to 18,
which plant every one of the 19 injected kinds. A state is every transition from the initial one to the
last. No drain stands for another: each is the drain contract above, made by the run that reached the state
(the last one) or by a replay of its own.

A schedule's states are shared among its items (`batches.EXHAUSTIVE`), three items to a module. An item runs
its schedule, which counts the states, and takes every `K`-th one from its own place among the `K` items,
so the items cover each state once whatever the count is. Each item carries a timeout of 600 s. A failure is
reported as a gate item's is, with the item's test id in the replay command; `RALPHD_DIST_SEED=<base>` runs the
items at another base seed.

### The coverage quotas

`tests/component/distributed/test_dist_schedules_windows_0.py` and `_1.py` replay the same 300 schedules
without drains, in 15 windows of 20 consecutive indexes however the drains are cut into items, one test each, named
`test_schedule_quotas[windowNN]` (`ralphd.testing.distfake.quotas`). What a schedule shows is read from
what happened after each of its transitions (the tap, the frames the proxy lost, the catalogue), never from
the steps it drew. A replay asks no oracle: the gate's items ask them of every one of these schedules. In each
window:

| Schedules | each of which shows |
|---|---|
| 4 | a cut that stands past a heartbeat deadline; a controller's death with an assignment that has no verdict; a worker's death while an engine of its node lives; a bound command asked again |
| 2 | a launcher's death; a data frame delivered more often than sent; a numbered frame delivered after a later one of its link; a last frame lost on a link and recovered by the sender's timer; two commands asked again at once; a verdict committed over a link accepted after its engine ended; a resume; an abort |
| 1 | a controller's death with a command unanswered whose worker logs it `unfinished`; a controller's death under a hold or the stop |
| 1 | beyond the control-plane spikes' bounds: three runs with no verdict at once, two deaths of one process, five links to one node, three events in an epoch, two command ids retried at once |

A window also fails when a planting of the fixed table does not take place in it, and when evidence a
schedule planted has not raised a cause its kind requires by the end of its step
(`injections.unraised`), a controller's death in the delivery included. Precedence is all that excuses one:
a hold told in a manifest that proves a stop, of which the stop alone commits, and a `hello` sent under a
stop that already stood, which the controller refuses unread. Evidence in a frame is judged under the stop
too and owes its cause there. A replay makes the window that holds the index run that schedule alone and
skips only its quota check.

### Installations and provisioning

A worker's installation is one random identity, written twice as `{"identity": ...}`: in
`installation.json` in its state directory and in the run-root marker, `<run root>/.installation`.
`python -m ralphd.dist.worker [--init | identity | join [--rotate]] <config>` reads one JSON object: `node` (the node name),
`controller_url` (`ws://` or `wss://`), `state_dir`, `run_root` and `launcher_socket` (absolute paths),
`heartbeat_interval`, `heartbeat_deadline`, `backoff_base`, `backoff_ceiling` (at least the base) and
`retransmit_interval` (whole seconds) and, optionally, `ca_file` (a PEM file of certificates, for a
`wss://` `controller_url` only) and `read_threads` (the threads of [the worker's reading](#the-workers-reading),
4 when left out). A configuration that cannot be used, including a `ca_file` that cannot be
loaded at an ordinary start, exits 2. A refusal prints `worker: <reason>: <detail>` on standard error and exits 1.

`--init` is the only path that creates an installation. If the state directory or the marker exists it
is refused `already_initialised` and creates nothing. Otherwise it creates the state directory, mode
`0700` (and every directory it has to make, the run root among them), then the identity file and the marker, mode `0600`, each exclusively and synced with the
directory that names it, making the run root when it is absent, and prints the identity. A creation cut
short leaves what it wrote: a start refuses it `installation_missing` and `--init`
`already_initialised`. It also makes the format marks of the two directories, each before the identity
it stands beside, so that a directory that holds one holds its mark
(see [Format marks and the refusal of an undrained a1 directory](#format-marks-and-the-refusal-of-an-undrained-a1-directory)).

An ordinary start only reads them. It refuses `installation_missing` when either identity is absent or
cannot be read, `installation_mismatch` when the two differ, and `installation_inconsistent` when no
catalogue is bound and any record, log or evidence entry exists. The binding is `binding.json` in the
state directory, `catalogue` (`null` until the first welcome) and `generation`; with no file, or a `null`
catalogue, nothing is bound, and a binding that cannot be read is `installation_inconsistent`. The
entries are whatever the directories `assignments`, `commands`, `evidence`, `events`, `watermarks` and `sources` of
the state directory hold, the temporary file of a cut-short write apart; one of those that cannot be
listed counts as holding one. A refused start creates and sends nothing. A start that passes goes on
as the worker's start below says.

One worker runs per state directory (`worker_locked`): before it reads anything a start takes an
exclusive `flock` on the state directory itself and holds it for the life of the process, so the kernel
frees it when the process dies. A second start is refused `worker_locked`.

**`identity`.** `python -m ralphd.dist.worker identity <config>` prints one JSON object with what the
`register` verb of [the admin interface](#the-admin-interface) takes: `node`, `identity` and `public_key`, the current
[node key](#node-keys)'s, or else the candidate's, which it makes and stores if there is none. It dials
nothing. It passes the checks of an ordinary start under the same lock, so beside a running worker it
is `worker_locked`; an a1 state directory is marked by it if drained and else refused
`upgrade_needs_drain` with nothing changed. A key file it cannot read is `installation_inconsistent`,
and no key is made in its place.

**First binding.** An installation is bound by its first welcome. Until then its `hello` names no
catalogue and is admitted only from a registered name and identity with an empty manifest. The binding is
one atomic record replacement, so what a worker says after dying in the middle of it depends on how far
that came:

| The worker dies | Its next `hello` |
|---|---|
| before the record is renamed into place, or before the welcome reaches it | unbound, admitted as the first one was |
| after the rename, before the directory is synced | bound: the next start finds the record and syncs the directory before it dials. Only a crash of the host can lose the rename, and the worker is then unbound, as in the first row |
| after the directory is synced | bound |

In the first two rows it had applied and answered nothing, and what was handed to it is resent once its
next `hello` is admitted. A write that fails without the worker dying ends the link and leaves the same
two states: the next dial syncs the state directory before it connects, so no `hello` names a binding
that is not durable.

**Another identity under a name.** A registered name keeps its identity. A `hello` that names it with
another one is refused `identity_mismatch` whatever its attempt, its manifest is not read as evidence
and the node's live link stays (`impostor_refused`). So a replacement provisioned by `--init` under an
old name is refused both at `register` (`node_registered`) and at its hello, and takes over none of the
old installation's assignments, positions, bindings or evidence.

### Node keys

A node's key is an Ed25519 key. **The private key stays on the worker**: in a 0600 file of its state
directory, `{"private_key": <64 hex>}`, `node_key.json` for the current key and
`node_key_candidate.json` for a candidate, each replaced whole as every record is
(`ralphd.dist.worker.keys`). It is never sent, logged or put in an error: a key file that cannot be read
is reported by its path and a reason code, and nothing from it.

The controller takes and keeps public keys alone (`ralphd.dist.controller.node_keys`): 64 lowercase
hexadecimal characters that encode a point of the curve (RFC 8032, 5.1.3) which is not of small order,
since against such a key a signature can be made without a private key. **A key's id is the SHA-256 of
its public key**, of the 32 bytes, in hexadecimal.

A signature, 128 hexadecimal characters, covers one canonical JSON object
(`ralphd.dist.protocol.signing`):

| Member | Holds |
|---|---|
| `domain` | the label: `ralphd.dist/proof` for `proof`, `ralphd.dist/enrol` for `enrol` |
| `version` | the protocol version |
| `catalogue` | the catalogue id the challenge gave |
| `random` | the challenge's random bytes, as the frame carries them |
| `stage1_sha256` | the SHA-256 of the exact text of the stage 1 frame, as sent |
| `public_key` | for `enrol` alone, the public key being enrolled |

So a signature made for one frame, catalogue, challenge or opening verifies for no other.

### Format marks and the refusal of an undrained a1 directory

The state directory and the run root each hold a format mark of their own, the record `{"format":2}`:
`format.json` in the state directory and `.format.json` in the run root, where no run id starts with a
dot. A fresh `--init` makes both with the directories. A run root that a launcher already keeps records
in (`<run root>/.launcher`) gets no mark from `--init`: that is left to the launcher's own check, as is a
mark that is there already.

A directory whose mark is b1's is checked by the process that keeps it before it reconciles anything,
each on the evidence it can reach:

| Process | Checks | Refuses while |
|---|---|---|
| worker | the assignment records of its state directory | one is neither `finished` nor `never_started` |
| launcher | the states of its run root, before it raises its generation | one is `starting`, `live` or `ambiguous` |

A record that cannot be read, or assignment records that cannot be listed, refuse the start too. A command
log without its answer (`unfinished`) and a launcher effect without its end (`uncertain`) can remain
beside a settled run and are no reason to refuse. The refusal is `upgrade_needs_drain` in both processes:
it exits 1, names each cause (`assignment <id> of run <run> is <state>`) and gives the order of
[the upgrade from b1](#the-upgrade-from-b1). A refused start changes nothing in the directory, so b1 starts
again over the same files.

#### The value of a format mark

A worker and a launcher read the value of their directory's mark (`format_value_read`) and judges it before it syncs or writes anything in
that directory: the worker at its start and in `identity`, `join` and `join --rotate`, each before it dials;
the launcher before it raises its generation. b1 judged a mark by its existence alone.

| The mark | What the process does |
|---|---|
| `{"format":3}` | syncs the mark and its directory, then goes on |
| `{"format":2}`, b1's | runs b1's own drain check, the table above. A drained directory gets `{"format":3}`; any other is refused `upgrade_needs_drain` |
| none | refuses `format_mark_missing`, whatever the directory holds: it is a1's, and b1's version upgrades it first |
| a greater `format` | refuses `format_mark_newer` |
| anything else, and one that can't be looked at, opened, read, synced or closed | refuses `format_mark_unreadable` |

A refusal changes nothing in the directory. A launcher judges the mark under its lock. Where the lock's
file is not there yet it judges first, the sync of the mark and the drain check included, and makes the
file only then: under a temporary name, with the lock already held, and only where no other launcher has
made it meanwhile. Otherwise it judges anew under that file's lock. A new mark replaces the old one
atomically; where a step fails before the rename the old one stays, and where the sync of the directory
fails after it the process does not go on: the next one syncs the mark before it goes by it, and a power
loss in between leaves b1's mark, which is upgraded again. A drain check that can't list or read the
records cannot show the directory drained, and is refused the same way, and so is one whose sync of the
settled records fails: a power loss could take them back. What the worker finds in its state directory
beside the mark it makes durable once the mark is judged.

The refusal of b1's undrained directory gives the order of the upgrade: submit nothing more and drain with
b1 running, since only its processes can finish their work; stop all of b1's processes, controller,
workers and launchers, keep them from starting again and see that none is left; upgrade the controller
first, with every worker and launcher still stopped; and upgrade no state directory or run root until the
controller has passed its drain check and finished the upgrade, which includes `identity`, `join` and
`join --rotate` over an existing state directory. A controller that refused `upgrade_needs_drain` has
upgraded nothing, and b1 may run again to finish the drain. A controller that has finished its upgrade
owes no result from a machine whose worker or launcher refuses: end its remaining engines by hand, keep
the old directories out of use, and remove its old registration with `remove_node` before reusing the
name, which gives up resume of its old runs; then set up a new installation with a new state directory and
run root, by `register` or by `join` with a newly issued token.

An empty run root has no mark either, and the launcher refuses it: the worker's `--init` marks it. A run
root that is not there at all the launcher makes, never without its mark: it makes the
directory as `.<name>.tmp` beside it, puts the mark in, syncs both, gives it its name only where nothing
has that name, and syncs the name before it goes on. A start that ends in between leaves no run root, or
one with its mark, and the next start uses what is left under the temporary name again. A finished
record of b1's needs nothing more, and nothing else in a directory is rewritten by the change of its mark.

### The worker's records

`ralphd.dist.worker.records.WorkerRecords` is the only writer of what a worker records about work. A
write is durable when it returns, and one that finds its record already there syncs its directory again
before it says so. A restarted worker syncs what it finds before it relies on it. No record is deleted.

| Under the state directory | Holds |
|---|---|
| `format.json` | the directory's format mark |
| `binding.json` | the bound catalogue id and the highest generation seen; a binding never changes to another catalogue, and the generation a frame carries is kept with the write the frame causes |
| `attempt.json` | the connection attempt number, incremented durably before each dial |
| `assignments/<h>.json` | one assignment record (`<h>`: SHA-256 of the assignment id): the frame's tuple and payload, the state, its completion tuple and the reason of a never-started one |
| `commands/<h>.key`, `commands/<h>.json` | (`<h>`: SHA-256 of the command id) the id with its run and assignment, written first; then its log, `begin`, `done` or `unfinished`, with the full binding, its principal included, and, for `done`, the answer, result and evidence source |
| `evidence/<id>.json` | one observation, ids from 1 and never reused, marked acknowledged by its `evidence_ack` |
| `events/<r>.<epoch>.jsonl` | (`<r>`: SHA-256 of the run id) the event buffer: one line per event with its seq, source device and inode, start and end offsets, line hash and verified chain |
| `watermarks/<r>.<epoch>.json` | the position the controller committed for that run and epoch |
| `sources/<r>.<epoch>.json` | the device and inode of that run and epoch's event source as first read; it never changes |

An assignment record says in `history` whether its engine records the run's history: every assignment
first recorded by this version does, and a record without the member is a1's and keeps saying so when it is
rewritten. The worker's `start` to the launcher and the engine's launch argument carry `history: true` for
such an assignment, and the fake engine then writes its history. A command log or evidence entry without a
principal is a1's and is read as `null`.

An assignment record moves `pending` → `live` → `finished`, `pending` → `finished` (an exit seen before
`live`) or `pending` → `never_started`, and never back: `finished` and `never_started` hold their tuple
for good, and the same frame again returns the record as it stands. A command log moves `begin` → `done`
or `unfinished`; a negative answer is written `done` without a `begin`. A write that would change a
record otherwise is refused and leaves it as it stands.

Every record but the buffer is replaced whole. The buffer is appended to, one fsync per event; an append
that makes the file anew syncs the events directory too. A torn
last line was never sent: it is dropped, and reading of the source resumes at the previous record's end
offset. A position the controller committed moves the watermark, never down, and the buffered events
strictly below it are trimmed: the event at the watermark stays, and so does the buffer's last record,
even below the watermark.

A buffer file of at most 64 KiB is trimmed by the ack that moves the watermark. A longer one is trimmed
later, by a task of its own that the ack does not wait for, once at least half of the file's bytes lie
below the watermark, or every event but the last does; then a torn line after the last one goes too. So a
long file may hold events below the watermark: up to about half of it, more while a trim runs and after one
that a failed step stopped. None of them gets a new `events` frame; a frame that already has its number is
sent again as it was until its link ack. The task works in steps of at most 128 KiB, or 256 KiB where it
takes that to get to the end of a line or a longer line was appended meanwhile, and between two of them
other writes and a scan take their turn.

Neither appends nor later positions put a trim off. It reads on from the front of the file and asks after
each step whether what it has read below the watermark is enough, where half means half of the file as it
was when it started reading. If so it removes what it has read, also where the watermark is further on by
then. It first judges, as a read does, each line it is going to remove, also one that was read before the
trim was due. It then copies the rest into a new file, up to the end of the old one, and judges each of
these lines too, and that a torn line after them is one still. An event that is appended during the copy
goes to the old file as ever and is copied like the others; but before it is written, at least as many
bytes of what the file already holds are copied on as it adds, in whole lines, each judged, at most
256 KiB at one turn. So what is left to copy does not grow, whatever the length and number of the events,
and other writes and the trim itself get turns between those turns. Where that reaches the end of the
file, the new file takes the buffer's place before the event is written. A damaged line, the last one
included, stops the trim, which changes nothing, and the buffer is found unreadable, as it is where the
file is not as long as what was appended to it: so the last event that can be read is never trimmed away.
The last line it copies it compares whole with the last record it holds of the buffer: one that differs,
also with the same seq, is a damaged line.
Where an append meets such a line, or fails to read the buffer, on the way, it is refused and writes
nothing. It judges each line as the file holds it by then: one that the trim had only begun to read it reads
again from its start, and one that was judged but is not all in the new file, as a line that takes several
turns, it compares whole with the file. No turn, of an append or of the trim, writes to the new file what
only an earlier turn has read: it reads that again and compares, so a damage since then stops the trim. And
an append writes nothing to the new file while it has only begun a line, so a failure there does not let it
pass over what it has read. The new file is synced piece by piece and put in the buffer's place with one
rename and a sync of the directory, so a reader sees the old file or the new one.

Once that is done it looks at the watermark again and goes on where another trim is due: by the same rule,
or where what is left is at most 64 KiB. A trim that stopped short of the watermark is besides followed by
one up to where the watermark was then; positions committed since do not make another one due, so what all
trims of a backlog read and write stays in proportion to it. A trim that a failed step stops is started
again by the next committed position. A failure on the new file leaves the buffer as it was; after one on
the buffer it is recovered first.

A process that ends during a trim leaves the old file or the new one, and may leave the temporary file of
the new one, which no reader takes for a buffer. The worker's start removes those of buffers, and no other
temporary file, once it holds the state directory's lock and the format is admitted and before it does
anything else. Opening the records, `identity` and `join` remove nothing.

Of each buffer memory holds the seq of its first line, its last record, its length and whether a torn line
ends it, so the last buffered event, where reading of the source resumes, is what a completion counts and
bounds a committed position, is known without reading the file. These are held only while the file and its
directory are durably as they say. At the first use after a start, after a failed write or sync, after a
read found the buffer unreadable, and at an append over a torn line, the file is read whole and it and its
directory are synced before anything is appended, advertised or sent on top of it. What was held goes
before that begins, so a step of it that fails ends that use, and the next one, whichever it is, starts
over. An append looks at the events directory before it reads or changes the buffer, so a look that fails
there leaves the file as it was; after one, or after a listing of the directory that failed, every buffer
is recovered before its next use. A look at the buffer's file that fails refuses the append too: the file
keeps its bytes, but for a torn last line that the append may already have dropped. Each buffer is recovered by itself, also after the events directory was once not
there, so one that cannot be read ends the uses of that buffer and takes no other buffer out of use. It
still costs more than its own run: it fails any scan and holds every outcome back (below). Events are sent
by reading the file forward, once over a link and from its front again after the buffer was recovered, each
line judged when it is read. Judged lines are kept only for a file of at most 64 KiB.

Memory holds a few facts per assignment record (its assignment, run, epoch and whether it is
`pending`), read from disk when the process starts and changed only once a write is durable. They say
where to look: a decision that rests on a record reads that one record, so that the admission of a
command, the checks of an `assignment` frame and of a committed position and a launch retry read, beside
records that are owed a new reading, none of a run they are not about. After a failed write or sync of a
record the file is read again, and it and its directory are made durable before anything is decided by what
it says, the refusal of a move included. A move to `live` or a completion tuple that is owed is made durable
by making that move again, or by the syncs of a scan; until then only the run and epoch of a record that was
durably there before the move are rested on. A directory whose creation was not confirmed is made durable
before the next write in it. What is owed after a failed write or sync goes only with the syncs that make it
durable, run after the file was read again, or with a later write that is durable itself: while the
directory is not there nothing can be synced, so it stays owed, and a `hello` is allowed all the same. That
last reading is the one that counts: where it fails, or the record reads otherwise than it did a moment
before, the use fails and no command begins, no outcome is reported and nothing is written over the record.
The worker deletes no record. One that is found not there, or that cannot be read, has no facts any more: it
is looked for at each use of its run, or of any run where its run is not known, and what is found in its
place is read and made durable, file and directory, before anything rests on it. A directory that is found
not there, at the start or later, has every file in it read and synced, and then itself, before anything in
it is used again or it counts as holding nothing; of the event buffers, each is read and synced by itself
before it is used. After a failed read, write or sync of a watermark, an event source, or a command's log or
key, that file is read again, and it and its directory are synced, before the next use of it, a `hello`
included. No step that writes a record writes over a file that it failed to read, also where it read it well
after that. Where the look at a directory, a watermark, the binding or a buffer fails, the use fails like
one whose read failed, nothing is written or sent on it and what is owed stays owed.

Memory also holds, of each evidence entry, its kind, whether it is acknowledged and a digest of its kind and
body, of a report of unavailable history the assignment it names, and with them the highest id seen, read
from disk when the process starts and changed only once a write is durable. A new entry, an `evidence_ack`
and a refusal read no other entry beside those that are owed a new reading, and a lost history only the
report its assignment has, so their cost does not grow with the acknowledged ones: a refusal that was logged
before is found by its digest and is not logged again, acknowledged or not, and only the unacked entries
that are to be sent are read. An entry that is not acknowledged can be read only when its body can,
whichever use reads it but the recording of its `evidence_ack`; the body of an acknowledged one is never
sent again and is not judged. After a failed write or sync of an entry, and for one found not there or in a
directory not yet made durable, the file is read again and made durable, as for a record above, before the
next id is taken, any entry is written or anything of the log is sent; while it cannot be read, none of
these is done. Where nothing is at its path, the sync of the directory is all that is owed of it: an entry
that turns up there later is read and made durable like any the worker does not know. An entry that was
durable and became unreadable keeps its id. It does not stop the link from logging and sending the report of
a lost history, where the process had read the entry well and it is not that report itself; but no refusal
is logged, and neither a `hello` nor a look of the ingestor sends anything of the log, until the entry has
been read again and made durable, or its `evidence_ack` was recorded. It is found by the next use of it, and
at the latest by the next `hello`, which reads every entry (below for a scan that fails before it). After an
evidence directory could not be listed, or held anything else, nothing is logged or sent until it has been
listed again.

One serializer (`ralphd.dist.worker.serializer`) carries every write. A scan holds it from its first
query until its hello is sent: only the scan's own observations are appended meanwhile, and every other
write waits, then runs in the order it was asked.

A record that cannot be read is never defaulted. A command whose log is torn, or does not fit its key,
is an `unreadable` entry, which the controller holds `command_unproven`. An unreadable assignment
record, evidence entry, watermark or event source, a command that cannot be named, a buffer line before the last that
cannot be read, and a directory that cannot be listed or holds anything else, fail the scan.

An event buffer, assignment record or evidence entry that becomes unreadable while the worker runs is
found by the next read of it, also where the look at its directory fails before the file is read. A line
of a buffer is read when its event is sent. The whole file is read when it is trimmed, which one of more
than 64 KiB is only once its trim is due, and at the first use of which memory holds nothing. An
assignment record is read by every use that rests on it, each new `events` frame of its run and epoch and
its `finished` report among them, by the first sending of events on a link, and by each look of the
ingestor while the record is `pending` or `live` or its tuple is still to be made durable. An
unacknowledged evidence entry
is read when the log's entries are sent; an acknowledged one by a refusal of the same observation. A `hello`
reads them all, so each is found by the next one at the latest, but where its scan fails before it comes to
it: a later one reads it then, and no link is welcomed before a scan has read them all. From the moment one
is found until it has been read well again no outcome is reported: no `finished` frame is handed to the
link, of that run or any other, and a `hello` fails its scan. One that was already numbered and is not yet
link-acked is not sent again either, at an interval or for a `nack`: it keeps its number and goes out again
with the same bytes once all reads well. If it was lost on its way, the controller applies the frames behind
it only then. An event buffer in which a look, a read, a write or a sync failed holds outcomes back in the
same way until it has been recovered. What was found is read again, and such a buffer recovered, before each
report and each repeat of one, at the latest after a retransmission interval, and a read that finds nothing
at its path ends the hold too. A torn last line of a buffer and an unreadable command entry that can be
named hold nothing back.

### The launcher

`ralphd.dist.launcher` is the one process on a node that starts engines; an engine is never the
worker's child. `python -m ralphd.dist.launcher <config>` reads one JSON object: `socket` and
`run_root` (absolute paths), `engine_command` (the argument list an engine is started with) and
`launch_timeout` (whole seconds).

The launcher holds a `flock` on `<run root>/.launcher.lock` for its life, and makes that file with its
lock held, once the run root's [format mark](#the-value-of-a-format-mark) lets it; a second launcher of the
run root exits `launcher_locked`. It keeps one durable record per assignment id under
`<run root>/.launcher/state/` (assignment, run, epoch, state, reason, confirmed and, once `exited`,
outcome, evidence and mark), and the run dir of a run is `<run root>/<run id>`. It reads the installation's identity from the run-root marker,
`<run root>/.installation`, and hands it to each engine it starts.

The first request on a connection is `root`: the worker names its run root's device, inode and marker.
The launcher answers with its own three, or refuses `launcher_mismatch` when they differ and
`marker_missing` when its run root has no marker. The worker compares the answer with its own, and on
any difference closes the connection having sent nothing else (`run_root_binding`).

The worker speaks to it over its Unix socket (mode `0600`), one JSON object per line each way. The wire
has a version, 3, which every request and every answer says as `version`, `root` and refusals included.
The launcher refuses a line without it, or with another, as `bad_request`, and does nothing else with it;
a worker takes an answer without it, or with another, for none: it closes the connection, sends nothing
more on it and says a failed scan. So neither b1's launcher under a newer worker nor b1's worker beside a
newer launcher starts an engine. It gives no protection against b1's worker and b1's launcher started
together. The requests are `start`, `cancel`, `stop`, `query` or `commit` for one assignment id, each
idempotent. A reply carries the
assignment's state: `none` (no record), `starting`, `live`, `exited`, `cancelled`, `refused`,
`ambiguous`, or `unreadable` for a record that cannot be read, which is never written over. A reply
about an `exited` assignment also carries its outcome, evidence (`child` or `record`) and the exit
record's final mark, `null` when there is none. A `cancel` or `stop` reply also carries `effect` and
`acting` (both `null` for an `unreadable` state), and the request of a fenced copy's stop says
`stop_timeout_seconds`, the seconds its engine is given to end ([the kill](#the-stop-of-a-fenced-copy)). The launcher handles one request at a time, each to its end, the
spawn included.

A `query` reply always has those three fields (`null` unless `exited`) and the run's lock: `lock`,
`free` or `held`, and `holder`, the assignment id, epoch and run-root marker of the run dir's identity
record when that record's process (pid and start time) holds the lock itself, else `null`. A process
that runs on after it gave the lock up is not its holder.
The lock is read inside the same one-at-a-time order as every decision, so a reading never shows the
launcher's own lock of a decision. This is how the worker reads locks.

Before it answers anything, a starting launcher checks a run root that has no format mark
([Format marks and the refusal of an undrained a1 directory](#format-marks-and-the-refusal-of-an-undrained-a1-directory)),
raises its generation by one
(`<run root>/.launcher/generation.json`), begins with an empty request queue (the queue is in memory
only) and reconciles what the launchers before it left:

| Found | The run's lock and records | Settled as |
|---|---|---|
| `starting` or `live` | the process of the assignment's own identity record holds the lock | `live` |
| `starting` or `live` | the launcher takes the lock and the id's exit record is there | `exited` (`record`) |
| `starting` or `live` | anything else | `ambiguous` |
| `none`, with a `begin` effect alone | the launcher takes the lock | `cancelled` (effect `cancelled`) |
| `none`, with a `begin` effect alone | another holds it | `ambiguous` (effect `uncertain`) |

A record that cannot be read is left as it is, and nothing is decided beside it. An unreadable
generation refuses the start (`generation_unreadable`), and a write or a lock that fails during it
stops the launcher before it serves.

A start settles only what is under its own run root (`launcher_scoped`). Each node's launcher keeps its
records, engines and requests to itself, so one node's launcher dying or restarting changes nothing on
another node: the other's engines keep their child status, its records and open requests stay as they
were, and no run of it is held.

A recorded state is not decided again, and nothing spawns twice. What a request does at each state:

| State | `start` | `cancel` or `stop` |
|---|---|---|
| `none` | lock taken → `starting`, lock released, engine spawned; unusable payload → `refused` (`invalid_payload`); not taken → `ambiguous` (`lock_held`) | lock taken → `cancelled`; not taken → `ambiguous` (`lock_held`) |
| `starting` | no second spawn | not acted on: `not_acted`, with no `begin`; a numbered start with no process is cancelled |
| `live` | the state; nothing spawns | the engine is signalled |
| `exited` | its outcome | its outcome |
| `cancelled` | the state; nothing spawns | the state |
| `refused` | the state; nothing spawns | the state |
| `ambiguous` | the state; nothing spawns | the state |

A never-started decision (`cancelled`, `refused`) holds the run's lock until its record is durable,
so no engine can appear while it is being made. Its record is written twice under that lock: first
unconfirmed, then, only once that write is durable, confirmed. An unconfirmed record is no state: it
reads as `none`, also to a launcher that starts later and finds it, and the next request decides
again, taking the lock first (`ambiguous`, `lock_held`, when another holds it). A payload is usable when it is one JSON object the
codec decodes and its launch argument fits in one argument of a process. A spawn that fails is
`ambiguous` (`spawn_failed`); of a numbered start it is `refused` (`spawn_failed`), see
[numbered starts](#numbered-starts).

#### Numbered starts

A start that belongs to a [request](#the-authority-directory) of the worker takes two steps. Only a
launcher made to take such starts does so (its constructor's `numbered_starts`), and no process of the
product makes one or sends one yet: elsewhere a numbered `start` and a `commit` are `bad_request`, and
such a launcher refuses a `start` without a number the same way.

* `start` also says the request `number` and `stop_timeout_seconds`. It **arms** the request and starts no
  engine.
* `commit` says the epoch and the number. It starts the engine of an armed request whose permit is
  `committed` and that nothing bars (the spawn, below); a second `commit` starts nothing.

The reply to either is `ok`, `state`, `reason`, `number` and `armed`, which is `true` while the request of
that number waits for its `commit`; an `exited` state also carries its outcome, evidence and mark. The
same `start` sent again says how far its request is.

The launcher compares the number with the assignment's permit before each step: as it takes the request,
before it writes `starting`, before it signals a lower epoch, as it arms, before it refuses a payload and
before the spawn [`request_bound`]. Whatever else a step needs is read before that, so nothing comes between
the comparison and the step. For a signal the launcher identifies the process first, then takes the
authority lock, compares, and holds the lock until the signal is sent, so no worker replaces the permit in
between. It compares once more as the last thing before any answer, a refusal and the answer to a `start`
sent again included. A request that is not the current one ends there, whether it was replaced before it
arrived or while the launcher carried it out: no step, no record and no answer. The connection goes on with
the requests after it, and the `number` of an answer says which request it is to, so whoever replaces a
request waits no longer for an answer to the older one. A permit that is absent, `revoked` or damaged makes
no request current. A permit that cannot be read decides nothing: the request is `io_error`, and a waiting
start is looked at again once per stop timeout.

`start` writes `starting`, with the number and the stop timeout, which the record keeps in every later
state, over a launcher's restart too. A `start` with a newer number takes over a `starting` record that has
no engine of this launcher, and what waited for the older number is let go. The launcher then sends
`SIGKILL` to every engine of a lower epoch of the run that it knows: its own children, and the process that
holds the run's lock where the run dir's identity record names it. The request is armed once none of its
lower children runs and it can take the run's lock. A payload that no engine can be handed is then `refused`
(`invalid_payload`). Nothing waits for this inside a request: the reply says `armed` `false`, the launcher
looks with its other looks, and every other request is served meanwhile. A holder of the lock that nothing
identifies is not signalled, only waited for. The stop timeout runs only from a signal that was sent. While
none was, because there is no identified process or sending to it failed, the reply has no `reason` and each
look tries to send one. When the lower epoch is not gone a stop timeout after a sent signal, the reply says
`reason` `predecessor_alive`, and the request tries again, the signal included, once per stop timeout, until
it is armed or no longer current. A try whose signal is not sent keeps that pace and the `reason`. A try
that sends no signal compares the number too, once per stop timeout, so a revoked or replaced request stops
waiting while the lock is still held.

What is armed or waiting is kept in the launcher's memory only. A launcher that starts again has none of
it: a `commit` starts nothing, and the `starting` record is settled like any other.

**The spawn.** The launcher holds the [authority lock](#the-authority-directory) from its last check until process
creation has returned. A refusal is therefore either stored before the check, and nothing starts, or it is
stored after the process exists, and then there is a process to stop. Under the lock it looks, in this
order:

1. at the permit, which has to be the request's and `committed`;
2. at everything in the authority directory that can bar the assignment [`spawn_checks_refusals`]: the
   retirement, its refusals (also one written beside another), the run's fence and the floor, each stored
   or really absent. A name that is known is looked at by its name; the others are listed under the lock,
   so a listing that misses a file that is being replaced proves nothing.

Then it writes the permit `consumed`, durably, and only then creates the process
[`permit_consumed_once`]. It waits for no run's lock and no answer while it holds the authority lock.

| At the `commit` | What follows |
|---|---|
| something bars the assignment | as for a `revoked` permit: no process, no record, no answer |
| a file that could bar it cannot be read, or is damaged | `io_error`: no process, the file stays, the start stays armed |
| the permit cannot be written | `io_error`: no process. Where the permit reads as before, the start stays armed and a later `commit` starts it |
| the new permit can be read but its directory not synced | `io_error`: no process, and nothing rests on the new state until it is durable. The next look that can sync it (a `commit`, or the launcher's own once per stop timeout) ends the assignment `refused` (`spawn_failed`): no process was made, and none can be |
| the process cannot be created | the assignment ends `refused` (`spawn_failed`) |

The `refused` end is a never-started decision like any other, made under the run's lock; while another
holds that lock, or the record cannot be written, the launcher tries again. After a launcher's death a
`consumed` permit does not tell whether a process was made, and no later launcher makes one of it.

A `starting` assignment is `live` once the run dir's identity record matches the spawn: the child's
pid and start time, the assignment id, epoch and run-root marker it was handed, and its launch
argument. A child that ends before that is `ambiguous` (`identity_unmatched`), unless its `waitpid`
status is a clean exit, the id's exit record is there and the launcher can take the run's lock: the
run completed, and the assignment is `exited`. Without a match within `launch_timeout` it is
`ambiguous` (`launch_timeout`). A match or an end that the launcher first sees once the timeout has
passed is too late, a completed run's too: nothing shows it was there in time. The launcher kills
nothing.

An end is proven by one of two kinds of evidence, each with the run's lock taken by the launcher:

| Evidence | The engine | Proven by | Outcome |
|---|---|---|---|
| `child` | spawned by this launcher and matched | its `waitpid` status | the exit record's; with none `failed`, or `aborted` for a death by signal when this launcher signalled the assignment, or an effect record shows that one did (`signal_proves_abort`) |
| `record` | adopted: `live`, spawned by an earlier launcher | its exit record | the exit record's |

Otherwise the assignment is `ambiguous`: `lock_held` (another holds the lock), `no_exit_record` (an
adopted engine left none), `identity_replaced` (the identity record is no longer of this assignment,
epoch and run root),
`identity_unreadable` or `effect_unreadable`. An adopted engine that is running and holds its lock
stays `live`.

A `cancel` or `stop` has one effect per command id, kept in a record under
`<run root>/.launcher/effects/` (assignment, run, epoch, command, effect, acting) and durable before
the reply. An id that acts writes `begin` before it does, and its effect after; the first such id is
the assignment's only acting id. Ids are handled one at a time.

| Effect | When |
|---|---|
| `cancelled` | the id made the never-started decision |
| `signalled` | the id sent the `live` engine `SIGTERM` |
| `none` | another id acts (`acting` names it), or the assignment had already ended (`acting` is `null` when no id acted) |
| `not_acted` | the request came at `starting`; written alone, with no `begin` |
| `uncertain` | the lock was held at `none`; the engine's process was not shown to be the one; a `begin` with no effect whose assignment has no live engine; or the assignment's effect records cannot be read (but see below for an engine this launcher signalled) |

The signal goes through a pidfd of the identity record's pid, after the process is seen to have the
identity's start time, so a pid that another process now holds is never signalled. A child of this
launcher must also be the pid it spawned. An id never acts twice: a retry reads its record and
repeats the effect. A `begin` without its effect (a crash in between) is no stop
[`unfinished_stop_goes_on`]: while the engine of a `live` assignment is shown to be the one, it is
signalled again under the same id, and `signalled` is recorded; of any other it reads as `uncertain`. At
`none`, where nothing was acted on, the retry finishes the never-started decision under the lock. An unreadable effect record is never written over, and while
one stands no id acts on the assignment. An id stays with the run and epoch of its effect records:
another is refused `assignment_mismatch`.

An effect whose write failed is not answered with, but for one: **an effect that happened is recorded as
having happened**. Where a signal was sent and writing `signalled` fails, that request is `io_error`, the
launcher keeps the record in memory, answers with it, writes it at its next look or request, and reports
`aborted` for a child of its own that ends by the signal. Where the effect records cannot be read after a
signal, the launcher keeps in memory that it sent it: it does not send `SIGTERM` again, and records it at
the first look or request that can read them. A request that cannot read them for an I/O error is `io_error`
then, not `uncertain`. A launcher that dies first leaves what the disk holds: a `begin` whose engine still
runs is signalled again, and one whose engine is gone proves no signal.

A launcher that starts sends `SIGTERM` again to each `live` engine that an earlier one had set out to stop,
by an effect of `begin` or `signalled`, without waiting for a request. Where the assignment's state record
or one of its effect records cannot be read then, or cannot be synced, they are looked at again once per
default stop timeout, 30 seconds, and nothing is signalled for them until they read and are durable.

A numbered start that has no process, waiting or armed, is cancelled for good by a `cancel` or `stop`
(`cancelled`), once the run's lock can be taken; until then the reply is `not_acted`.

#### The stop of a fenced copy

A **fenced copy** is one whose end was ordered by a verdict, a stop, a retirement or a later epoch of its
run, and not by an abort alone. Its `cancel` or `stop` says `stop_timeout_seconds`, which the id's effect
record keeps, also of an id that finds another one acting. The launcher sends the engine `SIGKILL` that
long after the first such order, through the handle of a child of its own and else after the identity
match, and once per stop timeout again until its end is seen. The first stop time recorded of an assignment
is the one it keeps: a later order, with the same or another time, or with none, puts the kill neither
sooner nor later. A launcher that starts counts the time anew from its start. A stop that says no stop
timeout, as an abort's does, and a fenced copy's while the worker cannot read the value, sends `SIGTERM`
only; the kill follows once an order says the time.

The launcher looks at an engine when a request names its assignment, and its server also looks at
every child it has not reaped a few times a second.

A request that is refused changes no state: `bad_request` (not a request of the wire), `bad_run` (a
run id that is not one directory name, or starts with a dot), `assignment_mismatch` (the id's record
names another run or epoch), `marker_missing` (no readable run-root marker, so nothing can start) and
`io_error` (the disk failed). A launcher never answers with a state whose write or sync it saw fail,
even when its file can be read: the state before it stands, `query` reports that one, and a retry
decides again. A spawn that failed with its `ambiguous` unwritten therefore stays `starting` until
the next launcher start settles it.

What an earlier launcher left, effect records included, is made durable before the launcher takes any fact
from it: it reads the record whole, then syncs its file and its directory. While a sync fails, nothing rests
on the record: no answer, no signal and no new state. A request that needs it is `io_error`, the next use
reads and syncs it again, and the other assignments go on. Only a failed sync of a directory that all
records share stops the launcher's start. A launcher can find a record whose write failed under an earlier
one: `starting`, which it then settles, `ambiguous`, which does not say the run never
starts, or a confirmed `cancelled` or `refused`, whose unconfirmed write was durable while the run's
lock was held.

### The worker's start and its link

An ordinary start of `python -m ralphd.dist.worker <config>` takes the state directory's lock
(`worker_locked`), checks the identity, the run-root marker and the binding, refuses an undrained a1
state directory (`upgrade_needs_drain`) or marks a drained one, and then, before it dials,
writes every command log at `begin` as `unfinished` (`unfinished_is_final`) and sends the launcher each
unfinished abort on an open record again ("Commands at the worker" below). A log that cannot be read
stays as it is, and a command log that cannot be listed refuses the start
`installation_inconsistent`. A start asks the launcher to start nothing: a `pending` record is only
reported, until a frame of the controller's gives the authority to start it again.

It then keeps one outbound websocket to `controller_url` (`ralphd.dist.worker.link`). Each dial takes the
next attempt number, and each connection begins with [the opening](#the-opening), then a scan and its `hello`. A dial that fails and a
link that ends are followed by another dial (but for one refused `manifest_too_large`, "The manifest's
limit") after a backoff that doubles from `backoff_base` to
`backoff_ceiling` seconds, less a random part of up to half of it, and starts over once a link
was welcomed. A failed scan waits the same way. The deadlines of a link are under "Heartbeats and the
handshake timeout" below.

The controller's frames are handled one at a time (`ralphd.dist.worker.session`). A frame that names
another connection attempt than that of the link's `hello`, or another link than the welcomed one, is
a superseded link's and is dropped unread, as every frame handed to a closed session is
([`current_connection_only`]), a `welcome` too: it is not the welcome of the link it came
over, and does not count as hearing the controller. On the `welcome` the
worker writes the catalogue id and the generation to its binding, durably, before it applies or
answers anything (`welcome_binding`). A bound worker refuses a `welcome` naming another catalogue,
`catalogue_mismatch`, and closes the link, changing no record (`welcome_catalogue_check`). An `assignment` or `resend` is handled in this order: the `pending` record,
durable; `accepted`; launch authority, and with it `start` to the launcher. One for another node,
installation or catalogue, with a payload that does not match its digest or that contradicts the record,
changes no record and ends the link, as does a frame before the welcome. `command` and `lookup` frames
are handled as "Commands at the worker" below says. An `evidence_ack` marks its evidence entry
acknowledged, durably, before the link ack of the frame ("Acknowledged evidence" below). The welcome's committed positions
move the watermarks, within the bounds under "Refused positions" below. How the frames are ordered, acknowledged and repeated, and how events are sent, is
under Links below.

**Launch authority** (`ralphd.dist.worker.launch`) comes from those two frames alone and is kept in
memory: it is lost when the worker exits, and a restarted worker starts no `pending` record by itself
(`no_start_without_frame`), whether it is not yet welcomed, its run is held, the catalogue is stopped or
its scan failed. A `start` the launcher could not be asked for or refused is asked again after a backoff
from `backoff_base` to `backoff_ceiling`; a start is idempotent. A cut link takes no authority away.

### The scan and the hello

Before each `hello` the worker scans (`ralphd.dist.worker.scan`). The scan holds the worker's serializer
from before its first query until the hello is sent. It first
[completes the records](#records-completed-from-the-directory) from the authority directory, which needs no
launcher. It then opens a new connection to the launcher and checks its run root, also where that completion
failed. A launcher on another run root is asked nothing: the scan fails with the result
`launcher_mismatch`, so the controller does not count the node eligible. It then reads the launcher's answer to `query` for every
assignment record, and for every directory of the run root that it has no record of, so it reads locks
only through the launcher. Then it reads again, until two successive reads agree. It also reads again,
however well they agree, while a `live` state meets a free lock or a `starting` state a holder nothing
identifies (`scan_until_stable`).

A scan fails when ten reads have not settled, and when the launcher cannot be reached or is on another
run root, a record of the worker or an answer of the launcher cannot be read, the run root cannot be
listed or the launcher refuses the query. A failed scan's
hello is its header only, with no entry (`failed_scan_header_only`): the controller holds nothing
for it and does not count the node eligible. The worker closes that link and dials again, with the next
attempt number, after a backoff.

Every held lock that is not the worker's own identified engine (an engine of this installation and of
an assignment it has a record of for that run) is appended to the evidence log as it is read, whatever
the record's state (`log_every_foreign_lock`). The one exception is an unidentified holder of a run
whose state is `starting`: that is a start in progress. It is in the log, durably, before any `hello` or
frame carries it (`evidence_logged_before_send`), so a worker that dies before saying it says it after its
restart. The log keeps an observation until its `evidence_ack`, across a worker's death and after the
holder has gone, and only the installation that saw it reports it. The entries of a later scan say what
that scan read.

**Acknowledged evidence.** The controller sends an `evidence_ack` only after the commit that records what
an entry proves, with that commit's generation: for an `evidence` frame once its transition has committed,
whatever the frame was classed as (also under a hold or the stop), and for the entries of an admitted
`hello` behind its `welcome`, ahead of the resends and commands. A withdrawn, refused or stopping `hello`
is answered by none, so its evidence stays in the log. A controller killed before that commit is told the
entry again by the next `hello`, and so is one killed after it and before the ack. The stop or hold it
committed stands from its start, before any worker reaches it. An acknowledged entry is not sent again.

The entries come from the records and the last read alone: one `assignment` entry per record with the
commands logged for it, one `lock` entry per run directory with a held lock and no record, and one
`orphan_command` entry per logged command whose assignment record is missing
(`orphan_command_entries`).

### Ingesting events

The worker (`ralphd.dist.worker.ingest`) reads an engine's source for each `pending` or `live` record
whose engine the launcher identifies: `live`, or `exited` even where the worker never read it `live`. A
`starting` one is waited for. It reads only up to the engine's durable mark (`ingest_within_mark`), so
bytes past it, a partial last line among them, stay unread until a later mark covers them. After the
engine's exit no later mark comes, so a source longer than its mark is unavailable history, whatever the
bytes past it are (`final_mark_equals_source`). It checks that the source is the
file the mark names, and the one it read first, which it records, and recomputes the chained hash from the last buffered
event up to the mark, which it must equal, before it buffers any of the new lines
(`prefix_verified_before_send`). Each buffered record keeps the line's offsets, hash and chain, so a
restarted worker, or one that trimmed its buffer, goes on from verified state. It reads an exited
engine's source once.

**Verification in steps.** A source is verified in steps of at most 64 KiB, so a line may take several,
and the link and the other runs have their turn between two of them. One mark, read first, and one open
file serve all the steps, so they find what one read of the source finds, and no line is buffered before
the last of them. After more than one step the worker asks again, without waiting in between, before it
accepts the lines: that the path still holds the file it opened, that this is no shorter than the mark
and what is buffered, after the exit no longer than the mark, and that the last buffered line has not
changed since the steps read it. That line is read again, all of it in one step however long it is, only
where the steps found it whole and the hashes right, so nothing past the mark is read here either. A source
that fails one of these is unavailable history with that case. Where the last buffered event itself is
another one between two steps, nothing is lost: the verification begins anew.

**What a look visits.** A look reads the records that owe something: the `pending` and `live` ones, and
those whose completion tuple this process has not yet made durable. It also hands every unacknowledged
history report to the link and asks for each `hello` that is still due. No other finished assignment is read
from disk, asked of the launcher or walked in memory, but for one that is owed a new reading, or that is
accepted or named by a wake while the look goes on: its record is read. A new process owes every recorded
tuple one such confirmation, by its first look or a `hello`'s scan.

**Turns.** In a look the runs take turns, first in, first out: at its turn a run reads one step of its
source and, once the source is verified, buffers at most 32 events, and after a turn that buffered events,
built a tuple or found a history unavailable the link is asked to send before the next run's turn, without
waiting for the end of the look, a history found unavailable first. So one run's long new history does not
hold back another run. A run that is accepted, that the launcher takes a start of or whose command is
answered by its execution while the look goes on, in a turn or while what a turn gave is handed to the link,
joins the next round: it waits behind the runs that already wait and goes before the one whose turn was the
latest, so from then on no other run has two turns before it has its own. Nothing tells the worker of an
engine's exit, or of what a live engine has written since its mark was read: while another run's history
keeps a look going for longer than a second, the runs that a later look would see again, but those whose
turn failed, are asked again in this one, at most once a second. That is a first turn anew: the launcher is
asked, the mark read and the source verified up to it, and the run waits behind the others. Such runs do not
keep a look going: it ends with the last turn of the others, and if one of them still waits for a turn then,
the next look follows at once and gives every run its turn again. The verification of a run's source begins
at its first turn, and the verified lines are held only until they are buffered. At a later turn the worker
reads the run's record again, and where the last buffered event is no longer the one that the next line
follows, it drops what it holds and verifies the run anew. A run that cannot be read or written at its turn
loses that turn alone: the others have theirs, and a later look tries it again. An assignment record or
evidence entry that the look cannot read as it begins, as one found unreadable before, stops the whole look,
which is tried again every second.

**What wakes the ingestor.** It looks at its start and again every second while an engine is starting or
live, the launcher reads one `ambiguous` or `unreadable`, something cannot be read or written, a
`pending` record whose engine never started lacks a condition of its tuple, or a `hello` is still due.
Otherwise it sleeps until it is woken: by a launcher that took a start; by a welcomed link; by an
assignment made durable, launched or not, also where its `accepted` could not be sent; by a command's
answer, given at once or by its execution; by an abort that a new process sent again and the launcher
took; by a record that becomes unreadable or missing after its tuple was durable; and once what held a
report back reads well again. No link ack, event ack or other acknowledgement wakes it by itself. A wake
during a look is followed by another look.

**A history lost in sending.** A link that finds a history unavailable while it sends events tells the
ingestor before it logs the report. From then on the ingestor buffers no further event of that assignment
and builds no completion tuple for it as long as its process lives, also where a look is under way and
where the report is acknowledged before the next one. A tuple that was built by then and waits to be
written is written before the report. Where the report cannot be logged, the ingestor goes on with the
assignment, and the link reads the event back again each time it sends events, at the next interval at
the latest. An entry that the failed write left in the log is the report once it reads well: it is made
durable and sent, the ingestor's next look ends the taking of that assignment, and no second is logged.

**The record goes `live`.** When the launcher reads the engine of a `pending` record `live`, the worker
first writes the record `live`, durably, then sends one `live` frame on its welcomed link, and only then
buffers anything of that engine, so the frame precedes every `events` frame of the assignment. A record
written after a link's `hello` was sent has its frame sent after that link's `welcome`. With no link, the
next `hello` carries the state `live`, and no later link sends the frame again. A `live` record is not
redelivered: a resend is for a `pending` record, or for one still `sent` that the manifest lacks. An
engine first seen `exited` leaves its record `pending`.

**A state only a manifest tells.** No frame says that a launcher reads an assignment `ambiguous` or
`unreadable`, or reads `none`, `cancelled` or `refused` beside a `live` record. A worker that reads one
drops its link, once an assignment in the life of its process, and the `hello` of the next link carries
the state, which holds the run ("The compatibility table"). The hold does not wait for a link to fail by
itself. An answer of a held run is not applied, so the worker first lets the assignment's commands be
answered and every answer sent have its link ack, looking again each second. A command whose frame is
still on its way then stays unanswered, as under any hold. A link still being dialled is left to stand:
its `hello` is not read yet.

A write of `live` that failed is made again at the next look, even where the record already reads `live`
and only its directory's sync failed. Until it succeeds no `live` frame is sent and nothing of that
engine is buffered, and a scan that meets such a record makes it durable before its `hello` carries it,
or fails.

A history that is unavailable is never taken short: nothing more of it is buffered, and the worker logs
one `history_unavailable` evidence entry, its body the run, epoch, assignment and case as first found. A
look, a later link or a new process that finds the history of that assignment unavailable again logs no
other, whatever case it finds: the entry that is there is the report, and once it is acknowledged none is
sent. While that entry cannot be read, or one that the process has never read well, which may be it, no
report of the assignment is logged, and nothing more of it is sent or buffered. The cases:

| Case | The worker finds |
|---|---|
| `source_missing` | no source |
| `source_replaced` | a source that is another file than the one read before |
| `shorter_than_offset` | a source shorter than what is already buffered |
| `shorter_than_mark` | a source shorter than the mark |
| `hash_differs` | the last buffered line changed, or lines that do not give the mark's count and chain |
| `unreadable` | a source or a mark that cannot be read |
| `longer_after_exit` | after the engine's exit, a source longer than the mark: a partial last line, or a whole one no mark covers |
| `mark_missing` | no mark |
| `mark_other_source` | a mark naming another source |
| `final_mark_differs` | after the exit, verified lines that are not the exit record's final mark |

The entry is durable before it is sent: one whose directory sync failed, or that a restarted worker finds,
is synced first, and until that succeeds no `evidence` frame carries it and a scan fails with no evidence
in its header. It is sent as an `evidence` frame on the welcomed link, once per link, and every `hello` carries
it until it is acknowledged. The controller holds the run `history_unavailable`, from the frame or from
the manifest. A report that names another installation's assignment holds that run `conflicting_copy`,
one whose run or epoch is not the assignment's holds `execution_mismatch`, and one naming an assignment
the catalogue lacks, or a future epoch, is `unknown_assignment` stop evidence.

### Completion

The worker builds an assignment's completion tuple (assignment, epoch, outcome, evidence, `final`) in one
step (`ralphd.dist.worker.completion`), once the look at the launcher and the source has buffered what there is. It has two forms,
and a missing precondition builds nothing:

| Record | Precondition | Tuple |
|---|---|---|
| `pending` or `live`, to `finished` | the launcher reads `exited` for the assignment, with an outcome and an evidence kind (`completion_built_from_evidence`) | the launcher's outcome and evidence; `final` is the count of the ingested history |
| `pending`, to `never_started` | the launcher reads `cancelled` or `refused` (`never_started_tuple`), and there is no source, mark, buffered event or engine of the assignment on the lock | outcome `aborted` for `cancelled`, `failed` for `refused`; evidence is the launcher state; `final` 0. The record keeps the launcher's reason |

An exited engine's history is complete only against its final mark, the exit record's or, with no exit
record, the last mark written: ingestion reads to it and the count, byte length and chained hash there must
be the same. A source longer than it is an uncertain tail, not history (`final_mark_equals_source`), and a
missing mark is never read as 0 (`mark_required`). A proven empty source settles at 0 from its zero mark.
The tuple of an exited engine is written only once the whole verified history is durably buffered, which
may take several turns of a look ("Ingesting events"): `final` is the `seq` of the last of those events.
A worker that stops between two turns leaves no tuple, and its next process goes on from the last
buffered event.
A precondition that can no longer be met is a case of unavailable history ("Ingesting events"): no tuple
is built, and the report goes out on the live link at once and in every later `hello`.

The tuple is durably in the record before anything reports it, and never changes. A write that failed is
made again, and until it succeeds no `finished` frame carries the tuple and a scan that meets the record
makes it durable or fails. A restart changes none of this: a tuple a process finds in a record may be one
whose directory sync failed before it started, so no `hello` or `finished` frame of that process carries it
until that process has synced the record itself. It is reported two ways: in the record's entry of every `hello`, and in a
`finished` frame once per welcomed link, each beside the launcher's state, outcome, evidence and mark as
read for that delivery. A launcher that cannot be read is asked again at the next retransmit interval, at no
acknowledgement, and the frame is sent once it answers ("Links", paragraph "Events").

**The controller's checks** (`ralphd.dist.controller.completion`) are the same for a manifest entry and a
`finished` frame, each against the tuple's own assignment:

| The tuple | Hold |
|---|---|
| names another run, assignment or epoch than what carries it, has no valid form, evidence or outcome, or is never-started beside committed events (`tuple_validated`) | `completion_unproven` |
| has a final below the committed position (`tuple_validated`) | `completion_conflict` |
| has a final below the highest buffered seq a manifest has listed for its (run, epoch), this one or an earlier one (`final_not_below_buffered`) | `completion_conflict` |
| differs from the tuple the catalogue committed for the assignment (`first_tuple_final`) | `completion_conflict` |

A frame naming another installation's assignment also holds its run `conflicting_copy`.

**Launcher agreement.** Every delivery carries the launcher's read beside the tuple, on a manifest entry
(`entry_agrees_with_launcher`) and on a `finished` frame (`frame_agrees_with_launcher`). The tuple must say
what that read says, else the run is held `completion_unproven`:

| The launcher reads | The tuple |
|---|---|
| `exited` | evidence `child` or `record` as read, the read's outcome, and as `final` the count of the exit record's final mark when the read has one |
| `cancelled` | evidence `cancelled`, outcome `aborted`, final 0 |
| `refused` | evidence `refused`, outcome `failed`, final 0 |
| any other state | none agrees |

The comparison is made before duplicate handling, so an equal repeat of a committed tuple holds too when
its read disagrees, and also when another cause already holds the entry or the run: the hold is recorded
beside it.

A tuple with no cause, of a run with no hold and under no stop, commits as the assignment's
`completion_pending`, and that first one is fixed; an equal one later is a duplicate and changes nothing.
**The verdict** (run, epoch, assignment, outcome, tuple, final) commits only once the committed history
reaches `final`: with the tuple, when the history is already whole, else with the `events` frame that
completes it. It never commits under a hold or the stop, and never changes. No event commits above the
final (`nothing_above_final`, "Committing events").

### Refused positions

A position the controller gives the worker, in an `event_ack` or a `welcome`, is taken only when the
worker has a record of that run and epoch and buffered an event that far; position 0 needs the record
alone. Any other is refused at once (`ack_range_check`): no watermark moves and nothing is trimmed, and the
link goes on. The worker logs an `ack_refusal` evidence entry, its body the run, epoch, position and case
(`not_held` or `above_produced`), and sends it behind the frames already queued (`ack_refusal_reported`); a
position given again is not logged again, whether or not the entry is acknowledged yet.

When the entry is delivered, in an `evidence` frame or a manifest, the controller holds the run
`history_conflict`. A verdict that committed first stands, its history having been complete; the hold
still commits and bars a resume. If the run's assignment at that epoch is another installation's the hold
is `conflicting_copy`, and an epoch the catalogue never issued for the run is `unknown_assignment` stop
evidence.

A position the worker did produce but the controller did not commit cannot be told apart at the worker.
It moves the watermark, and the next `hello` stops the catalogue `watermark_ahead`.

### The manifest

The manifest is a `hello` frame but for its `type` and `digest`: a header (protocol version, attempt, node
name, identity, bound catalogue id, highest generation, welcome watermarks, scan result `ok`, `failed` or
`launcher_mismatch` (a failed scan too),
and each unacked evidence entry as its id, kind and body) and the entries. `digest` is the SHA-256, in
hex, of its canonical JSON (`manifest_digest_check`). `ralphd.dist.protocol.manifest` types the entries;
an unknown kind, an unknown or missing field or a value that does not fit is a codec refusal. (The fourth
scan result, `manifest_too_large`, is [the notice's](#the-manifests-limit), which has other fields.) An evidence
entry of kind `lock_observation` is a logged lock reading: its body is the run and the lock, of a reading a
lock entry can have. One of kind `history_unavailable` is a report of unavailable history, one of kind
`ack_refusal` a refused position, and one of kind `stale_epoch_live` a resumed assignment the worker
refused ("Dispatch and launch resends").

| `entry` | Fields beside it |
|---|---|
| `assignment` | run, assignment, job, epoch, node, installation, catalogue id, issue generation, `sha256` of the record's payload bytes, record state (`pending`, `live`, `finished`, `never_started`), the completion tuple (of the last two states alone), the launcher's state, outcome, evidence and mark as read, the lock, the buffered seq range or `null`, and the command entries |
| `lock` | run and the lock, held, of a run dir with no record; it never reads `free` or `own` |
| `orphan_command` | run, assignment and one command entry whose assignment record is missing |

A lock is a `reading` (`free`, `own`, `other` for another identified engine of the run, `other_root`,
`unidentified`) and a `holder`, the assignment id and epoch for the three identified readings and `null`
otherwise. A command entry is its id, state (`begin`, `done`, `unfinished`, `unreadable`), binding (run,
epoch, assignment, kind, canonical arguments, principal; `null` only when unreadable) and reply (answer, result and
evidence source; of `done` alone).

An assignment entry's `sha256` is that of the payload bytes the record holds when the manifest is built,
never the digest the record stores (`payload_digest_check`). A manifest says each thing once: an entry
repeated byte for byte, or a command entry carried twice byte for byte, by one entry or by any two, is an
envelope failure.

### The manifest's limit

A `hello` is one frame, so it is at most 1 MiB (1,048,576 bytes), the most the controller reads of one.
No record is ever deleted, so an installation that works long enough reaches it. `nodes` shows the size
of each node's last manifest and the limit and warns from half of it (`manifest_bytes`,
`manifest_limit`, `manifest_warning`); the worker logs the same warning. The size is that of the last
`hello` that was admitted, or the one a notice reports, which stays until a later `hello` is welcomed.

**A worker whose `hello` would not fit sends a notice in its place** [`oversize_notice_is_fixed_size`], a
failed scan's header that would not fit too. It is a `hello` of `version`, `attempt`, `name`, `identity`,
bound `catalogue` id and highest `generation`, the `scan` result `manifest_too_large`, the `size` in
bytes of the `hello` it replaces, the `limit`, and `missing`, which is `watermarks`, `evidence` and
`entries`: no position, no evidence and no entry is in it, not even in part, and it has no digest.

The controller judges it by [the manifest transition](#the-manifest-transition)'s admission in its order,
so one from an older link changes nothing and a genuine one supersedes its installation's link, and then by the
catalogue id and the generation alone, which can still commit the stop. Else it refuses it
`manifest_too_large`: no run is settled, held or moved, no evidence is acknowledged and the node is not
eligible. The refusal is counted, and the catalogue keeps it: `nodes` shows the node `refused`
`manifest_too_large`, with both numbers, after a controller restart too, until the node is welcomed. A
later `hello` that is admitted does not end it before its `welcome` is sent: when the link is lost before
that, or a newer notice comes first, the node stays refused. A
run whose queued job names the node, or whose latest assignment is on it without a verdict, says so in
the `runs` and `jobs` listings: `waiting_on`, with the `node` and `refused`.

**What the notice leaves out is late, never lost** [`oversize_evidence_kept`]: the worker keeps every
position and every piece of evidence, and the first `hello` that fits carries them, stop causes
included. Until then the controller knows no more of the node than of an absent one. A worker that has
received the refusal stops dialling until it is restarted and logs why as an error; its engines run on.
When the answer was lost it dials again after its backoff.

The `welcome` carries a position for each assignment the `hello` listed, one per (run, epoch), each
smaller than the entry it answers, so every admitted `hello` has a `welcome` within the same limit.

### Record equality

`ralphd.dist.protocol.equality` holds the one comparison of each record kind (`record_equality`), made on
canonical bytes: an assignment on its id, run, job, epoch, node, installation, catalogue id, issue
generation and payload digest; a command binding on run, epoch, assignment, kind, canonical arguments and
principal;
an event on its canonical content; a completion tuple on every field. A command's committed answer is the canonical JSON of its answer and
result, so where a worker read them does not make two answers differ.

### The manifest transition

`ralphd.dist.controller.manifest_transition` judges a `hello` in one ledger transition, against the
catalogue as it stood before it, in these steps.

1. **Admission**, in this order. A refusal changes nothing, is counted ("Counted refusals") and keeps
   the installation's live link. A dropped `hello` is none: it is not counted.
   - The envelope decodes: a text frame holding a `hello` whose manifest is typed and says each thing
     once. Otherwise the connection ends.
   - A protocol version this build cannot drive, or an unknown type, is refused with the
     frame's reason.
   - A name with no registration is refused `node_unknown`. It is the one refusal that leaves a row of the
     disconnect history too, within the bounds of "The disconnect history of refused dials".
   - A registered name with another identity is refused `identity_mismatch`, whatever its attempt
     (`impostor_refused`).
   - An attempt at or below the highest this installation has used is dropped (`hello_newer_only`),
     whatever else the `hello` says and whether its inventory can be read or not: of two inventories of
     one installation the one with the higher attempt number is the newer. It touches nothing: no last
     contact, no size of a manifest, no counted refusal. Its connection is closed with `dropped`.
   - A hello whose key is no longer what the connection's opening proved is refused
     `node_key_not_current` ([the opening](#the-opening)).
   - A hello with no bound catalogue and any entry is refused `unbound_manifest`
     (`first_binding_needs_empty_manifest`).
   - While the stop stands it is refused `stopped` (`stop_admission`).

   [A notice](#the-manifests-limit) passes these as a `hello` with no entry does, and of the steps below
   only the catalogue id and the generation of step 2 are asked of it, before its link ends.

   Past these the hello supersedes the installation's live link and its attempt becomes the last accepted,
   whatever follows (`failed_scan_counts_attempt`). A digest that does not verify then withdraws the node:
   the link ends and no cause is read from the manifest (`manifest_digest_check`).
2. **Header stop evidence**: another catalogue id is `catalogue_mismatch`; a generation above the
   catalogue's is `gen_ahead`; a watermark above the committed position (0 for a run and epoch with none)
   is `watermark_ahead`; a watermark at 0 for an epoch past the latest the catalogue issued for that run
   is `unknown_assignment`, from a worker bound to this catalogue; a logged evidence entry whose kind is a
   stop cause is that cause, and a logged `binding_refusal` is `unknown_binding` unless both the bindings
   it names are the one the catalogue has for its id.
3. **A failed scan**, after step 2 (`header_before_withdrawal`): the link ends, no entry is read and the
   node is not eligible (`withdraw_on_failed_scan`).
4. **Entry stop evidence**. An assignment entry stamped with this catalogue's id that the catalogue lacks
   or has differently, a future epoch included, is `unknown_assignment`, whichever catalogue the worker is
   bound to, and so is one whose completion tuple names a future epoch. An entry stamped with another
   catalogue's id never is. An orphan command entry has no stamp: from a worker bound to this catalogue, one whose assignment the catalogue lacks is
   `unknown_assignment` too. A command binding, an orphan entry's included, that the catalogue lacks or has
   differently is `unknown_binding`. Every cause of steps 2 and 4 commits in the one stop
   (`stop_records_every_cause`), and nothing else of the manifest does.
5. **The manifest against itself** (`manifest_self_consistent`), in any entry order. A conflict holds the
   run, for the reporting installation:

   | The manifest says | Hold |
   |---|---|
   | one assignment in entries with different tuples | `completion_conflict` |
   | one assignment in entries that differ in anything else (a record both unfinished and finished) | `execution_mismatch` |
   | one command id with two contents (two results) | `command_conflict` |
   | an orphan command entry of an assignment that also has a record | `execution_mismatch` |
   | two lock entries of one run dir | `execution_mismatch` |
   | two unfinished records of a run, or one below the run's highest epoch in the manifest | `execution_mismatch` |
   | buffered events of a (run, epoch) that leave a gap above the watermark | `execution_mismatch` |

6. **Ownership, then the compatibility table.** Every assignment entry, command binding, watermark and
   lock holder must be the reporting installation's (`owned_by_reporter`). Another installation's holds its
   run `conflicting_copy`, and so does a holder that is another run's assignment, or an entry stamped with
   another catalogue's id, known id or not. Each entry, held by this or not, then goes through the
   compatibility table, by run and assignment. An entry stamped with another catalogue's id is compared
   with this catalogue's assignment of the same id, run and epoch, if there is one.
7. **Locks without a record, reports, and command entries.** Each logged `history_unavailable` report
   holds as "Ingesting events" says, each logged `ack_refusal` as "Refused positions" says and each logged
   `stale_epoch_live` as "Dispatch and launch resends" says, one naming
   an unknown assignment or a future epoch having stopped the controller at step 4. Each lock-only entry and each logged lock observation
   (an evidence entry of kind `lock_observation`, its body the run and the lock read) takes the first of
   these that fits:

   | The held lock | Hold |
   |---|---|
   | of a run with no assignment | `unknown_run` |
   | of a run assigned to another installation, or held by another installation's or run's assignment | `conflicting_copy` |
   | held from another run root (`other_root_is_copy`) | `conflicting_copy` |
   | of a run the manifest has a record of, finished ones included (`observation_beside_any_record`) | `execution_mismatch` |
   | otherwise, the run's latest assignment only `sent` | `unexplained_lock` |
   | otherwise, the run's latest assignment `accepted` | `holder_record_missing` |

   An orphan command entry of a known binding is `holder_record_missing`, a settled assignment's too
   (`settled_orphan_record_missing`). An unreadable command entry is `command_unproven`.
8. **Missing records.** An accepted, unsettled assignment of the reporting installation
   (`missing_check_own_only`) with no entry is `holder_record_missing`, whether it is running
   (`missing_record_holds`) or its completion is pending (`missing_record_after_tuple`).
9. **Every entry's own causes**, also where an earlier step already held the run (`every_entry_cause`),
   and whichever installation or catalogue the entry is of. A tuple is put to the controller's checks
   ("Completion"). One the launcher's read beside it contradicts is `completion_unproven`
   (`entry_agrees_with_launcher`). A command result unequal to the committed answer is `command_conflict`.
10. **The holds** of steps 5 to 9 commit.
11. **The ordinary entries** of runs without a hold apply: a `sent` assignment with a record is `accepted`,
    its highest buffered seq is kept, a reported tuple is recorded as the pending completion (the first one
    stands), with its verdict when the history is whole, and a reported result
    becomes the binding's answer. No entry applies before every cause of every run is found
    (`causes_before_apply`).
12. **Commit, then the welcome**, which carries the catalogue id, the commit's generation and the committed
    position of each of the installation's assignments the manifest listed (`welcome_names_own_only`).
    An `evidence_ack` for each evidence entry of the manifest follows it.

### Links

Each link has an id the controller chooses. A hello that passes admission ends the transport of the
node's earlier link and takes its place; it is not eligible for work until its welcome is sent. A withdrawn
hello,
and one that proves a stop, ends its own link too. A refusal closes the websocket with code 1008 and the
refusal reason as the close reason (a dropped hello gives `dropped`); a peer that does not answer the
close within the heartbeat deadline is cut off. Every link that ends is written to the node's disconnect
history, as `closed` (the worker closed it, or the controller ended it for a newer one or for a dead
frame), `error`, `heartbeat_timeout` or `handshake_timeout`. Nothing but the `hello` is read from a link before its welcome. Of the worker's frames after it
`accepted`, `live`, `events`, `finished`, `result`, an `evidence` report of unavailable history, of a refused
position or of a refused resumed assignment, `link_ack`, `nack`, `position_query`, `heartbeat` and
[the run service's](#the-run-services-frames) are handled; any other ends the link.

**Whose frame it is.** Every frame belongs to the installation and the connection it was sent on, whatever
it says and whichever way it goes, and that is judged before anything else of it
([`current_connection_only`]). "Current" is kept per installation, never per name. The controller drops a
frame that came on a connection which is no longer the installation's current one before it reads any of
it: such a frame is not heard, moves no deadline and changes nothing, however well it names the current
link and attempt. The binary data frames carry no link number, so for them the connection itself is what is
compared. A frame that names another link or attempt than the current ones is dropped at its envelope, at
both ends, and so is any frame handed to a worker's session that is closed. A connection belongs to one
controller process, so nothing from before a controller's restart counts either. What was dropped is given
again on the new connection, from the durable state. An `accepted` is therefore journalled only from the
current connection of the reserved installation, and one from another installation holds the run; a
repeated `accepted` is a duplicate and changes nothing.

**The last contact.** A contact with a node is any frame of its link, a heartbeat too, and a `hello` that is
the node's own by its installation and key, also one that gets no link: withdrawn, refused as
unbound or under the stop, or stopping the controller; a `hello` dropped as superseded is none. The controller commits the second of a contact in
`nodes.contact_at`, once for all of one second: a frame's before the frame is handled, a `hello`'s as it is
judged. A controller killed during a link so leaves the time to the next one. The frames of
[the run service](#the-run-services-frames) never change the catalogue, so the time of one is not committed,
then or later: the running controller keeps it in memory and tells it when it is the latest. A controller
started since tells the last contact of any other kind, the heartbeat that the worker sends each interval
beside its answers included.

**"Current" is kept per installation, never per name.** The controller keeps its links by installation,
and an opening that waits by its connection, with its deadline and what it has proven, until its
`hello` establishes the installation. A call of the run service and a follower are made on the link of the
installation that holds the run. So where two installations stand under one name, the registered one and
one removed from it, a `hello`, a frame, a data frame, a retransmission, a key change or a link's end of
one is never taken for the other's. Work queued for a name, and a `resume`, go to the installation
registered under it, once that one has a welcomed link: another's link makes the name eligible for
nothing.

**Heartbeats and the handshake timeout.** Each end queues a `heartbeat` on the link every
`heartbeat_interval` seconds from the welcome on. It is not numbered or answered. Each end gives the other
`heartbeat_deadline` seconds to be heard from, by a frame of any type of the link itself (a superseded
link's frame counts at neither end, and moves no deadline); a link that is not is aborted
without a close handshake and ends `heartbeat_timeout`, so a half-open link is found by each end within
one deadline plus one interval, whatever the other learns. The worker reads frames apart from handling
them and never stops reading, however many wait for the handler: a slow handler is not the controller's
silence, a controller that falls silent is found while the handler is behind, and a handler stuck sending
to a dead peer is cut. Past 16 waiting frames it does not keep a byte-for-byte repeat of one that still
waits; the first copy is handled, and answered, in its turn.

One handshake timeout, `heartbeat_deadline` seconds in length, runs on the worker from the dial until the
link's own welcome is received, and covers TCP, TLS, the upgrade, the opening, the scan, the `hello` and the
`welcome`. No frame before the `welcome` restarts it, and any other frame of the link in the place of the
`welcome` ends the link, which counts as one that was never welcomed. The controller has one of the same length from the
accepted connection to the `welcome`, the upgrade included, and then as long for the first frame after it.
A handshake that misses it is aborted
and ends `handshake_timeout`; the controller records it in the history once it has admitted the `hello`,
and has no node to record it for before that. Each end prints the cause with the link's id when it has one.
A missed deadline ends a link and nothing else: no run is held, and no assignment, epoch or verdict
changes.

**Numbers and order.** Each end numbers the frames it queues from 1 after the welcome and sends them in
that order. A frame's final check against the live catalogue (the assignment, its node's installation,
its verdict, a hold, the stop and the link) and its hand-off to that queue happen under the ledger lock
with no commit between (`send_revalidates`). The worker asks whether the link's connection still stands
before each frame that it queues, after whatever it waited for: from the moment the connection is gone, or
its close has begun, it takes no further number and queues nothing on that link, also while the handling of
an earlier frame still waits for the launcher. The receiver (`ralphd.dist.protocol.ordering`) applies only
the next number, *h*+1. It keeps a higher one until the gap fills and answers it with a `nack` naming the
first missing number. A number that arrives again must be byte for byte what arrived first, else the link
ends (`link_order`); a repeat of one already disposed is acknowledged again. Each frame taken in its turn
is answered by a `link_ack` with its disposition, `applied` or `refused`. A frame disposed `refused`, of a
held run or under the stop, does not end the link and advances the order like any other
(`dispose_refused_frames`), so it never blocks another run's.

**Retransmission.** A sender keeps each numbered frame until its `link_ack` and sends it again, byte for
byte the same, on the same link each retransmit interval: the worker's is `retransmit_interval`, the
controller's its `heartbeat_interval`. A `nack` has the missing frame sent at once. The worker holds a
`finished` frame back from both while an event buffer, assignment record or evidence entry that it found
unreadable has not read well again ("The worker's records"). Before the controller repeats a frame it checks
it again (`ralphd.dist.controller.delivery`): one that would now not be sent, its assignment's run held or
settled, its epoch superseded, an abort bound or the catalogue stopped, is not repeated and the controller
ends the link (`end_link_on_dead_frame`). The next `hello` shows whether it landed, and the frames behind it
are sent again on the new link as far as they still may be.

**Events** (`ralphd.dist.worker.session`). The worker sends the buffered events past the watermark, one to
an `events` frame, reading the buffer forward, and each event's line back from the source at the offsets its record keeps and checking its
hash; a line it cannot read back is reported as unavailable history. At most 32 event frames are
unacknowledged at once (the window *W*). An event stays buffered until an `event_ack` covers it, and only
an `event_ack` or a welcome position moves the watermark. An event whose frame was applied and is not yet
covered has left the window, and the worker asks after it with a `position_query` each interval
(`event_ack_recovery`); a refused one stays buffered, is not asked after, and is sent again only on a
later link, from the welcome's position.

Runs take turns: each run and epoch with a buffered event still to send gets one `events` frame at a
time, and the next one goes to the one of them that has had none on this link, or else whose last is the
oldest. So between two `events` frames of one run, every other run and epoch with an event to send gets
one while the window has room: one that becomes ready in the middle, and an earlier epoch whose events are
still buffered beside its successor's, too. Choosing reads no assignment record: all of them are read once
on a link, after its welcome, and from then on the worker notes in memory what it buffers and completes.
Once a run and epoch is chosen, its own record is read before its frame is made, and no other but those that
are owed a new reading. A run whose turn fails at a file of the worker's own loses that turn alone (an
unreadable assignment record whose run is not known fails every run's turn); the others go on, that pass
sends no `finished` frame after it, and the run is tried again at the next, at the latest after a retransmit
interval. Once the link is over, whatever the sending waited for, no number is taken and nothing is handed
to it. `finished` and `live` frames wait neither for an event ack nor for room in the window. `finished`
reports take turns with the runs: between two of them, each run and epoch with an event to send and room in
the window gets one `events` frame, also where a report's launcher query got no usable answer. Whether one
is owed that frame is asked before the launcher is, and again once it has answered: where a link ack made
room meanwhile, the events go first and the report follows with the answer it has, without a second query.
So after a welcome with many finished runs their reports do not hold back another run's events, nor do a
long backlog's events hold back the other reports. A run's own `finished` frame goes after its events while
they can get a frame, and before the rest of them once the window is full; the controller then keeps the
completion pending until they are committed. In the sending and the reports, a lost history, a source that
cannot be read and a launcher's refusal cost their own run its turn or its report, not another's.

A report's query to the launcher is made apart from the sending, one at a time. The worker's client of the
launcher asks one thing at a time, so whatever else asks the launcher meanwhile waits behind an open query.
The sending does not: while it is open, events are sent as the window allows, frames are repeated and
positions asked, and the query is not made again. A frame of the link whose handling needs no launcher is
handled. A handler that needs the launcher, as the check of a resumed assignment's predecessor does, waits
behind the query, and the frames received after its own wait with it, acknowledgements among them; only the
run service's frames still pass it, for the link's reader gives them to their calls itself. A turn of the
ingestor that asks the launcher waits too, with the turns behind it in that look; the query does not hold
the look up otherwise. The report goes once the query is answered. A query without a usable answer is due
again at the next retransmit interval, never at an acknowledgement. When a link's connection ends, its open
query is given up at once, also while the handling of a frame waits for the launcher behind it, so the next
link's scan is not held up by it, and no late frame is sent and no late number taken.

The controller sends the committed position in an `event_ack` after applying events, and in answer to a
`position_query` of the installation's own assignment. A query changes nothing, so it is answered under a
hold and under the stop too.

**Committing events** (`ralphd.dist.controller.events`). The committed history of a (run, epoch) is its
events 1 to the cursor, with no gap, and an applied `events` frame adds the next ones and moves the cursor
in one ledger transition; its `event_ack` follows that commit. An event equal to the committed one at its
position is acknowledged and changes nothing. One with other content at a committed position, or one past
the next position (a gap, `seq_gap_is_contradiction`), holds the run `history_conflict`: the hold records
the event's seq and the SHA-256 of its content, nothing of its frame commits, the frame is acknowledged
`refused` and no later retransmission changes that. A frame of an assignment another installation or
another (run, epoch) owns is judged as that and not compared. An event at the next position, above the
final of that (run, epoch)'s pending or settled completion, holds the run `history_conflict` too
(`nothing_above_final`); one further on is a gap, judged first.

### The run service's frames

The worker answers calls about its run directories over its one link: the controller opens a call, grants
it credit and may cancel it (`open`, `grant`, `cancel`), and the worker answers it (`head`, `mark`, `end`,
`error` and data frames). No operation is served yet; one that is, is answered through
[the worker's reading](#the-workers-reading). These text frames carry the link id and attempt and
no number. A **data frame** is binary: the call id in 8 bytes, most significant first, then at most
16 KiB of a body. Only a worker sends one.

**The exception to the frame classification**, complete. A text frame of these seven types passes its
first two steps as any other: its envelope is read, one of a stale link is dropped whatever the rest
holds, and only then is it decoded. Neither kind is looked at when its connection is not the
installation's current one ([`current_connection_only`]). A data frame has no link id: it belongs to the
connection it arrives on, and is dropped unless that connection is, at that moment, the node's welcomed link. A data frame
shorter than its call id or longer than 16 KiB behind it ends the link, as does a binary frame sent to a
worker or before the welcome. Neither kind goes further: it is not numbered, acknowledged, evidence or
subject to the stop or a hold, never takes the ledger lock and changes no durable state at either end
([`service_changes_nothing`]).

**Past the backlog.** At the worker, from the welcome on and once a frame is known not to be of a stale
link, a frame of the run service does not wait for the handler that the link's other frames wait for,
and none is left out as a repeat ([`service_passes_the_backlog`]): each `grant` and `cancel` is applied
once, in the order sent, equal grants add up, and a handler that is stuck holds back no `cancel`.
The rule for the other frames' [backlog](#links) is unchanged.

**Calls** (`ralphd.dist.protocol.calls`). Call ids rise by one within a link, given when the `open` is
handed to the socket, so the highest one tells a call that is over from one that never was. A frame for
a call that is over is dropped; one for an id never opened on the link, or an `open` that is not the next
id, ends the link. A link's calls die with it.

### The run service's credit

Credit is counted in whole data frames, and the controller keeps one account for each link
(`ralphd.dist.controller.credit`). A link has at most `link_max_calls` calls and streams (32) and a pool of
`link_credit_frames` frames (64, which is 1 MiB), never less than twice the calls; one controller has at
most `max_clients` clients (256), those of the run service and of the event streams together. Past the calls
of a link, or past the clients, the answer is `503` `busy`. A worker sends nothing it has no credit for.

**One frame of the pool is set aside for each place, open or not** ([`credit_reserved_per_call`]), so a
new call always finds its own. Only the rest is lent, in equal shares to the calls whose client is taking
data. A share is counted in whole frames of what the other calls leave to lend, and what does not divide
stays free. When more calls come, or fewer frames are left to lend, a share shrinks only as frames
return: nothing granted is taken back, and each frame that returns goes to the call that holds least.

**The account balances at every step** ([`credit_conserved`]): free, plus granted and not yet received,
plus received and not yet taken by the client's socket, is the pool. A frame's credit is free again only
when the client has taken the frame, so a slow client keeps at most what it holds. A data frame beyond its
call's credit ends the link ([`credit_bounds_sender`]).

**A call ends in two steps** ([`credit_freed_when_consumed`]). Its `end` or `error` says that no more data
comes and takes back at once the credit it has not used. The frames already received stay charged, and
the call keeps its place, until the client has taken them or the controller drops them. A lost link takes
this first step for every call.

A call that is given up has its buffered data and its grants not yet sent dropped at once. While its
worker may still send, its place and the credit sent stay charged, and what comes is counted against them
and dropped, until the call's ending or the loss of the link.

### The run service's calls

**The call limit** (`call_limit`, seconds) is the length of every deadline of a call. Left out, it is the
longer of 10 and `heartbeat_deadline`; one that is set and shorter than `heartbeat_deadline` refuses the
start, naming both keys and values ([`call_limit_covers_heartbeat`]).

The controller keeps each call (`ralphd.dist.controller.calling`) under at most one deadline at a time, on
its own clock:

| Deadline | Starts | Stops | Missed |
|---|---|---|---|
| the `open` | the call takes its place | the `open` is handed to the socket | the client is told `503` `worker_silent`; no id was used and no frame sent, and the link is left alone ([`unsent_open_is_bounded`]) |
| the head | the `open` is handed to the socket | the head | the client is told `worker_silent`; the call is given up |
| silence in a body | while credit that was sent is outstanding and more is to come: anew at each data frame, and when the credit sent goes from none to some, never at a top-up | the last announced byte, a follower's `mark`, or no credit sent outstanding | the same |
| the ending | the last announced byte, or the head of an empty body, is received | `end` or `error` | the link ends, `ending_overdue` ([`cancel_is_bounded`]) |
| the cancel | the `cancel` is handed to the socket | `end` or `error` | the link ends, `cancel_unanswered` ([`cancel_is_bounded`]) |

A follower's head announces no length, so it has no ending deadline. More is to come from its head, and
from data that follows a `mark`, until the next `mark` says that all there is for now was sent; a follower
that waits for growth is under no deadline, however long it is idle. A
`cancel` that waits for the writer has no deadline: its client was answered already, and its place stays
taken until the cancel is answered or the link ends. A link ended for a missed ending or cancel says so in
the controller's log, and [the disconnect history](#the-disconnect-history-of-refused-dials) records it as
`error`.

**A call that is given up is disposed of in one step** ([`abandoned_call_is_disposed`]), whether its client
left or a head or body deadline passed. *Its `open` not yet handed over:* the open and any waiting grant
are removed, and its place and credit are free at once, with no id, frame or timer. *Open, without an
ending, the link live:* buffered data and marks are dropped, grants not yet sent are withdrawn and one
`cancel` is sent; data on its way is counted against the grants sent and dropped. The place stays taken
until the first ending or the loss of the link; either ending answers the cancel and neither changes what
the client was told. *Its ending received:* what is left in the buffer is dropped and its charges freed,
with no `cancel` and no deadline. The loss of the link does whatever is outstanding, once: every call
without its ending has failed, and one with its ending keeps what it received for its client.

**A call ends once, by one answer** ([`call_ends_once`]). At the worker (`ralphd.dist.worker.serving`) the
first of `end`, `error` and the answer to a `cancel` that is decided wins. A `cancel` throws away the data
and marks not yet sent; the ending already decided, if there is one, is the answer, and there is no
second. The answer to a `cancel` with none decided is `error` with the reason `cancelled`.

**Limits.** A time that a frame waits for the writer ends no link. A frame is sent whole, and how long one
may take is judged by the deadlines of the [link](#links) alone. Three things follow.

* **A peer that still sends and no longer reads.** A worker that keeps to the protocol and receives no
  frame of its link ends it after its own `heartbeat_deadline`, whatever its handler does. That key is in
  the worker's configuration and may differ from the controller's. The controller may end the link
  earlier: for a missed ending, for a cancel handed over and not answered, or for one of the link's own
  reasons. If the peer keeps sending, ignores its own deadline and none of these deadlines of the
  controller is running, the controller has no general deadline for a writer that is blocked. The link's
  calls and credit are bounded by `link_max_calls` and `link_credit_frames`, but viewers who wait count
  against `max_clients`, and the protocol's frames queue without a bound while the writer is blocked. So
  the controller's memory and availability are not guaranteed against such a peer.
  [Revoking](#revocation) the node's key ends its link.
* **A cancel's deadline covers its way to the worker and its answer's way back** (`call_limit`): every frame
  already handed over, a frame begun before the worker learns of the cancel, and the time the send
  buffers take to drain. Either way can use up the time although neither side has gone a
  `heartbeat_deadline` without hearing the other, so the link can be ended although it would otherwise
  have been kept. One large frame can be enough, with equal heartbeat deadlines too. With a backlog that
  keeps coming back, cuts and reconnects can repeat, and a follower may make no progress. `call_limit` must
  exceed the longest such exchange that the installation expects: the longer of the two
  `heartbeat_deadline`s alone is no guarantee. The remedy is a smaller backlog, or a longer `call_limit`
  where that exchange is bounded. No finite value covers every delay. That advice still holds for a backlog
  of buffered events. A worker does not put all of them on the way at once, for at most 32 of its `events`
  frames are [unacknowledged](#links) at a time, but a larger backlog keeps the link filled for longer, and
  after a cut the new link fills with it again.
* **A finite read other than a download, whose next grant waits.** Once its head has come, a read whose
  next grant waits behind a blocked writer has no deadline of its own, whatever `call_limit` says: it ends
  with the link, or when its client gives up.

### The worker's reading

The worker reads the files of its calls (`ralphd.dist.worker.reading`) in one pool of `read_threads`
threads (4) with stacks of 256 KiB, never on its event loop, one data frame's worth at a time, however
many calls there are. The worker makes no further malloc arena once it has its pool: glibc would give each
thread one of its own, 64 MiB of address space each, and leave little of a process's limit on it to the rest.
A head that needs more reading than that takes a thread once for each frame's worth
and gives it back in between, and all of its turns are one step under one deadline. That holds for the
worker's own assignment records too, which every call reads first and which hold their jobs' payloads; only
the names in a directory are listed in one turn. A call reads the next frame only when it has credit and no
data frame of it waits to be sent, so it has at most one read waiting or running (a [follower](#following-the-logs)
reads its one frame ahead without credit too, so that it can say that there is nothing more); while it waits for its
turn on the link, for credit or for its file to grow it holds no thread. A `cancel` and a lost link remove a
read that waits.
**A read that hangs keeps its thread until it returns, cancelled or not**
([`hung_read_keeps_its_thread`]), so new calls cannot pile up more threads.

**The disk has a budget, always shorter than the controller's limit** ([`disk_read_is_bounded`]). `open`
carries it in milliseconds: half the [call limit](#the-run-services-calls), rounded down. All that one step
of a call does with the disk, waiting for a thread, reading and the last check of the file, a follower's
step too, is done within it: one deadline from the moment the step could begin, which no read inside the
step and no change of thread renews. Waiting for growth or for credit is no part of it. A step that passes
it ends its call with the error `busy`, and what its thread brings afterwards is dropped, as is what comes
after a `cancel`. Calls work again when a thread returns.

**The last check of the file belongs to the step of the last data frame**, or of the head for an empty
body: that frame is handed over only once the check is done, with `end` or `error` right behind it, so no
disk work is left when the controller waits for the ending. A file that ends before the length its head
announced ends the call with `changed`, and one that cannot be read with `unreadable`.

### The history reads

The worker answers these operations from a run's directory (`ralphd.dist.worker.history`), and the API's
[history routes](controller-api.md#history-reads) pass one call's answer on. The controller stores nothing
of it.

| Operation | Its own files under the run directory | Body |
|---|---|---|
| `status` | `status.json` | the file |
| `tasks` | `tasks.json` | the file |
| `documents` | `notes.md`, `review-findings.md`, `composite-prd.md`, `debt.md` | without a `name`, `{"items": [{"name", "size"}]}` of those that are there; with one, that file |
| `iterations` | the directory `iterations/` and `iterations/NNNN/meta.json` | a page: `{"items", "cursor"}` of the records after `after`, at most `limit` |
| `cost` | the same | `{"items": [{"number", "usage"}], "total"}` of every iteration |
| `logs` | the same, and each iteration's log | [a window of the logs](#the-logs) |
| `artifacts` | the files under `artifacts/` | a page of `{"items": [{"name", "size"}], "cursor"}` |
| `artifact` | one file under `artifacts/` | [the file, or a range of it](#the-artifacts) |

`open`'s arguments are `run`, `assignments`, the ids of the run's accepted assignments on the node, a
document's `name`, a page's `after`, an iteration's number, and `limit`, a window's `iteration`, `place`,
`limit` and `tail`, a page of artifacts' `after`, a name, and `limit`, and a download's `name`, `range` and
`if_range`. Which are accepted the catalogue alone says, whether the worker's `accepted` or an
admitted manifest recorded it: an assignment committed and not yet accepted is named by no call, and a run
with no other is `not_assigned`, its node linked. A worker that lacks the record of one of those
assignments answers `history_incomplete`. A file that is not there is `not_found`, and `not_recorded` when none of the
assignments' engines records history ([the upgrade from a1](#the-upgrade-from-a1)); the listing of such a
run with no document is `not_recorded` too.

The worker lists `iterations/`, which must be a directory of the run and no link, to find the latest number,
and opens only the records it answers from: a page's own, or all for `cost`. A record that is missing below
the latest number ends the call with `history_incomplete:<number>`, from which the controller takes the
refusal's `iteration`; the latest one's may not be written yet. The records are read before the head,
which announces the length of the answer made from them.

The numbers grow with the epochs, and **an iteration of an epoch later than the assignments named ends the
list**, so what a resumed epoch's engine wrote is not told before the catalogue has its acceptance. The
epoch is the record's own `epoch`. For a record that has none, as 0.x writes them, the worker
looks for the sources in `events/`, which each engine creates before its first iteration: with none of a
later epoch the iteration is listed, else the call ends with `unreadable`, for whose it is cannot be told. A run with no iteration and no engine that
records history is `not_recorded`.

**A file is served only when the place it is reached at is one of its operation's own**
([`path_confined`]). A name with an empty, `.` or `..` component, or an absolute one, is none. The worker
walks the path one component at a time, holding each directory open, and follows no link by the system's
resolution: it reads a link and walks its target instead, an absolute one only when it names a place in the
same run directory, at most eight in a row. What the walk ends at is served when it is a regular file among
the operation's own; a link that leads elsewhere, a1's and the engine's files (`identity.json`, the lock,
`events/`, `inbox/`, `replies/`, the fake engine's oracle and barrier files), a credential file, a FIFO, a
directory and a device are `not_found`. **The check and the open are one step**: what is opened is the entry
that was judged, in the directory that was judged, so a run that swaps a link meanwhile gets the file
judged or `not_found`. The worker's last check of the file finds the same one at the same place, no shorter
than its head announced, else the call ends with `changed`.

#### The logs

`logs` serves one byte stream: the logs of the iterations up to the latest of the accepted epochs, in the
order of their numbers, or with `iteration` that one alone. A finished iteration's log never changes and
numbers only grow, so a place in the stream is an iteration and a byte offset in its log, the run's start
being `(0, 0)`, before its first iteration. The cursor is that place and the run
(`ralphd.dist.protocol.cursors`), opaque to clients, and it holds across new iterations and epochs. The
controller refuses a malformed cursor, or another run's, before it opens a call; a place that the stream
has not, past its end included, ends the call with `bad_cursor`.

A window covers the bytes there when the worker sized the logs, so what is written meanwhile is not part of
it: from the cursor's place, or the stream's start, at most `limit` bytes, or the last `tail` bytes moved
forward to a line start, which follows a newline or begins an iteration's log. The head's `about` holds the
`size` of the stream, the `start` of the window in it, `next`, the cursor of the place after it, and `end`,
whether the window reaches the size.

An iteration whose log or record is missing while a later one exists ends the call with
`history_incomplete:<number>`, whether the stream or that iteration alone is asked for. The latest one's
may not be written yet: without its log it is empty, and without its record not yet of the stream. A
missing one is never read as an empty one. The worker sizes a few logs in each turn of a thread, holds one
file at a time, and checks each after its last read of it: replaced or shorter than it was sized, the call
ends with `changed`.

**A cut body is never passed off as whole** ([`last_byte_waits_for_end`]). The controller holds back the
last byte of a history read's body, and for an empty body the whole answer, until the worker's `end` has
come. On an `error`, a lost link or a length other than the head's, it drops the client's connection without
a clean end.

#### The artifacts

`artifacts` and `artifact` serve the regular files under the run's `artifacts/`, confined as every history
file is, but for credential files ([the API's rules](controller-api.md#artifacts)). The listing walks the
directories one component at a time and follows no link to one; a link to a file is listed when what it
leads to is an artifact. It answers a page in the order of the names, with a cursor that holds the run and
the last name looked at (`ralphd.dist.protocol.cursors`). The worker reads the whole tree for each page, with
its turns ending between directories and every so many entries, under the call's disk budget.

A download's entity tag is made of the file's device, inode, size, modification time and change time, so a
file that is replaced or written has another. The worker resolves the range against the size the file has
when it is opened; an unsatisfiable one ends the call with `range_not_satisfiable:<size>`. The head's `about`
holds the `etag`, the file's `size`, the `start` of the body in it and `partial`. The last check refuses a file
whose tag's parts differ from those at its head, at its open descriptor or at its place, so one that was
written, even without a change of length, is `changed`.

**The controller cuts an answer** whose token ends or whose client takes nothing
([a cut answer](controller-api.md#a-cut-answer)): it gives the call up and drops the connection with what is
buffered for it. While the client's socket is full, the call is lent no more credit.

### Following the logs

A follower is one stream of a run's logs that goes on as they grow. The controller
follows for it (`ralphd.dist.controller.following`) with one call of the operation `follow` after another,
and the worker answers each (`ralphd.dist.worker.following`). A follower's head announces no length. `open`'s
arguments are `run`, `assignments`, `epoch`, the epoch whose end the call follows, and where to start: `place`,
a cursor's iteration and offset, or `tail`, or neither, which is the run's start. The head's `about` holds
`start`, the cursor there.

**Each data frame holds a header and then bytes of one iteration's log**, all within the frame's 16 KiB: the
header is canonical JSON and a newline, with the `iteration`, the `offset` of the first byte in its log,
`next`, the cursor after the last one, `inside`, whether they begin after a line's start, by the byte before
them in the log, and `part`: `line`, the bytes end a line; `piece`, they are part of a line that no frame
holds whole; or `last`, they are the last of their iteration. An unfinished line waits
for its newline or for the end of its iteration, which has ended when a later one exists, its record gives
its end, or the followed epoch's engine is over: so an iteration's last bytes always come marked `last`, or
end a line. A place the logs have not is `bad_cursor`, a missing iteration below the latest, or a lost log or
record of the latest, is `history_incomplete:<number>`, and a log that was replaced or shrank ends the call
with `changed`.

A `mark` says that all there is for now has been sent, with the cursor of the place after it; it ends
nothing, at most one waits in a call, and the same one is not sent twice. The worker then looks again every
quarter of a second, holding no thread in between. **A `mark` that names the epoch says that its log is
complete** ([`log_end_is_proven`]). It is sent only when the worker's record of that epoch's assignment says
that its engine is over (`finished`) or never started (`never_started`): a verdict, or a file that is not
there, never stands in for that. The record is read before the logs are looked at, so what they hold then is
all the engine wrote. Every open and re-open gets this mark once it holds, at the end of the logs and for an
epoch that logged nothing. Its cursor is the place after the last byte logged, so an empty iteration or
epoch moves it nowhere, and with no byte at all it is the run's start. After it the call sends nothing more
and waits for its `cancel`. An epoch of an engine that records no history answers `not_recorded` and gets no
mark, but for one that never started, which logged nothing.

**A resumed legacy run is followed from its first epoch whose engine records history**, and the follower
waits there as for any run. Whatever the run directory holds of the epochs before is not given: the run's
start, a `tail` and a cursor in one of those epochs' iterations all reach no further back than that epoch's
first iteration. An iteration's `meta.json` says its `epoch` and `firstIteration`, the number of the first
one its engine made; one that names no epoch counts as an earlier engine's. So an iteration without a record
is passed over when it is from before the recording epoch, and is `history_incomplete:<number>` when it is of
that epoch, or may be: when an earlier recording epoch's records are all missing. A mark's cursor is still the
place after the last byte that the run directory holds, theirs included. **When all the epochs are legacy, the
latest alone decides** between the mark of one that never started and `not_recorded`, whatever the run
directory holds or lacks of the others.

**What was lost is never taken for what was not written yet.** An engine makes an iteration's log, though it
stays empty, before the record, and writes `status.json` after the record of the iteration it names. So a
followed iteration that has its record and no log ends the call with `history_incomplete:<number>`, the
latest one too, while the engine runs as after it. Before a mark names the epoch, and before a cursor past
what the logs hold is refused, the worker looks for the record of the iteration that `status.json` names, if
it is of a recording epoch the call names, and answers `history_incomplete:<number>` without it.

**The controller opens a call only for an accepted latest epoch**, and names the accepted epochs up to it.
While the run has no assignment or the latest one's acceptance is not in the catalogue, the follower says
that it waits, and no mark of an earlier epoch ends it; with no welcomed link it says that it is offline,
and a lost link drops what was not yet given, the mark included, which the next call asks for again from the
last cursor given. A worker that lacks a named assignment's record answers `history_incomplete`, with
no number, as no iteration is meant: the follower's last word.

**A failure that passes ends no follower.** After a lost link, a worker that stays silent (`worker_silent`:
the `open` was not handed over, no head came, or nothing came in the body) or one that is too busy (`busy`),
the call is [given up](#the-run-services-calls) and, once its place is free, the next one goes on from the
last cursor given, so a follower never has two calls. When no head came the follower says that it is
offline, and it says nothing of the node for the other two. A later call that finds every place of the link
taken waits for one. Any other failure after the first call is opened is the follower's last word.

**Every mark of an end and every `not_recorded` is read for the call's epoch**
([`late_error_is_for_its_epoch`]): when a resume has committed a later one, the old call is
[disposed of](#the-run-services-calls) and the follower goes on into the new epoch, from the same cursor,
once its place is free. It does so too after a mark that named what was then the latest epoch. Each of its
reads of the catalogue judges the client's token again.

**The log stream** of the API (`ralphd.dist.controller.streaming`; [its messages](controller-api.md#streaming))
passes a follower's records on to one client. A record makes one or more messages of at most 8 KiB of the
log, each whole lines or a part of one line: a line that no message holds is cut between characters, and the
start of a character that a `piece` ends in waits for the next record. Each part is marked `unfinished`, the
one that ends the line too, which holds no other line; a record's `inside` says so of the first message
after a restart within a line. **A message's `id` is the cursor after
its own bytes** ([`stream_resumes_exactly`]), inside a record too, so a client that starts again from any
`id` it was given gets exactly the rest. The controller keeps no viewer: the cursor is all there is of one.

The stream's `end` waits for the final mark of an epoch, and then for one read of the catalogue to say both
that the epoch has its verdict and that it is still the run's latest; until then the follower goes on, into a
later epoch too.

**The client's token is judged again every 2 seconds, on a timer of its own**, in both streams: also while the
client takes nothing of what is sent, and after the stream's ending while its last bytes still wait for the
client. Once a look finds that it holds no longer, nothing of the history is given to the connection any more,
a message that was waiting for the client to take the ones before it included: what is held for the viewer is
freed at once, its call is given up, and the stream's `error` is sent in its place. An ending that was decided before that stays the only one. 2 seconds later the connection is
dropped with whatever is still buffered for it, so a client that does not read keeps neither its connection,
its place nor its call for more than 5 seconds after its token's end.

**A viewer that stalls is dropped**, and lines are never skipped. **The stall time runs only while bytes of
the answer wait to be sent and the client's socket takes none of them**
([`stall_is_blocked_output`]): the controller looks every half second at what waits in its process, with TLS
what waits encrypted too, and what the kernel has not sent for want of room at the client, so a stream that is
idle or offline never stalls, however long, and a client that reads slowly is not taken for one that does not. After `viewer_stall_timeout` seconds (5 unless configured) the viewer's call is disposed of
with what it buffered, its place and credit counted until the worker's ending as
[any call's](#the-run-services-credit) are, the messages that wait to be sent, an event stream's page too, are
freed at that same moment, whatever the client still takes, and `dropped` is the stream's ending: it is given to the
connection, which is dropped 2 seconds later with whatever it still buffers. Where an ending was decided
before, or the token's end was found, the stall only drops the connection. A stream's ending gives its call
up before it is sent, so disposing of the call never waits for a client. While a message waits for the
client to take the ones before it, the viewer's call is lent no more credit and no record is read for it:
a viewer holds at most the data frames its call had been lent, at most the pool less the other places'
frames, one record's messages, or of an event stream one page's, and what the connection buffers: less than
its high-water mark and one message.

**The event stream** of the API ([its messages](controller-api.md#the-event-stream)) reads the catalogue and
asks no worker. One read takes at most 100 committed events after the last one sent, and no other once their
contents reach 64 KiB; the next read is made only when they are with the connection, so a viewer holds no
more. A read that finds no event says, in the same read, whether the run's latest epoch has its verdict,
which ends the stream. Each read judges the client's token again, and when there is nothing to send one is
made every half second. A stream holds one of the `max_clients` places.

### The shared connection

Each side has **one writer** (`ralphd.dist.protocol.writer`). It hands frames to the socket one at a time,
each only when the connection's own send buffer is below 64 KiB, and chooses a frame only then, so a frame
never waits in the process behind more than that and one frame. The send buffer is everything of the
connection that the process still holds: with TLS also what waits, encrypted, for the TCP socket. At the
worker it runs from the `welcome` on; the frames before that, the opening and the `hello`, are sent one by
one.

Two queues wait for it: the protocol's frames, in the order they were queued, and the run service's. **The
protocol's go first** ([`control_before_bulk`]); after 32 of them, or 256 KiB of them, in a row, one
waiting service frame goes ([`bulk_not_starved`]), so neither queue starves the other.

In the service's queue the calls that have a frame ready **take turns**, one frame each, and a call that
waits for credit or has nothing to send is passed over. At the worker a call's head, data, marks and
ending keep their order and use its turns; only data needs credit. At the controller each call has at
most one `open`, one merged `grant` and one `cancel` waiting.

**Two exceptions to the turns** ([`endings_do_not_queue`]). The data frame that completes the length a head
announced and the call's `end` or `error`, or the head of an empty body and its ending, are one turn: such
a frame waits until the ending is decided, the ending is the next frame on the connection once the send
buffer allows it, and nothing comes between the two. At the first boundary outside such a pair, waiting
cancels, and the worker's answers to them, go ahead of both queues, in the order they came. An ending
decided earlier that waited behind data without credit is such an answer, and the cancel sends it at once,
on an idle link too. An ending already sent is never sent again, and neither an ending nor a cancel waits
for credit.

The controller's reader of a worker's connection never waits for a client: a data frame is put in its
call's buffer, which credit bounds, and the next frame is read. So a client that takes nothing holds back
no event of the worker's.

### Dispatch and launch resends

**Dispatch** (`ralphd.dist.controller.assignments`) gives a queued job its run's first assignment: at
submission and after each welcome, in one ledger transition that creates the run, the assignment (epoch
1, delivery `sent`) and takes the job off the queue. That commit is the point of no return; the
`assignment` frame follows it, never the other way round. A controller killed before that commit leaves
the job queued and nothing else, and its next start dispatches it at a welcome. One killed after it, the
acceptance recorded or not, leaves that one assignment: the next welcome resends it, same id and payload,
while the worker reports it `pending` or, still `sent`, lacks it, and the launcher's idempotent start
keeps it to one engine. A job goes to the node it named, or to the
first eligible node by name. It stays queued while that node has no welcomed link, while its run is held
(`hold_admission`) or belongs to another job (`owner_check`), and while the stop stands. A run is
dispatched once: a later assignment is a resume. Its owner, node and installation never change.

**Resume** is the admin verb `resume`, the only source of an epoch past the first. In one ledger
transition it checks, in this order, and refuses with the first that fails: no stop (`stopped`); no hold
of the run (`held`); the run's current assignment is its owner job's and no second job names the run
(`run_owned`, `owner_check`); the current epoch has a committed verdict (`not_settled`) that is `failed`
or `aborted` (`succeeded`), both by `resume_needs_verdict`; and the run's pinned node has a welcomed link
and is registered with the pinned installation (`node_absent`). A run that has a job or a run row and was
never assigned is `not_settled`; before all of these, one that has neither is `run_not_found`.
A lost link, however long it has been lost, is no verdict, so it never authorizes a new epoch. The
assignment (the next epoch, delivery `sent`) is sent once the transition is committed, and is resent
under the rules of "Resends" below.

**Execution authority** belongs to the run's current epoch (`epoch_check`). The controller neither sends
nor resends an assignment of an older one. The worker records no assignment older than one it holds for
the run, the link ending as for any frame it cannot record, and starts no record a later epoch has
superseded. The engine refuses a command bound to another epoch (`other_epoch`) and applies nothing. A
frame or command with no epoch is refused by its schema.

The worker's `accepted` is classified like any frame and moves the delivery to `accepted`; under a hold or
the stop nothing moves. Its `live` frame is judged as an `accepted` one is and writes nothing: no
catalogue field records that an engine runs. Its `finished` frame commits the completion ("Completion").

**A settled epoch keeps its history.** A resume removes nothing of the epochs before it, and their
evidence is never refused for its age: each item is compared with its own assignment's committed history.
An equal event, tuple, result or acceptance is acknowledged and changes nothing. One that differs holds the
run by its kind: another tuple `completion_conflict`, another event or one past the final
`history_conflict`, another answer `command_conflict`, another epoch named for the assignment
`execution_mismatch`. Nothing beyond a settled epoch's history commits, and a held run's later evidence is
still judged (`held_evidence_still_judged`).

**A settled epoch's commands execute nothing.** A `command` frame sent under an earlier epoch that the
worker receives after the resume is answered from that assignment's `finished` record: `engine_gone`, an
`abort` `already_exited`, the same answer from the log after a restart. The controller sends nothing but a
`lookup` for an unanswered binding of an earlier epoch, so a retry is answered from the catalogue or by
that lookup, and neither a command nor an abort of an earlier epoch reaches the new engine.

**A future epoch stops the controller**, whatever type of worker frame names it. A frame that names an
assignment the catalogue lacks, or an epoch past the latest it issued for the assignment's run or for the
run the frame names, is stop evidence (`unknown_assignment`). This covers `accepted`, `live`, `events`,
`result`, the tuple of `finished`, and `position_query`, which names only a run and an epoch. A lock
holder names no catalogue, so one at an epoch the catalogue never issued is judged as a held lock.

**Resends.** A frame is the only source of launch authority, and a welcome reissues what may have been
lost: a `resend` for each of the installation's assignments that its manifest reports `pending`, and for
each one still `sent` that the manifest lacks, provided it is assignable now: its run's latest epoch, not
held, no stop and no verdict (`resend_only_if_assignable`), and no abort bound (`abort_bars_launch`).
Authority already delivered is not recalled.

**Renewal check.** The controller's proof that the earlier epoch ended is not enough for the next one:
another process may take the run's lock after the send. So on the first delivery and on every resend of a
resumed assignment (an epoch past the first) that the worker has not recorded, or has `pending`, and of
which the launcher holds nothing (`none`), the worker checks the predecessor before it writes or keeps any
authority (`worker_refuses_live_predecessor`). Authority it held for the assignment is dropped first. Then
all of these must hold:

| `case` when it does not | What must hold |
|---|---|
| `record` | the worker's record of the epoch before is `finished` or `never_started` |
| `launcher` | the launcher reads that assignment `exited`, `cancelled` or `refused` |
| `lock` | the run's lock is free |

If one does not, nothing is written, no `accepted` is sent and nothing is started. The worker logs one
`stale_epoch_live` evidence entry, its body the run, epoch, assignment and case, and sends it as an
`evidence` frame; every `hello` carries it until it is acknowledged. The controller holds the run
`stale_epoch_live`, from the frame or from the manifest; a report that does not fit its assignment holds or
stops as a `history_unavailable` one does ("Ingesting events"). A launcher that cannot be read gives no
authority either: the link ends, and the next welcome resends. The launcher is asked for the assignment
itself first. One it already has is not checked and is granted nothing: nothing is asked about its
predecessor, so a predecessor that cannot be read does not end the link. One the launcher took while the
check was being made counts as one it already has.

### Commands

`ralphd.dist.controller.commands` holds the controller's side. A client's id is bound once, in one
transition, to the run, the epoch and id of the run's current assignment, the kind, the canonical
arguments (`id_bound_once`) and the principal that asked. The `command` and `lookup` frames, the worker's
log, the manifest's command entries, refusal evidence and the engine's inbox carry that principal as
`{"id", "name"}`, taken from the binding and never from a caller's body, or `null` for a binding made
before the upgrade.

A request is judged in this order:

1. its kind and its shape: `unknown_command_kind` or `bad_request`, whether or not the id is bound;
2. its id, when that is bound. The id of a command bound before the upgrade is refused
   `command_id_reused` even for the same run, kind and arguments, and so is an id that another principal,
   or a write other than a `command` or an `abort`, has bound. With the same run, kind and arguments the
   request is a retry of the binding, whatever has happened since to the run or its node; with anything
   else it is refused `command_id_reused`;
3. for a new id, whether its run exists (`run_not_found`) and whether it may be bound now.

No refusal contacts a worker. A new id is refused under
the stop, under the run's hold and, for a command that is no abort, while the run's node is not connected
and welcomed (`command_refused_offline`): nothing is bound.

An abort is a command of kind `abort` with no arguments, bound only to a current assignment that has no
verdict, that its worker has accepted and whose node has a welcomed link (`abort_needs_live_link`): else
`already_finished`, `abort_not_accepted` or `abort_unavailable_offline`, the first that applies, and a
run that exists with no assignment `abort_not_accepted`. Once it is bound it is delivered and answered like any
command, and that assignment's launch authority is never sent again, whatever is restarted
(`abort_bars_launch`).

The frame is chosen as it is sent, under the ledger lock (`command_state_at_send`), and goes to the
binding's installation alone. Either type carries the generation of the commit that made the binding,
whatever has been committed since:

| Binding | Run | Sent |
|---|---|---|
| answered | any | nothing |
| unanswered, its assignment the run's latest and with no verdict | no hold, no stop | `command` |
| unanswered, its assignment settled or resumed past | no hold, no stop | `lookup` |
| unanswered | held, or the stop | nothing; it stays unanswered |

A binding is sent when it is made, and every unanswered one of an installation again at each welcome of
it, in the order they were bound and after that welcome's resends. An unacknowledged frame is repeated only
while it would still be chosen; otherwise the link ends, and the next welcome chooses again.

A `result` naming an id the catalogue does not bind, or binds to another run, epoch or assignment, stops
the catalogue (`unknown_binding`) and answers nothing. One whose answer or result is unequal to the
committed one holds the run (`command_conflict`), and the committed answer stands.

The first `result` naming a binding's id, run, epoch and assignment, or the reply a manifest carries,
becomes its answer, for good, and releases the requests waiting for it. A request that no answer reaches
within the request timeout is told `pending`; the binding stands, and a later request with the id reads it.

The controller logs to stderr how a command's answer travels. Each `command` or `lookup` queued on a link
is `controller: command '<id>' is sent as <type> on link <n> of <node>`, a retransmission logging nothing,
and each request that finds the answer already committed is
`controller: command '<id>' is answered from the catalogue`.

### Commands at the worker

`ralphd.dist.worker.commands` handles a `command` or `lookup` frame. It takes one lock per command id
across reading the log, registering the execution and writing `begin`, so two deliveries of one id make
one execution. An execution belongs to the worker process, not to the link that brought the frame.

A logged id answers from its log, whichever frame names it: `done` its answer, `unfinished`
`indeterminate`, and `begin` of this process joins the execution in flight. A `begin` that no execution of
the process holds is written `unfinished` (`unfinished_is_final`), at the worker's start and whenever one
is met later: it answers `indeterminate` for good and is not forwarded again. A log that cannot be read
answers nothing. A logged id with another binding is refused: nothing is answered or changed, and the
refusal is logged once as evidence of kind `binding_refusal` (the id, the binding logged and the one
received), which the next `hello` carries and which stops the catalogue there.

An id with no log is executed only for a `command` whose binding's assignment has a `live` record of that
run and epoch, or for an `abort` a `pending` one, with no record of a later epoch of the run
(`command_admission`). Every other case is
answered at once, `done` without a `begin`, durable before it is sent (`durable_negative_answer`):

| Record | `command` | `lookup` | Evidence `source` |
|---|---|---|---|
| none | `superseded` | `superseded` | `log` |
| `pending` | `superseded`; an `abort`, of the run's latest epoch, is executed: `cancel` | `superseded` | `record` |
| `live`, of the run's latest epoch | executed; an `abort` as `stop` | `superseded` | `record` |
| `finished` | `engine_gone`; an `abort` `already_exited` | `superseded` | `record` |
| `never_started` | `superseded`; an `abort` `already_exited` | `superseded` | `record` |

A `command` for a `finished` record is not answered `superseded`, since its engine ran
(`finished_record_answer`). An abort's answer says what its own id did, not how the assignment ended: one
that is first met at the `finished` record of an engine another abort stopped is `already_exited`, and
only the abort whose signal ended the engine is `stopped`.

The worker logs each `result` frame as it hands it to the link,
`worker: result of command '<id>' sent on link <n> as frame <number>`, and its link ack,
`worker: result of command '<id>' acknowledged on link <n>: <disposition>`. A `result` with no second line
was never acknowledged.

An execution writes `begin`, durably, before the engine is given anything or the launcher is sent an
abort. For a command that is no abort it then asks the launcher: a
`live` engine gets the command in its epoch's inbox, and a write that fails is made again; an engine read
`exited`, `cancelled` or `refused` is `engine_gone`, and an `ambiguous` one `indeterminate`; any other
reading is asked again. After the forward the engine's reply is looked for every 0.1 s: its `ok` or
`refused`, with its result, is the answer. An engine read `exited` or `ambiguous` with no reply to read
leaves the command `indeterminate`. `done` is written only from that evidence (`answer_from_evidence`),
with its `source` `engine` or `launcher`, and the answer is then sent on the newest welcomed link. An
answer that finds no link is not lost: the next welcome delivers the binding again, and the log answers.
A negative answer or a `begin` that cannot be written ends the link, so the next welcome delivers it
again. An id that got no log is then handled as new. A `begin` that reached the log but whose write failed
has no execution: it is `unfinished` when it is met, though nothing was forwarded.

An `abort` sends the launcher `cancel` while the record is `pending` and `stop` once it is `live`, under
its own command id, and the same request again every 0.1 s until the reply answers it. A request or a
reply that is lost, a launcher restarting with it unread included, is so sent again
(`abort_request_retried`), and costs nothing, since an id acts once. A launcher that cannot be reached,
refuses or reads `unreadable` answers nothing yet. The answer comes from the effect the launcher keeps for this id
("The launcher" above), with `source` `effect`. The first row that matches decides:

| The id's effect | The assignment at the launcher | Answer |
|---|---|---|
| `cancelled` | `cancelled` | `cancelled` |
| `none`, and its acting id's effect is `uncertain` | any | `indeterminate` |
| `uncertain` | any | `indeterminate` |
| any | `ambiguous` | `indeterminate` |
| any | not ended | none yet |
| `signalled` | `exited` with outcome `aborted` | `stopped` |
| any | `exited`, `cancelled`, `refused` | `already_exited` |

A worker that dies with an abort begun leaves it `unfinished`, answering `indeterminate`, whether or not
the launcher read it. So that it still acts, every worker start sends the launcher the `cancel` or `stop`
of each `unfinished` abort whose assignment's record is `pending` or `live`, with the same command id
(`abort_reissued_at_start`), one an earlier start marked and sent too (`reissue_every_start`). It is sent
while the launcher reads the assignment neither ended nor `ambiguous`, again every 0.1 s until a reply
names the id's effect, and holds up neither the start nor the link. It changes no answer: the run is
settled from what the launcher then holds.

### The compatibility table

`ralphd.dist.controller.compat.judge` decides each assignment entry by its record, launcher state and
lock, against what the catalogue and manifest hold beside it. The first row that matches decides.

| # | Record | Launcher | Lock | Outcome |
|---|---|---|---|---|
| 1 | any | `ambiguous`, `unreadable` | any | hold `launch_ambiguous` |
| 2 | running | any | any | hold `stale_epoch_live` when the manifest or the catalogue has a later epoch of the run |
| 3 | running | any | any | hold `live_after_verdict` when the assignment has a verdict |
| 4 | `pending`, `live` | any | any | hold `completion_conflict` when the catalogue has its `completion_pending` (`live_vs_completion_pending`) |
| 5 | holds a tuple | any | any | hold `completion_conflict` when it differs from the catalogue's (`first_tuple_final`) |
| 6 | `pending` | `none`, `starting` | free, own | ordinary |
| 7 | `pending` | `live` | own | ordinary, the engine adopted again (`readopt_pending_live`) |
| 8 | `pending` | `exited`, `cancelled`, `refused` | free | ordinary |
| 9 | `live` | `live` | own | ordinary |
| 10 | `live` | `exited` | free | ordinary |
| 11 | `live` | `cancelled`, `refused` | free | hold `execution_mismatch` (`live_vs_never_started`) |
| 12 | `finished` | `exited` | free | ordinary if the tuple agrees with the launcher, else `completion_unproven` |
| 13 | `never_started` | `cancelled`, `refused` | free | ordinary if the pair agrees (`aborted` with `cancelled`, `failed` with `refused`), else `completion_unproven` |
| 14 | any other combination | | | hold `execution_mismatch` (`unlisted_pair_holds`) |

Running is a `pending` or `live` record, or a launcher `live` with the worker's own engine on the lock.
Free also covers a lock held by an identified engine of a later epoch of the same run
(`lock_read_by_holder`). A tuple agrees with an `exited` reading when its evidence and outcome are the
reading's and, where the reading has a final mark, its final is the mark's count. A state behind one the
catalogue committed falls to row 14: a `pending` record read with `none`, `starting`, `cancelled` or
`refused` when the catalogue holds events of the assignment.

### The stop and holds

The stop is one row in the `stop` table, naming every stop cause found with each cause's first evidence.
It is final for the catalogue (`stop_terminal`): later evidence adds causes to it and nothing removes
it. Under it the ledger records evidence only: a frame that proves a further stop cause adds it, and one
that proves a hold cause records the hold.

A hold is one row in the `holds` table per run and cause, with its first evidence, and is never cleared
(`holds_never_lift`). A hold of one run leaves every other run as it was. A hold of a run the catalogue
has never seen also creates that run's row, with no owner and no node.

Both rows keep the generation of the commit that first wrote them.

### The authenticated controller's decisions

The rules that node identity, the two write interfaces and the history reads add are described with their
own surfaces. Each is also one decision of the protocol, with its own guard:

- **Who may open a link.** A frame of the opening has a bound [`opening_always_fits`]. The `hello` is
  admitted only while what the opening proved still holds [`key_current_at_admission`], and a worker of
  another catalogue that proves its key still reaches the stop [`mismatch_reaches_the_stop`].
- **Enrolment and keys.** A name has one open token [`one_open_token`], which every change of the node's
  key closes [`key_change_closes_tokens`] and which one `enrol` alone can use [`enrol_atomic`]. A change
  of a key ends the node's link [`key_change_ends_link`], and a dead key is never taken again
  [`dead_key_stays_dead`]. A worker sends no token to another catalogue [`token_withheld_on_mismatch`],
  replaces a candidate that is dead [`dead_candidate_replaced`], and takes a key as current only when a
  controller accepted it [`promote_only_proven`].
- **A closed start.** A worker listener that another machine can reach needs node keys
  [`offloopback_needs_node_key`], nothing is sent in clear off loopback [`no_plaintext_off_loopback`],
  the directories that hold state are closed to other users [`private_directories`], node names are
  bounded [`node_names_are_bounded`], every route and verb names an action of the policy
  [`unlisted_route_refused`], a version 1 catalogue is upgraded only when drained [`upgrade_needs_drain`],
  and the first admin's token is made once [`no_token_per_restart`].
- **Who asks.** A presented credential that does not hold is refused and never read as `local`
  [`one_credential`], a line of the admin socket needs one under `auth: token` [`socket_needs_principal`],
  a token is judged again where its request acts [`authority_at_commit`], no token grants more than its
  creator has [`no_wider_delegation`], and the client gives a context's token to that context's URL alone
  [`token_stays_with_context`].
- **What a write does.** It is judged and committed in one step [`judged_in_one_step`], with its audit row
  [`audit_with_write`], as the action it was authorized for [`authorized_is_performed`]. Its request id is
  bound to one request [`request_bound_once`] of one principal [`retry_same_principal`]. The rows that
  refused dials leave are bounded [`refused_dials_are_bounded`].
- **What a read says.** A history read that cannot be served now says that the history is unavailable
  [`history_unavailable_is_said`].

### The guards

A guard is one enforcement decision of P that the guard seam can switch off alone, for a test;
production code only asks whether it is on. `ralphd.dist.controller.guards.GUARDS` lists every guard
with the deterministic scenarios that reach it, and the category in which a kill of it shows: the
invariant of F it breaks, the drain contract, or the refusal it gives. A guard with rows of two
categories stands in both.

| Category of the kill | Guards |
|---|---|
| (J1) one launch | [`no_start_without_frame`], [`resend_only_if_assignable`], [`send_revalidates`], [`starting_before_spawn`] |
| (J2) one stream | [`ingest_within_mark`], [`link_order`], [`nothing_above_final`], [`prefix_verified_before_send`] |
| (J3) commands once | [`abort_effect_per_id`], [`answer_from_evidence`], [`command_admission`], [`durable_negative_answer`], [`epoch_check`], [`finished_record_answer`], [`id_bound_once`], [`retry_keeps_command_id`], [`signal_proves_abort`], [`unfinished_is_final`], [`welcome_binding`] |
| (J4) epochs | [`ledger_atomic`], [`resume_needs_verdict`] |
| (J5) exact causes | [`ack_range_check`], [`ack_refusal_reported`], [`entry_agrees_with_launcher`], [`every_entry_cause`], [`failed_scan_counts_attempt`], [`failed_scan_header_only`], [`final_mark_equals_source`], [`final_not_below_buffered`], [`first_binding_needs_empty_manifest`], [`first_tuple_final`], [`frame_agrees_with_launcher`], [`header_before_withdrawal`], [`held_evidence_still_judged`], [`hello_newer_only`], [`impostor_refused`], [`launcher_probe_serialized`], [`launcher_scoped`], [`live_vs_completion_pending`], [`lock_held_across_decision`], [`lock_read_by_holder`], [`manifest_digest_check`], [`manifest_self_consistent`], [`missing_check_own_only`], [`missing_record_after_tuple`], [`observation_beside_any_record`], [`orphan_command_entries`], [`other_root_is_copy`], [`owned_by_reporter`], [`payload_digest_check`], [`probe_before_never_started`], [`readopt_pending_live`], [`record_equality`], [`scan_until_stable`], [`seq_gap_is_contradiction`], [`settled_orphan_record_missing`], [`source_before_identity`], [`stop_records_every_cause`], [`tuple_validated`], [`unlisted_pair_holds`], [`unmatched_exit_ambiguous`], [`welcome_names_own_only`], [`withdraw_on_failed_scan`], [`worker_refuses_live_predecessor`] |
| (J6) verdicts | [`completion_built_from_evidence`], [`launcher_start_reconcile`], [`live_vs_never_started`], [`pidfd_signal`] |
| (J7) stop and holds | [`causes_before_apply`], [`entry_agrees_with_launcher`], [`hold_admission`], [`holds_never_lift`], [`manifest_self_consistent`], [`no_start_without_frame`], [`stop_admission`], [`stop_terminal`] |
| (J8) the abort gate | [`abort_bars_launch`] |
| the drain contract | [`abort_reissued_at_start`], [`abort_request_retried`], [`command_state_at_send`], [`dispose_refused_frames`], [`end_link_on_dead_frame`], [`event_ack_recovery`], [`evidence_logged_before_send`], [`log_every_foreign_lock`], [`mark_required`], [`missing_record_holds`], [`never_started_tuple`], [`reissue_every_start`] |

| Guard whose kill is a refusal | Refusals |
|---|---|
| [`abort_needs_live_link`] | `abort_unavailable_offline`, `abort_not_accepted`, `already_finished` |
| [`codec_before_compare`] | `codec` |
| [`command_refused_offline`] | `node_unreachable` |
| [`owner_check`] | `run_owned` |
| [`run_root_binding`] | `launcher_mismatch` |
| [`welcome_catalogue_check`] | `catalogue_mismatch` |
| [`worker_locked`] | `worker_locked` |

The guards of the authenticated controller are an inventory of their own beside P's:

| Guard of the authenticated controller | Refusals |
|---|---|
| [`key_current_at_admission`] | `node_key_not_current` |
| [`token_withheld_on_mismatch`] | `catalogue_mismatch` |
| [`one_open_token`] | `enrolment_token_revoked` |
| [`key_change_closes_tokens`] | `enrolment_token_revoked` |
| [`enrol_atomic`] | `enrolment_token_used` |
| [`dead_key_stays_dead`] | `key_not_acceptable` |
| [`key_change_ends_link`] | `stale` |
| [`offloopback_needs_node_key`] | `worker_listener_needs_keys` |
| [`no_plaintext_off_loopback`] | `plaintext_off_loopback` |
| [`private_directories`] | `directory_not_private` |
| [`node_names_are_bounded`] | `bad_request` |
| [`one_credential`] | `invalid` |
| [`authority_at_commit`] | `revoked` |
| [`socket_needs_principal`] | `credential_required` |
| [`no_wider_delegation`] | `not_allowed` |
| [`refused_dials_are_bounded`] | `node_unknown` |
| [`opening_always_fits`] | `opening_too_long` |
| [`request_bound_once`] | `command_id_reused` |
| [`retry_same_principal`] | `command_id_reused` |
| [`oversize_notice_is_fixed_size`] | `manifest_too_large` |
| [`upgrade_needs_drain`] | `upgrade_needs_drain` |
| [`unlisted_route_refused`] | `unlisted_route` |

The guards of the journal and of the fencing of launches are a third inventory:

| Category of the kill | Guards of the journal and of fencing |
|---|---|
| refusal: `catalogue_missing` | [`classify_before_write`] |
| the drain contract | [`controller_time`] |
| refusal: `controller_locked` | [`journal_lock`] |
| refusal: `upgrade_needs_drain` | [`format_value_read`] |
| the drain contract | [`journal_first`], [`journal_repeats_catalogue`], [`mark_before_effect`], [`second_change_fatal`], [`tried_before_journal`] |
| refusal: `mark_unreadable` | [`unreadable_mark_refuses`] |
| refusal: `mark_behind` | [`crash_never_refuses`] |
| refusal: `catalogue_old` | [`predecessor_fits`] |
| refusal: `journal_rolled_back` | [`offline_same_table`] |
| (J1) one launch: a frame of a connection that is not the current one was acted on | [`current_connection_only`] |
| (J1) one launch: an epoch that is over was accepted again | [`epoch_floor`] |
| (J1) one launch: what a run did to its own directory decided an acceptance | [`authority_outside_run`] |
| (J1) one launch: a permit that had become `consumed` was overwritten by a new request | [`authority_lock`] |
| (J1) one launch: a request number was used twice | [`request_number`] |
| (J1) one launch: an engine was started for a request that a newer one had replaced | [`request_bound`] |
| (J1) one launch: a permit could be used again after its engine was started | [`permit_consumed_once`] |
| (J1) one launch: an engine was started for a refused assignment | [`spawn_checks_refusals`] |
| (J1) one launch: a request was made over a permit that could not be read | [`unread_permit_never_unconsumed`] |
| (J1) one launch: a request was made beside a file that could not be read | [`unread_authority_bars`] |
| (J1) one launch: a request followed from a file that a listing missed | [`listing_never_proves_absence`] |
| (J1) one launch: a permit of a refused assignment still counted after a part of the refusal was durable | [`refusal_one_write`] |
| (J1) one launch: a launcher that is new was not told a stop that is owed | [`stop_owed`] |
| (J1) one launch: an engine that an unfinished stop had not reached was left running by a new launcher | [`unfinished_stop_goes_on`] |
| (J1) one launch: an inventory lacked what a write of the authority directory said | [`authority_completes_records`] |
| (J1) one launch: an inventory passed although a file that it needs could not be read | [`needed_file_fails_scan`], [`barred_acceptance_needs_file`] |
| (J1) one launch: a file that nothing needs any more failed an inventory | [`need_ends`] |
| service: a data frame of an earlier connection reached a call of the current one | [`current_connection_only`] |
| leak: a credential was written into the journal | [`no_credential_journalled`] |

A guard whose kill is none of those has a category named for what breaks:

| Category of the kill | Guards of the authenticated controller |
|---|---|
| audit: a write took effect without its audit row, or under a row that names another action | [`audit_with_write`], [`authorized_is_performed`] |
| mint: a start made a credential that it must not | [`no_token_per_restart`] |
| key: a worker took as current a key that no controller had accepted | [`promote_only_proven`] |
| leak: a credential was sent to a controller it was not meant for | [`token_stays_with_context`] |
| drain: a node could not get back in, so what waits for it never ends | [`dead_candidate_replaced`] |
| (J7) stop and holds | [`judged_in_one_step`], [`mismatch_reaches_the_stop`], [`oversize_evidence_kept`] |
| service: a rule of the run service did not hold: a frame of it reached the ledger or waited behind the worker's handler, a call's deadline, disposal or single ending did not apply, a link's credit account did not balance, bound its sender or keep a frame for every call, the writer's order on the shared connection did not hold, the worker's disk had no bound, a history read served a file that is not one of its operation's own or passed off a cut body as whole, a follower was told that an epoch's log is complete without proof, or an earlier epoch's end ended it, a history read's `503` did not say that the history is unavailable, a message of a log stream had an id that does not resume after it, or a stream with nothing waiting for its client was dropped as stalled | [`service_changes_nothing`], [`service_passes_the_backlog`], [`credit_conserved`], [`credit_bounds_sender`], [`credit_reserved_per_call`], [`credit_freed_when_consumed`], [`unsent_open_is_bounded`], [`cancel_is_bounded`], [`call_limit_covers_heartbeat`], [`abandoned_call_is_disposed`], [`call_ends_once`], [`control_before_bulk`], [`bulk_not_starved`], [`endings_do_not_queue`], [`hung_read_keeps_its_thread`], [`disk_read_is_bounded`], [`path_confined`], [`last_byte_waits_for_end`], [`log_end_is_proven`], [`late_error_is_for_its_epoch`], [`history_unavailable_is_said`], [`stream_resumes_exactly`], [`stall_is_blocked_output`] |

A structural test reads the package's source and holds two things of it: each required entry point
(a worker's connection, an admin request, the launcher's and the worker's own work) comes to its
guards along calls the test names, with every place a guard is asked about among them; and whatever
writes a catalogue table is called only from a ledger transition. Every function that commits a
transition says who writes: a client's write takes its request, whose principal is required, and the
others are those a worker's frame or the process start drives, a `backup`'s outcome, whose principal is
that of its `started` row, and the one transition of [counted refusals](#counted-refusals), which writes
audit rows of refusals and nothing else. A request of a caller who is nobody goes to that transition
alone. The ledger's own commit, which
writes the generation, is called only by that transition and only under the ledger's lock; the
statements that create and migrate the schema run only before there is a ledger. A function that is
only named, or looked up in a table and not run, is not called. The test plants the removal of each
named call in a copy, of the callee's name and of the call alone, and requires the check to report
both. The fake engine holds `source_before_identity`, so no line of the package asks about that one.

A frame the codec refuses is judged as plain JSON with [`codec_before_compare`] off.
`test_dist_guard_inventory.py` holds a map written apart from the registry. It fails when the two
differ in a guard, a category, a refusal or the exact test named as a witness, and when this page or
the code names a guard one of them lacks. It then runs each listed scenario to see that it reaches its
guard. Of the start refusals, only the worker listener's and the unlisted action's are switchable.
For the authenticated controller's guards it also holds five lists to one set, so that an id missing from
any one fails it: the registry's `WAVE_GUARDS`, the test's own map, the ids this section names outside the
guards' tables, the ids in the guard column of the two tables of these guards, and the ids the code asks
about.

`test_dist_guard_disabled.py` runs the scenario of each of F.2's rows 1 to 76 again, both of row 72's,
with only the row's guard, or its two guards, switched off. A row is killed only when the scenario
fails the one assertion nominated for it, which names the row's category, and every disabled decision
was reached. A scenario that passes, another assertion, a crash, a timeout or a failed setup is no kill.

Each other guard has its own such scenario, `test_guard_<guard>[<variant>]`, and
[`record_equality`] one for each record kind its equality functions compare: an assignment, a command
binding, the target a result names, an event and a completion tuple. The same test module runs each
one clean and then with its guard switched off, and a kill also needs the guard to have been asked at
the transition the scenario nominates. The authenticated controller's guards have such scenarios too, in
the registry, the test's map and the disabled runs, and are counted apart from P's. So are those of the
journal and of fencing, whose registry is `FENCING_GUARDS`.

## The refusal and hold matrix (D.3)

Each start refusal, wire refusal, hold cause and stop cause is named here with the evidence that
raises it and what it leaves unchanged; the refusals of an admin verb are in the status table of "The
admin interface". A stop is catalogue-wide and terminal; a hold is per-run and permanent; nothing in
the package clears either. A stop takes precedence over holds. The row numbers are those of D.3.

The tests of rows 11 to 38 name their evidence as delivered (`ralphd.testing.distfake.arrivals`: by
link and number, or by correlation id, as text or binary, and how many times it arrived) before they
assert what it refused, an exception included, and
`tests/component/distributed/test_dist_refusal_matrix_fixtures.py` reads their source to hold them to
it.

### Start refusals

Each leaves the catalogue, its `-wal` and its `-shm` byte for byte as they were, creates nothing but the
controller's lock file, and opens no listener or socket. The one exception is a migration whose result fails
the consistency check: the file has been opened by then, so its `-wal` may have been checkpointed, but its
version and rows are as they were.

| Row | Situation | Refusal |
|---|---|---|
| 1 | `--init` with an existing file or only its `-wal` | `already_initialised` |
| 2 | ordinary start, no file | `catalogue_missing` |
| 3 | zero length, or SQLite without the schema or id | `catalogue_empty` |
| 4 | not SQLite, truncated, failing `integrity_check`, or invalid metadata | `catalogue_corrupt` |
| 5 | an I/O error on the file or its `-wal` | `catalogue_unreadable` |
| 6 | a relation of the consistency check fails, in the file or in what a migration makes of it | `catalogue_inconsistent` |
| 7 | a schema newer than this build | `catalogue_too_new` |
| 8 | journal mode not WAL, or a schema older than the oldest migration | `catalogue_unsupported` |
| 9 | a relative, symlinked, hard-linked or non-`realpath` path | `catalogue_path_unsupported` |
| 10 | the controller lock is held | `controller_locked` |
| none | a version 1 catalogue that is not drained ([format marks](#format-marks-and-the-refusal-of-an-undrained-a1-directory)) | `upgrade_needs_drain` |
| none | the directory of the catalogue or of the admin socket is open to group or others, or another user's | `directory_not_private` |
| none | a verb or command kind names no action of the policy (judged before the worker listener) | `unlisted_route` |
| none | with `auth` `token`, the file at `first_admin_file` is not what [a crash of the first start](#the-first-admins-token) leaves; judged before a migration when one is due | `first_admin_file_unsafe` |
| none | the file at [`--token-file`](#recovering-an-admin-token) exists and is not what a crash of an earlier recovery leaves | `first_admin_file_unsafe` |

The worker listener's refusal is judged before all of these, and creates not even the lock file:

| Situation | Refusal |
|---|---|
| `listen_host` outside loopback without node keys, API tokens and TLS or the proxy option, or `plaintext_behind_tls_proxy` with `node_auth` `none` (see [The worker listener](#the-worker-listener)) | `worker_listener_needs_keys` |

### Opening refusals

Each closes the connection before it is a link and changes nothing but the refusal's count (see
[The opening](#the-opening)).

| Situation | Refusal |
|---|---|
| a `connect`, `join` or `hello` of a version the controller does not speak | `unsupported_version` |
| a `connect` of an unregistered name | `node_unknown` |
| another identity than the node's, or a `hello` that does not name the node and identity of stage 1 | `identity_mismatch` |
| a `connect` of a node without a key under `node_auth` `key` | `node_key_missing` |
| a `connect` of a node with a key that does not name its current one | `node_key_not_current` |
| a `hello` after the node's key changed, or it was revoked, since its connection's opening | `node_key_not_current` |
| a `connect` of a revoked node | `node_revoked` |
| a `proof` that does not verify | `bad_proof` |
| an `enrol` whose key is no valid one or not the one its `join` named, or whose signature is not its own | `bad_proof` |
| an `enrol` whose token is none of the node name's | `enrolment_token_invalid` |
| an `enrol` under the stop | `stopped` |
| an `enrol` of a name registered with another identity | `node_registered` |
| an `enrol` of an identity registered under another name | `identity_registered` |
| an `enrol` with a used token, but the repeat of the one that used it while its key is current | `enrolment_token_used` |
| an `enrol` with a closed token | `enrolment_token_revoked` |
| an `enrol` with an open token past its expiry | `enrolment_token_expired` |
| an `enrol` of a dead key or of another installation's | `key_not_acceptable` |
| a frame of stages 1 and 2 above 4,096 bytes | `opening_too_long` |
| an upgrade that carries `Origin` | `browser_request_refused` |
| a connection beyond `max_unwelcomed_connections` without a `welcome` | `too_many_unwelcomed` |

### Provisioning refusals

Nothing is created or sent.

| Row | Situation | Refusal |
|---|---|---|
| 39 | worker `--init` over an existing state directory or marker | `already_initialised` |
| 39 | worker start with either identity missing or unreadable | `installation_missing` |
| 39 | worker start with the two identities differing | `installation_mismatch` |
| 39 | worker start with no catalogue bound but records, or an unreadable binding | `installation_inconsistent` |
| none | worker start over an unmarked state directory that is not drained | `upgrade_needs_drain` |
| none | worker start, `identity`, `join` or `join --rotate` of [format 3](#the-value-of-a-format-mark) over b1's state directory that is not drained | `upgrade_needs_drain` |
| none | the same over a state directory without a format mark | `format_mark_missing` |
| none | the same over a format mark of a greater format | `format_mark_newer` |
| none | the same over a format mark that cannot be read or synced | `format_mark_unreadable` |
| 39 | `register` of a name that has an identity | `node_registered` |
| 39 | `register` of an identity another name holds | `identity_registered` |
| none | a second worker start on one state directory | `worker_locked` |
| none | worker start or `--init` with its state directory, run root, authority directory or launcher socket's directory open to group or others, or another user's | `directory_not_private` |

### Launcher refusals

A refused start serves nothing. A refused request changes no state.

| Situation | Refusal |
|---|---|
| a second launcher of one run root | `launcher_locked` |
| a start with the socket's directory, the run root or its authority directory open to group or others, or another user's | `directory_not_private` |
| a start over an unmarked run root that is not drained | `upgrade_needs_drain` |
| a start of [format 3](#the-value-of-a-format-mark) over b1's run root that is not drained | `upgrade_needs_drain` |
| such a start over a run root that is there without a format mark, an empty one too | `format_mark_missing` |
| such a start over a format mark of a greater format | `format_mark_newer` |
| such a start over a format mark that cannot be read or synced, or a run root that cannot be looked at | `format_mark_unreadable` |
| a start over a launcher generation record that cannot be read | `generation_unreadable` |
| a request that is not one of the launcher's wire | `bad_request` |
| a run id that is not one directory name, or starts with a dot | `bad_run` |
| an id whose record or effect records name another run or epoch | `assignment_mismatch` |
| no readable run-root marker | `marker_missing` |
| the launcher's disk fails, or it cannot read the permit of a numbered request | `io_error` |
| the worker's run root or marker differs from the launcher's | `launcher_mismatch` |

### Wire refusals

Nothing of a refused message is applied. After the welcome each refused frame here ends the link, as a
protocol error ("Versioning and unknown types"); a numbered frame disposed `refused` does not.

| Situation | Refusal |
|---|---|
| a `hello` of a protocol version this build cannot drive | `unsupported_version` |
| a frame of a type that is not defined, `log` and `service` among them | `unknown_frame_type` |
| a frame type sent by the side that does not send it | `wrong_sender` |
| a binary message; the transport is aborted | `binary_frame` |
| a worker's `controller_url` that is not `ws://` or `wss://` | `bad_url` |
| a TLS context for `ws://`, or one that does not verify chain and hostname | `unverified_tls` |
| a worker's `ws://` dial of a host that is neither a loopback literal nor `localhost`, or one connected off loopback | `plaintext_off_loopback` |

### Hello refusals

Nothing is applied or superseded, the live link is kept, and the refusal is counted.

| Row | Situation | Refusal |
|---|---|---|
| 33 | a registered name with another identity, also at a low attempt | `identity_mismatch` |
| 33 | an unregistered name | `node_unknown`, in the disconnect history too, which is bounded |
| 33 | an unbound hello with a non-empty manifest | `unbound_manifest` |

[A notice](#the-manifests-limit) of a manifest over the limit is refused too, and unlike these it
supersedes the node's live link:

| Situation | Refusal |
|---|---|
| a notice that passes the admission and proves no stop | `manifest_too_large` |

### Stop causes a hello raises

Each ends the hello's link before any welcome.

| Row | Evidence | Stop cause |
|---|---|---|
| 11 | a worker generation above the catalogue's | `gen_ahead` |
| 12 | an assignment of this catalogue unknown, different or at a future epoch, or a tuple or watermark at one | `unknown_assignment` |
| 13 | a watermark beyond what is committed | `watermark_ahead` |
| 14 | a command binding, an orphan entry's or a logged `binding_refusal`'s included, unknown or different; a `result` frame naming one stops the catalogue too | `unknown_binding` |
| 15 | another catalogue id | `catalogue_mismatch` |

### The stop standing

| Row | While the stop stands | Outcome |
|---|---|---|
| 16 | every `hello`, and every mutating admin verb (after a controller restart too) | the hello is refused and the verb answers 503, both `stopped`; a numbered frame on a link that outlived the stop is disposed `refused`, so no event is committed or acknowledged; the reading verbs answer |

### Reports with no authority

Nothing of the report is applied and no run changes. The link ends, and the node takes no work until a
later hello is accepted.

| Row | Report | Outcome |
|---|---|---|
| 34 | the registered installation's hello with a failed scan, a digest that does not verify or `launcher_mismatch` | it supersedes the node's link and its attempt counts; its own link is cut unwelcomed (a failed scan's header evidence still stops) |
| 34 | a numbered frame with other bytes under a number already applied | the link ends |

### Holds a worker's report raises

Each holds its own run: it gains no assignment, acceptance, tuple, verdict or position, and other runs
proceed.

| Row | Evidence | Hold cause |
|---|---|---|
| 17 | a lock-only entry for a run the catalogue does not know; a later `submit` of it is refused `held` | `unknown_run` |
| 18 | another installation's entry, event, tuple or result for a known run, or another installation's or run's holder of its lock; no stop | `conflicting_copy` |
| 19 | an unrelated holder that keeps a run's lock, classified as step 7 of "The manifest transition" says | `unknown_run`, `conflicting_copy`, `unexplained_lock`, `execution_mismatch` or `holder_record_missing` |
| 20 | an event at a committed position with other content, one above a pending or settled final, or one past the next position, once delivered; a frame lost with its link holds nothing | `history_conflict` |
| 21 | a second, different tuple; a tuple below the committed position or the highest buffered seq | `completion_conflict`, with `completion_unproven` when the launcher contradicts it |
| 22 | a tuple with `null` evidence, another id, an outcome its evidence does not give, or one the launcher's read contradicts, on a manifest entry or a `finished` frame; also beside a held lock, with that lock's own cause; nothing settles | `completion_unproven` |
| 23 | an accepted assignment's record gone, or a known, identical orphan command entry | `holder_record_missing` |
| 24 | a completed record reading live again: before its verdict, and after | `completion_conflict`, `live_after_verdict` |
| 25 | a previous epoch's record reading `live`, or a worker refusing a resumed assignment whose predecessor it cannot show over | `stale_epoch_live` |
| 26 | a launcher state that is `ambiguous` or unreadable; nothing is launched again and no verdict commits | `launch_ambiguous` |
| 27 | a never-started launcher state for a `live` record, or any other combination the compatibility table does not list | `execution_mismatch` |
| 28 | each case of unavailable history ("Ingesting events") | `history_unavailable` |
| 29 | a torn or unreadable command-log entry; the id stays unanswered (`pending`) | `command_unproven` |
| 30 | a logged result that differs from the committed one | `command_conflict` |

### What a hold forbids

| Row | Held run | Outcome |
|---|---|---|
| 31 | restarts, disconnects and later manifests, whatever they no longer show | the hold stays |
| 31 | `submit`, `resume`, `command` and `abort` with a new id | refused 409 `held` |
| 31 | dispatch and resend, acceptance, events, completion, verdict, forwarding a bound command and taking its answer | nothing of them commits or is sent; another run in the same state goes on |

### Stale, historical and mixed frames

| Row | Evidence | Outcome |
|---|---|---|
| 32 | a superseded link's frame, an older attempt's hello, an exact duplicate, or an equal tuple, event or result of a settled epoch, also after a resume | nothing changes; an unequal one of a settled epoch is its cause's hold |
| 32 | an older epoch's execution frame | it executes nothing and the history is unchanged: a `command` gets its durable negative answer, and an `assignment` or `resend` ends the link |
| 36 | a frame that fits two classes of "Frame classification" | the earlier class decides |
| 37 | one manifest with ordinary entries, a hold cause and a stop cause, in either order | the stop alone |
| 37 | one manifest with hold causes and ordinary entries, two tuples or two results of one assignment, or `pending` and `finished` for one, in either order | every hold; nothing ordinary for a held run, the others apply; a manifest that contradicts itself holds its run |
| 37 | an orphan command entry of an assignment the catalogue lacks, or a failed scan whose header names another catalogue | the stop |
| 38 | a restarted worker's `pending` record while its run is held, the catalogue is stopped, its node is withdrawn or it has not yet reconciled | nothing starts without fresh authority |

### Resume refusals

A refused `resume` creates nothing.

| Row | Situation | Refusal |
|---|---|---|
| 35 | no verdict, after a long outage and a controller restart; the run goes on when its worker returns | `not_settled` |
| none | no job and no run row names the run | `run_not_found` |
| none | a `succeeded` verdict | `succeeded` |
| none | the pinned node has no welcomed link | `node_absent` |
| none | the run is held | `held` |
| none | the stop stands | `stopped` |
| none | the run is another job's | `run_owned` |

## Known limits (F.3)

The limits of the guarantee, one sentence each.

- Catalogue loss, emptying, restore or rollback is refused or stops the controller for good, unless the copy
  put back [lacks no more than the start makes up](#backups-and-putting-one-back): the package rebuilds no
  catalogue.
- The only way on is an offline procedure that retires the whole old installation and never clears a stop
  or a hold: keep the stop's evidence, prove that no engine, pending record or launcher state of the old
  catalogue survives, replace every worker's state directory, run root and marker, start a fresh catalogue
  with `--init` at a fresh path, and resubmit.
- Rollback detection covers only evidence a worker still holds.
- An abort needs a connected worker with an accepted assignment.
- There is no node loss: nothing declares a node lost, so an absent node may leave a run waiting
  indefinitely, and a held or ambiguous execution is never replaced.
- Workers are trusted: a node key proves which node a worker is and nothing of what it does.
- Under `auth` `none` whoever opens the admin socket or reaches the API listener is `local`, with the role
  admin, so it serves loopback alone and nothing may forward other machines' connections to it.
- Under `node_auth` `none` the controller believes the node name and installation identity a worker says,
  so its worker listener serves loopback alone and nothing may forward other machines' connections to it.
- With a TLS proxy the path from the proxy to the listener is in clear and must be one that no untrusted
  process can read, change or inject into, the proxy asserts no identity, and the controller cannot see a
  forwarder that nobody declared.
- The audit log only grows: nothing removes or compacts its rows.
- No backup that is put back without the mark brings back a revoked token or key, but a journal and a mark
  put back together to an earlier state are not noticed and forget what came after it, revocations included.
- The run lock is proven on local filesystems only.
- The package runs no real engine.
- An event whose `events` frame would pass the controller's 1 MiB limit cannot be delivered: the controller
  ends the node's link each time it is sent, so its run gets no verdict.
- The turns that runs take keep another run from waiting for the end of one run's backlog, but they make no
  link faster, so for a `cancel` whose time a backlog uses up the advice of
  [The run service's calls](#the-run-services-calls), a smaller backlog or a longer `call_limit`, still holds.

### Outside the guarantee

These conditions are not supported:

- Launch authority once delivered is never recalled.
- Nothing recovers from a hold or the stop.
- Crashes alone can hold a healthy run, as the accepted cost of the launcher writing ahead: a launcher
  dying between `starting` and the spawn, or an engine dying before its identity matched, can end in
  `launch_ambiguous` or `execution_mismatch`.
- Catalogue loss, corruption or rollback beyond the start refusals and stop causes above is not covered.
- A torn catalogue commit is not covered.
- Frames reordered within one websocket are not covered.
- A second intruding holder of a run's lock is not covered.
- A reused pid beyond what the pidfd check catches is not covered.
- A foreign lock holder that is gone before its observation is logged is not covered.
- Power loss is not covered.
- Clock faults are not covered.
- A full disk is not covered.
- Cloned installation identities are not covered.
- A scan that never stabilises is not covered.

### Assumptions about processes and storage

The protocol's model takes these as given, so only tests on real processes can check them:

- A file is replaced atomically, and what was synced is durable in the order it was synced.
- The kernel releases the lock of a holder that dies.
- `waitpid` and pidfds behave as documented.
- A detached engine reads as an unidentified holder of the lock.
- One websocket keeps frame order, through a half-close and a late `hello`.
- A launcher that restarts has lost its request queue.
- The worker's serializer runs its writes one at a time.
- The engine itself refuses a command bound to another epoch.
- The drain bound holds against real timing.

### Limits of the evidence

These are limits of the evidence for the protocol only, from its model and from the tests: none of them is a
limit of the package.

- An executable model checked the core of the protocol P exhaustively per family at small bounds (one
  controller, two installations, two runs, two epochs, two events, three links, and one controller, two
  worker and one launcher crash), never as one combined search.
- Only its completed families are claimed, within their limits: one owner per run, resume only after
  `failed`, few command and retry combinations, incomplete mixed-evidence intersections, fixed fault
  ceilings, and some families explored by random walks only.
- It modelled two installations and the refusal of an impostor, but not real registration, more
  installations, launcher isolation, that a command refused offline binds nothing, the codec, the rules
  this package adds beyond it or the drain bound against real timing.
- The package's tests go further than the model and are still not exhaustive.
- The gate drains each of its 300 schedules from three states only, its last one and two drawn earlier ones,
  and the full matrix drains just 20 fixed schedules from every state each visits, so a state of the other
  280 from which the run would not settle can be missed.
