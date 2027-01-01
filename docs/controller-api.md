# The controller's API

This page specifies how clients reach the controller of the distributed package (`ralphd.dist`,
specified in [distributed.md](distributed.md)): routes, credentials, roles, refusals, streaming and the
command line. It is written in the present tense and describes what the code does.

A configuration that names an API address gives the controller an HTTP listener for the API, which serves
[its routes](#routes). [The admin socket](distributed.md#the-admin-interface) is the other client interface, and the
only one without an API address.

## The listener

The API listener is at `api_host` (an IP literal) and `api_port`; without them there is none. It runs in
the controller's process and event loop, apart from the worker listener, and takes no signal: a signal does
to the controller what it does without an API. A controller whose API listener cannot open, or whose open
one stops serving, ends with status 1. Once it listens, the controller prints
`controller: API listening on <url>`.

- **TLS.** With `api_tls_cert_file` and `api_tls_key_file` the listener serves TLS, at any address, and
  answers nothing in clear. The files are read at the start, and ones that cannot be used (a key that asks
  for a passphrase among them) are a configuration the controller refuses with status 2, before it opens
  anything. An address off loopback needs them, or the proxy option.
- **A proxy.** `api_plaintext_behind_tls_proxy` is for a proxy that terminates TLS and forwards everything
  else. It allows an address off loopback without a certificate and key, and is refused with `auth` `none`.
  Every start with it logs a warning that names the listener. The path from the proxy to the listener must
  be one that no untrusted process can read, change or inject into. Such a proxy asserts no identity: a
  process that reaches the listener directly still needs a credential. Nothing may forward the listener of
  a controller with `auth` `none` to other machines.
- **What it does not do.** It sets no cookie and no CORS header, serves none of the framework's generated
  documentation routes (each is `404`, as every path without a route is), redirects nowhere, serves no websocket, ignores a
  proxy's forwarding headers and writes no access log, so no request's query string or headers are logged.

The configuration refuses, besides, the combinations that
[the controller's configuration](distributed.md#the-controllers-configuration) lists.

## Credentials

The first admin token is made by the first start or by the offline recovery, and every other token by an
admin over the API ([below](#api-tokens)). With `auth` `token` the admin socket is closed: each of its lines carries a token in
its member `token`, and the file's mode `0600` is no authority (`socket_needs_principal`). With `auth`
`none`, whose TCP listeners are all on loopback, no credential is accepted, and whoever can open the admin
socket is the principal `local`, whose role is `admin`, and can ask it anything the socket offers. `none`
trusts every local process that can reach a listener.

### The judgement of a credential

One function judges what a request presented, for both interfaces
(`ralphd.dist.controller.credentials`): the admin socket's line member `token`, or the values of the
`Authorization` headers, of which there is one, `Bearer <token>`.

| Presented | `auth` `token` | `auth` `none` |
|---|---|---|
| nothing | `401` `credential_required` | the principal `local` |
| two `Authorization` headers, another scheme or no token | `400` `bad_credential_shape` | `400` `bad_credential_shape` |
| a token that no digest of the catalogue matches, or no token's shape | `401` `invalid` | `400` `bad_credential_shape` |
| a token of another controller | `401` `wrong_controller` | `400` `bad_credential_shape` |
| a revoked token | `401` `revoked` | `400` `bad_credential_shape` |
| an expired token | `401` `expired` | `400` `bad_credential_shape` |
| a token that holds | the principal of its id, with its role and actions | `400` `bad_credential_shape` |

A credential in a query string of the API is never read: such a request has none.

`wrong_controller`, `revoked` and `expired` are told only once the secret matched. A refused credential
never falls back to another principal (`one_credential`), and the refusal is counted for nobody.

Authority holds at the commit. A token's expiry, by the controller's clock, and its revocation are judged
again in the ledger transition that commits a write or answers its replay, and in the catalogue snapshot
of a read (`authority_at_commit`): a write falls wholly before or wholly after a revocation. A write
refused there commits its refusal row and nothing else. A command bound before a revocation is still
delivered.

A request that waits for a command's answer is judged once more when the wait ends, by the answer or by the
request timeout, in the one read that takes the outcome: a token revoked or expired by then is `401`. That
goes for an original request and for a retry. The request has its one audit row already, committed before
the wait, so this refusal adds none; the binding stands, and what was bound is still carried out.

### Browsers

A browser is not a client of the API, in either mode of `auth`: otherwise a web page could drive a
controller with `auth` `none` on its visitor's machine. A request is `403` `browser_request_refused`, before
its credential is judged and whatever its path and method, when it has

- an `Origin` header;
- a `Sec-Fetch-Site` header other than `none`; or
- not exactly one `Host` header that names the listener: its `api_host` literal, one of `api_host_names`,
  or `localhost` when `api_host` is on loopback. A name is compared without regard to case and an address by
  its value; the port is not compared. A listener on a wildcard address is named by `api_host_names`.

A write whose content type is not `application/json` is `415` besides. The worker listener refuses an
upgrade that carries an `Origin` for the same reason.

### API tokens

The controller's ledger creates and revokes API tokens (`ralphd.dist.controller.tokens`). An admin asks
both writes and lists the tokens over the API ([routes](#routes)); the admin socket has no verb for them.

- **The first one.** A controller with `auth: token` writes one admin token, named `first-admin`, to a
  file on its first start ([the first admin's token](distributed.md#the-first-admins-token)).
- **Recovery.** With the controller stopped, `--new-admin-token` makes another admin token and writes it
  to a new file ([recovering an admin token](distributed.md#recovering-an-admin-token)).
- **Shape.** `rdc_t_<controller id>_<token id>_<secret>`: the catalogue's id, a random id of 32
  hexadecimal characters and a secret of 256 random bits in hexadecimal. The catalogue holds the SHA-256
  of the whole token, never the token or its secret. A presented token is looked up by its id, and its
  digest compared in constant time.
- **A token has** a name, a role (`viewer`, `operator` or `admin`), optionally a list of actions that
  narrows the role, an expiry and the principal that created it. Its principal is its token id; the name
  is for display. A narrowed token may do, of its role's actions, those its list names; `healthz` and
  `meta` need no role.
- **A name** is 1 to 255 bytes of UTF-8, holds nothing shaped like a token, and is unique among unrevoked
  tokens that are not void, expired ones included (`token_name_taken`).
- **A void token** is one that a crash left without its hash
  ([distributed.md](distributed.md#the-ledger)). It never authenticates and its name is free. It is listed
  like any token and may be revoked; create another.
- **Narrowing** takes only actions the role has, or the creation is `bad_request`. `delete` is nobody's.
- **Delegation.** A creator grants only actions it has itself, its own narrowing counted, or the creation
  is `not_allowed` (`no_wider_delegation`).
- **Expiry** is a number of days, `token_default_days` (90) when left out and at most `token_max_days`
  (365), else `bad_request`.
- **A creation** answers the token's `id`, `name`, `expires_at` and, once, the `token`. A retry under the
  same request id answers the first three.
- **Revocation** is immediate and final; it answers the `id` and `revoked_at`. Revoking a revoked token
  answers the first revocation's time, and an unknown id is `token_not_found`. The last admin token can be
  revoked too. A token's row is never deleted, so its id is never used again.

Both writes are one ledger transition each, with their request binding and audit row, under [the order of
judgement](#the-order-of-judgement) from step 5 on, and both commit under the stop. A creation's audit row
has the name as its target, a revocation's the token id.

### Enrolment tokens

The controller's ledger issues enrolment tokens (`ralphd.dist.controller.enrolment`). An admin asks for
one over the API ([routes](#routes)); the admin socket has no verb for it. A token is what a worker enrols
with ([enrolment](distributed.md#enrolment)).

- **Shape.** `rdc_n_<controller id>_<token id>_<secret>`, with the id, the secret, the stored digest and
  the comparison of an API token.
- **It is for** one node name, of 1 to 255 bytes of UTF-8 that holds nothing shaped like a token. The
  name need not be registered.
- **Expiry** is a number of hours, 24 when left out and at most 720 (30 days), else `bad_request`.
- **A name has at most one open token:** an issue closes the one before.
- **An issue** answers the token's `id`, `node`, `expires_at` and, once, the `token`. A retry under the
  same request id answers the first three.

An issue is one ledger transition, with its request binding and audit row, whose target is the node name.
Under the stop it is refused `stopped`.

### Node revocation

The controller's ledger revokes a node (`ralphd.dist.controller.enrolment`). An admin asks for it over the
API ([routes](#routes)); the admin socket has no verb for it. What a revocation does is in
[distributed.md](distributed.md#revocation).

- **It is for** one node name. It answers that `node`, and a retry under the same request id answers
  the same and changes nothing, whatever the node has been given since.
- **A name that has no node and no open enrolment token** is `node_not_found`.

It is one ledger transition, with its request binding and audit row, whose target is the node name. The
stop does not bar it.

## Roles

An action is one semantic operation: each command kind is its own action, as is each kind of read. One
closed table (`ralphd.dist.controller.policy`) names the lowest role that has each, and one function decides
from the principal, the action and the run, if any. A role has the actions of the roles above it in this
table, and a narrowed token those of them it names.

| Role | Actions |
|---|---|
| none needed | `healthz`, `meta` |
| `viewer` | `runs`, `jobs`, `assignments`, `events`, `commands`, `history`, `logs`, `nodes`, `catalogue`, `whoami` |
| `operator` | `submit`, `resume`, `abort`, `steer`, `budget`, `answer`, `rule`, `amend`, `note`, `release` |
| `admin` | `token_create`, `token_list`, `token_revoke`, `enrolment_token`, `register`, `node_revoke`, `audit`, `backup`, `delete` |

`delete` is reserved: nobody can do it, and no route, verb or frame has it.

The admin socket offers `register`, `submit`, `resume`, `abort`, `runs`, `jobs`, `assignments`, `events`,
`commands`, `nodes`, `catalogue` and `backup`, each the action its verb names, and `command`, whose action is its kind.
The kinds a client may send are `note`, `release`, `steer`, `budget`, `answer`, `rule` and `amend`; `abort` is
an action of its own and no kind. The API
offers `healthz`, `meta`, `whoami`, `runs`, `jobs`, `assignments`, `events`, `commands`, `nodes`,
`catalogue`, `history`, `logs`, `audit`, `token_list`, `token_create`, `token_revoke`, `submit`, `resume`,
`abort`, each command kind a client may send, `enrolment_token` and `node_revoke`. `register` and `backup` are
the socket's alone. A verb, kind or route that names no action stops the controller at its
start (`unlisted_route_refused`).

### The order of judgement

The first refusal wins. For a write the policy and the shape come first, and steps 4 to 8, the effect, the
request binding and the audit row are one ledger transition, a replay included.

| Step | What is judged | Refusals |
|---|---|---|
| 1 | a browser's request of the API; then the credential, the line's `token` or the request's `Authorization`, before anything else is read | `403` `browser_request_refused`, `400` `bad_credential_shape`, `401` `credential_required`, `401` `invalid`, `401` `expired`, `401` `revoked`, `401` `wrong_controller` |
| 2 | the policy on the action; a verb or a command kind with no action | `403` `not_allowed`, `400` `unknown_verb`, `400` `unknown_command_kind`, `400` `bad_request` (an empty kind, or `abort` as a kind) |
| 3 | the shape: the size of the API's body, a write's content type, the arguments, a command's size, the request id's presence, the run id | `413` `body_too_large`, `415` `content_type_not_json`, `400` `bad_request`, `400` `request_id_required`, `400` `bad_run` |
| 4 | a token's expiry and revocation again (`local` has no token) | `401` `expired`, `401` `revoked` |
| 5 | the request id of a write: a bound one answers its outcome or is refused, a new one goes on | `409` `command_id_reused` |
| 6 | the target: the run of an action on one run, or what a revocation revokes | `404` `run_not_found`, `404` `token_not_found`, `404` `node_not_found` |
| 7 | the stop, then the run's hold | `503` `stopped`, `409` `held` |
| 8 | the verb's own rules | [the admin interface](distributed.md#the-admin-interface), [API tokens](#api-tokens), [enrolment tokens](#enrolment-tokens) |

The steps are those of both interfaces, and each class of request has of them these:

- **A read** has steps 1 to 4, 6 and 8. It binds no id, and answers under the stop and a hold. The reads of
  the admin socket are listings, which have no step 6.
- **A write on one run** (`submit`, `resume`, `abort`, a command) has every step, but `submit` has no
  step 6: the run it names need not exist.
- **An admin write** has step 6 only when it revokes, and no hold at step 7. The stop bars `register` and
  the issue of an enrolment token; the creation and revocation of an API token, a node's revocation and
  `backup` commit under it.

A retry of a write, under its own request id, is judged in this order too: a principal that has lost the
right to the action is refused at step 2 and not told the outcome, and what it had bound is still carried
out.

At step 5 a bound id of another principal is refused before anything else of the request is compared.

A run exists if a job or a run row of the catalogue names it. A listing filtered by a run that does not
exist is an empty page, and reads answer under the stop and a hold. `backup` commits under the stop.

## Routes

| Route | Role | Answer |
|---|---|---|
| `GET /healthz` | none needed | `{}`: the process is alive |
| `GET /api/v1/meta` | none needed | `controller_id` (the catalogue's id), `api_version` (`1`) and `auth` (`token` or `none`) |
| `GET /api/v1/whoami` | `viewer` | the principal's `id`, `name` and `role`: a token's, or `local` under `auth` `none` |
| `GET /api/v1/runs` | `viewer` | a [page](#pages) of the runs: each one's `run_id`, `owner_job`, `node`, `installation`, `created_generation` and `legacy`. `node` narrows it to the runs of one node, which is the machine registered under that name now |
| `GET /api/v1/runs/{id}` | `viewer` | [one run](#catalogue-reads), as `runs` lists it |
| `GET /api/v1/runs/{id}/status` | `viewer` | the run's [`status.json`](#history-reads) |
| `GET /api/v1/runs/{id}/tasks` | `viewer` | the run's [`tasks.json`](#history-reads) |
| `GET /api/v1/runs/{id}/documents` | `viewer` | the [state documents](#history-reads) the run has: `items`, each a `name` and `size` |
| `GET /api/v1/runs/{id}/documents/{name}` | `viewer` | [one of them](#history-reads), as text |
| `GET /api/v1/runs/{id}/iterations` | `viewer` | a [page](#history-reads) of the run's iterations: `items`, each iteration's record, and `cursor` |
| `GET /api/v1/runs/{id}/cost` | `viewer` | [the recorded usage](#history-reads) of each iteration, `items`, and their `total` |
| `GET /api/v1/runs/{id}/logs` | `viewer` | [a window](#logs) of the iterations' logs, as bytes |
| `GET /api/v1/runs/{id}/logs/stream` | `viewer` | [the log stream](#streaming), as server-sent events |
| `GET /api/v1/runs/{id}/events/stream` | `viewer` | [the event stream](#the-event-stream), as server-sent events |
| `GET /api/v1/runs/{id}/artifacts` | `viewer` | a [page](#artifacts) of the files under the run's `artifacts/`: `items`, each a `name` and `size`, and `cursor` |
| `GET /api/v1/runs/{id}/artifacts/{name}` | `viewer` | [one of them](#artifacts), whole or one range of it, as an attachment |
| `GET /api/v1/jobs` | `viewer` | a page of the jobs; `run` narrows it to one run's |
| `GET /api/v1/assignments` | `viewer` | a page of the assignments; `run` narrows it to one run's |
| `GET /api/v1/events` | `viewer` | a page of one run's events; `run` names it (else `run_required`) |
| `GET /api/v1/commands` | `viewer` | a page of one run's [command bindings](#catalogue-reads); `run` names it (else `run_required`) |
| `GET /api/v1/nodes` | `viewer` | [the nodes](distributed.md#the-admin-interface), whole |
| `GET /api/v1/catalogue` | `viewer` | [the catalogue](distributed.md#the-admin-interface), whole |
| `GET /api/v1/audit` | `admin` | a page of [the audit log](#catalogue-reads) |
| `GET /api/v1/tokens` | `admin` | a [page](#pages) of the tokens, oldest first: each one's `id`, `name`, `role`, `actions` (`null` when not narrowed), `creator`, `created_at`, `expires_at` and `revoked_at` (`null` while it is not revoked); never a secret or a digest |
| `POST /api/v1/tokens` | `admin` | [a creation](#api-tokens): `id`, `name`, `expires_at` and, the first time only, `token`. The body is `name`, `role` and, optionally, `actions` and `expires_days` |
| `DELETE /api/v1/tokens/{id}` | `admin` | [a revocation](#api-tokens): `id` and `revoked_at`. The body is empty or `{}` |
| `POST /api/v1/runs` | `operator` | [`submit`](#runs-and-commands): `job` and `run`. The body is `run`, `payload` and, optionally, `node` |
| `POST /api/v1/runs/{id}/resume` | `operator` | `resume`: `run`, `assignment` and `epoch`. The body is empty, `{}` or `payload` |
| `POST /api/v1/runs/{id}/abort` | `operator` | `abort`: `id`, `state` and, once answered, `answer` and `result`. The body is empty or `{}` |
| `POST /api/v1/runs/{id}/commands/{kind}` | `operator` | a command of the kind `{kind}`, answered as `abort` is. The body is `arguments`, an object |
| `POST /api/v1/nodes/enrolment-tokens` | `admin` | [an enrolment token](#enrolment-tokens): `id`, `node`, `expires_at` and, the first time only, `token`. The body is `node` and, optionally, `expires_hours` |
| `DELETE /api/v1/nodes/{name}/key` | `admin` | [a node's revocation](#node-revocation): `node`. The body is empty or `{}`; a slash in the name is written `%2F` |

An answer is `200` with one JSON object, or `202` for an `abort` or a command whose answer has not come
([runs and commands](#runs-and-commands)). A route that needs no role needs no credential; one that is
presented there is judged all the same, so an invalid one is refused and none is taken under `auth` `none`.
`{kind}` is the whole rest of its path: an empty kind, or one with a slash in it, is refused as any other
text that is no kind is ([the order of judgement](#the-order-of-judgement)). Every other path, one with an
empty `{id}` among them, and every other method of these, is answered `404` or `405`, to a browser `403`.

A read takes no body and no query parameter but those of its pages and the filters and order named for it:
another one, one given twice or a body is `400` `bad_request`, and a body over `max_body_bytes` (524288)
`413` `body_too_large`.

### Runs and commands

`submit`, `resume`, `abort` and the command kinds are the writes of
[the admin socket's verbs](distributed.md#the-admin-interface) of the same names: each route types its
request as the verb types its line and performs it by the same ledger transition, so the refusals, their
order and the answer are the verb's. The path gives the run, and a command's kind, which the body may not
repeat (`bad_request`). The request id is the header `Idempotency-Key` ([writes](#writes)); for `abort` and
a command it is the command's id, the `id` of the answer. `abort` and a command wait for the answer outside every
ledger transition, up to the controller's request timeout (`request_timeout`, 30 seconds unless
configured). When no answer has come by then the response is `202` with `id` and `state` `pending`; a retry
under the same id waits the same way and collects the answer. An answer that came is `200` with `id`,
`state` `answered`, `answer` and `result`; `indeterminate` is the `answer` of a command whose effect is not
known, and no success. The principal a command records is that of the request's credential: a member of the
body that claims one is refused `bad_request` like any unknown member, and one inside `arguments` is only
part of the arguments.

### History reads

`status`, `tasks`, `documents`, `iterations`, `cost`, `logs` and `artifacts` are read from the run directory of the worker
that has the run, as [the history reads](distributed.md#the-history-reads) say; the action of `logs` is `logs`,
and of the others `history`. `status` and `tasks`
are the file's bytes as `application/json`, a document's `text/plain; charset=utf-8`, each with
`X-Content-Type-Options: nosniff`, and the other answers are JSON. They answer for a run that is live or settled, and under the stop and a
hold while the node's link lasts.

`iterations` answers `{"items": [...], "cursor": ...}`. Each item is the iteration's record as the run holds
it, with its `number`, in the order of the numbers; `limit` is 1 to 500 iterations (100 when left out, else
`bad_limit`) and `cursor` the value that the page before answered, `null` on the last page. A cursor belongs
to its run; any other value is `bad_cursor`. A page reads the records of its own iterations only, so walking
all pages reads each once, and an iteration added meanwhile comes after those already listed.

`cost` answers `{"items": [{"number", "usage"}], "total": {...}}`: every iteration's recorded usage, `null`
for one whose record holds none, and the sum of each number in them by its name, in objects inside them too.
What is no number, such as a flag or a basis, is not summed.

Iterations are numbered from 1. One whose record is missing while a later iteration exists is `502`
`history_incomplete`, and the refusal names it in `iteration`; a page answers so for the iterations it
holds, `cost` for any. The latest iteration's record may not be written yet, and it is then not listed. A
record that is no JSON object, or over 256 KiB, is `502` `history_unreadable`. An iteration of a resumed
epoch is in neither answer until the catalogue has that epoch's assignment accepted (below): the list ends
before it, also when the engine wrote it already. The last page's `cursor` may so lead to an empty page. A run with no iteration has an
empty list and an empty total, or is `404` `not_recorded` when none of its engines records history.

#### Logs

`logs` answers the bytes of the iterations' logs, in the order of their numbers, as one stream, or with
`iteration=N` the log of one iteration, as `text/plain; charset=utf-8`. A read is one window of the stream,
either `cursor` and `limit` or `tail`:

| Parameter | What it asks |
|---|---|
| `cursor` | the window starts at this place; left out, at the stream's start |
| `limit` | at most this many bytes; 1 MiB left out; less than 1 is `bad_limit` |
| `tail` | the last so many bytes, moved forward to a line start; with `cursor` or `limit` it is `bad_request` |
| `iteration` | one iteration's log alone, numbered from 1 |

The answer's headers say where the window is: `X-Log-Size`, the bytes of the stream when it was read;
`X-Log-Start`, where in it the window starts; `X-Log-Next`, the cursor of the place after the window; and
`X-Log-Eof`, `1` when the window reaches that size, else `0`. Walking `X-Log-Next` gives every byte once,
across iterations and resumes and while the logs grow; a cursor at the end gives an empty window, and the
same cursor gives what has been written since. A cursor is opaque and belongs to its run; a malformed one,
another run's and one that names no place of the stream asked for, past its end included, are `400`
`bad_cursor`.

An iteration whose log or record is missing while a later one exists is `502` `history_incomplete`, named
in `iteration`, never an empty log. An `iteration` that the run has not is `404` `not_found`.

The token is judged again in the step that admits the call, so a token revoked before it is `401` and the
worker is sent nothing. A run that neither a job nor a run row names is `404` `run_not_found`, and one never
assigned `404` `not_assigned`. An assigned run whose node has no welcomed link is `503`, whatever else
holds ([when the worker is not there](#when-the-worker-is-not-there)).

**An assignment is read once the catalogue has it accepted**, which the worker's `accepted` or an admitted
manifest records. Until then a run's first assignment is `404` `not_assigned`, and a resumed run answers
from its earlier accepted epochs. From then on a worker that lacks the assignment's record answers `502`
`history_incomplete`, never an empty history or an earlier epoch's.
[The run service's limits](distributed.md#the-run-services-credit) hold: past them `503` `busy`.

The answer has the exact length of the body. **A cut body is never passed off as whole**: its last byte, or
for an empty one the whole answer, waits for the worker's last check. When that fails, the file having
been replaced or shortened, the link is lost or the length is wrong, the connection is closed short of the
announced length.

#### Artifacts

`artifacts` answers `{"items": [{"name", "size"}], "cursor": ...}`: the files under the run's `artifacts/`,
each named by its path below it, in the order of the names' characters. `limit` is 1 to 500 files (100 when
left out, else `bad_limit`) and `cursor` the value that the page before answered, `null` on the last page;
a cursor belongs to its run, any other value is `bad_cursor`. A file added before the cursor is not in the
pages that follow. A name that has a control character or is not UTF-8 is not listed, nor is a credential
file or a link that leads to no artifact. A run with no artifact has an empty list, or is `404`
`not_recorded` when none of its engines records history.

`artifacts/{name}` answers one file, its `/` written as it is or as `%2F`, with:

- `Content-Type: application/octet-stream` and `X-Content-Type-Options: nosniff`, whatever the file holds;
- `Content-Disposition: attachment`, with the last part of the name percent-encoded in `filename*` and
  beside it a `filename` of printable ASCII;
- `Content-Length`, `Accept-Ranges: bytes` and a strong `ETag`, which changes when the file is replaced or
  written.

A name with an empty, `.` or `..` part or a control character, a link that leads out of `artifacts/`, a
credential file and anything that is no regular file are `404` `not_found`. A credential file is one in a
`.creds` directory, one whose name ends in `.env` or `.vars`, and `gitconfig`, `git-credentials` and `netrc`,
with a leading dot or without.

**One range** (`Range: bytes=a-b`, `bytes=a-` or `bytes=-n`) is answered `206` with `Content-Range`, and one
that holds no byte of the file, any range of an empty one, `416` `range_not_satisfiable` with
`Content-Range: bytes */<size>`. Several ranges, and a `Range` that is no range of bytes, get the whole file,
`200`. With `If-Range` the part is answered only when it is the file's own entity tag; any other value, a weak
tag or a date gets the whole file.

A file that is replaced, written or shortened while it is read ends the answer short of its length.

#### A cut answer

Every history read, a download above all, is cut in two cases, its call disposed of and the connection
dropped short of the announced length:

- the token that asked is revoked or expires: it is looked at again every 2 seconds, so the answer ends
  within 5. Before the answer's head this is `401` `revoked` or `expired`;
- after the head, the client takes nothing for `download_stall_timeout` seconds (30 unless configured),
  whatever the answer waits for. A part counts as taken once the connection's send buffer has room for it.

### When the worker is not there

`runs` and `GET /api/v1/runs/{id}`, and the socket's `runs`, always answer from the catalogue. Each run says:

- `stale` `true` when its node has no welcomed link, with `last_contact`, the time of the last contact with
  the node, in whole seconds; else `stale` `false` and `last_contact` `null`, a run that no node has yet too.
  [Each contact is recorded](distributed.md#links) as it is made, so a controller killed during the link
  leaves its time to the next one. Only an answer to a history read is never recorded: the running
  controller counts it, and one started since tells the last recorded contact, such as the heartbeats the
  worker sends beside its answers. It is `null` for a node that was never heard;
- `held`, the causes of its holds, when it has any, and `stopped`, the causes of the stop, when the
  controller is stopped.

History reads answer under a hold and the stop while the node's link lasts. **A history read's `503` says
that the history is unavailable** ([`history_unavailable_is_said`]): it has the header
`X-History: unavailable`, and its body has `"history": "unavailable"`, the `reason`, the `node`, the `run`,
`stale` and `last_contact`. The reason is `node_unreachable` when the node has no welcomed link and
`link_lost` when the link is lost before the answer's head, or in place of either the refusal the node
stands under: `node_revoked` ([revocation](distributed.md#revocation)) or `manifest_too_large`
([the manifest's limit](distributed.md#the-manifests-limit)). It is `worker_silent` when the worker took up
no call, and `busy` past the limits. The controller answers for an absent node without waiting for it, and
after the node's reconnect the same request answers from the run directory.

### Catalogue reads

The reads of the catalogue answer what [the admin socket's verbs](distributed.md#the-admin-interface) of the
same names answer: the same functions make both (`ralphd.dist.controller.reads`), each from one catalogue
snapshot in which the token is judged again. They answer under the stop and a hold.

- **One run.** `GET /api/v1/runs/{id}` answers the run's row as `runs` lists it. A run that only a job
  names has no row until its first assignment: all but its `run_id` is `null`, and it is not `stale`. A run that neither a job nor
  a run row names is `404` `run_not_found`. A filtered listing of such a run, or of a node with no run, is
  an empty page.
- **A run from before the upgrade** is `legacy` `true` in `runs` and in one run
  ([the upgrade from a1](distributed.md#the-upgrade-from-a1)).
- **A node's manifest.** `nodes` shows each node's `manifest_bytes`, `manifest_limit`, `manifest_warning`
  and `refused` ([the manifest's limit](distributed.md#the-manifests-limit)). A run or a job that waits for
  a node refused `manifest_too_large` has `waiting_on`, with the `node` and `refused`, in `runs`, `jobs`
  and one run.
- **Commands.** `commands` lists the bindings of one run, oldest first: `command_id`, `run_id`, `epoch`,
  `assignment_id`, `kind`, `principal` (the `id` and `name` of who bound it), `legacy`, `state` (`pending`
  or `answered`) and, when answered, `answer` and `result` (else `null`). A binding made before the upgrade
  is `legacy` `true` and its `principal` is `unknown`, never a name. No arguments are shown.
- **The audit log.** `audit` answers each row's `number`, `at`, `principal`, `name`, `role`, `interface`,
  `peer`, `action`, `target`, `request_id`, `outcome`, `reason`, `state`, `kind`, `arguments_sha256`,
  `arguments_length` and `count`, oldest first, or newest first with `order=newest` (the other value is
  `oldest`). `principal` (a row's principal id), `action` and `target` each narrow it to the
  rows that hold the value; a target that a row holds as its digest is found by its own text.

### Pages

A listing answers `{"items": [...], "cursor": ...}` and takes the query parameters `limit`, 1 to 100 rows
(100 when left out, else `bad_limit`), and `cursor`, the value that the page before answered; `null` is the
last page. The cursors are [a1's](distributed.md#the-admin-interface): a row added after one never moves a
row already listed or skips one. A cursor belongs to its listing, its filters and its order, and with any
other it is `bad_cursor`. A listing walked newest first goes down from its cursor: what is added meanwhile
is not in it.

### Writes

Every write is `Content-Type: application/json`, a `DELETE` with no body too, takes no query string, and
has a request id of the client's choosing in the header `Idempotency-Key`: without it the write is `400`
`request_id_required`, and two of them or an empty one `bad_request`. Its bytes are read as UTF-8, so one id
is the same on the API and on a line of the socket. One that holds what could be a token (`rdc_t_` or
`rdc_n_`) is `bad_request`: an id is kept in the catalogue, logged and, for a command, sent to the worker
(a refused write's audit row holds its digest). A retry under the same id by the same principal, with
the same content, answers the recorded outcome and does nothing more; any other use of the id is `409`
`command_id_reused`.

## Refusals

A refusal of a route is `{"ok": false, "status": <code>, "reason": "<word>"}`, the shape and, where the
socket has them, the words of [the admin interface](distributed.md#the-admin-interface). The first refusal
wins, in [the order of judgement](#the-order-of-judgement). A write that both interfaces offer is refused
with the reasons of its verb; the table lists those the API's routes add or share with the reads.

| Status | Reason | When |
|---|---|---|
| 400 | `bad_credential_shape` | two `Authorization` headers, another scheme or no token; any credential under `auth` `none` |
| 400 | `bad_request` | a query parameter the route does not take, or one given twice; a body on a read; a write's body that is not one JSON object the codec takes, or not the arguments its route takes; an empty or repeated `Idempotency-Key`, one that is not UTF-8 or one that could be a token |
| 400 | `request_id_required` | a write without `Idempotency-Key` |
| 400 | `bad_cursor`, `bad_limit` | [a page](#pages) that names none, or [a window of the logs](#logs) that names none |
| 400 | `run_required` | `events` or `commands` without a `run` |
| 401 | `credential_required` | no credential under `auth` `token`, on a route that needs a role |
| 401 | `invalid`, `expired`, `revoked`, `wrong_controller` | a token that does not hold ([the judgement of a credential](#the-judgement-of-a-credential)), at the request or in the read's snapshot |
| 403 | `browser_request_refused` | [a browser's request](#browsers) |
| 403 | `not_allowed` | the principal's role or token lacks the route's action, or a creation grants an action its creator lacks |
| 404 | `run_not_found` | a single run's read, or a write on one run, of an id that nothing names |
| 404 | `node_not_found` | a revocation of a name that has no node and no open enrolment token |
| 404 | `token_not_found` | a revocation of an id no token has |
| 404 | `not_assigned` | [a history read](#history-reads) of a run never assigned, or with no accepted assignment |
| 404 | `not_found` | a history read of what the run directory has not, or of a file that is none of the operation's own |
| 404 | `not_recorded` | a history read of what a run that records no history does not hold |
| 409 | `command_id_reused` | the request id is bound to another request or to another principal's |
| 409 | `token_name_taken` | a creation under the name of an unrevoked token that is not void |
| 413 | `body_too_large` | a body over `max_body_bytes`; the connection is closed after it |
| 415 | `content_type_not_json` | a write whose content type is not `application/json` |
| 416 | `range_not_satisfiable` | a [download](#artifacts) of a range that holds no byte of the artifact |
| 502 | `history_incomplete` | the node's worker lacks the record of an accepted assignment, or an iteration's record or log before a later one |
| 502 | `history_unreadable` | the node's worker could not read the file |
| 503 | `node_unreachable` | a history read of a run whose node has no welcomed link |
| 503 | `node_revoked` | such a read of a run whose node is revoked |
| 503 | `manifest_too_large` | such a read of a run whose node is refused its manifest |
| 503 | `link_lost` | the link was lost before the answer's head |
| 503 | `busy` | [the run service's limits](distributed.md#the-run-services-credit): every call of the node's link is taken, or the controller has its limit of clients |
| 503 | `worker_silent` | the node's worker did not take up a call of the run service within [the call limit](distributed.md#the-run-services-calls) |

A refused read, and a failure to authenticate, is recorded in the audit log at a bounded rate
([counted refusals](distributed.md#counted-refusals)); an authenticated principal's refused write has its
own row. A path without a route asks neither and is not recorded.

## Streaming

`GET /api/v1/runs/{id}/logs/stream` follows [the logs](#logs) of a run as server-sent events
(`text/event-stream`), while they grow and across iterations and resumes. It takes the action `logs`.

**Where it starts.** At the beginning; at a cursor, given as `Last-Event-ID` or as `?cursor=`; or, with
`?tail=N`, at a line start within the last N bytes. Two cursors that differ, two `Last-Event-ID` headers and
`?cursor=` with `?tail=` are `400` `bad_request`; an empty `Last-Event-ID` is none. With a `Last-Event-ID`,
`tail` is not looked at, so a client that reconnects to the URL it started with goes on where it was. A
cursor is one of this run's logs: any other, an event's too, is `400` `bad_cursor`. Whether the logs hold the
place it names only the worker can tell, so one that they do not hold ends the stream with `error` `bad_cursor`.

The request is judged as every read, and refused as one before the stream begins. After the `200` each event
has a name and one line of `data`, a JSON object:

| Event | `data` | What it says |
|---|---|---|
| `log` | `iteration`, `unfinished`, and `text` or `base64` | bytes of one iteration's log; `text` when they are valid UTF-8; `unfinished` when they are a part of a line |
| `source` | `state` | `offline`: the node has no welcomed link, or its worker did not take up a call of the run service; `waiting`: the run has no assignment yet, or its latest one is not accepted; `online`: what was missing is there again |
| `end` | `epoch`, `verdict` | the epoch's log was sent whole and the run has its verdict |
| `error` | `reason`, and `iteration` where the reason is of one iteration | the stream cannot go on, for [one of these reasons](#why-a-log-stream-fails) |
| `dropped` | nothing: `{}` | the client [stalled](#a-viewer-that-stalls); it goes on from its last `id` with a new request |

- **The bytes of all the `log` events, joined, are the log's bytes.** An event holds whole lines, several
  short ones together, at most 8 KiB. A longer line comes in pieces cut between characters, the last of
  which ends with the line's newline and holds nothing of the next line. A last line without a newline
  comes once its iteration has ended. `unfinished` is `true` on every such piece, the last one and those
  after a reconnect too, and on such a last line; it is `false` on whole lines. An empty iteration sends
  nothing.
- **Only a `log` event has an `id`**, the cursor after its bytes. From any `id` the rest follows with no gap
  and no duplicate, after a restart of the client, the worker or the controller too
  ([`stream_resumes_exactly`]).
- **A stream has one ending**: `end`, `error` or `dropped`, or the client's leaving, the first that is
  decided. It is the last event, the answer ends cleanly after it and its connection is closed
  (`Connection: close`); after `end` and `error` a client does not reconnect. `end` is sent once the catalogue has the epoch's verdict, the whole of its log was sent and
  the epoch is still the run's latest. A stream that is open across a resume goes on into the new epoch.
- While the node is away the stream stays open, says `offline` once and `online` once when something comes
  again. What only the worker can judge is judged then, so a stream opened meanwhile may end late with an
  `error`.
- A failure that passes does not end the stream: a lost link, a worker that stays silent or is too busy to
  read. The controller asks again and goes on after the bytes it was last given, with no gap and no
  duplicate. When the worker does not take the request up at all, the stream says `offline` meanwhile.
  A follower that only waits for the log to grow is never cut, however long it waits.
- A token that is revoked or expires ends the stream within 5 seconds, with `error` `revoked` or `expired`. A
  client that has not taken what waits for it by then, that `error` or an `end` sent before included, loses its
  connection without it.
- A stream that has had nothing to say for 15 seconds is sent the comment `: keep-alive`.

#### Why a log stream fails

The `reason` of a log stream's `error`. Its `data` holds nothing else, but for the first row's `iteration`.

| `reason` | When |
|---|---|
| `history_incomplete`, with `iteration` | the log or the record of that iteration is lost |
| `history_incomplete`, without `iteration` | the node's worker lacks the record of an accepted assignment, so there is no iteration to name |
| `bad_cursor` | the logs do not hold the place that the cursor names |
| `not_recorded` | the engine of the run's latest epoch ran and records no history |
| `not_found` | what stands in the place of a log, of an iteration's record or of `status.json` is not a file of the run's own |
| `history_unreadable` | a log was replaced or got shorter while it was followed, or the worker could not read a file or make sense of a record |
| `busy` | every call of the node's link was taken when the stream asked its worker for the first time; a new stream may be asked for later |
| `revoked`, `expired` | the token holds no longer |

### The event stream

`GET /api/v1/runs/{id}/events/stream` follows the committed events of a run, those `GET /api/v1/events`
lists, as server-sent events. It takes the action `events`. It reads the catalogue alone: no worker is asked,
so it answers for a run that no node has yet and for one whose node is away.

It starts where [the log stream](#streaming) does, by the same rules, except that its cursor is one of the
run's events and `?tail=N` starts before the last N events. Its cursor is the one `GET /api/v1/events` gives;
a log's cursor, like another run's, is `400` `bad_cursor`, and an event's is `bad_cursor` to the log stream.
It is judged as every read and holds one of the controller's [places for clients](distributed.md#the-run-services-credit),
past which the answer is `503` `busy`.

| Event | `data` | What it says |
|---|---|---|
| `event` | `run_id`, `epoch`, `seq`, `content` | one committed event, as the listing says it |
| `end` | `epoch`, `verdict` | the run's latest epoch has its verdict and every event of it was sent |
| `error` | `reason`: `revoked` or `expired` | the token holds no longer |
| `dropped` | nothing: `{}` | the client [stalled](#a-viewer-that-stalls) |

- **Each `event` has an `id`**, the cursor after it, made from its own epoch and seq, the last one too. From
  any `id` the rest follows with no gap and no duplicate, after a restart of the controller and across a
  resume of the run.
- `end` is judged in one read: the latest epoch, its verdict and that no event is left. An epoch that
  committed no event ends with no new cursor. A stream that is open when a later epoch is committed goes on
  into it, and a new request from the last `id` of an ended stream goes on into an epoch resumed since.
- **A stream has one ending**, as the log stream has, and a token that is revoked or expires ends it too.
- A stream that has had nothing to say for 15 seconds is sent the comment `: keep-alive`.

### A viewer that stalls

A client that does not take what a stream sends is dropped. It loses no line: what it was not sent it reads
with a new request from its last `id`.

- **The stall time runs only while something waits for the client and its socket takes none of it**
  ([`stall_is_blocked_output`]). A stream with nothing to say, idle or offline, is never dropped for it.
- After `viewer_stall_timeout` seconds (5 unless the controller is configured otherwise) the stream ends: the
  controller frees at once what it holds for the viewer, but for what it has given to the connection, and
  sends `dropped`, which the client gets only if it takes it within 2 seconds. Then the connection is closed. A client can lose its connection without any
  event, and resumes from its last `id` then too.
- An `end` or `error` that waits for the client stays the only ending: after the same time the connection is
  closed without it.
- What the controller holds for one viewer has a fixed bound: while its client takes nothing, nothing more is
  read for it, from the worker or from the catalogue.

## The client

`python -m ralphd.dist.client [--controller <URL or context>] [--token-file <file>] <verb>` asks a
controller's API. It uses the standard library alone and needs no extra. Its verbs:

| Verb | What it does |
|---|---|
| `context add <name> --url <URL> [--ca-file <file>] [--token-file <file>]` | keeps a controller under a name; a name that is taken is refused |
| `context use <name>` | makes it the current context |
| `context ls [--json]` | the contexts, the current one marked |
| `context rm <name>` | forgets it |
| `whoami [--json]` | the id, name and role of the credential |
| `runs [--node <name>]` | the runs, one line each |
| `status <run>` | the run's row and its `status.json` |
| `status <run> --wait` | [waits for the run's verdict](#waiting-for-a-run) |
| `tasks <run>` | the tasks of its `tasks.json` |
| `logs <run> [--iteration N] [--tail N] [-f, --follow]` | [the logs](#logs), their bytes |
| `iteration <run> N [--no-log]` | one iteration's record, then its log |
| `docs <run> [name]` | the state documents, or one of them |
| `cost <run>` | each iteration's recorded usage and the total |
| `artifacts <run> [ls]` | the run's artifacts, each with its size |
| `artifacts <run> show <name>` | one artifact, to standard output once it is whole |
| `artifacts <run> pull [directory]` | every artifact, into `./artifacts` or the directory given |
| `events <run>` | the run's committed events |
| `nodes` | the nodes, each `online` or `offline`, and what keeps one from work |
| `audit [--principal <id>] [--action <action>] [--target <target>] [--newest]` | the audit log |
| `start [--run-id <run>] [--node <name>] [--payload <file>]` | submits a run; the payload is a JSON object, `{}` when none is given |
| `resume <run> [--payload <file>]` | the next epoch of a run that failed or was aborted |
| `abort <run>` | ends a run |
| `steer <run> <message> \| --file <file> [--name <name>]` | the command `steer` |
| `budget <run> [+N\|N] [--approaches] [--iteration-timeout] [--cure-passes] [--rate-limit-wait] [--input-timeout] [--spend]... [--spend-approach]...` | the command `budget` |
| `answer <run> [--waive <id>...] [--accept <id>...] [--cure-rounds K] [--approaches +N] [--note-file <file>] [--name <name>]` | the command `answer` |
| `rule <run> --file <file> [--name <name>]` | the command `rule` |
| `amend <run> [task] [text] [--file <file>] [--waive] [--status <status>] [--wave] [--reopen]` | the command `amend` |
| `node token <name> [--expires-hours N]` | [an enrolment token](#enrolment-tokens) |
| `node revoke <name>` | [revokes a node](#node-revocation) |
| `token create <name> --role <role> [--action <action>]... [--expires-days N]` | [an API token](#api-tokens) |
| `token ls [--json]` | the tokens |
| `token revoke <id>` | revokes a token |
| `rm` | refused by name until v1.0-c: nothing deletes a run |

A controller's URL is `http://host[:port]` or `https://host[:port]`, with no user, path, query or fragment.

### What the reads print

Each of the reads above prints what the API answers, all pages of a listing, one line for one thing; with
`--json` it prints the answer as one JSON document, a listing as `{"items": [...]}`. `status --json` is
`{"run": <the run's row>, "status": <status.json>}`, a document or an artifact `{"name", "text"}`, with
`base64` in place of `text` for bytes that are not UTF-8, and `logs --json` one line for each window or each
message of the stream.

**What is stale is marked in both.** A run whose node has no welcomed link is `stale (last contact <time>)`
in `runs` and `status`, as `stale` and `last_contact` are in their JSON; a node without one is `offline`.
[A history that is unavailable](#when-the-worker-is-not-there) ends the command with exit code 4, saying
that the node is stale and when it was last heard; with `--json` the refusal's body is printed, which for
`status` is the `refusal` beside the `run`, its `status` then `null`.

`logs` writes every byte there is, and with `--iteration` those of one iteration. `--tail N` writes the last
N lines. `--follow` goes on with [the log stream](#streaming): a stream that is cut or dropped as stalled,
or whose controller is restarting or busy, is asked for again from the cursor after the last bytes written,
for as long as it takes, so that what is written is the log's bytes, each once. It ends at the stream's
`end`, or with its `error`, and with `--iteration` when a later iteration's log begins. That a node is
offline is said on standard error.

`artifacts pull` puts each file under its name in the directory, and only once it is whole and of one
version. A download that is cut goes on with `Range` and `If-Range` on the first answer's `ETag`: a `206` is
taken only when it carries that same `ETag` and no other, its `Content-Range` starts where the file stopped
and ends at the end of a file of the same length, and its body is exactly that long; one sent in chunks has
to come to the end of its last chunk and trailers, each line of them in the form HTTP gives it, and an
`ETag` among the trailers has to be the same one too; one that says its `Content-Length` is taken once that
many bytes came, however its connection ends after them;
one that says neither a `Content-Length` nor chunks has to be ended by the close of its connection, so
that one whose connection stays silent or breaks is not taken, although all of its bytes came (over
`https://` the close has to be announced by TLS's closing message);
a `200`, which has to say its `Content-Length`, starts the file again. A `206` that is otherwise, one that is
itself cut included, fails the resume and ends the pull, which publishes no new file under that name and
leaves a file that already exists under it as it was. An answer with no `ETag`, a weak one or several is not
gone on with: it is asked for whole again. An artifact whose name has an empty, `.` or `..` part or a control
character makes the pull write nothing, and no link in the directory is followed out of it.

**On a terminal, control characters are escaped.** When standard output is a terminal, every control
character in what is printed is written as `\x1b` and the like (`\u009b` in JSON), newlines and tabs of a
log or a document excepted, unless `--raw` is given. Elsewhere the bytes are written as they came.

An option of `ralphctl` whose meaning needs the real engine is refused by its name: `runs --state`,
`--sort` and `--reverse`; `tasks --approach` and `--all`; `steer --now` and `--list`; `abort --reason`;
`answer --secret-handled`; `amend --list`, `--force`, `--approach`, `--repoint` and `--to`; and the options of
`start` and `resume` that shape a job container or its engine, such as `--prd`, `--template` or
`--iterations`.

### Writes of the client

A command's arguments are what its verb's options hold, each under the option's name with `_` for `-`: the
message of `steer` and the text of `--file` of `rule` as `message`, the text of `--note-file` as `note`, the
task of `amend` as `task_id`, and `+N` of `budget` as `iterations`. What the arguments mean is the engine's.
`-` as a file is standard input. A write prints each member of the answer on a line, or with `--json` the
answer as one document. A `start` without `--run-id` names the run after its request id.

**Each write has a request id**, a new one, or the one of `--request-id`. The client asks again by itself
only when a connection was lost or the answer is `pending`, always under that id, and within `--timeout`
seconds (120 when none is given), so however often the write is sent it has one effect. Here `--timeout` is
the client's on every verb, `start`, `resume` and `budget` too, not a job's wall clock, and one written `+N`
as `ralphctl` writes a top-up is refused. It is a limit on the whole of a command, not on each wait: an
answer that is still coming when it passes, however steadily, is no answer. It begins before a file or
standard input is read, so when a pipe has not ended by then nothing is sent. When something of a
write has been sent and no answer of the controller says what became of it, the client prints the id: run the
same command again with `--request-id <id>`. A secret, an API or enrolment token, is in the first answer to
an id only; when that answer was lost, revoke what was made and make another.

A command that is answered ends with 0 for `ok`, `stopped` and `cancelled`, with 5 for `indeterminate`, and
with 1 for any other answer.

### Waiting for a run

`status <run> --wait` follows [the event stream](#the-event-stream) until the run's latest epoch has its
verdict, then prints the run and the verdict, `{"run", "epoch", "verdict"}` with `--json`. The verdict is the
catalogue's, so it comes for a run whose node is offline once the controller has it, and the client asks
again after a restart of the controller or a cut connection, for as long as `--timeout` allows, without end
when none is given. It ends with 0 for `succeeded` and 1 for `failed` or `aborted`. It takes the actions
`runs` and `events`.

### Contexts

The contexts are one file, `contexts.json`, mode 0600, in `ralphd` of `$XDG_CONFIG_HOME`, else of
`~/.config`. The client makes that directory 0700 and never changes the mode of one that is there. The file
holds the path of a token file, never a token.

A context remembers the id of the controller it first meets. Before each request of a context's URL the
client asks for that id, without a credential, and it sends a controller whose id is another nothing
further. The request itself goes on the same connection, and is not sent where that has been closed since: a
new connection may lead to another controller. A controller, or a proxy before it, that closes the connection
after each answer therefore cannot be used through a context. To accept the new controller, remove the
context and add it again. The id is a consistency check: it does not authenticate a controller, which TLS
does.

### Which controller and which credential

The controller is `--controller`, else `RALPHD_CONTROLLER`, else the current context. The credential is the
file of `--token-file`, else `RALPHD_TOKEN`, else the context's token file; with none of them the request
carries no credential. **A context's token goes only to that context's URL** ([`token_stays_with_context`]):
with a URL given that is not the current context's, neither that context's token, nor its CA file, nor the
id it remembers is used. A context's name takes all three of that context.

A token file is a regular file closed to group and others; any other is refused, and so is a file or a set
variable that holds no token. No argument takes a token.

### The connection

Nothing at all is sent over `http://` but to a loopback address literal or `localhost`, and to `localhost`
only where the address connected to is loopback. An `https://` controller's certificate and hostname are
always verified, against the context's CA file alone, or without one against the system store. A connection
that ends without TLS's closing message is an error, never the end of an answer. No redirect is followed. No
proxy is used: those the environment names are ignored.

### Exit codes

| Code | |
|---|---|
| 0 | done; with `--wait`, the run succeeded |
| 1 | refused, by the controller or by the client (a plaintext URL off loopback, a changed controller id); a run that failed or was aborted; a command that was not carried out |
| 2 | usage: an argument, a context, a token file or a CA file that does not do; `rm` and an option that needs the real engine |
| 3 | not authenticated or not allowed (`401`, `403`) |
| 4 | no controller answered: unreachable, a certificate that does not verify, a redirect, a connection closed after the controller id; a history that is unavailable or incomplete; a download that was not given whole. Nothing of a write was sent, or a redirect or a closed connection says it was not taken |
| 5 | the outcome of a write is not known: an answer that is none of a controller, a retry refused `401` or `403`, or a command answered `indeterminate` |
| 124 | `--timeout` passed |
| 130 | interrupted by the user |

## The command line

`python -m ralphd.dist.admin` speaks to the admin socket. It takes the
token from the file of `--token-file`, else from `RALPHD_TOKEN`, and has no argument for the token itself. A
file or a set variable that holds no token, a blank one too, is exit 2 with nothing sent.
