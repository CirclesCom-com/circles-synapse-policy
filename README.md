# circles-synapse-policy

The invite rules of [Circles](https://circlescom.com) as a module for an unmodified
[Synapse](https://github.com/element-hq/synapse): cross-company chats, chat requests, and external
invitations switched off by an organisation (Circles spec, D3).

Every invite, including those made while creating a room, goes through Synapse's
`user_may_invite` callback. The module asks the Circles services whether the invite is allowed;
the services decide and record first contacts as chat requests. If the services can't be reached,
the invite is refused.

While an organisation is read-only because its invoice is unpaid, its members can't send messages
(Circles Admin API 0.5.0). With `sender_check_url` set, Synapse's `check_event_for_spam` callback
asks the services about the sender of each message (`m.room.message`, `m.room.encrypted`,
`m.sticker`, `m.reaction`, `m.poll.start`) and refuses it with `M_FORBIDDEN` and
`"circles_code": "tenant_read_only"`. Answers are kept for a minute per sender. If the services
can't be reached, messages go through.

Calls (Circles Chat API 0.5.0): with `call_member_url` set, Synapse's `on_new_event` callback
reports each MatrixRTC call membership (`org.matrix.msc3401.call.member`, `m.call.member`) to the
services: room, user, whether that user and, in a 1on1, the other person are in the call, and the
time and, for a join, the call's intent (`audio` or `video`, from `m.call.intent`); nothing
else of the event's content. The services ring the other person or tell them about a missed
call. A 1on1 is a room whose create event names exactly one additional creator and whose joined
members are those two people. A report that fails is retried for about 15 seconds (a restart of
the services), then dropped. A decline of a ring (`org.matrix.msc4310.rtc.decline`,
`m.rtc.decline`) is reported too: room, user and time, so the services send no missed call for a
declined ring (Chat API 0.6.1).

Call rooms (Circles Chat API 0.8.0): with `room_create_check_url` set, a createRoom request for a
call room (`m.room.create` `type` `com.circlescom.call_room`) is passed to the services (without
its invite list) and refused unless they allow it; with `join_check_url` set, every join is checked,
so a person rung into a call room can't join after the ring. Leaving a call room oneself is
reported like a decline. The services also see a request's `power_level_content_override`
(Chat API 0.10.1), so a call room body that carries one is refused.

Closed Teams (Circles Chat API 0.9.0): a Team whose organisation's contract ended is closed for
everyone, as a disbanded Team is. With `closed_teams_url` set, the module fetches the closed
Teams' room IDs every minute and refuses every new event in them except a member's own leave.
Every event of a local user, invites and joins included, is refused with `M_FORBIDDEN` and
`"circles_code": "team_closed"`, so the app shows its notice; an event from another server is
refused without it. If the list can't be fetched, the last one is kept (none before the first answer); a
payment that reopens the organisation reopens its Teams with the next fetch.

Refusal codes and removals (0.9.0; Circles Chat API 0.11.0, decision 42): the closed-rooms answer
may carry a code per room (`codes`: `team_closed`, or `chat_closed` for a 1on1 or Team closed
because of a frozen account), and the sender check a `code` (`tenant_read_only` or
`account_frozen`); the module passes them on as `circles_code` (unknown codes fall back to
`team_closed` and `tenant_read_only`). With `removals_url` and `removal_done_url` set, a person
removed from an organisation leaves the Teams where they were an ordinary member at once: the
module fetches the open removals every minute (on one instance), writes each person's own leave
through the module API (`update_room_membership`, so the others see the usual "has left" line and
Matrix keeps everything posted later from the person) and confirms it. A removal whose person is
no longer in the room is confirmed too; a failed leave is tried again a minute later. Only local
users are handled.

Disbanded Teams (Circles Chat API 0.6.0): a Team admin's app disbands a Team with one state event
`com.circlescom.team.disbanded` (state key `""`, content `{"by": <Matrix ID>, "ts": <ms>}`)
instead of removing everyone. Synapse's `check_event_allowed` callback then refuses every new
event in that room except a member's own leave: no messages, reactions, redactions, calls,
invites, removals or state changes, and the marker can't be removed or replaced. Only a room
creator or a sender with power level 100 may set it, with `by` naming the sender and `ts`
within 5 minutes of the server's own time for the event (so it can't be backdated). Nobody is
removed and the history stays readable; the Circles services delete the room 180 days after `ts`.
This rule needs no configuration.

One 1on1 per pair (Circles Chat API 0.6.2): Synapse's `user_may_create_room` callback refuses a
new 1on1 while the two people already share one, with `M_FORBIDDEN`,
`"circles_code": "one_1on1_per_pair"` and the existing `room_id`, so the app opens that room
instead. A new 1on1 is a createRoom request whose `additional_creators` name exactly one other
person, or with the `trusted_private_chat` preset and exactly one other person invited. An
existing one is a room whose create event names exactly those two people and in which both are
still joined or invited; one that either of them has left, or that was deleted, doesn't count.
Teams and other rooms are not affected. If the lookup fails, the room is created (fail open).
This rule needs no configuration.

Unencrypted messages in encrypted rooms (0.11.0; Circles Chat API 0.13.0): with
`refuse_plaintext: true`, Synapse's `check_event_allowed` callback refuses an `m.room.message`,
`m.sticker` or poll event (`m.poll.start`, `m.poll.response`, `m.poll.end` and their
`org.matrix.msc3381.poll.*` names) that is not a state event, from a local sender, in a room whose
state has `m.room.encryption`, with `M_FORBIDDEN` and `"circles_code": "not_encrypted"`. The module
raises the error itself, so Synapse doesn't log the event, and a refused event is never stored.
Reactions, redactions, state events (membership, names, call membership, the disband marker),
rings, declines and `com.circlescom.call.moved` still pass. The module logs nothing about it; it
counts the refusals by event type only (`circles_policy_plaintext_refused_total{type}`, on
Synapse's metrics port). Off by default.

## Configuration (homeserver.yaml)

```yaml
modules:
  - module: circles_synapse_policy.CirclesPolicy
    config:
      check_url: http://api:3000/internal/chat/v1/invite-check
      sender_check_url: http://api:3000/internal/chat/v1/sender-check  # optional
      call_member_url: http://api:3000/internal/chat/v1/call-member  # optional
      room_create_check_url: http://api:3000/internal/chat/v1/room-create-check  # optional
      join_check_url: http://api:3000/internal/chat/v1/join-check  # optional
      closed_teams_url: http://api:3000/internal/chat/v1/closed-teams  # optional
      removals_url: http://api:3000/internal/chat/v1/removals  # optional, with removal_done_url
      removal_done_url: http://api:3000/internal/chat/v1/removals/done
      refuse_plaintext: false  # optional (0.11.0): true refuses unencrypted messages in encrypted rooms
      token: <shared secret, at least 32 characters>
```

## Tests

```sh
python3 -m unittest discover -s tests -t .
```

## Licence

Copyright (c) 2026 The Circles authors. GNU Affero General Public License v3.0 or later
(see `LICENSE` and `NOTICE`).
