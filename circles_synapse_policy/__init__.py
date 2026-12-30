# Circles Synapse policy module
# Copyright (c) 2026 The Circles authors
#
# This program is free software: you can redistribute it and/or modify it under the terms of the
# GNU Affero General Public License as published by the Free Software Foundation, either version 3
# of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY;
# without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License along with this
# program. If not, see <https://www.gnu.org/licenses/>.
"""Invite rules of Circles (spec D3) and read-only organisations for an unmodified Synapse.

Every invite, including those made while creating a room, goes through Synapse's
``user_may_invite`` callback. The module asks the Circles services whether it is allowed
(Chat API 0.1.0, rules 1 to 5); the services also record the first contact as a chat request.
The decision lives in the services, so the module holds no data and no rules of its own.

If the services can't be reached, invites are refused (fail closed): an invite that slipped
through can't be taken back, a refused one can be sent again.

Messages (Circles Admin API 0.5.0): while an organisation is read-only because its invoice is
unpaid, its members can't send messages. Synapse's ``check_event_for_spam`` callback asks the
services about the sender (``sender_check_url``) and refuses with ``M_FORBIDDEN`` and
``"circles_code": "tenant_read_only"``. Answers are kept for a minute per sender, so a payment
takes effect within a minute. If the services can't be reached, messages go through (fail
open): a few extra messages from an unpaid organisation do less harm than stopping all chats.

Calls (Circles Chat API 0.5.0): call memberships are unencrypted MatrixRTC state events. After
one is stored, Synapse's ``on_new_event`` callback reports it to the services
(``call_member_url``): room, user, whether that user and, in a 1on1, the other person are in the
call, the time and, for a join, the call's intent (``audio`` or ``video``, from ``m.call.intent``);
nothing else of the event's content. The services then ring the other person or tell
them about a missed call. A 1on1 is a room whose create event names exactly one additional
creator and whose joined members are those two people. A report that fails is retried for about
15 seconds (a restart of the services), then dropped: the phone's own ring still works. A decline
of a ring (``rtc.decline``, MSC4310) is reported too (room, user, time), so the services send no
missed call for a declined one (Chat API 0.6.1).

Disbanded Teams (Circles Chat API 0.6.0, spec decision 21): an admin's app disbands a Team with
one state event ``com.circlescom.team.disbanded`` (state key ``""``, content
``{"by": <Matrix ID>, "ts": <ms>}``) instead of removing everyone. Synapse's
``check_event_allowed`` callback then closes the room: it refuses every new event except a
member's own leave, so messages, reactions, redactions, calls, invites, removals and state
changes (removing or replacing the marker too) are refused. Only a room creator or a sender with
power level 100 may set the marker, with ``by`` naming the sender and ``ts`` within 5 minutes of
the server's own time for the event (the 180 days count from it, so it can't be backdated).
Nobody is removed and the history stays readable; the services delete the room 180 days after
``ts``.

One 1on1 per pair (spec decision 30, Chat API 0.6.2): Synapse's ``user_may_create_room`` callback
refuses a new 1on1 while the two people already share one, with ``M_FORBIDDEN``,
``"circles_code": "one_1on1_per_pair"`` and the existing ``room_id``, so the app opens that room
instead. A new 1on1 is a createRoom request whose ``additional_creators`` name exactly one other
person, or with the ``trusted_private_chat`` preset and exactly one other person invited. An
existing one is a room whose create event names exactly those two people (as above) and in which
both are still joined or invited; a 1on1 one of them has left, or that was deleted, doesn't count,
so a new one can be started. Teams and every other room are not affected. If the lookup fails,
the room is created (fail open): a duplicate does less harm than a chat that can't be started.

Call rooms (Chat API 0.8.0): "Hinzufügen" moves a call into a hidden call room, a room whose
``m.room.create`` has ``type`` ``com.circlescom.call_room``. ``user_may_create_room`` asks the
services (``room_create_check_url``) whether the creator may make one: only with the contract's
fixed body and a live call grant. If they can't be asked, the room is refused (fail closed: the app
then stays in its call). ``user_may_join_room`` asks them (``join_check_url``) about every join, so
that a person rung into a call room can't join once the ring is over; if they can't be asked, the
join goes through (Synapse's own rules still need an invite). Leaving a call room oneself is
reported like a decline (room, user, time), so a rejected ring counts as declined, not missed.
The services also see a request's ``power_level_content_override`` (Chat API 0.10.1), so a call
room body that carries one is refused.

Closed Teams (Chat API 0.9.0): a Team whose organisation's contract ended is closed for everyone,
as a disbanded Team is. The module fetches the closed Teams' room IDs from the services
(``closed_teams_url``) every minute and refuses every new event in those rooms except a member's
own leave. Every event of a local user, invites and joins included, is refused with
``M_FORBIDDEN`` and ``"circles_code": "team_closed"``, so the app shows its notice (Synapse runs
``check_event_allowed`` before the spam checks and passes a ``SynapseError`` raised there on to the
client); an event from another server is refused without it. If the list
can't be fetched, the last one is kept (none before the first answer); a payment that reopens the
organisation reopens its Teams with the next fetch.

Read-only senders, beyond messages (0.10.0): the same sender check also refuses a ring
(``rtc.notification``, MSC4075, and its older ``call.notify``), joining a call (a MatrixRTC call
membership with content; leaving with an empty one stays allowed) and ``user_may_create_room``
(a new chat, Team or call room), with the same ``circles_code``. Decision 41's frozen
organisation and decision 42's frozen account are read-only, calls included; the services
already refuse such a sender a LiveKit token.

Refusal codes and removals (0.9.0; Circles Chat API 0.11.0, decision 42): the closed-rooms answer
may carry a code per room (``codes``: ``team_closed`` for a Team whose contract ended,
``chat_closed`` for a 1on1 or Team closed because of a frozen account), and the sender check a
``code`` (``tenant_read_only`` or ``account_frozen``); the module passes them on as
``circles_code``. Unknown or missing codes fall back to ``team_closed`` and ``tenant_read_only``.
A person removed from an organisation leaves the Teams where they were an ordinary member at once,
without their session: with ``removals_url`` and ``removal_done_url`` set, the module fetches the
open removals (``{"removals": [{"userId", "roomId"}]}``) every minute, writes each person's own
leave through the module API (``update_room_membership``, sender and target the person, so the
others see the usual "has left" line and Matrix stops the person from reading anything later), and
confirms it. A removal whose person is no longer in the room is confirmed too; one that fails while
they still are is tried again a minute later. Only local users are handled.

Unencrypted messages in encrypted rooms (0.11.0, Chat API 0.13.0): with ``refuse_plaintext: true``,
an ``m.room.message``, ``m.sticker`` or poll event that is not a state event, from a local sender,
in a room whose state has ``m.room.encryption``, is refused: ``check_event_allowed`` raises
``M_FORBIDDEN`` with ``"circles_code": "not_encrypted"``. Raising (rather than returning False)
keeps Synapse from logging the event, and a refused event is never stored. Reactions, redactions,
state events (membership, names, call membership, the disband marker), rings, declines and
``call.moved`` still pass. The module logs nothing about it; it only counts the refusals by event
type (``circles_policy_plaintext_refused_total``, no room, sender or content). Off by default.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
import time
from dataclasses import dataclass
from typing import Any, Callable, Literal, Optional, Union

logger = logging.getLogger(__name__)

__version__ = "0.11.0"

#: Event types that count as sending a message.
MESSAGE_TYPES = frozenset(
    {"m.room.message", "m.room.encrypted", "m.sticker", "m.reaction", "m.poll.start"}
)
#: How long an answer about a sender is kept, in seconds.
SENDER_TTL = 60.0
#: MatrixRTC call membership state events (MSC3401/MSC4143 and the stable name).
CALL_MEMBER_TYPES = frozenset({"org.matrix.msc3401.call.member", "m.call.member"})
#: MatrixRTC rings and call notifications (MSC4075, its older ``call.notify`` and the stable names).
RING_TYPES = frozenset(
    {
        "org.matrix.msc4075.rtc.notification",
        "m.rtc.notification",
        "org.matrix.msc4075.call.notify",
        "m.call.notify",
    }
)
#: Events that must be encrypted in an encrypted room (0.11.0): messages, stickers, polls.
PLAINTEXT_TYPES = frozenset(
    {
        "m.room.message",
        "m.sticker",
        "m.poll.start",
        "org.matrix.msc3381.poll.start",
        "m.poll.response",
        "org.matrix.msc3381.poll.response",
        "m.poll.end",
        "org.matrix.msc3381.poll.end",
    }
)
#: The refusal of such an event (Chat API 0.13.0).
NOT_ENCRYPTED = "not_encrypted"
#: MatrixRTC declines of a ring (MSC4310 and the stable name).
CALL_DECLINE_TYPES = frozenset({"org.matrix.msc4310.rtc.decline", "m.rtc.decline"})
#: Waits before each retry of a failed call report, in seconds (about 15 s in all, so a restart of
#: the services doesn't lose the end of a call).
REPORT_RETRIES = (1.0, 2.0, 4.0, 8.0)
#: The only values of ``m.call.intent`` that are passed on.
CALL_INTENTS = frozenset({"audio", "video"})
#: The state event that disbands a Team (Chat API 0.6.0).
DISBANDED = "com.circlescom.team.disbanded"
#: The power level needed to disband (a Team admin).
DISBAND_LEVEL = 100
#: How far the marker's ``ts`` may be from the server's time for the event, in milliseconds.
DISBAND_TS_SLACK = 5 * 60 * 1000

#: The ``type`` in a call room's ``m.room.create`` (Chat API 0.8.0).
CALL_ROOM_TYPE = "com.circlescom.call_room"
#: What of a call room's createRoom request is passed to the services (no invite list).
CALL_ROOM_FIELDS = (
    "creation_content", "preset", "visibility", "name", "topic", "room_alias_name", "initial_state",
    "power_level_content_override",
)
#: The ``circles_code`` values the services may name for a closed room and a refused sender (0.9.0).
CLOSED_CODES = frozenset({"team_closed", "chat_closed"})
SENDER_CODES = frozenset({"tenant_read_only", "account_frozen"})
#: How often the open removals are fetched, in seconds (0.9.0).
REMOVALS_EVERY = 60.0
#: How often the closed Teams are fetched, in seconds.
CLOSED_TEAMS_EVERY = 60.0
#: After how long without a fresh list an event check fetches it itself, in seconds.
CLOSED_TEAMS_STALE = 2 * CLOSED_TEAMS_EVERY

#: The createRoom preset of a 1on1 (room version 12).
TRUSTED_PRESET = "trusted_private_chat"
#: Memberships that keep a 1on1 in use.
IN_ROOM = ("join", "invite")

NOT_SPAM: Literal["NOT_SPAM"] = "NOT_SPAM"

try:  # Synapse is there at run time; the tests run without it.
    from synapse.api.errors import Codes, SynapseError

    FORBIDDEN: Any = Codes.FORBIDDEN
except ImportError:  # pragma: no cover - only without Synapse
    FORBIDDEN = "M_FORBIDDEN"

    class SynapseError(Exception):  # type: ignore[no-redef]
        def __init__(self, code: int, msg: str, errcode: str = "", additional_fields: Any = None):
            super().__init__(msg)
            self.code, self.msg, self.errcode = code, msg, errcode
            self.additional_fields = additional_fields or {}

try:  # Synapse serves the default registry on its metrics port; the tests run without it.
    from prometheus_client import Counter

    PLAINTEXT_REFUSED: Any = Counter(
        "circles_policy_plaintext_refused",
        "Unencrypted events refused in encrypted rooms, by event type (no room, sender or content)",
        ["type"],
    )
except ImportError:  # pragma: no cover - only without prometheus_client
    PLAINTEXT_REFUSED = None

#: The refusal in a Team closed because its organisation's contract ended (Chat API 0.9.0).
TEAM_CLOSED: Any = (FORBIDDEN, {"circles_code": "team_closed"})


@dataclass(frozen=True)
class Config:
    #: e.g. http://api:3000/internal/chat/v1/invite-check (internal network only)
    check_url: str
    #: shared secret, sent as a bearer token
    token: str
    #: e.g. http://api:3000/internal/chat/v1/sender-check; without it, messages aren't checked
    sender_check_url: Optional[str] = None
    #: e.g. http://api:3000/internal/chat/v1/call-member; without it, calls aren't reported
    call_member_url: Optional[str] = None
    #: e.g. http://api:3000/internal/chat/v1/room-create-check; without it, call rooms aren't checked
    room_create_check_url: Optional[str] = None
    #: e.g. http://api:3000/internal/chat/v1/join-check; without it, joins aren't checked
    join_check_url: Optional[str] = None
    #: e.g. http://api:3000/internal/chat/v1/closed-teams; without it, closed Teams stay open
    closed_teams_url: Optional[str] = None
    #: e.g. http://api:3000/internal/chat/v1/removals and .../removals/done (0.9.0); both or none
    removals_url: Optional[str] = None
    removal_done_url: Optional[str] = None
    #: refuse unencrypted messages, stickers and polls in encrypted rooms (0.11.0); off by default
    refuse_plaintext: bool = False


class CirclesPolicy:
    def __init__(self, config: Config, api: Any, clock: Callable[[], float] = time.monotonic) -> None:
        self._config = config
        self._api = api
        self._clock = clock
        self._senders: dict[str, tuple[float, bool, str]] = {}
        self._closed: frozenset[str] = frozenset()
        self._codes: dict[str, str] = {}
        self._closed_at: Optional[float] = None
        callbacks: dict[str, Any] = {
            "user_may_invite": self.user_may_invite,
            "user_may_create_room": self.user_may_create_room,
        }
        if config.sender_check_url:
            callbacks["check_event_for_spam"] = self.check_event_for_spam
        if config.join_check_url or config.closed_teams_url:
            callbacks["user_may_join_room"] = self.user_may_join_room
        api.register_spam_checker_callbacks(**callbacks)
        rules: dict[str, Any] = {"check_event_allowed": self.check_event_allowed}
        if config.call_member_url:
            rules["on_new_event"] = self.on_new_event
        api.register_third_party_rules_callbacks(**rules)
        if config.closed_teams_url:
            api.looping_background_call(
                self._refresh_closed,
                CLOSED_TEAMS_EVERY * 1000,
                desc="circles_closed_teams",
                run_on_all_instances=True,
            )
        if config.removals_url and config.removal_done_url:
            # One instance only: a leave needn't be written twice.
            api.looping_background_call(
                self._process_removals,
                REMOVALS_EVERY * 1000,
                desc="circles_removals",
                run_on_all_instances=False,
            )

    @staticmethod
    def parse_config(raw: dict[str, Any]) -> Config:
        url = raw.get("check_url")
        token = raw.get("token")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ValueError("circles_synapse_policy: check_url must be an http(s) URL")
        if not isinstance(token, str) or len(token) < 32:
            raise ValueError("circles_synapse_policy: token must be at least 32 characters")
        optional: dict[str, Optional[str]] = {}
        for key in (
            "sender_check_url", "call_member_url", "room_create_check_url", "join_check_url",
            "closed_teams_url", "removals_url", "removal_done_url",
        ):
            value = raw.get(key)
            if value is not None and (
                not isinstance(value, str) or not value.startswith(("http://", "https://"))
            ):
                raise ValueError(f"circles_synapse_policy: {key} must be an http(s) URL")
            optional[key] = value
        if bool(optional.get("removals_url")) != bool(optional.get("removal_done_url")):
            raise ValueError(
                "circles_synapse_policy: removals_url and removal_done_url go together"
            )
        refuse_plaintext = raw.get("refuse_plaintext", False)
        if not isinstance(refuse_plaintext, bool):
            raise ValueError("circles_synapse_policy: refuse_plaintext must be true or false")
        return Config(check_url=url, token=token, refuse_plaintext=refuse_plaintext, **optional)

    async def user_may_invite(
        self, inviter: str, invitee: str, room_id: str
    ) -> Union[Literal["NOT_SPAM"], Any]:
        if room_id in await self._closed_rooms():
            return self._closed_refusal(room_id)
        try:
            answer = await self._api.http_client.post_json_get_json(
                self._config.check_url,
                {"inviter": inviter, "invitee": invitee, "roomId": room_id},
                headers={"Authorization": [f"Bearer {self._config.token}"]},
            )
        except Exception as e:  # noqa: BLE001 - any failure refuses the invite
            logger.warning("Circles invite check failed (%s); invite refused", type(e).__name__)
            return FORBIDDEN
        if isinstance(answer, dict) and answer.get("allow") is True:
            return NOT_SPAM
        return FORBIDDEN

    async def user_may_create_room(
        self, user_id: str, room_config: Any
    ) -> Union[Literal["NOT_SPAM"], Any]:
        """One 1on1 per pair (spec decision 30) and call rooms (Chat API 0.8.0); see the module's
        docstring."""
        # 0.10.0: a read-only sender (unpaid organisation, frozen account) starts no chat and no
        # call room, as they send no message.
        if self._config.sender_check_url:
            allowed, code = await self._sender(user_id)
            if not allowed:
                return (FORBIDDEN, {"circles_code": code})
        call_room = call_room_config(room_config)
        if call_room is not None:
            return await self._call_room_allowed(user_id, call_room)
        peer = new_1on1_peer(user_id, room_config)
        if peer is None:
            return NOT_SPAM
        try:
            existing = await self._existing_1on1(user_id, peer)
        except Exception as e:  # noqa: BLE001 - fail open, see the module's docstring
            logger.warning("Circles 1on1 check failed (%s); room created", type(e).__name__)
            return NOT_SPAM
        if existing is None:
            return NOT_SPAM
        return (FORBIDDEN, {"circles_code": "one_1on1_per_pair", "room_id": existing})

    async def _call_room_allowed(
        self, user_id: str, config: dict[str, Any]
    ) -> Union[Literal["NOT_SPAM"], Any]:
        """A call room only as the services allow (fail closed: the app then stays in its call)."""
        if not self._config.room_create_check_url:
            return NOT_SPAM
        try:
            answer = await self._api.http_client.post_json_get_json(
                self._config.room_create_check_url,
                {"creator": user_id, "config": config},
                headers={"Authorization": [f"Bearer {self._config.token}"]},
            )
        except Exception as e:  # noqa: BLE001 - fail closed for call rooms
            logger.warning("Circles call room check failed (%s); refused", type(e).__name__)
            return FORBIDDEN
        if isinstance(answer, dict) and answer.get("allow") is True:
            return NOT_SPAM
        return (FORBIDDEN, {"circles_code": "call_room_refused"})

    async def user_may_join_room(
        self, user_id: str, room_id: str, is_invited: bool
    ) -> Union[Literal["NOT_SPAM"], Any]:
        """No join into a call room after the ring (Chat API 0.8.0); fails open, since Synapse's
        own rules (an invite is needed) still apply. No join into a closed Team (0.9.0)."""
        if room_id in await self._closed_rooms():
            return self._closed_refusal(room_id)
        if not self._config.join_check_url:
            return NOT_SPAM
        try:
            answer = await self._api.http_client.post_json_get_json(
                self._config.join_check_url,
                {"userId": user_id, "roomId": room_id},
                headers={"Authorization": [f"Bearer {self._config.token}"]},
            )
        except Exception as e:  # noqa: BLE001 - fail open, see above
            logger.warning("Circles join check failed (%s); join let through", type(e).__name__)
            return NOT_SPAM
        if isinstance(answer, dict) and answer.get("allow") is False:
            return (FORBIDDEN, {"circles_code": "call_ring_over"})
        return NOT_SPAM

    async def _existing_1on1(self, user_id: str, peer: str) -> Optional[str]:
        rooms = await self._api.run_db_interaction(
            "circles_shared_rooms", _shared_rooms, user_id, peer
        )
        for room_id in sorted(rooms):
            state = await self._api.get_room_state(room_id, [("m.room.create", "")])
            create = state.get(("m.room.create", ""))
            if create is not None and is_1on1_of(create, user_id, peer):
                return room_id
        return None

    async def check_event_for_spam(self, event: Any) -> Union[Literal["NOT_SPAM"], Any]:
        if not is_writing(event):
            return NOT_SPAM
        allowed, code = await self._sender(event.sender)
        if allowed:
            return NOT_SPAM
        return (FORBIDDEN, {"circles_code": code})

    async def _sender_allowed(self, sender: str) -> bool:
        return (await self._sender(sender))[0]

    async def _sender(self, sender: str) -> tuple[bool, str]:
        """Whether the sender may send, and the refusal's code (0.9.0: the services' own)."""
        now = self._clock()
        cached = self._senders.get(sender)
        if cached and cached[0] > now:
            return cached[1], cached[2]
        try:
            answer = await self._api.http_client.post_json_get_json(
                self._config.sender_check_url,
                {"sender": sender},
                headers={"Authorization": [f"Bearer {self._config.token}"]},
            )
        except Exception as e:  # noqa: BLE001 - fail open, see the module's docstring
            logger.warning("Circles sender check failed (%s); message let through", type(e).__name__)
            return True, "tenant_read_only"
        allowed = not (isinstance(answer, dict) and answer.get("allow") is False)
        given = answer.get("code") if isinstance(answer, dict) else None
        code = given if given in SENDER_CODES else "tenant_read_only"
        if len(self._senders) > 10000:
            self._senders = {k: v for k, v in self._senders.items() if v[0] > now}
        self._senders[sender] = (now + SENDER_TTL, allowed, code)
        return allowed, code

    async def check_event_allowed(
        self, event: Any, state_events: Any
    ) -> tuple[bool, Optional[dict[str, Any]]]:
        """Closes a disbanded Team (Chat API 0.6.0) and a closed one (0.9.0); see the module's
        docstring."""
        room_id = getattr(event, "room_id", None)
        if room_id in await self._closed_rooms() and not is_own_leave(event):
            if self._api.is_mine(event.sender):
                refusal = self._closed_refusal(room_id)
                raise SynapseError(
                    403, "This chat is closed", FORBIDDEN, additional_fields=refusal[1]
                )
            return (False, None)
        if (
            self._config.refuse_plaintext
            and is_plaintext_in_encrypted_room(event, state_events)
            and self._api.is_mine(event.sender)
        ):
            if PLAINTEXT_REFUSED is not None:
                PLAINTEXT_REFUSED.labels(type=event.type).inc()
            # No content, room or sender in the message: Synapse logs it with the request.
            raise SynapseError(
                403,
                "Messages in this chat must be encrypted",
                FORBIDDEN,
                additional_fields={"circles_code": NOT_ENCRYPTED},
            )
        try:
            return (disband_allows(event, state_events), None)
        except Exception as e:  # noqa: BLE001 - a malformed room never stops Synapse
            logger.warning("Circles disband check skipped (%s)", type(e).__name__)
            return (True, None)

    def _closed_refusal(self, room_id: Any) -> Any:
        """``M_FORBIDDEN`` with the room's code (0.9.0), ``team_closed`` if the services named none."""
        return (FORBIDDEN, {"circles_code": self._codes.get(room_id, "team_closed")})

    async def _closed_rooms(self) -> frozenset[str]:
        """The closed Teams' room IDs; fetched here only when the minutely fetch hasn't run."""
        if self._config.closed_teams_url and (
            self._closed_at is None or self._clock() - self._closed_at > CLOSED_TEAMS_STALE
        ):
            await self._refresh_closed()
        return self._closed

    async def _refresh_closed(self) -> None:
        """Fetches the closed Teams; on a failure the last list is kept (fail open at the start)."""
        self._closed_at = self._clock()
        try:
            answer = await self._api.http_client.get_json(
                self._config.closed_teams_url,
                headers={"Authorization": [f"Bearer {self._config.token}"]},
            )
        except Exception as e:  # noqa: BLE001 - see the docstring
            logger.warning("Circles closed Teams fetch failed (%s); last list kept", type(e).__name__)
            return
        ids = answer.get("roomIds") if isinstance(answer, Mapping) else None
        if not _is_list(ids) or not all(isinstance(r, str) for r in ids):
            logger.warning("Circles closed Teams answer malformed; last list kept")
            return
        self._closed = frozenset(ids)
        codes = answer.get("codes") if isinstance(answer, Mapping) else None
        self._codes = (
            {r: c for r, c in codes.items() if isinstance(r, str) and c in CLOSED_CODES}
            if isinstance(codes, Mapping)
            else {}
        )

    async def _process_removals(self) -> None:
        """Writes the open removals' leaves (0.9.0); see the module's docstring."""
        headers = {"Authorization": [f"Bearer {self._config.token}"]}
        try:
            answer = await self._api.http_client.get_json(self._config.removals_url, headers=headers)
        except Exception as e:  # noqa: BLE001 - tried again a minute later
            logger.warning("Circles removals fetch failed (%s)", type(e).__name__)
            return
        entries = answer.get("removals") if isinstance(answer, Mapping) else None
        if not _is_list(entries):
            logger.warning("Circles removals answer malformed")
            return
        done = failed = 0
        for entry in entries:
            user = entry.get("userId") if isinstance(entry, Mapping) else None
            room = entry.get("roomId") if isinstance(entry, Mapping) else None
            if not (isinstance(user, str) and isinstance(room, str) and room.startswith("!")):
                continue
            if not self._api.is_mine(user):
                continue
            if not await self._leave(user, room):
                failed += 1
                continue
            try:
                await self._api.http_client.post_json_get_json(
                    self._config.removal_done_url,
                    {"userId": user, "roomId": room},
                    headers=headers,
                )
                done += 1
            except Exception as e:  # noqa: BLE001 - confirmed again next time (the leave is a no-op)
                logger.warning("Circles removal confirmation failed (%s)", type(e).__name__)
        if done or failed:
            logger.info("Circles removals: %d left, %d to try again", done, failed)

    async def _leave(self, user: str, room: str) -> bool:
        """The person's own leave; True once they are out of the room."""
        try:
            await self._api.update_room_membership(
                sender=user, target=user, room_id=room, new_membership="leave"
            )
            return True
        except Exception as e:  # noqa: BLE001 - maybe they had already left
            error = type(e).__name__
        try:
            state = await self._api.get_room_state(room, [("m.room.member", user)])
            ev = state.get(("m.room.member", user)) if isinstance(state, Mapping) else None
            membership = _content(ev).get("membership") if ev is not None else None
        except Exception:  # noqa: BLE001 - unknown: try again later
            membership = "join"
        if membership not in ("join", "invite", "knock"):
            return True
        logger.warning("Circles removal leave failed (%s); tried again later", error)
        return False

    async def on_new_event(self, event: Any, state_events: Any) -> None:
        """Reports a call membership change (Chat API 0.5.0) or the callee's decline of a ring
        (0.6.1); see the module's docstring."""
        is_member = event.type in CALL_MEMBER_TYPES and getattr(event, "state_key", None) is not None
        rejected = is_call_room_leave(event, state_events)
        if not is_member and not rejected and event.type not in CALL_DECLINE_TYPES:
            return
        try:
            report = call_report(event, state_events) if is_member else decline_report(event)
        except Exception as e:  # noqa: BLE001 - a malformed room never stops Synapse
            logger.warning("Circles call report skipped (%s)", type(e).__name__)
            return
        for attempt, wait in enumerate((0.0, *REPORT_RETRIES)):
            if wait:
                await self._sleep(wait)
            try:
                await self._api.http_client.post_json_get_json(
                    self._config.call_member_url,
                    report,
                    headers={"Authorization": [f"Bearer {self._config.token}"]},
                )
                if attempt:
                    logger.info("Circles call report sent after %d retries", attempt)
                return
            except Exception as e:  # noqa: BLE001 - retried, then dropped
                error = type(e).__name__
        logger.warning("Circles call report failed (%s), dropped after retries", error)

    async def _sleep(self, seconds: float) -> None:
        sleep = getattr(self._api, "sleep", None)
        if sleep is not None:
            await sleep(seconds)
        else:  # pragma: no cover - Synapse's ModuleApi has sleep
            await asyncio.sleep(seconds)


