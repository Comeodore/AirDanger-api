from datetime import UTC, datetime, timedelta

from app.review import REQUEST, group_marks

T0 = datetime(2026, 11, 3, 0, 0, tzinfo=UTC)


def mark(minutes: int, mid: int) -> dict:
    return {"id": mid, "ts": T0 + timedelta(minutes=minutes)}


def test_marks_of_one_night_go_to_one_review_and_the_next_night_to_another():
    groups = group_marks([mark(90, 2), mark(0, 1), mark(300, 3), mark(24 * 60, 4)])
    assert [[m["id"] for m in g] for g in groups] == [[1, 2, 3], [4]]


def test_no_marks_no_reviews():
    assert group_marks([]) == []


def test_request_ids_are_narrow():
    assert REQUEST.match("20261217-091500-night-1")
    for bad in ("x", "20261217-091500-$(id)", "20261217-091500-a b", "../etc"):
        assert not REQUEST.match(bad)
