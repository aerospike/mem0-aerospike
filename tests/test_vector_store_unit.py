"""Unit tests for AerospikeDB with a staged fluent-session fake (no server)."""

import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from aerospike_sdk import BinDataType, DataSet, Order, ResultCode, Vector, VectorDistanceMetric
from aerospike_sdk.exceptions import AerospikeError
from aerospike_sdk.policy.behavior_settings import Mode, OpKind, OpShape
from pydantic import ValidationError

import mem0_aerospike  # noqa: F401  -- registers the provider
import mem0_aerospike.vector_stores.aerospike as provider_module
from mem0_aerospike.filters import CORE_STRING_FIELDS, METADATA_BIN
from mem0_aerospike.vector_stores.aerospike import AerospikeDB
from tests.stage_fakes import UNSET, FakeRecordResult, FakeSession


@pytest.fixture
def db(mocker):
    """AerospikeDB whose cluster/session are staged fakes; no server required."""
    session = FakeSession()
    cluster = MagicMock()
    cluster.create_session.return_value = session
    definition = MagicMock()
    definition.connect.return_value = cluster
    mocker.patch(
        "mem0_aerospike.vector_stores.aerospike.ClusterDefinition",
        return_value=definition,
    )
    instance = AerospikeDB(
        namespace="test",
        collection_name="unit_test",
        embedding_model_dims=4,
        host="localhost",
        port=3000,
    )
    instance._test_cluster = cluster
    instance._test_definition = definition
    return instance


def _payload(**overrides):
    payload = {
        "data": "hello",
        "hash": "h1",
        "user_id": "u1",
        "created_at": "2025-06-01T10:00:00.000+00:00",
        "updated_at": "2025-06-01T10:00:00.000+00:00",
        "category": "docs",
    }
    payload.update(overrides)
    return payload


def _row(db, vector_id, payload=None, score=None):
    bins = db._payload_to_bins(payload or _payload(), vector=[1.0])
    bins.pop("embedding")
    if score is not None:
        bins["score"] = score
    return FakeRecordResult(key_value=vector_id, bins=bins)


# -- constructor validation ---------------------------------------------------


@pytest.mark.parametrize("name", ["", " ", "\t"])
def test_empty_collection_name_rejected_before_connect(mocker, name):
    cluster_definition = mocker.patch(
        "mem0_aerospike.vector_stores.aerospike.ClusterDefinition",
    )
    with pytest.raises(ValidationError):
        AerospikeDB(namespace="test", collection_name=name, embedding_model_dims=4)
    cluster_definition.assert_not_called()


def _stage_cluster(mocker, supports_vector, supports_query_top_k):
    session = FakeSession()
    cluster = MagicMock()
    cluster.create_session.return_value = session
    cluster.supports_vector.return_value = supports_vector
    cluster.supports_query_top_k.return_value = supports_query_top_k
    definition = MagicMock()
    definition.connect.return_value = cluster
    mocker.patch(
        "mem0_aerospike.vector_stores.aerospike.ClusterDefinition",
        return_value=definition,
    )
    return cluster


@pytest.mark.parametrize(
    ("supports_vector", "supports_query_top_k", "expected", "unexpected"),
    [
        (False, True, "vector bins", "Top-K queries"),
        (True, False, "Top-K queries", "vector bins"),
        (False, False, "vector bins and Top-K queries", None),
    ],
)
def test_incompatible_cluster_rejected(mocker, caplog, supports_vector, supports_query_top_k, expected, unexpected):
    cluster = _stage_cluster(mocker, supports_vector, supports_query_top_k)
    with caplog.at_level(logging.INFO, logger="mem0_aerospike.vector_stores.aerospike"):
        with pytest.raises(RuntimeError, match="8.2.1") as excinfo:
            AerospikeDB(namespace="test", collection_name="unit_test", embedding_model_dims=4)

    assert expected in str(excinfo.value)
    if unexpected is not None:
        assert unexpected not in str(excinfo.value)
    cluster.close.assert_called_once()
    cluster.create_session.assert_not_called()
    assert "Connected to Aerospike" not in caplog.text


