"""
Tool connection requests — the "ticket" an end user files when they pick a
tool that needs a connection nobody has set up yet, instead of an admin
pre-configuring all 1000+ catalog tools up front (most of which may never
be used by anyone).

One row per (tool_id, department): PartitionKey=department, RowKey=tool_id,
so there is naturally at most one open request per (tool, department) pair
— filing again while one is already "pending" just returns the existing
row rather than creating a duplicate ticket.

Storage: Azure Table Storage, the same service and client pattern
api/agents/store.py already uses for AgentRecords — a request is a small,
evolving-status record, which fits that pattern better than the JSON-blob
config Azure App Configuration holds for tool_connection_admin.py.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Optional

from azure.core.exceptions import ResourceNotFoundError
from azure.data.tables import TableServiceClient, UpdateMode
from azure.identity import DefaultAzureCredential

logger = logging.getLogger(__name__)

_ENDPOINT = os.environ["TABLE_STORAGE_ENDPOINT"]
_TABLE_NAME = os.environ.get("TOOL_CONNECTION_REQUESTS_TABLE_NAME", "ToolConnectionRequests")

_service: Optional[TableServiceClient] = None
_table = None


def _get_table():
    global _service, _table
    if _table is not None:
        return _table
    if _service is None:
        _service = TableServiceClient(endpoint=_ENDPOINT, credential=DefaultAzureCredential())
    _service.create_table_if_not_exists(_TABLE_NAME)
    _table = _service.get_table_client(_TABLE_NAME)
    return _table


def _to_dict(entity: dict) -> dict:
    return {
        "toolId": entity["RowKey"],
        "department": entity["PartitionKey"],
        "status": entity["status"],
        "requestedBy": entity["requestedBy"],
        "requestedAt": entity["requestedAt"],
        "fulfilledAt": entity.get("fulfilledAt"),
    }


def request_connection(tool_id: str, department: str, requested_by: str) -> dict:
    """
    Files a ticket, or returns the existing one if this (tool, department)
    already has an open request — idempotent, so a user clicking "Request"
    twice (or refreshing) never creates duplicate tickets for the same
    admin to triage.
    """
    table = _get_table()
    try:
        existing = table.get_entity(partition_key=department, row_key=tool_id)
        if existing.get("status") == "pending":
            return _to_dict(existing)
    except ResourceNotFoundError:
        pass

    entity = {
        "PartitionKey": department,
        "RowKey": tool_id,
        "status": "pending",
        "requestedBy": requested_by,
        "requestedAt": datetime.now(timezone.utc).isoformat(),
        "fulfilledAt": None,
    }
    table.upsert_entity(entity=entity, mode=UpdateMode.REPLACE)
    logger.info("Tool connection requested: tool=%s department=%s by=%s", tool_id, department, requested_by)
    return _to_dict(entity)


def get_request(tool_id: str, department: str) -> Optional[dict]:
    try:
        entity = _get_table().get_entity(partition_key=department, row_key=tool_id)
    except ResourceNotFoundError:
        return None
    return _to_dict(entity)


def list_requests(status: Optional[str] = None) -> list[dict]:
    """All requests across every department — the admin page's "Pending
    requests" list. Table Storage has no cross-partition ORDER BY, so this
    sorts in Python, same as agents/store.py does for updatedAt."""
    query = f"status eq '{status}'" if status else None
    entities = _get_table().query_entities(query_filter=query) if query else _get_table().list_entities()
    requests = [_to_dict(e) for e in entities]
    return sorted(requests, key=lambda r: r["requestedAt"], reverse=True)


def mark_fulfilled(tool_id: str, department: str) -> None:
    """Called automatically once an admin successfully connects a tool for
    this department (api/admin/routes.py) — not something the admin does
    as a separate step. A no-op, not an error, if no request ever existed
    (an admin can always connect a tool proactively without anyone
    requesting it first)."""
    table = _get_table()
    try:
        entity = table.get_entity(partition_key=department, row_key=tool_id)
    except ResourceNotFoundError:
        return
    if entity.get("status") == "fulfilled":
        return
    entity["status"] = "fulfilled"
    entity["fulfilledAt"] = datetime.now(timezone.utc).isoformat()
    table.upsert_entity(entity=entity, mode=UpdateMode.REPLACE)