def _is_list(value: Any) -> bool:
    """A JSON array as Synapse hands it to modules (a list, or a tuple in frozen content)."""
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes))


def _alive(entry: dict[str, Any], sent_ts: Any, now_ts: Any) -> bool:
    """Whether a membership hasn't expired: ``expires`` (ms) counts from ``created_ts``, or from
    when the state event was sent. Without ``expires`` it counts as alive."""
    expires = entry.get("expires")
    if not isinstance(expires, (int, float)) or not isinstance(now_ts, (int, float)):
        return True
    start = entry.get("created_ts")
    if not isinstance(start, (int, float)):
        start = sent_ts
    if not isinstance(start, (int, float)):
        return True
    return start + expires > now_ts


def _in_call(ev: Any, now_ts: Any) -> bool:
    """Whether a call membership event means "in a call" now: not empty (a leave) and not expired.

    Synapse (1.164 and later) hands modules event content as an immutable mapping (its Rust
    ``JsonObject``), not a ``dict``; any ``Mapping`` counts.

    A member whose app quit without leaving keeps a non-empty membership in the room state until
    it expires; until then it would look like someone already in the call.
    """
    content = ev.content
    if not isinstance(content, Mapping) or not content:
        return False
    sent = getattr(ev, "origin_server_ts", None)
    if content.get("application") == "m.call":
        return _alive(content, sent, now_ts)
    memberships = content.get("memberships")  # the older, per-user form
    return _is_list(memberships) and any(
        isinstance(m, Mapping) and _alive(m, sent, now_ts) for m in memberships
    )