def test_compatible_cluster_connects_and_logs(mocker, caplog):
    _stage_cluster(mocker, True, True)
    with caplog.at_level(logging.INFO, logger="mem0_aerospike.vector_stores.aerospike"):
        AerospikeDB(namespace="test", collection_name="unit_test", embedding_model_dims=4)
    assert "Connected to Aerospike" in caplog.text


# -- payload <-> bins ---------------------------------------------------------


def test_payload_to_bins_splits_core_and_metadata(db):
    bins = db._payload_to_bins(_payload(a_very_long_custom_field="v"), vector=[1.0, 0.0])
    assert bins["data"] == "hello"
    assert bins["user_id"] == "u1"
    assert "created_at" not in bins
    assert isinstance(bins["created_at_ms"], int)
    assert bins["metadata"]["category"] == "docs"
    assert bins["metadata"]["a_very_long_custom_field"] == "v"
    assert "embedding" in bins


def test_bins_to_payload_roundtrip(db):
    payload = _payload(extra_field="x")
    bins = db._payload_to_bins(payload, vector=[1.0])
    bins.pop("embedding")
    assert db._bins_to_payload(bins) == payload


# -- insert validation and staged chained writes -------------------------------


def test_insert_requires_ids(db):
    with pytest.raises(ValueError, match="ids is required"):
        db.insert(vectors=[[1.0, 0.0, 0.0, 0.0]], payloads=[_payload()], ids=None)


def test_insert_rejects_mismatched_lengths(db):
    with pytest.raises(ValueError, match="payloads length"):
        db.insert(vectors=[[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]], payloads=[_payload()], ids=["a", "b"])
    with pytest.raises(ValueError, match="ids length"):
        db.insert(vectors=[[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]], payloads=[_payload(), _payload()], ids=["a"])


def test_insert_rejects_wrong_dimension_vector(db):
    with pytest.raises(ValueError, match="dimension"):
        db.insert(vectors=[[1.0, 0.0]], payloads=[_payload()], ids=["bad-dims"])


def test_update_rejects_wrong_dimension_vector(db):
    with pytest.raises(ValueError, match="dimension"):
        db.update("id-1", vector=[1.0, 0.0])


def test_search_rejects_wrong_dimension_query(db):
    with pytest.raises(ValueError, match="dimension"):
        db.search("ignored", vectors=[1.0, 0.0], top_k=5, filters={"user_id": "u1"})


def test_insert_builds_one_chained_replace_batch(db):
    db.insert(
        vectors=[[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]],
        payloads=[_payload(agent_id="agent-1"), _payload(run_id="run-1")],
        ids=["id-1", "id-2"],
    )

    assert len(db.session.write_chains) == 1
    chain = db.session.write_chains[0]
    assert chain.execute_count == 1
    assert len(chain.segments) == 2
    assert [segment["op"] for segment in chain.segments] == ["replace", "replace"]
    assert [segment["key"].value for segment in chain.segments] == ["id-1", "id-2"]
    assert all(segment["never_expire"] for segment in chain.segments)
    assert chain.segments[0]["bins"]["agent_id"] == "agent-1"
    assert "agent_id" not in chain.segments[1]["bins"]
    assert all("embedding" in segment["bins"] for segment in chain.segments)


def test_first_insert_uses_create_or_replace_segment(db):
    db.insert(vectors=[[1.0, 0.0, 0.0, 0.0]], payloads=[_payload()], ids=["new-id"])

    segment = db.session.write_chains[0].segments[0]
    assert segment["op"] == "replace"
    assert segment["key"].value == "new-id"


