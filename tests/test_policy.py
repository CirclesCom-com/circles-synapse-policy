import asyncio
import unittest
from collections.abc import Mapping

from circles_synapse_policy import (
    DISBANDED,
    SynapseError,
    FORBIDDEN,
    NOT_SPAM,
    SENDER_TTL,
    CirclesPolicy,
    call_report,
)


class FakeHttp:
    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = answer, error, []

    async def get_json(self, uri, args=None, headers=None):
        self.calls.append((uri, None, headers))
        if self.error:
            raise self.error
        return self.answer

    async def post_json_get_json(self, uri, body, headers=None):
        self.calls.append((uri, body, headers))
        if self.error:
            raise self.error
        return self.answer


class Event:
    def __init__(self, type="m.room.message", sender="@a:circlescom.com", state=False):
        self.type, self.sender, self._state = type, sender, state

    def is_state(self):
        return self._state


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeApi:
    def __init__(self, http):
        self.http_client = http
        self.callbacks = {}

    def register_spam_checker_callbacks(self, **callbacks):
        self.callbacks.update(callbacks)

    def register_third_party_rules_callbacks(self, **callbacks):
        self.callbacks.update(callbacks)

    def is_mine(self, user_id):
        return user_id.endswith(":circlescom.com")

    def looping_background_call(self, f, msec, *args, desc=None, run_on_all_instances=False):
        self.looping = (f, msec, desc, run_on_all_instances)
        self.loopings = getattr(self, "loopings", []) + [self.looping]

    async def sleep(self, seconds):
        self.slept = getattr(self, "slept", []) + [seconds]


class Frozen(Mapping):
    """Like Synapse's event content since 1.164: an immutable mapping (its Rust JsonObject), not a
    dict, with JSON arrays as tuples."""

    def __init__(self, content):
        self._d = {
            k: Frozen(v) if isinstance(v, dict) else tuple(v) if isinstance(v, list) else v
            for k, v in content.items()
        }

    def __getitem__(self, key):
        return self._d[key]

    def __iter__(self):
        return iter(self._d)

    def __len__(self):
        return len(self._d)


class StateEvent:
    def __init__(self, type, state_key, sender, content, room_id="!room", ts=1700000000000):
        self.type, self.state_key, self.sender = type, state_key, sender
        self.content = Frozen(content)
        self.room_id, self.origin_server_ts = room_id, ts


A, B, C = "@a:circlescom.com", "@b:circlescom.com", "@c:circlescom.com"
CALL = "org.matrix.msc3401.call.member"
JOINED = {"application": "m.call", "call_id": "", "scope": "m.room", "device_id": "D"}


def room(creator=A, additional=(B,), members=(A, B), calls=()):
    """A room's state: create event, joined members, and call memberships (sender, device)."""
    state = {
        ("m.room.create", ""): StateEvent(
            "m.room.create", "", creator, {"room_version": "12", "additional_creators": list(additional)}
        )
    }
    for m in members:
        state[("m.room.member", m)] = StateEvent("m.room.member", m, m, {"membership": "join"})
    for sender, device in calls:
        key = f"_{sender}_{device}_m.call"
        state[(CALL, key)] = StateEvent(CALL, key, sender, JOINED)
    return state


def call_event(sender, device, joined=True, ts=1700000001000):
    return StateEvent(CALL, f"_{sender}_{device}_m.call", sender, JOINED if joined else {}, ts=ts)


RAW = {"check_url": "http://api:3000/internal/chat/v1/invite-check", "token": "x" * 40}
SENDER_URL = "http://api:3000/internal/chat/v1/sender-check"


def run(policy):
    return asyncio.run(policy.user_may_invite("@a:circlescom.com", "@b:circlescom.com", "!r:c"))


class PolicyTest(unittest.TestCase):
    def make(self, **http):
        api = FakeApi(FakeHttp(**http))
        return CirclesPolicy(CirclesPolicy.parse_config(RAW), api), api

    def test_registers_the_invite_callback(self):
        policy, api = self.make(answer={"allow": True})
        self.assertEqual(
            api.callbacks,
            {
                "user_may_invite": policy.user_may_invite,
                "user_may_create_room": policy.user_may_create_room,
                "check_event_allowed": policy.check_event_allowed,
            },
        )

    def test_registers_the_message_callback_with_a_sender_check_url(self):
        policy, api = self.with_sender_check(answer={"allow": True})
        self.assertEqual(
            api.callbacks,
            {
                "user_may_invite": policy.user_may_invite,
                "user_may_create_room": policy.user_may_create_room,
                "check_event_for_spam": policy.check_event_for_spam,
                "check_event_allowed": policy.check_event_allowed,
            },
        )

    def test_allows_what_the_services_allow(self):
        policy, api = self.make(answer={"allow": True})
        self.assertEqual(run(policy), NOT_SPAM)
        uri, body, headers = api.http_client.calls[0]
        self.assertEqual(uri, RAW["check_url"])
        self.assertEqual(
            body, {"inviter": "@a:circlescom.com", "invitee": "@b:circlescom.com", "roomId": "!r:c"}
        )
        self.assertEqual(headers, {"Authorization": ["Bearer " + "x" * 40]})

    def test_refuses_everything_else(self):
        for answer in ({"allow": False}, {}, None, {"allow": "yes"}):
            policy, _ = self.make(answer=answer)
            self.assertEqual(run(policy), FORBIDDEN)

    def test_fails_closed(self):
        policy, _ = self.make(error=TimeoutError())
        self.assertEqual(run(policy), FORBIDDEN)

    def with_sender_check(self, clock=None, **http):
        api = FakeApi(FakeHttp(**http))
        config = CirclesPolicy.parse_config({**RAW, "sender_check_url": SENDER_URL})
        return CirclesPolicy(config, api, **({"clock": clock} if clock else {})), api

    def test_refuses_messages_of_read_only_organisations(self):
        policy, api = self.with_sender_check(answer={"allow": False})
        result = asyncio.run(policy.check_event_for_spam(Event()))
        self.assertEqual(result, (FORBIDDEN, {"circles_code": "tenant_read_only"}))
        uri, body, headers = api.http_client.calls[0]
        self.assertEqual((uri, body), (SENDER_URL, {"sender": "@a:circlescom.com"}))
        self.assertEqual(headers, {"Authorization": ["Bearer " + "x" * 40]})
        for kind in ("m.room.encrypted", "m.sticker", "m.reaction"):
            self.assertNotEqual(asyncio.run(policy.check_event_for_spam(Event(kind))), NOT_SPAM)

    def test_lets_other_events_and_allowed_senders_through(self):
        policy, api = self.with_sender_check(answer={"allow": False})
        for event in (Event("m.room.member"), Event("m.room.message", state=True)):
            self.assertEqual(asyncio.run(policy.check_event_for_spam(event)), NOT_SPAM)
        self.assertEqual(api.http_client.calls, [])
        for answer in ({"allow": True}, {}, None):
            policy, _ = self.with_sender_check(answer=answer)
            self.assertEqual(asyncio.run(policy.check_event_for_spam(Event())), NOT_SPAM)

    def test_keeps_an_answer_for_a_minute(self):
        clock = Clock()
        policy, api = self.with_sender_check(clock=clock, answer={"allow": False})
        for _ in range(3):
            asyncio.run(policy.check_event_for_spam(Event()))
        self.assertEqual(len(api.http_client.calls), 1)
        api.http_client.answer = {"allow": True}
        clock.now += SENDER_TTL + 1
        self.assertEqual(asyncio.run(policy.check_event_for_spam(Event())), NOT_SPAM)
        self.assertEqual(len(api.http_client.calls), 2)

    def test_messages_fail_open(self):
        policy, _ = self.with_sender_check(error=TimeoutError())
        self.assertEqual(asyncio.run(policy.check_event_for_spam(Event())), NOT_SPAM)

    def test_checks_its_config(self):
        with self.assertRaises(ValueError):
            CirclesPolicy.parse_config({"check_url": "api:3000", "token": "x" * 40})
        with self.assertRaises(ValueError):
            CirclesPolicy.parse_config({"check_url": RAW["check_url"], "token": "short"})
        with self.assertRaises(ValueError):
            CirclesPolicy.parse_config({**RAW, "sender_check_url": "api:3000/sender-check"})