def call_report(event: Any, state_events: Any) -> dict[str, Any]:
    """The report for one call membership event, from the room state around it.

    The event itself counts as stored, whether or not ``state_events`` already includes it.
    """
    entries = dict(state_events.items()) if state_events else {}
    entries[(event.type, event.state_key)] = event
    in_call: set[str] = set()
    joined: set[str] = set()
    for (kind, key), ev in entries.items():
        if kind in CALL_MEMBER_TYPES and _in_call(ev, event.origin_server_ts):
            in_call.add(ev.sender)
        elif kind == "m.room.member" and ev.content.get("membership") == "join":
            joined.add(key)
    peer: Optional[str] = None
    create = entries.get(("m.room.create", ""))
    if create is not None:
        extra = create.content.get("additional_creators")
        if _is_list(extra) and len(extra) == 1 and isinstance(extra[0], str):
            pair = {create.sender, extra[0]}
            if len(pair) == 2 and joined == pair and event.sender in pair:
                peer = next(u for u in pair if u != event.sender)
    intent = event.content.get("m.call.intent") if isinstance(event.content, Mapping) else None
    report: dict[str, Any] = {
        "roomId": event.room_id,
        "userId": event.sender,
        "inCall": event.sender in in_call,
        "peer": peer,
        "peerInCall": peer is not None and peer in in_call,
        "ts": event.origin_server_ts,
    }
    if intent in CALL_INTENTS and _in_call(event, event.origin_server_ts):
        report["intent"] = intent
    return report