def test_duplicate_insert_uses_replace_and_omits_stale_optional_bins(db):
    db.insert(vectors=[[1.0, 0.0, 0.0, 0.0]], payloads=[_payload(agent_id="old-agent")], ids=["same-id"])
    db.insert(vectors=[[1.0, 0.0, 0.0, 0.0]], payloads=[_payload()], ids=["same-id"])

    assert len(db.session.write_chains) == 2
    first = db.session.write_chains[0].segments[0]
    second = db.session.write_chains[1].segments[0]
    assert first["op"] == second["op"] == "replace"
    assert first["bins"]["agent_id"] == "old-agent"
    assert "agent_id" not in second["bins"]


def test_insert_raises_on_row_level_batch_failure(db):
    db.session.write_results = [
        FakeRecordResult(key_value="good-id"),
        FakeRecordResult(
            key_value="bad-id",
            result_code=ResultCode.KEY_EXISTS_ERROR,
            server_message="exists",
        ),
    ]
    with pytest.raises(AerospikeError, match="batch insert failed"):
        db.insert(vectors=[[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]], payloads=[_payload(), _payload()], ids=["good-id", "bad-id"])


@pytest.mark.parametrize(
    ("specs", "expected"),
    [
        ([False, True], True),
        ([True, False], True),
        ([False, False], False),
        ([None, False, True], True),
        ([None, True, None], True),
        ([True], True),
        ([False], False),
    ],
)
def test_insert_batch_failure_in_doubt_reflects_any_failed_row(db, specs, expected):
    db.session.write_results = [
        FakeRecordResult(key_value=f"id{i}")
        if spec is None
        else FakeRecordResult(key_value=f"id{i}", result_code=ResultCode.TIMEOUT, in_doubt=spec)
        for i, spec in enumerate(specs)
    ]
    vectors = [[1.0, 0.0, 0.0, 0.0]] * len(specs)
    with pytest.raises(AerospikeError, match="batch insert failed") as excinfo:
        db.insert(vectors=vectors, payloads=[_payload()] * len(specs), ids=[f"id{i}" for i in range(len(specs))])
    assert excinfo.value.in_doubt is expected


def test_insert_oversized_record_raises(db):
    with pytest.raises(ValueError, match="max_record_bytes"):
        db.insert(vectors=[[1.0, 0.0, 0.0, 0.0]], payloads=[_payload(data="x" * 2_000_000)], ids=["big"])


def test_update_oversized_record_raises(db):
    with pytest.raises(ValueError, match="max_record_bytes"):
        db.update("id", vector=[1.0, 0.0, 0.0, 0.0], payload=_payload(data="x" * 2_000_000))


# -- get / delete / update ------------------------------------------------------


def test_get_returns_memory_result(db):
    bins = db._payload_to_bins(_payload(), vector=[1.0])
    bins.pop("embedding")
    db.session.get.return_value = MagicMock(bins=bins)
    result = db.get("some-id")
    assert result.id == "some-id"
    assert result.payload["user_id"] == "u1"
    assert result.score is None


def test_get_returns_none_on_key_not_found(db):
    db.session.get.side_effect = AerospikeError("not found", result_code=ResultCode.KEY_NOT_FOUND_ERROR)
    assert db.get("missing") is None


def test_get_reraises_other_errors(db):
    db.session.get.side_effect = AerospikeError("boom", result_code=ResultCode.SERVER_ERROR)
    with pytest.raises(AerospikeError):
        db.get("id")


def test_delete_executes(db):
    db.delete("id-1")
    db.session.delete.return_value.execute.assert_called_once()


def test_update_executes_update_only_write_with_never_expire(db):
    db.update("id-1", vector=[1.0, 0.0, 0.0, 0.0], payload=_payload(data="new"))

    chain = db.session.write_chains[-1]
    segment = chain.segments[0]
    assert chain.execute_count == 1
    assert segment["op"] == "update"
    assert segment["never_expire"] is True
    assert "embedding" in segment["bins"]