if __name__ == "__main__":
    unittest.main()


CALL_URL = "http://api:3000/internal/chat/v1/call-member"


class CallReportTest(unittest.TestCase):
    def test_a_caller_joining_a_1on1(self):
        report = call_report(call_event(A, "D1"), room())
        self.assertEqual(
            report,
            {
                "roomId": "!room",
                "userId": A,
                "inCall": True,
                "peer": B,
                "peerInCall": False,
                "ts": 1700000001000,
            },
        )

    def test_reads_synapse_s_immutable_content(self):
        # Synapse 1.164 hands modules content that is a Mapping, not a dict.
        event = call_event(A, "D1")
        self.assertNotIsInstance(event.content, dict)
        report = call_report(event, room())
        self.assertTrue(report["inCall"])
        self.assertEqual(report["peer"], B)

    def test_passes_on_only_a_known_intent(self):
        video = StateEvent(CALL, "_a_D_m.call", A, {**JOINED, "m.call.intent": "video"})
        self.assertEqual(call_report(video, room())["intent"], "video")
        odd = StateEvent(CALL, "_a_D_m.call", A, {**JOINED, "m.call.intent": "<script>"})
        self.assertNotIn("intent", call_report(odd, room()))
        self.assertNotIn("intent", call_report(call_event(A, "D"), room()))

    def test_the_callee_answering_and_the_last_device_leaving(self):
        state = room(calls=[(A, "D1")])
        self.assertEqual(call_report(call_event(B, "P"), state)["peerInCall"], True)
        state = room(calls=[(A, "D1"), (A, "D2")])
        self.assertTrue(call_report(call_event(A, "D1", joined=False), state)["inCall"])
        state = room(calls=[(A, "D1")])
        self.assertFalse(call_report(call_event(A, "D1", joined=False), state)["inCall"])

    def test_an_expired_membership_is_not_in_the_call(self):
        # B's app quit 5 hours ago without leaving: its membership expired after 4 hours.
        stale = StateEvent(
            CALL,
            "_b_P_m.call",
            B,
            {**JOINED, "expires": 4 * 3600 * 1000},
            ts=1700000001000 - 5 * 3600 * 1000,
        )
        state = room()
        state[(CALL, "_b_P_m.call")] = stale
        self.assertFalse(call_report(call_event(A, "D1"), state)["peerInCall"])
        fresh = StateEvent(CALL, "_b_P_m.call", B, {**JOINED, "expires": 4 * 3600 * 1000})
        state[(CALL, "_b_P_m.call")] = fresh
        self.assertTrue(call_report(call_event(A, "D1"), state)["peerInCall"])
        # created_ts counts when present; the older per-user form too.
        made = StateEvent(
            CALL, "_b_P_m.call", B, {**JOINED, "expires": 1000, "created_ts": 1700000000500}
        )
        state[(CALL, "_b_P_m.call")] = made
        self.assertTrue(call_report(call_event(A, "D1"), state)["peerInCall"])
        legacy = StateEvent(
            CALL, B, B, {"memberships": [{"expires": 1000, "created_ts": 1}]}
        )
        state[(CALL, "_b_P_m.call")] = legacy
        self.assertFalse(call_report(call_event(A, "D1"), state)["peerInCall"])

    def test_teams_and_other_rooms_have_no_peer(self):
        self.assertIsNone(call_report(call_event(A, "D"), room(additional=()))["peer"])
        self.assertIsNone(
            call_report(call_event(A, "D"), room(members=(A, B, C)))["peer"]
        )
        self.assertIsNone(call_report(call_event(A, "D"), room(additional=(B, C)))["peer"])
        self.assertIsNone(call_report(call_event(C, "D"), room(members=(A, C)))["peer"])

    def test_reports_only_call_memberships_and_never_their_content(self):
        api = FakeApi(FakeHttp(answer={}))
        policy = CirclesPolicy(
            CirclesPolicy.parse_config({**RAW, "call_member_url": CALL_URL}), api
        )
        self.assertEqual(api.callbacks["on_new_event"], policy.on_new_event)
        asyncio.run(policy.on_new_event(Event(), room()))
        asyncio.run(policy.on_new_event(call_event(A, "D1"), room()))
        self.assertEqual(len(api.http_client.calls), 1)
        uri, body, headers = api.http_client.calls[0]
        self.assertEqual(uri, CALL_URL)
        self.assertEqual(headers, {"Authorization": [f"Bearer {'x' * 40}"]})
        self.assertNotIn("D1", str(body))

    def test_a_failed_report_is_dropped(self):
        api = FakeApi(FakeHttp(error=RuntimeError("down")))
        policy = CirclesPolicy(
            CirclesPolicy.parse_config({**RAW, "call_member_url": CALL_URL}), api
        )
        asyncio.run(policy.on_new_event(call_event(A, "D1"), room()))
        # Tried once and retried four times, then dropped without raising.
        self.assertEqual(len(api.http_client.calls), 5)

    def test_without_the_url_nothing_is_registered(self):
        _, api = PolicyTest.make(PolicyTest(), answer={})
        self.assertNotIn("on_new_event", api.callbacks)

    def test_refuses_a_bad_url(self):
        with self.assertRaises(ValueError):
            CirclesPolicy.parse_config({**RAW, "call_member_url": "api:3000"})



