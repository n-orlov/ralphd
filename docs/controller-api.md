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

The controller issues no token and reads no credential: whoever can open the admin socket can ask it
anything the socket offers. It starts only with `auth` `none`, whose TCP listeners are all on loopback.
`none` trusts every local process that can reach a listener.

## Roles

There are no roles: no request is judged by who sends it.

## Routes

There are none.

## Refusals

The API refuses nothing, having no request to judge. The admin socket's refusals are in
[distributed.md](distributed.md#the-admin-interface).

## Streaming

Nothing is streamed.

## The command line

There is no client of the API. `python -m ralphd.dist.admin` speaks to the admin socket.