def test_vector_only_update_does_not_replace_or_remove_payload_bins(db):
    db.update("id-1", vector=[1.0, 0.0, 0.0, 0.0], payload=None)

    chain = db.session.write_chains[-1]
    segment = chain.segments[0]
    assert chain.execute_count == 1
    assert segment["op"] == "update"
    assert segment["never_expire"] is True
    assert set(segment["bins"]) == {"embedding"}
    assert segment["removed_bins"] == []


@pytest.mark.parametrize(
    ("vector", "payload"),
    [
        ([1.0, 0.0, 0.0, 0.0], None),
        (None, _payload()),
        ([1.0, 0.0, 0.0, 0.0], _payload()),
    ],
)
def test_update_missing_id_raises_key_not_found(db, vector, payload):
    db.session.missing_keys.add("id-1")
    with pytest.raises(AerospikeError) as excinfo:
        db.update("id-1", vector=vector, payload=payload)

    assert excinfo.value.result_code == ResultCode.KEY_NOT_FOUND_ERROR
    chain = db.session.write_chains[-1]
    assert chain.execute_count == 1
    assert all(segment["op"] != "upsert" for segment in chain.segments)


def test_update_without_vector_or_payload_is_noop(db):
    write_count = len(db.session.write_chains)

    db.update("id-1", vector=None, payload=None)

    assert len(db.session.write_chains) == write_count


def test_update_with_explicit_empty_payload_is_complete_replacement(db):
    db.update("id-1", vector=[1.0, 0.0, 0.0, 0.0], payload={})

    segment = db.session.write_chains[-1].segments[0]
    assert segment["bins"][METADATA_BIN] == {}
    assert "embedding" in segment["bins"]
    assert set(segment["removed_bins"]) == set(CORE_STRING_FIELDS) | {"created_at_ms", "updated_at_ms"}


def test_update_with_vector_and_supplied_payload_replaces_complete_payload(db):
    payload = {"data": "new", "user_id": "u1", "category": "new-category"}
    db.update("id-1", vector=[1.0, 0.0, 0.0, 0.0], payload=payload)

    segment = db.session.write_chains[-1].segments[0]
    assert segment["bins"]["data"] == "new"
    assert segment["bins"]["user_id"] == "u1"
    assert segment["bins"][METADATA_BIN] == {"category": "new-category"}
    assert "embedding" in segment["bins"]
    assert "hash" in segment["removed_bins"]
    assert "agent_id" in segment["removed_bins"]
    assert "created_at_ms" in segment["removed_bins"]


def test_update_without_vector_preserves_embedding_and_removes_absent_fixed_bins(db):
    payload = {
        "data": "new",
        "user_id": "u1",
        "created_at": "2025-06-01T10:00:00.000+00:00",
        "updated_at": "2025-06-01T10:00:00.000+00:00",
        "category": "new-category",
    }
    db.update("id-1", vector=None, payload=payload)

    segment = db.session.write_chains[-1].segments[0]
    assert "embedding" not in segment["bins"]
    assert segment["bins"][METADATA_BIN] == {"category": "new-category"}
    assert "agent_id" in segment["removed_bins"]
    assert "run_id" in segment["removed_bins"]
    assert "hash" in segment["removed_bins"]
    assert "created_at_ms" not in segment["removed_bins"]
    assert "updated_at_ms" not in segment["removed_bins"]
    assert METADATA_BIN not in segment["removed_bins"]
    assert "embedding" not in segment["removed_bins"]
    assert set(segment["removed_bins"]) <= set(CORE_STRING_FIELDS) | {"created_at_ms", "updated_at_ms"}


# -- collection lifecycle -------------------------------------------------------


def test_create_col_creates_scope_indexes(db):
    assert db.session.index.call_count == 3  # user_id, agent_id, run_id


def test_create_col_skips_existing_indexes(db):
    db.session.index.reset_mock()
    db.session.list_indexes.return_value = [{"name": "unit_test_user_id_idx", "namespace": "test", "set": "unit_test"}]
    db.create_col()
    assert db.session.index.call_count == 2


