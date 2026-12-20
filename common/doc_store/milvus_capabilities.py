"""Native query capabilities shared by chunk and memory Milvus adapters."""

import re
from importlib.metadata import version
from typing import Any

from pymilvus import MilvusClient


def supports_verified_milvus_3(client: MilvusClient) -> bool:
    """Check the supported stable SDK/server family; propagate failed probes.

    The verified official 3.0.6 image reports its build identity instead of a
    patch semver. Unknown builds and prereleases are deliberately not enabled.
    """
    if re.fullmatch(r"3\.\d+\.\d+", version("pymilvus")) is None:
        return False
    server_version = client.get_server_version(timeout=5)
    return re.fullmatch(r"v?3\.\d+\.\d+", server_version) is not None or server_version in {"3.0-20261110-63100f8f5b", "3.0-20261110-63100f8f5b4"}


def supports_native_query_order_by(client: MilvusClient) -> bool:
    """Require the supported pair for the scalar query ORDER BY capability."""
    return supports_verified_milvus_3(client)


def source_filter(expression: str, schema: dict[str, Any]) -> str:
    """Exclude compiler records before counting, ranking or mutating source chunks."""
    if not any(f["name"] == "compile_kwd" for f in schema.get("fields", [])):
        return expression
    return f"({expression}) && compile_kwd is null" if expression else "compile_kwd is null"