ADMIN = "@admin:circlescom.com"


def team(levels=None, marker=None, members=(A, B, C, ADMIN)):
    """A Team: created by A (room version 12, no additional creators), ADMIN at power level 100."""
    state = room(creator=A, additional=(), members=members)
    state[("m.room.power_levels", "")] = StateEvent(
        "m.room.power_levels", "", A, {"users": levels or {ADMIN: 100, B: 50}, "users_default": 0}
    )
    if marker is not None:
        state[(DISBANDED, "")] = StateEvent(DISBANDED, "", marker, {"by": marker, "ts": 1700000000000})
    return state


def disband(sender, by=None, ts=1700000000000, sent=1700000000000):
    return StateEvent(DISBANDED, "", sender, {"by": by or sender, "ts": ts}, ts=sent)


class Message:
    def __init__(self, sender, type="m.room.encrypted"):
        self.type, self.sender, self.room_id = type, sender, "!room"
        self.content = Frozen({"ciphertext": "x"})


def member(sender, target, membership):
    return StateEvent("m.room.member", target, sender, {"membership": membership})


class DisbandTest(unittest.TestCase):
    def allowed(self, event, state):
        policy, _ = PolicyTest.make(PolicyTest(), answer={})
        return asyncio.run(policy.check_event_allowed(event, state))

    def test_an_admin_or_the_creator_may_disband(self):
        self.assertEqual(self.allowed(disband(ADMIN), team()), (True, None))
        self.assertEqual(self.allowed(disband(A), team()), (True, None))

    def test_nobody_else_may_and_the_marker_must_name_its_sender(self):
        self.assertEqual(self.allowed(disband(B), team()), (False, None))  # level 50
        self.assertEqual(self.allowed(disband(C), team()), (False, None))  # default 0
        self.assertEqual(self.allowed(disband(ADMIN, by=B), team()), (False, None))
        self.assertEqual(self.allowed(disband(ADMIN, ts="soon"), team()), (False, None))
        # ts can't be backdated (the 180 days count from it), nor set ahead.
        day = 24 * 3600 * 1000
        self.assertEqual(self.allowed(disband(ADMIN, ts=1700000000000 - day), team()), (False, None))
        self.assertEqual(self.allowed(disband(ADMIN, ts=1700000000000 + day), team()), (False, None))
        self.assertEqual(self.allowed(disband(ADMIN, ts=1700000000000 - 60000), team()), (True, None))
        bad_key = StateEvent(DISBANDED, "x", ADMIN, {"by": ADMIN, "ts": 1})
        self.assertEqual(self.allowed(bad_key, team()), (False, None))

    def test_a_disbanded_team_refuses_everything_but_a_member_s_own_leave(self):
        closed = team(marker=ADMIN)
        self.assertEqual(self.allowed(member(B, B, "leave"), closed), (True, None))
        for event in (
            Message(B),
            Message(ADMIN, type="m.reaction"),
            Message(ADMIN, type="m.room.redaction"),
            call_event(B, "D1"),
            member(ADMIN, B, "leave"),  # removing someone
            member(ADMIN, "@new:circlescom.com", "invite"),
            member(C, C, "join"),
            StateEvent("m.room.name", "", ADMIN, {"name": "New"}),
            StateEvent(DISBANDED, "", ADMIN, {}),  # removing the marker
            disband(A),  # replacing it
        ):
            with self.subTest(event=getattr(event, "type", None)):
                self.assertEqual(self.allowed(event, closed), (False, None))

    def test_other_rooms_are_unaffected(self):
        self.assertEqual(self.allowed(Message(C), team()), (True, None))
        self.assertEqual(self.allowed(member(ADMIN, B, "leave"), team()), (True, None))
        self.assertEqual(self.allowed(Message(A), {}), (True, None))

    def test_an_empty_marker_does_not_close_the_room(self):
        state = team()
        state[(DISBANDED, "")] = StateEvent(DISBANDED, "", ADMIN, {})
        self.assertEqual(self.allowed(Message(B), state), (True, None))


class FlakyHttp(FakeHttp):
    """Fails the first `fails` posts (e.g. the services restarting)."""

    def __init__(self, fails):
        super().__init__(answer={})
        self.fails = fails

    async def post_json_get_json(self, uri, body, headers=None):
        self.calls.append((uri, body, headers))
        if len(self.calls) <= self.fails:
            raise RuntimeError("DNSLookupError")
        return self.answer


class Decline:
    def __init__(self, sender, type="org.matrix.msc4310.rtc.decline"):
        self.type, self.sender, self.room_id = type, sender, "!room"
        self.origin_server_ts = 1700000002000
        self.content = Frozen({"m.relates_to": {"rel_type": "m.reference", "event_id": "$n"}})


class ReportRetryTest(unittest.TestCase):
    def make(self, http):
        api = FakeApi(http)
        policy = CirclesPolicy(CirclesPolicy.parse_config({**RAW, "call_member_url": CALL_URL}), api)
        return policy, api

    def test_a_failed_report_is_retried_until_it_goes_through(self):
        policy, api = self.make(FlakyHttp(fails=2))
        asyncio.run(policy.on_new_event(call_event(A, "D1", joined=False), room()))
        self.assertEqual(len(api.http_client.calls), 3)
        self.assertEqual(api.slept, [1.0, 2.0])

    def test_gives_up_after_about_15_seconds(self):
        policy, api = self.make(FlakyHttp(fails=99))
        asyncio.run(policy.on_new_event(call_event(A, "D1"), room()))
        self.assertEqual(len(api.http_client.calls), 5)
        self.assertEqual(sum(api.slept), 15.0)

    def test_reports_a_decline_without_its_content(self):
        policy, api = self.make(FakeHttp(answer={}))
        for kind in ("org.matrix.msc4310.rtc.decline", "m.rtc.decline"):
            asyncio.run(policy.on_new_event(Decline(B, type=kind), room()))
        self.assertEqual(
            [c[1] for c in api.http_client.calls],
            [{"roomId": "!room", "userId": B, "decline": True, "ts": 1700000002000}] * 2,
        )

    def test_other_events_are_not_reported(self):
        policy, api = self.make(FakeHttp(answer={}))
        asyncio.run(policy.on_new_event(Message(B), room()))
        self.assertEqual(api.http_client.calls, [])