def test_delete_col_waits_for_task(db):
    task = MagicMock()
    db.session.truncate.return_value = task
    db.delete_col()
    task.wait_till_complete_blocking.assert_called_once()


def test_delete_col_tolerates_none_task(db):
    db.session.truncate.return_value = None
    db.delete_col()


@pytest.mark.parametrize("set_name", ["", "   "])
def test_delete_col_rejects_empty_set_name(db, set_name):
    db.dataset = DataSet.of(db.namespace, set_name)
    with pytest.raises(ValueError, match="empty"):
        db.delete_col()
    db.session.truncate.assert_not_called()


@pytest.mark.parametrize("set_name", ["", "   "])
def test_reset_rejects_empty_set_name(db, set_name):
    db.dataset = DataSet.of(db.namespace, set_name)
    with pytest.raises(ValueError, match="empty"):
        db.reset()
    db.session.truncate.assert_not_called()


def test_col_info_reports_count(db):
    db.session.info.return_value.sets.return_value = [
        MagicMock(name="unit_test", objects=7),
    ]
    db.session.info.return_value.sets.return_value[0].name = "unit_test"
    assert db.col_info() == {"name": "unit_test", "count": 7}


def test_col_info_missing_set(db):
    db.session.info.return_value.sets.return_value = []
    assert db.col_info() == {"name": "unit_test", "count": 0}


# -- scope resolution -----------------------------------------------------------


def test_resolve_scope_literal_and_eq(db):
    assert db._resolve_scope({"user_id": "alice"}) == ("user_id", "alice")
    assert db._resolve_scope({"user_id": {"eq": "alice"}}) == ("user_id", "alice")
    assert db._resolve_scope({"agent_id": "a"}) == ("agent_id", "a")
    assert db._resolve_scope({"run_id": "r"}) == ("run_id", "r")


def test_resolve_scope_non_eq_operator_rejected_by_default(db):
    with pytest.raises(ValueError, match="user_id|scoping"):
        db._resolve_scope({"user_id": {"ne": "alice"}})


def test_resolve_scope_non_eq_operator_scans_when_configured(db):
    db.allow_scans_with_where = True
    assert db._resolve_scope({"user_id": {"ne": "alice"}}) == (None, None)


def test_resolve_scope_empty_filters(db):
    assert db._resolve_scope(None) == (None, None)
    assert db._resolve_scope({}) == (None, None)


def test_resolve_scope_rejects_unscoped_by_default(db):
    with pytest.raises(ValueError, match="user_id|scoping"):
        db._resolve_scope({"category": "work"})


def test_resolve_scope_allows_scan_when_configured(db):
    db.allow_scans_with_where = True
    assert db._resolve_scope({"category": "work"}) == (None, None)


def test_resolve_scope_rejects_non_string_scope_value(db):
    with pytest.raises(ValueError, match="must be a string"):
        db._resolve_scope({"user_id": 5})
    with pytest.raises(ValueError, match="must be a string"):
        db._resolve_scope({"user_id": {"eq": 5}})


@pytest.mark.parametrize(
    "filters",
    [
        {"user_id": None},
        {"user_id": {"eq": None}},
        {"agent_id": None},
        {"run_id": {"eq": None}},
        {"user_id": None, "category": "work"},
    ],
)
def test_none_scope_value_rejected_and_never_scans(db, filters):
    with pytest.raises(ValueError, match="must be a string"):
        db._resolve_scope(filters)
    with pytest.raises(ValueError, match="must be a string"):
        db.list(filters)
    with pytest.raises(ValueError, match="must be a string"):
        db.search("q", [0.1, 0.2, 0.3, 0.4], filters=filters)
    assert db.session.queries == []


def test_timestamp_filter_compiles_to_epoch_ms_expression(db):
    db.session.query_rows = []
    db.list({"user_id": "u1", "created_at": {"gt": "2023-06-01T00:00:00+00:00"}})
    query = db.session.queries[-1]
    assert len(query.where_calls) == 1