def is_writing(event: Any) -> bool:
    """What a read-only sender may not send (0.10.0): a message, a ring, or joining a call (a call
    membership with content). Leaving a call (an empty membership), a decline, a leave and every
    other event stay allowed."""
    state = getattr(event, "is_state", lambda: False)()
    if event.type in MESSAGE_TYPES or event.type in RING_TYPES:
        return not state
    if event.type in CALL_MEMBER_TYPES:
        return state and bool(_content(event))
    return False


def _content(ev: Any) -> Mapping[str, Any]:
    content = getattr(ev, "content", None)
    return content if isinstance(content, Mapping) else {}


def _disbanded(entries: Mapping[Any, Any]) -> bool:
    marker = entries.get((DISBANDED, ""))
    return marker is not None and bool(_content(marker))


def _power(sender: str, entries: Mapping[Any, Any]) -> float:
    """The sender's power level; a room creator's is unlimited (room version 12)."""
    create = entries.get(("m.room.create", ""))
    if create is not None:
        extra = _content(create).get("additional_creators")
        creators = {create.sender, *(extra if _is_list(extra) else ())}
        if sender in creators:
            return float("inf")
    levels = _content(entries.get(("m.room.power_levels", "")))
    users = levels.get("users")
    level = users.get(sender) if isinstance(users, Mapping) else None
    if level is None:
        level = levels.get("users_default", 0)
    return level if isinstance(level, (int, float)) else 0


