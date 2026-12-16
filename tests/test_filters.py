"""Unit tests for the filter-dict -> Exp compiler (no server required)."""

import pytest
from aerospike_sdk import Exp

from mem0_aerospike.filters import _epoch_ms_to_iso, _iso_to_epoch_ms, compile_filters


def test_empty_filters_compile_to_none():
    assert compile_filters(None) is None
    assert compile_filters({}) is None


def test_literal_equality_compiles():
    assert compile_filters({"user_id": "alice"}) is not None


def test_operator_dicts_compile():
    for op, value in [
        ("eq", "alice"),
        ("ne", "alice"),
        ("gt", 10),
        ("gte", 20),
        ("lt", 20),
        ("lte", 20),
        ("in", ["a", "b"]),
        ("nin", ["a"]),
        ("contains", "work"),
        ("icontains", "WORK"),
    ]:
        assert compile_filters({"user_id": "u", "name": {op: value}}) is not None


def test_unsupported_operator_raises():
    with pytest.raises(ValueError, match="Unsupported filter operator"):
        compile_filters({"user_id": "u", "name": {"$regex": ".*"}})


def test_unsupported_value_type_raises():
    with pytest.raises(ValueError, match="Unsupported filter value type"):
        compile_filters({"meta": {"eq": object()}})


def test_empty_in_nin_are_constants():
    expr = compile_filters({"score": {"in": []}})
    assert expr is not None
    expr = compile_filters({"score": {"nin": []}})
    assert expr is not None


def test_or_and_not_compilers_recurse():
    expr = compile_filters(
        {
            "user_id": "u",
            "$or": [{"name": {"eq": "a"}}, {"$or": [{"name": {"eq": "b"}}, {"name": {"eq": "c"}}]}],
            "$not": [{"color": {"eq": "red"}}],
        }
    )
    assert expr is not None


def test_or_and_not_accept_single_dict():
    """A bare dict for $or/$not should be treated as a single condition."""
    expr_or = compile_filters({"user_id": "u", "$or": {"name": {"eq": "a"}}})
    assert expr_or is not None
    expr_not = compile_filters({"user_id": "u", "$not": {"color": {"eq": "red"}}})
    assert expr_not is not None


def test_exclude_key_propagates_into_nested_conditions():
    """The excluded scope key should not reappear inside $or/$not branches."""
    expr = compile_filters(
        {"user_id": "u", "$or": {"user_id": {"eq": "v"}, "name": {"eq": "a"}}},
        exclude_key="user_id",
    )
    assert expr is not None


def test_exclude_key_is_skipped():
    expr = compile_filters({"user_id": "u", "name": {"eq": "a"}}, exclude_key="user_id")
    assert expr is not None
    # Excluding the only clause yields None
    assert compile_filters({"user_id": "u"}, exclude_key="user_id") is None


def test_special_characters_are_values_not_ael():
    # Must not raise and must produce an Exp tree, not an interpolated string.
    expr = compile_filters({"user_id": "u", "name": {"eq": "'; drop"}})
    assert isinstance(expr, Exp)


def test_exclude_key_drops_top_level_scope_clause():
    assert compile_filters({"user_id": "alice"}, exclude_key="user_id") is None


def test_exclude_key_is_not_applied_inside_not():
    assert compile_filters({"user_id": "alice", "$not": [{"user_id": "bob"}]}, exclude_key="user_id") is not None


def test_exclude_key_is_not_applied_inside_or():
    assert compile_filters({"user_id": "alice", "$or": [{"user_id": "bob"}]}, exclude_key="user_id") is not None


def test_exclude_key_keeps_sibling_operators_on_scope_key():
    assert compile_filters({"user_id": {"eq": "alice", "ne": "bob"}}, exclude_key="user_id") is not None
    assert compile_filters({"user_id": {"eq": "alice", "in": ["alice"]}}, exclude_key="user_id") is not None


def test_exclude_key_drops_lone_eq_on_scope_key():
    assert compile_filters({"user_id": {"eq": "alice"}}, exclude_key="user_id") is None


# -- timestamp helpers ----------------------------------------------------------


def test_iso_to_epoch_ms_is_millisecond_exact():
    assert _iso_to_epoch_ms("1970-01-01T00:00:01.001+00:00") == 1001
    assert _epoch_ms_to_iso(1001) == "1970-01-01T00:00:01.001+00:00"
    assert _iso_to_epoch_ms("1970-01-01T00:00:01.001+00:00") > _iso_to_epoch_ms("1970-01-01T00:00:01.000+00:00")


def test_iso_to_epoch_ms_round_trips_ms_exact_values():
    for ms in [0, 1, 999, 1001, 1_748_772_000_123, *range(1_700_000_000_000, 1_700_000_000_000 + 5000)]:
        assert _iso_to_epoch_ms(_epoch_ms_to_iso(ms)) == ms


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2025-06-01T10:00:00.5", 1748772000500),
        ("2025-06-01T10:00:00.001+05:30", 1748752200001),
        ("2025-06-01T10:00:00.999999+00:00", 1748772000999),
        ("2025-06-01T10:00:00+00:00", 1748772000000),
        ("1969-12-31T23:59:59.999+00:00", -1),
    ],
)
def test_iso_to_epoch_ms_inputs(value, expected):
    assert _iso_to_epoch_ms(value) == expected
