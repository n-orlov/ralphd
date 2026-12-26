# The controller's API

This page specifies how clients reach the controller of the distributed package (`ralphd.dist`,
specified in [distributed.md](distributed.md)): routes, credentials, roles, refusals, streaming and the
command line. It is written in the present tense and describes what the code does.

A configuration that names an API address gives the controller an HTTP listener for the API, which has no
route yet. [The admin socket](distributed.md#the-admin-interface) is the other client interface, and the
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
  documentation routes (each is `404`, as every path is), redirects nowhere, serves no websocket, ignores a
  proxy's forwarding headers and writes no access log, so no request's query string or headers are logged.

The configuration refuses, besides, the combinations that
[the controller's configuration](distributed.md#the-controllers-configuration) lists.

## Credentials

No interface issues a token: an admin token is made by the first start or by the offline recovery
([below](#api-tokens)). With `auth` `token` the admin socket is closed: each of its lines carries a token in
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

`wrong_controller`, `revoked` and `expired` are told only once the secret matched. A refused credential
never falls back to another principal (`one_credential`), and the refusal is counted for nobody.

Authority holds at the commit. A token's expiry, by the controller's clock, and its revocation are judged
again in the ledger transition that commits a write or answers its replay, and in the catalogue snapshot
of a read (`authority_at_commit`): a write falls wholly before or wholly after a revocation. A write
refused there commits its refusal row and nothing else. A command bound before a revocation is still
delivered.

### API tokens

The controller's ledger creates and revokes API tokens (`ralphd.dist.controller.tokens`); no route or verb
reaches those writes.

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
  tokens, expired ones included (`token_name_taken`).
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

The controller's ledger issues enrolment tokens (`ralphd.dist.controller.enrolment`); no route or verb
reaches that write. A token is what a worker enrols with
([enrolment](distributed.md#enrolment)).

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

The controller's ledger revokes a node (`ralphd.dist.controller.enrolment`); no route or verb reaches it
yet. What a revocation does is in [distributed.md](distributed.md#revocation).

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
`nodes`, `catalogue` and `backup`, each the action its verb names, and `command`, whose action is its kind.
The kinds a client may send are `note` and `release`; `abort` is an action of its own and no kind. The other
actions of the table have no interface yet. A verb or kind that names no action stops the controller at its
start.

### The order of judgement

The first refusal wins. For a write the policy and the shape come first, and steps 4 to 8, the effect, the
request binding and the audit row are one ledger transition, a replay included.

| Step | What is judged | Refusals |
|---|---|---|
| 1 | the credential, the line's `token`, before anything but the line's members is read | `400` `bad_credential_shape`, `401` `credential_required`, `401` `invalid`, `401` `expired`, `401` `revoked`, `401` `wrong_controller` |
| 2 | the policy on the action; a verb or a command kind with no action | `403` `not_allowed`, `400` `unknown_verb`, `400` `unknown_command_kind`, `400` `bad_request` (an empty kind, or `abort` as a kind) |
| 3 | the shape: the arguments, a command's size, the request id's presence, the run id | `400` `bad_request`, `400` `request_id_required`, `400` `bad_run` |
| 4 | a token's expiry and revocation again (`local` has no token) | `401` `expired`, `401` `revoked` |
| 5 | the request id of a write: a bound one answers its outcome or is refused, a new one goes on | `409` `command_id_reused` |
| 6 | the target of an action on one run | `404` `run_not_found` |
| 7 | the stop, then the run's hold | `503` `stopped`, `409` `held` |
| 8 | the verb's own rules | [the admin interface](distributed.md#the-admin-interface) |

A retry of a write, under its own request id, is judged in this order too: a principal that has lost the
right to the action is refused at step 2 and not told the outcome, and what it had bound is still carried
out.

Under `auth` `token` no principal may `abort` or send a command yet: every `abort` and `command`, a retry
included, is `503` `command_unavailable` right after step 2 and before the shape, on every interface. It
has its audit row; no id is looked up, and nothing is bound or sent. `local`, under `auth` `none`, sends
both. At step 5 a bound id of another principal is refused before anything else of the request is compared.

A run exists if a job or a run row of the catalogue names it. A listing filtered by a run that does not
exist is an empty page, and reads answer under the stop and a hold. `backup` commits under the stop.

## Routes

There are none: every request is answered `404`.

## Refusals

The API judges no request yet. The admin socket's refusals are in
[distributed.md](distributed.md#the-admin-interface).

A refused read, and a failure to authenticate, is recorded in the audit log at a bounded rate
([counted refusals](distributed.md#counted-refusals)).

## Streaming

Nothing is streamed.

## The command line

There is no client of the API. `python -m ralphd.dist.admin` speaks to the admin socket. It takes the
token from the file of `--token-file`, else from `RALPHD_TOKEN`, and has no argument for the token itself. A
file or a set variable that holds no token, a blank one too, is exit 2 with nothing sent.