def is_plaintext_in_encrypted_room(event: Any, state_events: Any) -> bool:
    """A message, sticker or poll event that isn't a state event, in a room whose state has
    ``m.room.encryption`` (0.11.0)."""
    if getattr(event, "type", None) not in PLAINTEXT_TYPES:
        return False
    if getattr(event, "state_key", None) is not None:
        return False
    return bool(state_events) and ("m.room.encryption", "") in state_events


def is_own_leave(event: Any) -> bool:
    """A member leaving a room themselves."""
    return (
        getattr(event, "type", None) == "m.room.member"
        and getattr(event, "state_key", None) == getattr(event, "sender", None)
        and _content(event).get("membership") == "leave"
    )


def disband_allows(event: Any, state_events: Any) -> bool:
    """Whether ``event`` may be stored, as far as disbanding a Team is concerned."""
    entries = dict(state_events.items()) if state_events else {}
    if _disbanded(entries):
        # Closed: only a member's own leave.
        return is_own_leave(event)
    if event.type != DISBANDED:
        return True
    content = _content(event)
    ts, sent = content.get("ts"), getattr(event, "origin_server_ts", None)
    return (
        getattr(event, "state_key", None) == ""
        and content.get("by") == event.sender
        and isinstance(ts, int)
        and not isinstance(ts, bool)
        and isinstance(sent, int)
        and abs(ts - sent) <= DISBAND_TS_SLACK
        and _power(event.sender, entries) >= DISBAND_LEVEL
    )