class Txn:
    """A cursor over Synapse's local_current_membership: {(room, user): membership}."""

    def __init__(self, members):
        self.members, self.rows = members, []

    def execute(self, sql, args):
        a, b, *allowed = args
        rooms = {r for (r, u), m in self.members.items() if u == a and m in allowed[:2]}
        self.rows = [
            (r,) for r in sorted(rooms) if self.members.get((r, b)) in allowed[2:]
        ]

    def __iter__(self):
        return iter(self.rows)


class RoomsApi(FakeApi):
    def __init__(self, members=None, creates=None, error=None):
        super().__init__(FakeHttp({"allow": True}))
        self.members, self.creates, self.error = members or {}, creates or {}, error

    async def run_db_interaction(self, desc, func, *args):
        if self.error:
            raise self.error
        return func(Txn(self.members), *args)

    async def get_room_state(self, room_id, event_filter=None):
        create = self.creates.get(room_id)
        return {("m.room.create", ""): create} if create else {}


A, B, C = "@a:circlescom.com", "@b:circlescom.com", "@c:circlescom.com"


def one_on_one(sender, other, room="!dm"):
    return StateEvent("m.room.create", "", sender, {"additional_creators": [other]}, room_id=room)


class OneOnOnePerPairTest(unittest.TestCase):
    def policy(self, **kw):
        api = RoomsApi(**kw)
        return CirclesPolicy(CirclesPolicy.parse_config(RAW), api), api

    def create(self, policy, user, config):
        return asyncio.run(policy.user_may_create_room(user, config))

    def test_registers_the_callback(self):
        _, api = self.policy()
        self.assertIn("user_may_create_room", api.callbacks)

    def test_a_second_1on1_is_refused_with_the_existing_room(self):
        policy, _ = self.policy(
            members={("!dm", A): "join", ("!dm", B): "join"}, creates={"!dm": one_on_one(B, A)}
        )
        for config in (
            {"preset": "trusted_private_chat", "is_direct": True, "invite": [B]},
            {"creation_content": {"additional_creators": [B]}, "invite": [B]},
        ):
            self.assertEqual(
                self.create(policy, A, config),
                (FORBIDDEN, {"circles_code": "one_1on1_per_pair", "room_id": "!dm"}),
            )

    def test_an_open_invite_counts_too(self):
        policy, _ = self.policy(
            members={("!dm", A): "invite", ("!dm", B): "join"}, creates={"!dm": one_on_one(B, A)}
        )
        config = {"preset": "trusted_private_chat", "invite": [B]}
        self.assertEqual(self.create(policy, A, config)[1]["room_id"], "!dm")

    def test_the_first_1on1_and_one_with_someone_else_are_created(self):
        policy, _ = self.policy(
            members={("!dm", A): "join", ("!dm", C): "join"}, creates={"!dm": one_on_one(A, C)}
        )
        self.assertEqual(self.create(policy, A, {"preset": "trusted_private_chat", "invite": [B]}), NOT_SPAM)

    def test_teams_and_other_rooms_are_not_affected(self):
        policy, api = self.policy(
            members={("!dm", A): "join", ("!dm", B): "join"}, creates={"!dm": one_on_one(A, B)}
        )
        for config in (
            {"preset": "private_chat", "name": "Team", "invite": [B]},
            {"preset": "private_chat", "invite": [B]},
            {"preset": "trusted_private_chat", "invite": [B, C]},
            {"preset": "trusted_private_chat"},
            {},
            None,
        ):
            self.assertEqual(self.create(policy, A, config), NOT_SPAM, config)

    def test_a_shared_team_is_no_1on1(self):
        team = StateEvent("m.room.create", "", A, {}, room_id="!team")
        both = StateEvent("m.room.create", "", A, {"additional_creators": [B, C]}, room_id="!three")
        policy, _ = self.policy(
            members={(r, u): "join" for r in ("!team", "!three") for u in (A, B)},
            creates={"!team": team, "!three": both},
        )
        self.assertEqual(self.create(policy, A, {"preset": "trusted_private_chat", "invite": [B]}), NOT_SPAM)

    def test_a_deleted_or_left_1on1_allows_a_new_one(self):
        # Deleted: no rows at all. Left: the other person's membership is leave.
        for members in ({}, {("!dm", A): "join", ("!dm", B): "leave"}, {("!dm", A): "leave", ("!dm", B): "join"}):
            policy, _ = self.policy(members=members, creates={"!dm": one_on_one(A, B)})
            self.assertEqual(
                self.create(policy, A, {"preset": "trusted_private_chat", "invite": [B]}), NOT_SPAM
            )

    def test_fails_open(self):
        policy, _ = self.policy(error=RuntimeError("db"))
        self.assertEqual(self.create(policy, A, {"preset": "trusted_private_chat", "invite": [B]}), NOT_SPAM)


CREATE_URL = "http://api:3000/internal/chat/v1/room-create-check"
JOIN_URL = "http://api:3000/internal/chat/v1/join-check"
CALL_URL_080 = "http://api:3000/internal/chat/v1/call-member"
CALL_ROOM_BODY = {
    "creation_content": {"type": "com.circlescom.call_room"},
    "preset": "private_chat",
    "visibility": "private",
    "invite": [B, C],
    "initial_state": [
        {"type": "m.room.encryption", "state_key": "", "content": {"algorithm": "m.megolm.v1.aes-sha2"}}
    ],
}


def call_room_state(members=(A,)):
    state = {
        ("m.room.create", ""): StateEvent(
            "m.room.create", "", A, {"room_version": "12", "type": "com.circlescom.call_room"}
        )
    }
    for m in members:
        state[("m.room.member", m)] = StateEvent("m.room.member", m, m, {"membership": "join"})
    return state


