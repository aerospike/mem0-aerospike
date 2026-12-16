"""Test doubles for the staged synchronous Aerospike SDK fluent API."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from aerospike_sdk import ResultCode
from aerospike_sdk.exceptions import RecordNotFoundError

UNSET = object()


class FakeRecordResult:
    """Small RecordResult analogue used by the fluent fakes."""

    def __init__(
        self,
        *,
        key=None,
        key_value=None,
        bins=None,
        result_code=ResultCode.OK,
        in_doubt=False,
        server_message=None,
        exception=None,
    ):
        if key is None:
            key = SimpleNamespace(value=key_value)
        self.key = key
        self.result_code = result_code
        self.in_doubt = in_doubt
        self.server_message = server_message
        self.exception = exception
        self.record = None if bins is None else SimpleNamespace(key=key, bins=bins)

    @property
    def is_ok(self):
        return self.exception is None and self.result_code == ResultCode.OK


class FakeWriteChain:
    """Records staged write segments and returns row results on execute()."""

    def __init__(self, session, op_type, key):
        self.session = session
        self.segments = []
        self.execute_count = 0
        self.rows_override = None
        self._start_segment(op_type, key)

    def _start_segment(self, op_type, key):
        self.segments.append(
            {
                "op": op_type,
                "key": key,
                "bins": {},
                "removed_bins": [],
                "never_expire": False,
            }
        )
        return self

    def _chain_write(self, op_type, key, *more_keys):
        if more_keys:
            raise AssertionError("these tests chain one key per segment")
        return self._start_segment(op_type, key)

    def replace(self, key, *more_keys):
        return self._chain_write("replace", key, *more_keys)

    def upsert(self, key, *more_keys):
        return self._chain_write("upsert", key, *more_keys)

    def update(self, key, *more_keys):
        return self._chain_write("update", key, *more_keys)

    def put(self, bins):
        self.segments[-1]["bins"].update(dict(bins))
        return self

    def remove_bin(self, bin_name):
        self.segments[-1]["removed_bins"].append(bin_name)
        return self

    def never_expire(self):
        self.segments[-1]["never_expire"] = True
        return self

    def execute(self):
        self.execute_count += 1
        for segment in self.segments:
            if segment["op"] == "update" and segment["key"].value in self.session.missing_keys:
                raise RecordNotFoundError("record not found", result_code=ResultCode.KEY_NOT_FOUND_ERROR)
        rows = self.rows_override if self.rows_override is not None else self.session.write_results
        if rows is None:
            rows = [FakeRecordResult(key=segment["key"]) for segment in self.segments]
        return iter(rows)


class FakeQueryBin:
    """Per-bin read/projection step that returns control to its query."""

    def __init__(self, query, bin_name):
        self.query = query
        self.bin_name = bin_name

    def get(self):
        self.query.projection_ops.append(("get", self.bin_name))
        return self.query

    def select_from(self, expression, *params, ignore_eval_failure=UNSET):
        self.query.projection_ops.append(("select_from", self.bin_name, expression, ignore_eval_failure))
        return self.query


class FakeQuery:
    """Records staged query chaining and returns configured rows on execute()."""

    def __init__(self, session, dataset):
        self.session = session
        self.dataset = dataset
        self.filter_calls = []
        self.where_calls = []
        self.bin_list = None
        self.projection_ops = []
        self.order_by_calls = []
        self.top_k_calls = []
        self.limit_calls = []
        self.execute_count = 0
        self.rows_override = None

    def filter(self, filter_expression):
        self.filter_calls.append(filter_expression)
        return self

    def where(self, expression):
        self.where_calls.append(expression)
        return self

    def bins(self, bin_names):
        self.bin_list = tuple(bin_names)
        return self

    def bin(self, bin_name):
        return FakeQueryBin(self, bin_name)

    def order_by(self, *args):
        self.order_by_calls.append(args)
        return self

    def top_k(self, count):
        self.top_k_calls.append(count)
        return self

    def limit(self, count):
        self.limit_calls.append(count)
        return self

    def execute(self):
        self.execute_count += 1
        rows = self.rows_override if self.rows_override is not None else self.session.query_rows
        return iter(rows)


class FakeSession:
    """Sync-session fake exposing the staged fluent entry points used by mem0."""

    def __init__(self):
        self.write_chains = []
        self.queries = []
        self.write_results = None
        self.missing_keys = set()
        self.query_rows = []
        self.list_indexes = MagicMock(return_value=[])
        self.index = MagicMock()
        self.info = MagicMock()
        self.truncate = MagicMock()
        self.get = MagicMock()
        self.delete = MagicMock()

    def _write(self, op_type, key):
        chain = FakeWriteChain(self, op_type, key)
        self.write_chains.append(chain)
        return chain

    def replace(self, key):
        return self._write("replace", key)

    def upsert(self, key):
        return self._write("upsert", key)

    def update(self, key):
        return self._write("update", key)

    def query(self, dataset):
        query = FakeQuery(self, dataset)
        self.queries.append(query)
        return query