def decline_report(event: Any) -> dict[str, Any]:
    """The report for a decline of a ring (Chat API 0.6.1): who declined, where and when; nothing
    of the event's content."""
    return {
        "roomId": event.room_id,
        "userId": event.sender,
        "decline": True,
        "ts": event.origin_server_ts,
    }


def call_room_config(room_config: Any) -> Optional[dict[str, Any]]:
    """The parts of a createRoom request that makes a call room (Chat API 0.8.0), else None."""
    if not isinstance(room_config, Mapping):
        return None
    creation = room_config.get("creation_content")
    if not isinstance(creation, Mapping) or creation.get("type") != CALL_ROOM_TYPE:
        return None
    return {k: _plain(room_config[k]) for k in CALL_ROOM_FIELDS if k in room_config}


def _plain(value: Any) -> Any:
    """JSON-ready copy of request content (mappings and sequences as dicts and lists)."""
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if _is_list(value):
        return [_plain(v) for v in value]
    return value


def is_call_room_leave(event: Any, state_events: Any) -> bool:
    """Someone leaving a call room themselves (Chat API 0.8.0): for a rung person, rejecting its
    invite is the decline of the ring. Reported like a decline; the services ignore a leave that
    isn't one."""
    if getattr(event, "type", None) != "m.room.member":
        return False
    if getattr(event, "state_key", None) != event.sender:
        return False
    if _content(event).get("membership") != "leave":
        return False
    create = (state_events or {}).get(("m.room.create", "")) if state_events else None
    return create is not None and _content(create).get("type") == CALL_ROOM_TYPE


