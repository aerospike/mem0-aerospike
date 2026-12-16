import json
import logging

try:
    from aerospike_sdk import (
        Behavior,
        BinDataType,
        DataSet,
        Exp,
        Filter,
        Host,
        Order,
        ResultCode,
        Vector,
        VectorDistanceMetric,
    )
    from aerospike_sdk.exceptions import AerospikeError
    from aerospike_sdk.policy import Settings
    from aerospike_sdk.sync import ClusterDefinition
except ImportError as e:
    raise ImportError(
        "Aerospike vector store support requires the public 'aerospike-sdk' release "
        "containing the staged vector API. Install a compatible released version with: "
        "pip install 'aerospike-sdk>=1.1.0,<2.0.0'."
    ) from e

from mem0.vector_stores.base import VectorStoreBase

from mem0_aerospike.configs.vector_stores.aerospike import AerospikeConfig, TlsSettings
from mem0_aerospike.filters import (
    CORE_STRING_FIELDS,
    EMBEDDING_BIN,
    FIXED_NON_EMBEDDING_PAYLOAD_BINS,
    METADATA_BIN,
    SCOPE_FIELDS,
    TIMESTAMP_FIELDS,
    _epoch_ms_to_iso,
    _iso_to_epoch_ms,
    compile_filters,
)
from mem0_aerospike.models import MemoryResult

logger = logging.getLogger(__name__)

MAX_TOP_K = 1000


def _check_scope_value(field: str, value):
    """Reject scope equality values the string secondary index cannot serve."""
    if not isinstance(value, str):
        raise ValueError(
            f"scope filter '{field}' must be a string to use the secondary index; got {type(value).__name__}"
        )