class CallRoomTest(unittest.TestCase):
    def make(self, **http):
        raw = {
            **RAW,
            "room_create_check_url": CREATE_URL,
            "join_check_url": JOIN_URL,
            "call_member_url": CALL_URL_080,
        }
        api = FakeApi(FakeHttp(**http))
        return CirclesPolicy(CirclesPolicy.parse_config(raw), api), api

    def test_registers_the_join_callback_with_its_url(self):
        _, api = self.make(answer={"allow": True})
        self.assertIn("user_may_join_room", api.callbacks)
        _, plain = PolicyTest().make(answer={"allow": True})
        self.assertNotIn("user_may_join_room", plain.callbacks)

    def test_asks_about_a_call_room_without_the_invite_list(self):
        policy, api = self.make(answer={"allow": True})
        self.assertEqual(asyncio.run(policy.user_may_create_room(A, Frozen(CALL_ROOM_BODY))), NOT_SPAM)
        (uri, body, _), = api.http_client.calls
        self.assertEqual(uri, CREATE_URL)
        self.assertEqual(body["creator"], A)
        self.assertNotIn("invite", body["config"])
        self.assertEqual(body["config"]["creation_content"], {"type": "com.circlescom.call_room"})
        self.assertIsInstance(body["config"]["initial_state"], list)

    def test_refuses_a_call_room_the_services_refuse_or_can_t_answer_for(self):
        policy, _ = self.make(answer={"allow": False})
        self.assertEqual(
            asyncio.run(policy.user_may_create_room(A, CALL_ROOM_BODY)),
            (FORBIDDEN, {"circles_code": "call_room_refused"}),
        )
        policy, _ = self.make(error=RuntimeError("down"))
        self.assertEqual(asyncio.run(policy.user_may_create_room(A, CALL_ROOM_BODY)), FORBIDDEN)

    def test_other_rooms_are_not_asked_about(self):
        policy, api = self.make(answer={"allow": False})
        self.assertEqual(
            asyncio.run(policy.user_may_create_room(A, {"preset": "private_chat", "invite": [B, C]})),
            NOT_SPAM,
        )
        self.assertEqual(api.http_client.calls, [])

    def test_a_join_after_the_ring_is_refused_and_a_failed_check_lets_it_through(self):
        policy, api = self.make(answer={"allow": False})
        self.assertEqual(
            asyncio.run(policy.user_may_join_room(B, "!call", True)),
            (FORBIDDEN, {"circles_code": "call_ring_over"}),
        )
        self.assertEqual(api.http_client.calls[0][1], {"userId": B, "roomId": "!call"})
        policy, _ = self.make(answer={"allow": True})
        self.assertEqual(asyncio.run(policy.user_may_join_room(B, "!call", True)), NOT_SPAM)
        policy, _ = self.make(error=RuntimeError("down"))
        self.assertEqual(asyncio.run(policy.user_may_join_room(B, "!call", True)), NOT_SPAM)

    def test_leaving_a_call_room_oneself_is_reported_like_a_decline(self):
        policy, api = self.make(answer={})
        leave = StateEvent("m.room.member", B, B, {"membership": "leave"}, room_id="!call", ts=1700000003000)
        asyncio.run(policy.on_new_event(leave, call_room_state()))
        self.assertEqual(
            [c[1] for c in api.http_client.calls],
            [{"roomId": "!call", "userId": B, "decline": True, "ts": 1700000003000}],
        )

    def test_other_leaves_are_not_reported(self):
        policy, api = self.make(answer={})
        # A leave in a Team, and a kick (revoking an invite) in a call room.
        asyncio.run(policy.on_new_event(StateEvent("m.room.member", B, B, {"membership": "leave"}), room()))
        asyncio.run(
            policy.on_new_event(StateEvent("m.room.member", B, A, {"membership": "leave"}), call_room_state())
        )
        self.assertEqual(api.http_client.calls, [])


CLOSED_URL = "http://api:3000/internal/chat/v1/closed-teams"


class ClosedHttp(FakeHttp):
    """Answers the closed Teams fetch with ``closed`` (or raises ``closed_error``), and every
    other request with ``answer``."""

    def __init__(self, closed, closed_error=None, **kw):
        super().__init__(**kw)
        self.closed, self.closed_error = closed, closed_error

    async def get_json(self, uri, args=None, headers=None):
        self.calls.append((uri, None, headers))
        if self.closed_error:
            raise self.closed_error
        return self.closed


class ClosedTeamTest(unittest.TestCase):
    def make(self, closed=None, closed_error=None, answer=None, **raw):
        clock = Clock()
        http = ClosedHttp({"roomIds": ["!room"]} if closed is None else closed, closed_error, answer=answer)
        api = FakeApi(http)
        config = CirclesPolicy.parse_config({**RAW, "closed_teams_url": CLOSED_URL, **raw})
        return CirclesPolicy(config, api, clock=clock), api, clock

    def test_registers_its_callbacks_and_the_minutely_fetch(self):
        policy, api, _ = self.make()
        self.assertNotIn("check_event_for_spam", api.callbacks)  # no sender_check_url
        self.assertEqual(api.callbacks["user_may_join_room"], policy.user_may_join_room)
        f, msec, _, everywhere = api.looping
        self.assertEqual((f, msec, everywhere), (policy._refresh_closed, 60000, True))
        _, plain = PolicyTest().make(answer={"allow": True})
        self.assertFalse(hasattr(plain, "looping"))

    def refused(self, policy, event, state):
        """The code check_event_allowed refuses a local event with (Synapse passes the
        SynapseError on to the client), or None if it lets the event through."""
        try:
            self.assertEqual(asyncio.run(policy.check_event_allowed(event, state)), (True, None))
            return None
        except SynapseError as e:
            self.assertEqual((e.code, e.errcode), (403, FORBIDDEN))
            return e.additional_fields.get("circles_code")

    def test_fetches_with_the_policy_token(self):
        policy, api, _ = self.make()
        asyncio.run(policy._refresh_closed())
        (uri, _, headers), = api.http_client.calls
        self.assertEqual(uri, CLOSED_URL)
        self.assertEqual(headers, {"Authorization": [f"Bearer {RAW['token']}"]})

    def test_a_closed_team_refuses_everything_but_a_member_s_own_leave(self):
        policy, _, _ = self.make()
        state = team()
        self.assertIsNone(self.refused(policy, member(B, B, "leave"), state))
        for event in (
            Message(B),
            Message(ADMIN, type="m.reaction"),
            call_event(B, "D1"),
            member(ADMIN, B, "leave"),
            member(C, C, "join"),
            StateEvent("m.room.name", "", ADMIN, {"name": "New"}),
            disband(ADMIN),
        ):
            with self.subTest(event=event.type):
                self.assertEqual(self.refused(policy, event, state), "team_closed")

    def test_an_event_from_another_server_is_refused_without_the_code(self):
        policy, _, _ = self.make()
        remote = Message("@x:elsewhere.example")
        self.assertEqual(asyncio.run(policy.check_event_allowed(remote, team())), (False, None))

    def test_invites_and_joins_are_refused_with_the_code(self):
        policy, api, _ = self.make(answer={"allow": True})
        closed = (FORBIDDEN, {"circles_code": "team_closed"})
        self.assertEqual(asyncio.run(policy.user_may_invite(A, C, "!room")), closed)
        self.assertEqual(asyncio.run(policy.user_may_join_room(C, "!room", True)), closed)
        self.assertEqual(asyncio.run(policy.user_may_invite(A, C, "!other")), NOT_SPAM)
        self.assertEqual(asyncio.run(policy.user_may_join_room(C, "!other", True)), NOT_SPAM)
        # Only the one fetch: no join check is configured, and the invite check is the only post.
        self.assertEqual([c[0] for c in api.http_client.calls], [CLOSED_URL, RAW["check_url"]])

    def test_other_rooms_are_unaffected(self):
        policy, _, _ = self.make()
        event = StateEvent("m.room.message", "", B, {"body": "hi"}, room_id="!other")
        self.assertIsNone(self.refused(policy, event, team()))

    def test_the_list_is_kept_for_a_minute_and_a_reopened_team_opens(self):
        policy, api, clock = self.make()
        self.assertEqual(self.refused(policy, Message(B), team()), "team_closed")
        clock.now += 100  # within two minutes: no new fetch from an event
        self.assertEqual(self.refused(policy, Message(B), team()), "team_closed")
        self.assertEqual(len(api.http_client.calls), 1)
        api.http_client.closed = {"roomIds": []}  # a payment reopened the organisation
        asyncio.run(policy._refresh_closed())  # the minutely fetch
        self.assertEqual(self.refused(policy, Message(B), team()), None)

    def test_a_failed_or_malformed_fetch_keeps_the_last_list(self):
        policy, api, clock = self.make()
        asyncio.run(policy._refresh_closed())
        for bad in ({"roomIds": "!room"}, {"roomIds": [1]}, ["!room"], None):
            api.http_client.closed = bad
            asyncio.run(policy._refresh_closed())
            self.assertEqual(self.refused(policy, Message(B), team()), "team_closed")
        api.http_client.closed_error = RuntimeError("down")
        clock.now += 1000
        self.assertEqual(self.refused(policy, Message(B), team()), "team_closed")

    def test_before_the_first_answer_nothing_is_closed(self):
        policy, _, _ = self.make(closed_error=RuntimeError("down"))
        self.assertIsNone(self.refused(policy, Message(B), team()))

    def test_without_the_url_nothing_is_fetched(self):
        policy, api = PolicyTest().make(answer={"allow": True})
        self.assertEqual(self.refused(policy, Message(B), team()), None)
        self.assertEqual(asyncio.run(policy.user_may_invite(A, C, "!room")), NOT_SPAM)
        self.assertEqual([c[0] for c in api.http_client.calls], [RAW["check_url"]])

    def test_the_url_must_be_http(self):
        with self.assertRaises(ValueError):
            CirclesPolicy.parse_config({**RAW, "closed_teams_url": "ftp://x"})