def new_1on1_peer(creator: str, room_config: Any) -> Optional[str]:
    """The other person of a createRoom request that makes a 1on1, else None."""
    if not isinstance(room_config, Mapping):
        return None
    others: set[str] = set()
    creation = room_config.get("creation_content")
    extra = creation.get("additional_creators") if isinstance(creation, Mapping) else None
    if _is_list(extra):
        others.update(x for x in extra if isinstance(x, str))
    if room_config.get("preset") == TRUSTED_PRESET:
        invite = room_config.get("invite")
        if _is_list(invite):
            others.update(x for x in invite if isinstance(x, str))
    others.discard(creator)
    return next(iter(others)) if len(others) == 1 else None


def is_1on1_of(create: Any, a: str, b: str) -> bool:
    """Whether a room's create event makes it the 1on1 of a and b."""
    extra = _content(create).get("additional_creators")
    if not _is_list(extra) or len(extra) != 1:
        return False
    return {getattr(create, "sender", None), extra[0]} == {a, b}


def _shared_rooms(txn: Any, a: str, b: str) -> list[str]:
    """Rooms in which both a and b are joined or invited (Synapse's own table, read only)."""
    txn.execute(
        "SELECT x.room_id FROM local_current_membership AS x"
        " JOIN local_current_membership AS y ON x.room_id = y.room_id"
        " WHERE x.user_id = ? AND y.user_id = ?"
        " AND x.membership IN (?, ?) AND y.membership IN (?, ?)",
        (a, b, *IN_ROOM, *IN_ROOM),
    )
    return [row[0] for row in txn]
