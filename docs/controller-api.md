# The controller's API

This page specifies how clients reach the controller of the distributed package (`ralphd.dist`,
specified in [distributed.md](distributed.md)): routes, credentials, roles, refusals, streaming and the
command line. It is written in the present tense and describes what the code does.

The controller serves no HTTP API. It opens no API listener, whatever its configuration says, and its one
client interface is [the admin socket](distributed.md#the-admin-interface).

## The listener

The configuration takes the API listener's address and port, its certificate and key and its proxy option,
and refuses the combinations that
[the controller's configuration](distributed.md#the-controllers-configuration) lists. Nothing listens on
that address.

## Credentials

The controller issues no token and reads no credential: whoever can open the admin socket is the principal
`local`, whose role is `admin`, and can ask it anything the socket offers. It starts only with `auth` `none`, whose TCP listeners are all on loopback.
`none` trusts every local process that can reach a listener.

## Roles

An action is one semantic operation: each command kind is its own action, as is each kind of read. One
closed table (`ralphd.dist.controller.policy`) names the lowest role that has each, and one function decides
from the principal, the action and the run, if any. A role has the actions of the roles above it in this
table.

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
| 1 | the credential, the line's `token`, before anything but the line's members is read | `400` `bad_credential_shape` |
| 2 | the policy on the action; a verb or a command kind with no action | `403` `not_allowed`, `400` `unknown_verb`, `400` `unknown_command_kind`, `400` `bad_request` (an empty kind, or `abort` as a kind) |
| 3 | the shape: the arguments, a command's size, the request id's presence, the run id | `400` `bad_request`, `400` `request_id_required`, `400` `bad_run` |
| 4 | the credential again (`local` presents none) | none |
| 5 | the request id of a write: a bound one answers its outcome or is refused, a new one goes on | `409` `command_id_reused` |
| 6 | the target of an action on one run | `404` `run_not_found` |
| 7 | the stop, then the run's hold | `503` `stopped`, `409` `held` |
| 8 | the verb's own rules | [the admin interface](distributed.md#the-admin-interface) |

A retry of a write, under its own request id, is judged in this order too: a principal that has lost the
right to the action is refused at step 2 and not told the outcome, and what it had bound is still carried
out. At step 5 a bound id of another principal is refused before anything else of the request is compared.

A run exists if a job or a run row of the catalogue names it. A listing filtered by a run that does not
exist is an empty page, and reads answer under the stop and a hold. `backup` commits under the stop.

## Routes

There are none.

## Refusals

The API refuses nothing, having no request to judge. The admin socket's refusals are in
[distributed.md](distributed.md#the-admin-interface).

A refused read, and a failure to authenticate, is recorded in the audit log at a bounded rate
([counted refusals](distributed.md#counted-refusals)).

## Streaming

Nothing is streamed.

## The command line

There is no client of the API. `python -m ralphd.dist.admin` speaks to the admin socket.