class CallRoomOverrideTest(unittest.TestCase):
    def test_the_power_level_override_is_passed_on(self):
        policy, api = CallRoomTest().make(answer={"allow": False})
        body = {**CALL_ROOM_BODY, "power_level_content_override": {"events": {"m.room.name": 0}}}
        self.assertEqual(
            asyncio.run(policy.user_may_create_room(A, Frozen(body))),
            (FORBIDDEN, {"circles_code": "call_room_refused"}),
        )
        (_, sent, _), = api.http_client.calls
        self.assertEqual(sent["config"]["power_level_content_override"], {"events": {"m.room.name": 0}})


REMOVALS_URL = "http://api:3000/internal/chat/v1/removals"
DONE_URL = "http://api:3000/internal/chat/v1/removals/done"


class CodesTest(unittest.TestCase):
    """0.9.0: the services name the refusal's code (Chat API 0.11.0, decision 42)."""

    def test_a_room_closed_by_a_freeze_is_refused_with_chat_closed(self):
        policy, _, _ = ClosedTeamTest().make(
            closed={"roomIds": ["!room", "!dm"], "codes": {"!room": "team_closed", "!dm": "chat_closed"}},
            answer={"allow": True},
        )
        dm = StateEvent("m.room.message", "", B, {"body": "hi"}, room_id="!dm")
        self.assertEqual(ClosedTeamTest().refused(policy, dm, team()), "chat_closed")
        self.assertEqual(ClosedTeamTest().refused(policy, Message(B), team()), "team_closed")
        self.assertEqual(
            asyncio.run(policy.user_may_join_room(C, "!dm", True)),
            (FORBIDDEN, {"circles_code": "chat_closed"}),
        )
        self.assertEqual(
            asyncio.run(policy.user_may_invite(A, C, "!dm")),
            (FORBIDDEN, {"circles_code": "chat_closed"}),
        )

    def test_an_unknown_or_missing_code_falls_back_to_team_closed(self):
        for codes in ({"!room": "whatever"}, {"!room": 3}, "chat_closed", None):
            with self.subTest(codes=codes):
                closed = {"roomIds": ["!room"]} if codes is None else {"roomIds": ["!room"], "codes": codes}
                policy, _, _ = ClosedTeamTest().make(closed=closed)
                self.assertEqual(ClosedTeamTest().refused(policy, Message(B), team()), "team_closed")

    def test_a_frozen_sender_is_refused_with_account_frozen(self):
        policy, _ = PolicyTest().with_sender_check(answer={"allow": False, "code": "account_frozen"})
        self.assertEqual(
            asyncio.run(policy.check_event_for_spam(Event(sender=A))),
            (FORBIDDEN, {"circles_code": "account_frozen"}),
        )

    def test_a_sender_without_or_with_an_unknown_code_gets_tenant_read_only(self):
        for answer in ({"allow": False}, {"allow": False, "code": "nope"}):
            with self.subTest(answer=answer):
                policy, _ = PolicyTest().with_sender_check(answer=answer)
                self.assertEqual(
                    asyncio.run(policy.check_event_for_spam(Event(sender=A))),
                    (FORBIDDEN, {"circles_code": "tenant_read_only"}),
                )


class RemovalHttp(FakeHttp):
    def __init__(self, removals, fail_done=False):
        super().__init__(answer={})
        self.removals, self.fail_done = removals, fail_done

    async def get_json(self, uri, args=None, headers=None):
        self.calls.append((uri, None, headers))
        return self.removals

    async def post_json_get_json(self, uri, body, headers=None):
        self.calls.append((uri, body, headers))
        if self.fail_done:
            raise RuntimeError("down")
        return {}