class AerospikeDB(VectorStoreBase):
    """Aerospike-backed vector store provider."""

    def __init__(
        self,
        namespace: str,
        collection_name: str,
        embedding_model_dims: int,
        host: str = "localhost",
        port: int = 3000,
        hosts: list[tuple[str, int] | tuple[str, int, str]] | None = None,
        tls: "TlsSettings | dict | None" = None,
        username: str | None = None,
        password: str | None = None,
        auth_mode: str = "internal",
        allow_scans_with_where: bool = False,
        max_record_bytes: int = 943718,
        order_list_results: bool = False,
    ):
        """Connect to Aerospike, derive a sendKey-enabled session, and create the collection.

        Args:
            namespace: Aerospike namespace holding the collection.
            collection_name: Aerospike set name used as the collection.
            embedding_model_dims: Dimension of stored embedding vectors.
            host: Seed host.
            port: Seed port.
            hosts: Seed nodes as ``(host, port)`` or ``(host, port, tls_name)``
                tuples for multi-node clusters; overrides ``host``/``port``
                when provided.
            tls: Optional ``TlsSettings`` (or its dict form, as produced by
                ``AerospikeConfig.model_dump()``); when set, all cluster
                connections are TLS-encrypted.
            username: Internal-auth username; must be paired with ``password``.
            password: Internal-auth password; must be paired with ``username``.
            auth_mode: ``"internal"`` (username/password) or ``"certificate"``
                (PKI client-certificate auth; requires mTLS and a resolvable
                tls_name on every seed).
            allow_scans_with_where: Permit filtered queries without a
                user_id/agent_id/run_id scope predicate to fall back to a scan.
            max_record_bytes: Client-side record-size guardrail (~0.9 MiB default).
            order_list_results: Order ``list()`` results by ``created_at_ms``
                descending and register a ``created_at_ms`` secondary index in
                ``create_col()``. Off by default, keeping unordered results.

        Raises:
            RuntimeError: If the connected cluster does not support vector bins
                and Top-K queries (every node must run Aerospike Server 8.2.1
                or newer).
        """
        # Validate through AerospikeConfig so the direct-construction path gets
        # the same pairing/empty-string/certificate-mode guarantees as the
        # config-dict path (VectorStoreFactory feeds model_dump() output here).
        validated = AerospikeConfig(
            namespace=namespace,
            collection_name=collection_name,
            embedding_model_dims=embedding_model_dims,
            host=host,
            port=port,
            hosts=hosts,
            tls=tls,
            username=username,
            password=password,
            auth_mode=auth_mode,
            allow_scans_with_where=allow_scans_with_where,
            max_record_bytes=max_record_bytes,
            order_list_results=order_list_results,
        )
        self.namespace = validated.namespace
        self.collection_name = validated.collection_name
        self.embedding_model_dims = validated.embedding_model_dims
        self.host = validated.host
        self.port = validated.port
        self.hosts = validated.hosts
        self.tls = validated.tls
        self.username = validated.username
        self.password = validated.password
        self.auth_mode = validated.auth_mode
        self.allow_scans_with_where = validated.allow_scans_with_where
        self.max_record_bytes = validated.max_record_bytes
        self.order_list_results = validated.order_list_results
        self.dataset = DataSet.of(self.namespace, self.collection_name)

        global_tls_name = self.tls.tls_name if self.tls is not None else None
        seed_entries = self.hosts if self.hosts else [(self.host, self.port)]
        host_objs = [
            Host(entry[0], entry[1], entry[2] if len(entry) > 2 else global_tls_name) for entry in seed_entries
        ]

        logger.debug("Connecting to Aerospike seeds %s", seed_entries)
        definition = ClusterDefinition(hosts=host_objs)
        if self.tls is not None:
            definition.with_tls_config(
                tls_name=self.tls.tls_name,
                ca_file=self.tls.ca_file,
                client_cert_file=self.tls.client_cert_file,
                client_key_file=self.tls.client_key_file,
                protocols=self.tls.protocols,
                ciphers=self.tls.ciphers,
            )
        if auth_mode == "certificate":
            definition.with_certificate_credentials()
        elif username is not None:
            definition.with_native_credentials(username, password)
        self._cluster = definition.connect()
        missing = [
            label
            for label, supported in (
                ("vector bins", self._cluster.supports_vector()),
                ("Top-K queries", self._cluster.supports_query_top_k()),
            )
            if not supported
        ]
        if missing:
            self.close()
            raise RuntimeError(
                f"Aerospike cluster does not support {' and '.join(missing)}; "
                "every node must run Aerospike Server 8.2.1 or newer"
            )
        logger.info("Connected to Aerospike namespace=%s set=%s", namespace, collection_name)
        # sendKey = true so memory_id can be recovered from secondary-index and
        # Top-K query results, which otherwise return only digests.
        behavior = Behavior.DEFAULT.derive_with_changes(
            f"mem0-aerospike-{collection_name}",
            writes=Settings(send_key=True),
        )
        self.session = self._cluster.create_session(behavior)

        self.create_col()

    def close(self) -> None:
        """Close the underlying Aerospike cluster connection, idempotently."""
        cluster = getattr(self, "_cluster", None)
        if cluster is not None:
            logger.debug("Closing Aerospike cluster connection")
            cluster.close()
            self._cluster = None

    def __enter__(self) -> "AerospikeDB":
        return self

    def __exit__(self, *exc):
        self.close()

    # -- Collection lifecycle --------------------------------------------------

    def create_col(self, name=None, vector_size=None, distance=None):
        """Create the collection's secondary indexes on user_id/agent_id/run_id (idempotent).

        ``vector_size`` and ``distance`` are accepted for API compatibility with
        the mem0 ``VectorStoreBase`` seam but are currently ignored; this
        provider relies on the Aerospike server's vector bin handling rather
        than creating a client-side vector index.
        """
        collection_name = name or self.collection_name
        dataset = DataSet.of(self.namespace, collection_name) if name else self.dataset

        existing = {
            idx.get("name")
            for idx in self.session.list_indexes()
            if idx.get("namespace") == self.namespace and idx.get("set") == collection_name
        }
        for field in SCOPE_FIELDS:
            index_name = f"{collection_name}_{field}_idx"
            if index_name in existing:
                continue
            task = self.session.index(dataset).on_bin(field).named(index_name).string().create()
            task.wait_till_complete_blocking()
        if self.order_list_results:
            index_name = f"{collection_name}_created_at_ms_idx"
            if index_name not in existing:
                task = self.session.index(dataset).on_bin("created_at_ms").named(index_name).integer().create()
                task.wait_till_complete_blocking()

    def list_cols(self):
        """Return the names of all sets (collections) in the namespace."""
        return [s.name for s in self.session.info().sets(self.namespace)]

    def delete_col(self):
        """Truncate the collection's set and wait for the truncate task to finish.

        Raises:
            ValueError: If the collection's set name is empty; Aerospike
                treats an empty set name as "no set".
        """
        if not (self.dataset.set_name or "").strip():
            raise ValueError("refusing to truncate: collection set name is empty")
        task = self.session.truncate(self.dataset)
        if task is not None:
            task.wait_till_complete_blocking()

    def reset(self):
        """Empty the collection and recreate its secondary indexes."""
        self.delete_col()
        self.create_col()

    def col_info(self):
        """Return ``{"name", "count"}`` for this collection (count is the record total)."""
        for set_detail in self.session.info().sets(self.namespace):
            if set_detail.name == self.collection_name:
                return {"name": self.collection_name, "count": set_detail.objects}
        return {"name": self.collection_name, "count": 0}

    # -- Payload <-> bins translation ------------------------------------------

    def _payload_to_bins(self, payload: dict, vector=None) -> dict:
        bins = {}
        metadata = {}
        for key, value in (payload or {}).items():
            if key in TIMESTAMP_FIELDS:
                bins[f"{key}_ms"] = _iso_to_epoch_ms(value)
            elif key in CORE_STRING_FIELDS:
                bins[key] = value
            else:
                metadata[key] = value
        bins[METADATA_BIN] = metadata
        if vector is not None:
            bins[EMBEDDING_BIN] = Vector(vector)
        return bins

    def _bins_to_payload(self, bins: dict) -> dict:
        payload = {}
        for key in CORE_STRING_FIELDS:
            if bins.get(key) is not None:
                payload[key] = bins[key]
        for key in TIMESTAMP_FIELDS:
            ms_value = bins.get(f"{key}_ms")
            if ms_value is not None:
                payload[key] = _epoch_ms_to_iso(ms_value)
        metadata = bins.get(METADATA_BIN) or {}
        payload.update(metadata)
        return payload

    def _check_vector_dims(self, vector):
        if len(vector) != self.embedding_model_dims:
            raise ValueError(
                f"vector has {len(vector)} dimensions; expected {self.embedding_model_dims} (embedding_model_dims)"
            )

    def _clamp_top_k(self, top_k: int) -> int:
        if top_k > MAX_TOP_K:
            logger.warning(
                "top_k=%d exceeds the Aerospike maximum of %d; clamping to %d", top_k, MAX_TOP_K, MAX_TOP_K
            )
            return MAX_TOP_K
        return top_k

    def _check_size(self, payload: dict, vector=None):
        size = len(json.dumps(payload or {}, default=str).encode("utf-8"))
        if vector is not None:
            size += len(vector) * 4
        if size > self.max_record_bytes:
            raise ValueError(f"record size {size} bytes exceeds max_record_bytes ({self.max_record_bytes})")

    # -- Insert, get, update, delete --------------------------------------------

    def insert(self, vectors, payloads=None, ids=None):
        """Batch-write vectors and payloads under the given ids using full-record replacement.

        Raises ValueError if ids is None or lengths mismatch, AerospikeError if
        any record in the batch fails.
        """
        payloads = payloads or [{} for _ in vectors]
        if ids is None:
            raise ValueError("ids is required for insert")
        if len(payloads) != len(vectors):
            raise ValueError(f"payloads length ({len(payloads)}) must match vectors length ({len(vectors)})")
        if len(ids) != len(vectors):
            raise ValueError(f"ids length ({len(ids)}) must match vectors length ({len(vectors)})")

        chain = None
        for vector, payload, vector_id in zip(vectors, payloads, ids):
            self._check_vector_dims(vector)
            self._check_size(payload, vector)
            key = self.dataset.id(vector_id)
            bins = self._payload_to_bins(payload, vector)
            if chain is None:
                chain = self.session.replace(key)
            else:
                chain = chain.replace(key)
            chain.put(bins).never_expire()

        if chain is None:
            return
        results = list(chain.execute())
        failures = [row for row in results if not row.is_ok]
        if failures:
            first = failures[0]
            key_value = getattr(first.key, "value", first.key)
            detail = first.server_message or first.exception or first.result_code
            raise AerospikeError(
                f"batch insert failed for {len(failures)}/{len(results)} keys (first: {key_value!r}: {detail})",
                result_code=first.result_code,
                in_doubt=any(row.in_doubt for row in failures),
            )

    def get(self, vector_id):
        """Fetch one record by id; returns a MemoryResult or None if not found."""
        key = self.dataset.id(vector_id)
        try:
            record = self.session.get(key)
        except AerospikeError as e:
            if e.result_code == ResultCode.KEY_NOT_FOUND_ERROR:
                return None
            raise
        return MemoryResult(id=vector_id, payload=self._bins_to_payload(record.bins))

    def delete(self, vector_id):
        """Delete the record with the given id."""
        key = self.dataset.id(vector_id)
        self.session.delete(key).execute()

    def update(self, vector_id, vector=None, payload=None):
        """Update the vector and, when supplied, replace the full payload for an existing id;
        raises AerospikeError (KEY_NOT_FOUND_ERROR) if the id has no record."""
        if vector is None and payload is None:
            return

        key = self.dataset.id(vector_id)
        if vector is not None:
            self._check_vector_dims(vector)
        if payload is None:
            self._check_size({}, vector)
            write = self.session.update(key).put({EMBEDDING_BIN: Vector(vector)})
        else:
            self._check_size(payload, vector)
            bins = self._payload_to_bins(payload, vector)
            write = self.session.update(key).put(bins)
            for bin_name in FIXED_NON_EMBEDDING_PAYLOAD_BINS:
                if bin_name not in bins:
                    write.remove_bin(bin_name)
        write.never_expire().execute()

    # -- Filtered access: shared scoping guard ----------------------------------

    def _resolve_scope(self, filters):
        """Return the scope field and value for the secondary-index Filter.

        Returns a tuple ``(scope_field, scope_value)`` for the first
        user_id/agent_id/run_id equality predicate (a literal or ``{"eq": ...}``).
        Both are ``None`` when ``filters`` is empty, or when it has no such
        predicate and ``allow_scans_with_where`` is set (full-scan fallback).

        Raises ``ValueError`` when `filters` is non-empty but contains no
        index-usable equality predicate on user_id/agent_id/run_id (e.g. only
        ``{"user_id": {"ne": "alice"}}``) and `allow_scans_with_where` is not
        set, or when the scope value is not a string.
        """
        if not filters:
            return None, None
        for field in SCOPE_FIELDS:
            if field not in filters:
                continue
            value = filters[field]
            if not isinstance(value, dict):
                _check_scope_value(field, value)
                return field, value
            if "eq" in value:
                _check_scope_value(field, value["eq"])
                return field, value["eq"]
        if not self.allow_scans_with_where:
            raise ValueError(
                "Filtered queries must include at least one of user_id, agent_id, or run_id as an "
                "equality scoping predicate, or set allow_scans_with_where=True to allow a full scan."
            )
        return None, None

    def _read_bin_names(self):
        return list(CORE_STRING_FIELDS) + ["created_at_ms", "updated_at_ms", METADATA_BIN]

    # -- list() ------------------------------------------------------------------

    def list(self, filters: dict = None, top_k: int = None):
        """Return ``[results]`` of MemoryResults matching the filter dict.

        Queries are scoped by a secondary-index predicate on
        user_id/agent_id/run_id when available; a metadata-only filter raises
        unless ``allow_scans_with_where`` is set.

        When ``order_list_results`` is enabled and ``top_k`` is provided,
        results are ordered by ``created_at_ms`` descending; otherwise
        ordering is unspecified and ``top_k`` is an unordered limit. In
        ordered mode ``top_k`` is capped at 1000 (the SDK maximum) with a
        warning logged when clamped, so only the newest 1000 rows are
        returned.
        """
        scope_field, scope_value = self._resolve_scope(filters)
        query = self.session.query(self.dataset)
        if scope_field is not None and scope_value is not None:
            query = query.filter(Filter.equal(scope_field, scope_value))
        remaining_expr = compile_filters(filters, exclude_key=scope_field)
        if remaining_expr is not None:
            query = query.where(remaining_expr)

        query = query.bins(self._read_bin_names())
        if self.order_list_results and top_k:
            query = query.order_by("created_at_ms", BinDataType.INTEGER, Order.DESC).top_k(self._clamp_top_k(top_k))
        elif top_k:
            query = query.limit(top_k)

        results = []
        for row in query.execute():
            if not row.is_ok or row.record is None:
                continue
            payload = self._bins_to_payload(row.record.bins)
            results.append(MemoryResult(id=row.record.key.value, payload=payload))
        return [results]

    # -- search() ------------------------------------------------------------------

    def search(self, query, vectors, top_k: int = 5, filters: dict = None):
        """Top-K cosine-similarity search over the filtered candidate set.

        ``query`` is ignored; the search uses ``vectors`` and the Aerospike
        vector bin directly, matching the mem0 ``VectorStoreBase`` seam.
        Returns MemoryResults ordered by descending score, with ``score``
        populated. Same scoping rules as ``list()``. ``top_k`` is capped at
        1000 (the SDK maximum), with a warning logged when clamped.
        """
        self._check_vector_dims(vectors)
        top_k = self._clamp_top_k(top_k)
        scope_field, scope_value = self._resolve_scope(filters)
        qbuilder = self.session.query(self.dataset)
        if scope_field is not None and scope_value is not None:
            qbuilder = qbuilder.filter(Filter.equal(scope_field, scope_value))
        remaining_expr = compile_filters(filters, exclude_key=scope_field)
        if remaining_expr is not None:
            qbuilder = qbuilder.where(remaining_expr)

        score_expr = Exp.vector_distance(
            VectorDistanceMetric.COSINE_SIMILARITY,
            Vector(vectors),
            Exp.vector_bin(EMBEDDING_BIN),
        )
        qbuilder = qbuilder.bin("score").select_from(score_expr)
        for bin_name in self._read_bin_names():
            qbuilder = qbuilder.bin(bin_name).get()
        qbuilder = qbuilder.order_by("score", BinDataType.DOUBLE, Order.DESC).top_k(top_k)

        results = []
        for row in qbuilder.execute():
            if not row.is_ok or row.record is None:
                continue
            bins = dict(row.record.bins)
            raw_score = bins.pop("score", None)
            score = max(0.0, raw_score) if raw_score is not None else None
            payload = self._bins_to_payload(bins)
            results.append(MemoryResult(id=row.record.key.value, payload=payload, score=score))
        return results

    def keyword_search(self, query: str, top_k: int = 5, filters: dict = None):
        """Keyword search is not supported; always returns None."""
        return None
