"""Integration tests require the staged public SDK; only plain-server tests need a reachable server."""

import importlib.util
import os
import socket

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


if not _staged_sdk_available():
    collect_ignore_glob = ["*"]
elif not _server_reachable():
    collect_ignore_glob = ["test_aerospike.py"]