class RemovalApi(FakeApi):
    """The module API's update_room_membership and get_room_state, as far as removals use them."""

    def __init__(self, http, joined=(), fail=()):
        super().__init__(http)
        self.joined, self.fail, self.memberships = set(joined), set(fail), []

    async def update_room_membership(self, sender, target, room_id, new_membership, content=None):
        if (target, room_id) in self.fail:
            raise RuntimeError("refused")
        self.memberships.append((sender, target, room_id, new_membership))
        self.joined.discard((target, room_id))

    async def get_room_state(self, room_id, types):
        (_, user), = types
        if (user, room_id) in self.joined:
            return {("m.room.member", user): StateEvent("m.room.member", user, user, {"membership": "join"})}
        return {("m.room.member", user): StateEvent("m.room.member", user, user, {"membership": "leave"})}


class RemovalsTest(unittest.TestCase):
    """0.9.0: a removed person leaves the Teams where they were an ordinary member, at once,
    server-side (brief for stream A of 16 Dec 2026, 17:08)."""

    def make(self, removals, joined=(), fail=(), fail_done=False, **raw):
        http = RemovalHttp(removals, fail_done=fail_done)
        api = RemovalApi(http, joined=joined, fail=fail)
        config = CirclesPolicy.parse_config(
            {**RAW, "removals_url": REMOVALS_URL, "removal_done_url": DONE_URL, **raw}
        )
        return CirclesPolicy(config, api), api

    def done(self, api):
        return [body for uri, body, _ in api.http_client.calls if uri == DONE_URL]

    def test_registers_the_minutely_pass_on_one_instance(self):
        policy, api = self.make({"removals": []})
        f, msec, desc, everywhere = api.looping
        self.assertEqual((f, msec, desc, everywhere), (policy._process_removals, 60000, "circles_removals", False))

    def test_the_person_writes_their_own_leave_and_it_is_confirmed(self):
        removals = {"removals": [{"userId": B, "roomId": "!team"}]}
        policy, api = self.make(removals, joined={(B, "!team")})
        asyncio.run(policy._process_removals())
        # A real leave by the person (sender = target): the others see "has left", and Matrix's
        # history visibility keeps everything posted afterwards from them.
        self.assertEqual(api.memberships, [(B, B, "!team", "leave")])
        self.assertEqual(self.done(api), [{"userId": B, "roomId": "!team"}])
        (uri, _, headers), = [c for c in api.http_client.calls if c[0] == REMOVALS_URL]
        self.assertEqual(headers, {"Authorization": [f"Bearer {RAW['token']}"]})

    def test_a_person_who_already_left_is_confirmed_without_a_leave(self):
        removals = {"removals": [{"userId": B, "roomId": "!team"}]}
        policy, api = self.make(removals, fail={(B, "!team")})
        asyncio.run(policy._process_removals())
        self.assertEqual(api.memberships, [])
        self.assertEqual(self.done(api), [{"userId": B, "roomId": "!team"}])

    def test_a_failed_leave_while_still_joined_is_tried_again_later(self):
        removals = {"removals": [{"userId": B, "roomId": "!team"}]}
        policy, api = self.make(removals, joined={(B, "!team")}, fail={(B, "!team")})
        asyncio.run(policy._process_removals())
        self.assertEqual(self.done(api), [])

    def test_remote_users_and_malformed_entries_are_skipped(self):
        removals = {"removals": [
            {"userId": "@x:elsewhere.example", "roomId": "!team"},
            {"userId": B, "roomId": "no-room"},
            {"userId": 1, "roomId": "!team"},
            "junk",
        ]}
        policy, api = self.make(removals)
        asyncio.run(policy._process_removals())
        self.assertEqual((api.memberships, self.done(api)), ([], []))
        for bad in (None, {"removals": "x"}, ["!team"]):
            api.http_client.removals = bad
            asyncio.run(policy._process_removals())
        self.assertEqual(self.done(api), [])

    def test_a_failed_confirmation_is_logged_and_the_pass_goes_on(self):
        removals = {"removals": [{"userId": B, "roomId": "!a"}, {"userId": C, "roomId": "!b"}]}
        policy, api = self.make(removals, joined={(B, "!a"), (C, "!b")}, fail_done=True)
        asyncio.run(policy._process_removals())
        self.assertEqual([m[1] for m in api.memberships], [B, C])

    def test_both_urls_or_none(self):
        with self.assertRaises(ValueError):
            CirclesPolicy.parse_config({**RAW, "removals_url": REMOVALS_URL})
        with self.assertRaises(ValueError):
            CirclesPolicy.parse_config({**RAW, "removals_url": "ftp://x", "removal_done_url": DONE_URL})
        policy, api = PolicyTest().make(answer={"allow": True})
        self.assertFalse(hasattr(api, "loopings"))


class ContentEvent(Event):
    def __init__(self, type, content, state=False, sender="@a:circlescom.com"):
        super().__init__(type, sender, state)
        self.content = content


class ReadOnlyBeyondMessagesTest(unittest.TestCase):
    """0.10.0: a read-only sender rings no one, joins no call and starts no room."""

    def refused(self, event, answer={"allow": False, "code": "account_frozen"}):
        policy, _ = PolicyTest().with_sender_check(answer=answer)
        return asyncio.run(policy.check_event_for_spam(event))

    def test_a_ring_is_refused(self):
        for kind in ("org.matrix.msc4075.rtc.notification", "m.rtc.notification", "m.call.notify"):
            with self.subTest(kind=kind):
                self.assertEqual(
                    self.refused(ContentEvent(kind, {"notification_type": "ring"})),
                    (FORBIDDEN, {"circles_code": "account_frozen"}),
                )

    def test_joining_a_call_is_refused_but_leaving_is_not(self):
        join = ContentEvent("org.matrix.msc3401.call.member", {"application": "m.call"}, state=True)
        self.assertEqual(
            self.refused(join, {"allow": False}), (FORBIDDEN, {"circles_code": "tenant_read_only"})
        )
        leave = ContentEvent("org.matrix.msc3401.call.member", {}, state=True)
        self.assertEqual(self.refused(leave), NOT_SPAM)
        for event in (
            ContentEvent("org.matrix.msc4310.rtc.decline", {"m.relates_to": {}}),
            ContentEvent("m.room.member", {"membership": "leave"}, state=True),
        ):
            self.assertEqual(self.refused(event), NOT_SPAM)

    def test_an_allowed_sender_still_calls(self):
        join = ContentEvent("m.call.member", {"application": "m.call"}, state=True)
        self.assertEqual(self.refused(join, {"allow": True}), NOT_SPAM)

    def test_no_new_room_or_call_room(self):
        policy, api = PolicyTest().with_sender_check(answer={"allow": False, "code": "account_frozen"})
        for config in ({"preset": "private_chat"}, {"preset": "trusted_private_chat", "invite": ["@b:c"]}):
            self.assertEqual(
                asyncio.run(policy.user_may_create_room("@a:circlescom.com", config)),
                (FORBIDDEN, {"circles_code": "account_frozen"}),
            )
        self.assertEqual([c[0] for c in api.http_client.calls], [SENDER_URL])

    def test_room_creation_fails_open_and_needs_the_sender_check(self):
        policy, _ = PolicyTest().with_sender_check(error=TimeoutError())
        self.assertEqual(
            asyncio.run(policy.user_may_create_room("@a:circlescom.com", {"preset": "private_chat"})),
            NOT_SPAM,
        )
        plain, api = PolicyTest().make(answer={"allow": False})
        self.assertEqual(
            asyncio.run(plain.user_may_create_room("@a:circlescom.com", {"preset": "private_chat"})),
            NOT_SPAM,
        )
        self.assertEqual(api.http_client.calls, [])


