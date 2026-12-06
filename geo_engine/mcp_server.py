"""MCP server with read-only tools (MODE-4, MVP scope). Transport: stdio.

The caller is identified by GEO_ENGINE_API_KEY (same keys as the REST API). Tools return numbers
computed by the service layer; an assistant must quote them, not estimate its own (ADR-006).
Run: GEO_ENGINE_API_KEY=ge_... python -m geo_engine.mcp_server
"""
from __future__ import annotations

import json
import os
from typing import Any

from mcp.server.mcpserver import MCPServer

from geo_engine import auth, service
from geo_engine.db import connect

mcp = MCPServer("geo-engine")


def _org_id() -> int:
    with connect() as conn:
        found = auth.resolve_api_key(conn, os.environ.get("GEO_ENGINE_API_KEY"))
    if not found:
        raise PermissionError("GEO_ENGINE_API_KEY is missing or invalid")
    return found["org_id"]


def _json(obj: Any) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False)


@mcp.tool()
def list_sources() -> str:
    """List the dataset sources with their licence and licence domain (permissive / odbl)."""
    with connect() as conn:
        return _json(service.list_sources(conn))


@mcp.tool()
def list_areas() -> str:
    """List the saved areas of interest (AOIs) of the caller's organisation."""
    org = _org_id()
    with connect() as conn:
        return _json(service.list_aois(conn, org))


@mcp.tool()
def area_statistics(aoi_id: int) -> str:
    """Building counts, sizes, density, built-up ratio, places by category and road length for one AOI.
    Quote these numbers as given; each block names its source and licence."""
    org = _org_id()
    with connect() as conn:
        return _json(service.aoi_stats(conn, org, aoi_id))


@mcp.tool()
def territory_plans(aoi_id: int) -> str:
    """List territory plans generated for an AOI."""
    org = _org_id()
    with connect() as conn:
        return _json(service.list_territory_plans(conn, org, aoi_id))


@mcp.tool()
def territory_plan_summary(plan_id: int) -> str:
    """Summary of one territory plan: per territory the building count, place count, weight and area
    (geometries omitted; use the REST API for them)."""
    org = _org_id()
    with connect() as conn:
        plan = service.get_territory_plan(conn, org, plan_id)
    rows = [f["properties"] for f in plan.pop("territories")["features"]]
    plan["territories"] = rows
    return _json(plan)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
