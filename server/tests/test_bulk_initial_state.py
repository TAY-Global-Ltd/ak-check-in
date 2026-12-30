"""initial_state reads the sign-ups of all its classes in one call and its users
in batches (task same-one-roster-call-per-cla); the attendees are those of the
old one-call-per-class reads."""

import json
import pickle
import random
import uuid
from datetime import date
from types import SimpleNamespace

import kydb
import pytest

import lambda_function
from lambda_function import Handler

from test_user_action import FakeUser

DAYS = (date(2026, 12, 30), date(2026, 12, 31))


class Timetable:
    """ak-class-timetable: ``get_classes``, one roster, and all rosters."""

    def __init__(self, events, signups, bulk=True):
        self.events, self.signups, self.bulk, self.calls = events, signups, bulk, []

    def invoke(self, FunctionName, InvocationType, Payload):
        event = json.loads(Payload)
        method = event["method"]
        self.calls.append(method)
        assert FunctionName == "ak-class-timetable-uat"
        status, body = 200, None
        if method == "get_classes":
            body = {"events": self.events}
        elif method == "signups_for_event":
            body = self.signups[event["kwargs"]["event_id"]]
        elif method == "signups_for_classes" and self.bulk:
            assert event["kwargs"] == {
                "start_date": "2026-12-30",
                "end_date": "2026-12-31",
            }
            body = self.signups
        else:
            status, body = 404, "no such method"
        raw = json.dumps({"statusCode": status, "body": json.dumps(body)}).encode()
        return {"Payload": SimpleNamespace(read=lambda: raw)}


def one_by_one(h, events, signups):
    """The attendees as the old code built them, class by class."""
    res, stars = [], h._get_stars()
    for event in events:
        users = {}
        for su in signups[event["id"]]:
            u, pid = h.db["/users/" + su["email"]], su["participant_id"]
            users[f"{u.email()}!{pid}" if pid >= 0 else u.email()] = (u, pid, "signedup")
        for name in h.db.ls(f"/checkins/{event['start_dt'][:10]}/{event['id']}/"):
            who, _, pid = name.partition("!")
            pid = int(pid or -1)
            key = who if pid < 0 else name
            users[key] = (h.db["/users/" + who], pid, "checkedin")
        res += [
            h._process_action(event["id"], u, stars, s, pid)
            for u, pid, s in users.values()
        ]
    return res


@pytest.fixture
def world(monkeypatch):
    rnd = random.Random(5)
    db = kydb.connect(f"memory://{uuid.uuid4()}")
    db["/configs/timetable"] = {"provider": "kakuto"}
    db["/rewards/stars"] = {"p1@x.com": 2}
    people = [f"p{n}@x.com" for n in range(130)]
    for who in people:
        db[f"/users/{who}"] = FakeUser(who, who[:3], participants=[{"alias": "Kid"}])
    events, signups = [], {}
    for n in range(12):
        event_id, day = f"evt{n}", DAYS[n % 2]
        events.append({"id": event_id, "start_dt": f"{day}T10:00:00+00:00"})
        signups[event_id] = [
            {"email": who, "participant_id": rnd.choice([-1, 0])}
            for who in rnd.sample(people, 20)
        ]
        db[f"/checkins/{day}/{event_id}/none@x.com"] = True
        db.delete(f"/checkins/{day}/{event_id}/none@x.com")
        for who in rnd.sample(people, 6):
            key = who + rnd.choice(["", "!-1", "!0"])
            db[f"/checkins/{day}/{event_id}/{key}"] = True
    monkeypatch.setitem(__import__("sys").modules, "calendar_provider", None)

    def make(bulk=True):
        fake = Timetable(events, signups, bulk)
        monkeypatch.setattr(lambda_function.boto3, "client", lambda service: fake)
        return Handler(db, "uat"), fake

    return SimpleNamespace(db=db, events=events, signups=signups, make=make)


def test_attendees_are_those_of_one_call_per_class(world):
    h, fake = world.make()
    expected = one_by_one(h, world.events, world.signups)
    assert h._get_participants(*DAYS) == expected
    assert {a["status"] for a in expected} == {"signedup", "checkedin"}
    assert fake.calls == ["get_classes", "signups_for_classes"]


def test_an_older_ak_class_timetable_is_asked_class_by_class(world):
    h, fake = world.make(bulk=False)
    assert h._get_participants(*DAYS) == one_by_one(h, world.events, world.signups)
    assert fake.calls.count("signups_for_event") == len(world.events)


def test_a_class_missing_from_the_bulk_answer_is_read_alone(world):
    h, fake = world.make()
    expected = one_by_one(h, world.events, world.signups)
    fake.signups = dict(world.signups)
    bulk = {k: v for k, v in world.signups.items() if k != "evt3"}
    h._signed_ups_between = lambda s, e: bulk
    assert h._get_participants(*DAYS) == expected
    assert fake.calls.count("signups_for_event") == 1


def test_users_are_read_in_batches_and_a_left_out_one_alone(world):
    h, _ = world.make()
    db, sizes = world.db, []

    def batch_get_item(RequestItems):
        keys = [k["path"] for k in RequestItems["t"]["Keys"]]
        assert len(keys) == len(set(keys)) <= 100
        sizes.append(len(keys))
        return {
            "Responses": {
                "t": [
                    {"path": k, "contents": pickle.dumps(db[k])} for k in keys[1:]
                ]
            }
        }

    expected = one_by_one(h, world.events, world.signups)
    client = SimpleNamespace(batch_get_item=batch_get_item)
    db.table = SimpleNamespace(name="t", meta=SimpleNamespace(client=client))
    assert h._get_participants(*DAYS) == expected
    assert len(sizes) == 2 and sum(sizes) > 100

    def denied(RequestItems):
        raise RuntimeError("AccessDenied")

    client.batch_get_item = denied
    assert h._get_participants(*DAYS) == expected
    with pytest.raises(KeyError):
        h._read_users({"nobody@x.com"})