class FakeCounter:
    def __init__(self):
        self.counts = {}

    def labels(self, type):
        counter = self

        class Child:
            def inc(self):
                counter.counts[type] = counter.counts.get(type, 0) + 1

        return Child()


def encrypted(state=None):
    """A Team whose state has m.room.encryption (every Talk on Circles is encrypted from creation)."""
    state = team() if state is None else state
    state[("m.room.encryption", "")] = StateEvent(
        "m.room.encryption", "", A, {"algorithm": "m.megolm.v1.aes-sha2"}
    )
    return state


class PlainMessage:
    def __init__(self, sender, type="m.room.message", content=None):
        self.type, self.sender, self.room_id = type, sender, "!room"
        self.content = Frozen(content or {"msgtype": "m.text", "body": "geheim 1234"})
        self.origin_server_ts = 1700000002000


class NotEncryptedTest(unittest.TestCase):
    """0.11.0 (Chat API 0.13.0): unencrypted messages, stickers and polls are refused in encrypted
    rooms, behind ``refuse_plaintext``."""

    def make(self, **raw):
        api = FakeApi(FakeHttp(answer={}))
        return CirclesPolicy(CirclesPolicy.parse_config({**RAW, **raw}), api), api

    def setUp(self):
        import circles_synapse_policy as module

        self.module, self.counter = module, FakeCounter()
        self.saved, module.PLAINTEXT_REFUSED = module.PLAINTEXT_REFUSED, self.counter

    def tearDown(self):
        self.module.PLAINTEXT_REFUSED = self.saved

    refused = ClosedTeamTest.refused

    def test_off_by_default_and_only_a_boolean(self):
        policy, _ = self.make()
        self.assertIsNone(self.refused(policy, PlainMessage(B), encrypted()))
        for bad in ("true", 1, None):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                CirclesPolicy.parse_config({**RAW, "refuse_plaintext": bad})

    def test_text_file_sticker_and_polls_are_refused(self):
        policy, _ = self.make(refuse_plaintext=True)
        for event in (
            PlainMessage(B),
            PlainMessage(B, content={"msgtype": "m.file", "body": "a.pdf", "url": "mxc://x/y"}),
            PlainMessage(B, content={"msgtype": "m.notice", "body": "note"}),
            PlainMessage(B, content={"body": "* edit", "m.new_content": {"body": "edit"}}),
            PlainMessage(B, type="m.sticker", content={"body": "s", "url": "mxc://x/s"}),
            PlainMessage(B, type="m.poll.start", content={}),
            PlainMessage(B, type="org.matrix.msc3381.poll.start", content={}),
            PlainMessage(B, type="m.poll.response", content={}),
            PlainMessage(B, type="org.matrix.msc3381.poll.response", content={}),
            PlainMessage(B, type="m.poll.end", content={}),
            PlainMessage(B, type="org.matrix.msc3381.poll.end", content={}),
        ):
            with self.subTest(type=event.type, content=dict(event.content)):
                self.assertEqual(self.refused(policy, event, encrypted()), "not_encrypted")

    def test_what_still_passes(self):
        policy, _ = self.make(refuse_plaintext=True)
        state = encrypted()
        for event in (
            Message(B),  # m.room.encrypted
            Message(B, type="m.reaction"),
            Message(B, type="m.room.redaction"),
            Message(B, type="org.matrix.msc4075.rtc.notification"),
            Message(B, type="m.rtc.notification"),
            Message(B, type="org.matrix.msc4075.call.notify"),
            Decline(B),
            Decline(B, type="m.rtc.decline"),
            Message(B, type="com.circlescom.call.moved"),
            member(B, B, "leave"),
            member(A, C, "invite"),
            StateEvent("m.room.name", "", ADMIN, {"name": "New"}),
            call_event(B, "D1"),
            disband(ADMIN),
            StateEvent("m.room.message", "", ADMIN, {"body": "a state event of that type"}),
        ):
            with self.subTest(type=event.type):
                self.assertIsNone(self.refused(policy, event, state))
        self.assertEqual(self.counter.counts, {})

    def test_only_in_encrypted_rooms_and_only_local_senders(self):
        policy, _ = self.make(refuse_plaintext=True)
        self.assertIsNone(self.refused(policy, PlainMessage(B), team()))
        self.assertIsNone(self.refused(policy, PlainMessage(B), {}))
        remote = PlainMessage("@x:elsewhere.example")
        self.assertEqual(asyncio.run(policy.check_event_allowed(remote, encrypted())), (True, None))

    def test_counted_by_type_only(self):
        policy, _ = self.make(refuse_plaintext=True)
        for event in (PlainMessage(B), PlainMessage(C), PlainMessage(B, type="m.sticker", content={})):
            self.refused(policy, event, encrypted())
        self.assertEqual(self.counter.counts, {"m.room.message": 2, "m.sticker": 1})

    def test_a_refused_text_appears_in_no_log_and_not_in_the_error(self):
        policy, _ = self.make(refuse_plaintext=True)
        with self.assertNoLogs("circles_synapse_policy", level="DEBUG"):
            with self.assertRaises(SynapseError) as raised:
                asyncio.run(policy.check_event_allowed(PlainMessage(B), encrypted()))
        e = raised.exception
        text = " ".join(map(str, (e, e.msg, e.additional_fields)))
        for secret in ("geheim", "1234", "!room", B):
            self.assertNotIn(secret, text)
        self.assertEqual(e.additional_fields, {"circles_code": "not_encrypted"})

    def test_a_closed_team_keeps_its_own_code(self):
        policy, api = self.make(refuse_plaintext=True, closed_teams_url=CLOSED_URL)
        api.http_client = ClosedHttp({"roomIds": ["!room"]})
        asyncio.run(policy._refresh_closed())
        self.assertEqual(self.refused(policy, PlainMessage(B), encrypted()), "team_closed")
