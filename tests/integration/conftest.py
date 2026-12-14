"""Integration tests require the staged public SDK and a reachable Aerospike server."""

import importlib.util
import os
import socket

import pytest

HOST = os.environ.get("AEROSPIKE_HOST", "localhost")
PORT = int(os.environ.get("AEROSPIKE_PORT", "3000"))


def _server_reachable() -> bool:
    try:
        with socket.create_connection((HOST, PORT), timeout=2):
            return True
    except OSError:
        return False


def _staged_sdk_available() -> bool:
    if importlib.util.find_spec("aerospike_native") is None:
        return False
    try:
        import aerospike_sdk
    except ImportError:
        return False
    return all(hasattr(aerospike_sdk, name) for name in ("BinDataType", "VectorDistanceMetric"))


if not _staged_sdk_available() or not _server_reachable():
    collect_ignore_glob = ["*"]
    pytestmark = pytest.mark.skip(
        reason="integration tests require the public staged aerospike-sdk and Aerospike Server 8.2.1+"
    )