def test_timestamp_filter_rejects_invalid_value(db):
    with pytest.raises(ValueError, match="invalid ISO-8601 timestamp"):
        db.list({"user_id": "u1", "created_at": {"gt": "not-a-date"}})
    with pytest.raises(ValueError, match="not supported for timestamp field"):
        db.list({"user_id": "u1", "created_at": {"contains": "2023"}})


# -- list() ordering ------------------------------------------------------------


def test_list_uses_unordered_limit_by_default(db):
    db.session.query_rows = []
    db.list(top_k=5)

    query = db.session.queries[-1]
    assert query.limit_calls == [5]
    assert query.order_by_calls == []


def test_list_orders_by_created_at_ms_when_enabled(db):
    db.order_list_results = True
    db.session.query_rows = [
        _row(db, "newest", _payload(created_at="2025-03-01T00:00:00.000+00:00")),
        _row(db, "middle", _payload(created_at="2025-02-01T00:00:00.000+00:00")),
        _row(db, "oldest", _payload(created_at="2025-01-01T00:00:00.000+00:00")),
    ]

    results = db.list(top_k=3)

    query = db.session.queries[-1]
    assert query.order_by_calls == [("created_at_ms", BinDataType.INTEGER, Order.DESC)]
    assert query.top_k_calls == [3]
    assert query.limit_calls == []
    assert [m.id for m in results[0]] == ["newest", "middle", "oldest"]
    assert [m.payload["created_at"] for m in results[0]] == [
        "2025-03-01T00:00:00.000+00:00",
        "2025-02-01T00:00:00.000+00:00",
        "2025-01-01T00:00:00.000+00:00",
    ]


def test_list_order_flag_is_noop_without_top_k(db):
    db.order_list_results = True
    db.session.query_rows = []
    db.list()

    query = db.session.queries[-1]
    assert query.order_by_calls == []
    assert query.limit_calls == []


@pytest.mark.parametrize("top_k", [1004, 10000])
def test_list_ordered_clamps_top_k_above_sdk_maximum(db, caplog, top_k):
    db.order_list_results = True
    db.session.query_rows = []
    with caplog.at_level(logging.WARNING, logger="mem0_aerospike.vector_stores.aerospike"):
        db.list(top_k=top_k)

    query = db.session.queries[-1]
    assert query.top_k_calls == [1000]
    assert query.limit_calls == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(top_k) in warnings[0].getMessage()
    assert "1000" in warnings[0].getMessage()


@pytest.mark.parametrize("top_k", [60, 1000])
def test_list_ordered_passes_top_k_through_without_warning(db, caplog, top_k):
    db.order_list_results = True
    db.session.query_rows = []
    with caplog.at_level(logging.WARNING, logger="mem0_aerospike.vector_stores.aerospike"):
        db.list(top_k=top_k)

    query = db.session.queries[-1]
    assert query.top_k_calls == [top_k]
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


def test_list_unordered_limit_not_clamped(db, caplog):
    db.session.query_rows = []
    with caplog.at_level(logging.WARNING, logger="mem0_aerospike.vector_stores.aerospike"):
        db.list(top_k=10000)

    query = db.session.queries[-1]
    assert query.limit_calls == [10000]
    assert query.top_k_calls == []
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


def test_create_col_creates_ordering_index_when_enabled(db):
    db.session.index.reset_mock()
    db.order_list_results = True
    db.create_col()
    assert db.session.index.call_count == 4  # user_id, agent_id, run_id, created_at_ms
    type_chain = db.session.index.return_value.on_bin.return_value.named.return_value
    type_chain.integer.assert_called_once()
    assert type_chain.string.call_count == 3


# -- search() projection and ordering -------------------------------------------


def test_search_projects_distance_and_payload_bins_with_chained_reads(db, monkeypatch):
    calls = []

    def fake_vector_distance(metric, probe, vector_bin):
        calls.append((metric, probe, vector_bin))
        return "score-expression"

    monkeypatch.setattr(provider_module.Exp, "vector_distance", staticmethod(fake_vector_distance))
    db.session.query_rows = [_row(db, "hit", score=0.75)]

    results = db.search("ignored", vectors=[1.0, 0.0, 0.0, 0.0], top_k=5, filters={"user_id": "u1"})

    assert len(results) == 1
    assert results[0].id == "hit"
    assert results[0].score == 0.75
    metric, probe, vector_bin = calls[0]
    assert metric is VectorDistanceMetric.COSINE_SIMILARITY
    assert isinstance(probe, Vector)
    assert vector_bin is not None

    query = db.session.queries[-1]
    assert query.bin_list is None
    select_ops = [op for op in query.projection_ops if op[0] == "select_from"]
    assert select_ops == [("select_from", "score", "score-expression", UNSET)]
    get_bins = [op[1] for op in query.projection_ops if op[0] == "get"]
    assert get_bins == db._read_bin_names()
    assert query.order_by_calls == [("score", BinDataType.DOUBLE, Order.DESC)]
    assert query.top_k_calls == [5]


def test_search_clamps_negative_scores_to_zero(db):
    db.session.query_rows = [_row(db, "hit", score=-0.2)]
    results = db.search("ignored", vectors=[1.0, 0.0, 0.0, 0.0], top_k=5, filters={"user_id": "u1"})
    assert results[0].score == 0.0


@pytest.mark.parametrize("top_k", [1004, 10000])
def test_search_clamps_top_k_above_sdk_maximum(db, caplog, top_k):
    db.session.query_rows = [_row(db, "hit", score=0.5)]
    with caplog.at_level(logging.WARNING, logger="mem0_aerospike.vector_stores.aerospike"):
        db.search("ignored", vectors=[1.0, 0.0, 0.0, 0.0], top_k=top_k, filters={"user_id": "u1"})
    assert db.session.queries[-1].top_k_calls == [1000]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(top_k) in warnings[0].getMessage()
    assert "1000" in warnings[0].getMessage()


@pytest.mark.parametrize("top_k", [60, 1000])
def test_search_passes_top_k_through_without_warning(db, caplog, top_k):
    db.session.query_rows = [_row(db, "hit", score=0.5)]
    with caplog.at_level(logging.WARNING, logger="mem0_aerospike.vector_stores.aerospike"):
        db.search("ignored", vectors=[1.0, 0.0, 0.0, 0.0], top_k=top_k, filters={"user_id": "u1"})
    assert db.session.queries[-1].top_k_calls == [top_k]
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


# -- connection policy and static migration guards ------------------------------


def test_session_behavior_scopes_send_key_to_writes(db):
    behavior = db._test_cluster.create_session.call_args.args[0]
    write_batch = behavior.get_settings(OpKind.WRITE_RETRYABLE, OpShape.BATCH, Mode.AP)
    write_point = behavior.get_settings(OpKind.WRITE_RETRYABLE, OpShape.POINT, Mode.AP)
    read_point = behavior.get_settings(OpKind.READ, OpShape.POINT, Mode.AP)
    assert write_batch.send_key is True
    assert write_point.send_key is True
    assert read_point.send_key is not True


def test_provider_modules_do_not_use_native_escape_hatches():
    root = Path(__file__).resolve().parents[1]
    sources = [
        root / "src" / "mem0_aerospike" / "vector_stores" / "aerospike.py",
        root / "src" / "mem0_aerospike" / "filters.py",
    ]
    combined = "\n".join(path.read_text() for path in sources)
    assert "aerospike_async" not in combined
    assert "aerospike_native" not in combined
    assert "underlying_client.batch_write_blocking" not in combined


def test_keyword_search_returns_none(db):
    assert db.keyword_search("q", top_k=5, filters={"user_id": "u"}) is None


def test_close_calls_cluster_close(db):
    cluster = db._cluster
    db.close()
    cluster.close.assert_called_once()


def test_close_is_idempotent(db):
    db.close()
    db.close()
    assert db._cluster is None
