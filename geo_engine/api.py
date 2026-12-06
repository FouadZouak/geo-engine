"""REST API v1 (FastAPI). Run: uvicorn geo_engine.api:app --port 8000"""
from __future__ import annotations

import io
import json
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Iterator

import psycopg
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from geo_engine import auth, jobs, planning, service
from geo_engine.db import connect

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


@asynccontextmanager
async def lifespan(_: FastAPI):
    with connect() as conn:
        jobs.mark_interrupted(conn)
    yield

app = FastAPI(
    title="Geo Engine API",
    version="0.1.0-poc",
    description="Building, territory and boundary intelligence. Every number is computed by GIS code, "
                "and every layer carries its source and licence.",
    lifespan=lifespan,
)


app.mount("/web/vendor", StaticFiles(directory=WEB_DIR / "vendor"), name="vendor")


@app.exception_handler(service.NotFound)
async def _not_found(_: Request, exc: service.NotFound) -> JSONResponse:
    return JSONResponse(status_code=404, content={"error": str(exc)})


@app.exception_handler(service.InvalidInput)
async def _invalid(_: Request, exc: service.InvalidInput) -> JSONResponse:
    return JSONResponse(status_code=422, content={"error": str(exc)})


def get_conn() -> Iterator[psycopg.Connection]:
    with connect() as conn:
        yield conn


Conn = Annotated[psycopg.Connection, Depends(get_conn)]


class Caller(BaseModel):
    org_id: int
    scopes: list[str]


def caller(conn: Conn, x_api_key: Annotated[str | None, Header()] = None) -> Caller:
    found = auth.resolve_api_key(conn, x_api_key)
    if not found:
        raise HTTPException(status_code=401, detail="missing or invalid X-API-Key")
    return Caller(**found)


def reader(c: Annotated[Caller, Depends(caller)]) -> Caller:
    if "read" not in c.scopes:
        raise HTTPException(status_code=403, detail="this key has no read scope")
    return c


def writer(c: Annotated[Caller, Depends(caller)]) -> Caller:
    if "write" not in c.scopes:
        raise HTTPException(status_code=403, detail="this key has no write scope")
    return c


Reader = Annotated[Caller, Depends(reader)]
Writer = Annotated[Caller, Depends(writer)]


class AoiIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    geometry: dict[str, Any]


class IngestIn(BaseModel):
    groups: list[str] | None = None


class FromDivisionIn(BaseModel):
    division_id: int
    name: str | None = Field(default=None, max_length=200)


class TerritoriesIn(BaseModel):
    k: int = Field(ge=1, le=200)
    weight: str = "buildings"
    source: str | None = None


class RoadTerritoriesIn(BaseModel):
    k: int = Field(ge=1, le=200)
    level: str = "main"
    weight: str = "area"
    min_km2: float = Field(default=0.01, ge=0, le=500)


class SectorsIn(BaseModel):
    level: str = "main"
    min_km2: float = Field(default=0.01, ge=0, le=500)


class RenameIn(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    assignee: str | None = Field(default=None, max_length=200)


class TeamMemberIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    email: str | None = Field(default=None, max_length=320)
    color: str | None = Field(default=None, max_length=7)


class AssignIn(BaseModel):
    assignee_id: int | None = None


class ZoneIn(BaseModel):
    members: list[int] = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    assignee_id: int | None = None


class SavePlanIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    zones: list[ZoneIn] = Field(min_length=1, max_length=200)


class MoveBlockIn(BaseModel):
    territory_id: int


class ValidationIn(BaseModel):
    status: str
    user: str = Field(min_length=1, max_length=200)
    geometry: dict[str, Any] | None = None
    note: str | None = Field(default=None, max_length=2000)


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/v1/health")
def health(conn: Conn) -> dict:
    conn.execute("SELECT 1")
    return {"status": "ok"}


@app.get("/v1/sources")
def sources(conn: Conn, _: Reader) -> list[dict]:
    return service.list_sources(conn)


@app.get("/v1/aois")
def list_aois(conn: Conn, c: Reader) -> list[dict]:
    return service.list_aois(conn, c.org_id)


def _start_ingest(conn: psycopg.Connection, org_id: int, aoi_id: int, background: BackgroundTasks,
                  groups: list[str] | None = None) -> dict:
    try:
        job, created = jobs.enqueue(conn, org_id, aoi_id, groups)
    except ValueError as exc:
        raise service.InvalidInput(str(exc)) from exc
    if created:
        background.add_task(jobs.run, job["id"])
    return job


@app.post("/v1/aois", status_code=201)
def create_aoi(body: AoiIn, conn: Conn, c: Writer) -> dict:
    """Save an area anywhere in the world. Nothing is downloaded yet: the caller decides what to
    load with POST /v1/aois/{id}/ingest, because the road network alone is a far smaller job than
    the building layers."""
    return service.create_aoi(conn, c.org_id, body.name, body.geometry)


@app.get("/v1/divisions")
def find_divisions(bbox: str, conn: Conn, _: Reader, subtype: str | None = None,
                   limit: int = 200) -> dict:
    """Named outlines covering a map view, as GeoJSON: bbox=west,south,east,north.

    The first look at a place downloads them (a few seconds); later ones are served from the
    database. Outlines are Overture divisions, ODbL: the response carries the attribution.
    """
    return service.find_divisions(conn, bbox.split(","), subtype, limit)


@app.post("/v1/aois/from-division", status_code=201)
def create_aoi_from_division(body: FromDivisionIn, conn: Conn, c: Writer) -> dict:
    """Use a named outline as an area, instead of drawing one. Nothing is downloaded yet; see
    POST /v1/aois."""
    return service.create_aoi_from_division(conn, c.org_id, body.division_id, body.name)


@app.post("/v1/aois/{aoi_id}/ingest", status_code=202)
def start_ingest(aoi_id: int, conn: Conn, c: Writer, background: BackgroundTasks,
                 body: IngestIn | None = None) -> dict:
    """Load open data for an AOI, or reload what failed. Rectangles already loaded are skipped.

    groups defaults to every building layer, places and roads. Pass ["roads"] for the territory
    tools alone, which is a much smaller download.
    """
    service.get_aoi(conn, c.org_id, aoi_id)
    return _start_ingest(conn, c.org_id, aoi_id, background, body.groups if body else None)


@app.get("/v1/aois/{aoi_id}/ingest")
def ingest_status(aoi_id: int, conn: Conn, c: Reader) -> dict:
    service.get_aoi(conn, c.org_id, aoi_id)
    job = jobs.latest(conn, c.org_id, aoi_id)
    if not job:
        raise service.NotFound("no ingest job for this AOI")
    return job


@app.get("/v1/aois/{aoi_id}")
def get_aoi(aoi_id: int, conn: Conn, c: Reader) -> dict:
    return service.get_aoi(conn, c.org_id, aoi_id)


@app.get("/v1/aois/{aoi_id}/stats")
def aoi_stats(aoi_id: int, conn: Conn, c: Reader) -> dict:
    return service.aoi_stats(conn, c.org_id, aoi_id)


@app.get("/v1/aois/{aoi_id}/buildings")
def aoi_buildings(aoi_id: int, conn: Conn, c: Reader,
                  source: str | None = None,
                  limit: Annotated[int, Query(ge=1, le=50000)] = 5000) -> dict:
    return service.buildings_geojson(conn, c.org_id, aoi_id, source, limit)


@app.get("/v1/aois/{aoi_id}/export")
def export_buildings(aoi_id: int, conn: Conn, c: Reader, source: str | None = None) -> Response:
    fc = service.buildings_geojson(conn, c.org_id, aoi_id, source, 50000)
    source = fc["provenance"]["source"]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("buildings.geojson", json.dumps(fc, default=str))
        z.writestr("ATTRIBUTION.txt", service.export_attribution(conn, [source]))
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="aoi-{aoi_id}-{source}.zip"'})


MAX_CSV_BYTES = 16 * 1024 * 1024


@app.post("/v1/accounts", status_code=201)
async def load_accounts(request: Request, conn: Conn, c: Writer) -> dict:
    """Your own account list, as a CSV in the request body (no form, no file field).

    It needs a latitude and a longitude column; a name and an amount column are used when they
    are there. This replaces the organisation's list, and the answer says which columns were
    read, so a wrong one is caught before it skews a plan. Then balance a plan on
    weight=accounts or weight=account_value.
    """
    raw = await request.body()
    if len(raw) > MAX_CSV_BYTES:
        raise service.InvalidInput(f"the file is larger than {MAX_CSV_BYTES // 1024 // 1024} MB")
    return service.load_accounts(conn, c.org_id, raw)


@app.get("/v1/accounts")
def account_summary(conn: Conn, c: Reader) -> dict:
    """How many accounts this organisation has loaded, and where they are."""
    return service.account_summary(conn, c.org_id)


@app.post("/v1/aois/{aoi_id}/territories", status_code=201)
def create_territories(aoi_id: int, body: TerritoriesIn, conn: Conn, c: Writer) -> dict:
    return service.create_territories(conn, c.org_id, aoi_id, body.k, body.weight, body.source)


@app.post("/v1/aois/{aoi_id}/road-territories", status_code=201)
def create_road_territories(aoi_id: int, body: RoadTerritoriesIn, conn: Conn, c: Writer) -> dict:
    """k territories for a team: the road blocks grouped into connected, near-equal shares.

    Unlike /territories, which cuts in straight lines, every border here is a real road.
    """
    return service.create_road_territories(conn, c.org_id, aoi_id, body.k, body.level,
                                           body.weight, body.min_km2)


@app.post("/v1/aois/{aoi_id}/sectors", status_code=201)
def create_road_sectors(aoi_id: int, body: SectorsIn, conn: Conn, c: Writer) -> dict:
    return service.create_road_sectors(conn, c.org_id, aoi_id, body.level, body.min_km2)


@app.get("/v1/aois/{aoi_id}/territories")
def list_territory_plans(aoi_id: int, conn: Conn, c: Reader) -> list[dict]:
    return service.list_territory_plans(conn, c.org_id, aoi_id)


@app.get("/v1/territory-plans/{plan_id}")
def territory_plan(plan_id: int, conn: Conn, c: Reader) -> dict:
    return service.get_territory_plan(conn, c.org_id, plan_id)


@app.patch("/v1/territories/{territory_id}")
def rename_territory(territory_id: int, body: RenameIn, conn: Conn, c: Writer) -> dict:
    """Name a zone, and say who runs it by name instead of by team id.

    The name is matched against the team, case ignored, and whoever is not in it yet is added,
    with a colour. So a zone named this way keeps its owner's colour, and one salesperson never
    ends up in the team twice. Pass an empty assignee to take the zone back.
    """
    return service.rename_territory(conn, c.org_id, territory_id, body.name, body.assignee)


class NeighbourhoodZonesIn(BaseModel):
    subtype: str = "neighborhood"


@app.post("/v1/aois/{aoi_id}/neighbourhood-zones", status_code=201)
def create_neighbourhood_zones(aoi_id: int, body: NeighbourhoodZonesIn, conn: Conn, c: Writer) -> dict:
    """One zone per named neighbourhood inside the area (Overture divisions, ODbL), plus the rest
    of the area as one zone. Then merge, delete, rename and save it like any plan."""
    return planning.create_neighbourhood_plan(conn, c.org_id, aoi_id, body.subtype)


@app.get("/v1/team")
def list_team(conn: Conn, c: Reader) -> list[dict]:
    """The organisation's salespeople, each with the colour used for their zones on the map."""
    return planning.list_team(conn, c.org_id)


@app.post("/v1/team", status_code=201)
def add_team_member(body: TeamMemberIn, conn: Conn, c: Writer) -> dict:
    return planning.add_team_member(conn, c.org_id, body.name, body.email, body.color)


@app.delete("/v1/team/{member_id}")
def remove_team_member(member_id: int, conn: Conn, c: Writer) -> dict:
    """Their zones are kept and become unassigned."""
    return planning.remove_team_member(conn, c.org_id, member_id)


@app.put("/v1/territories/{territory_id}/assignee")
def assign_territory(territory_id: int, body: AssignIn, conn: Conn, c: Writer) -> dict:
    """Give a zone to a salesperson of the team (assignee_id null takes it back). Returns the plan."""
    return planning.assign_territory(conn, c.org_id, territory_id, body.assignee_id)


@app.put("/v1/territory-plans/{plan_id}")
def save_plan(plan_id: int, body: SavePlanIn, conn: Conn, c: Writer) -> dict:
    """Save the manager's edits under a plan name, all or nothing.

    zones lists the zones to keep, in order: several members in one zone merge them; a zone of
    the plan listed nowhere is deleted. Each zone has a name and, optionally, a salesperson.
    """
    return planning.save_plan(conn, c.org_id, plan_id, body.name,
                              [z.model_dump() for z in body.zones])


class UnionIn(BaseModel):
    members: list[int] = Field(min_length=1, max_length=200)


@app.post("/v1/territory-plans/{plan_id}/union-preview")
def union_preview(plan_id: int, body: UnionIn, conn: Conn, c: Reader) -> dict:
    """The outline that merging these zones would give. Saves nothing."""
    return planning.union_preview(conn, c.org_id, plan_id, body.members)


@app.delete("/v1/territory-plans/{plan_id}")
def delete_plan(plan_id: int, conn: Conn, c: Writer) -> dict:
    return planning.delete_plan(conn, c.org_id, plan_id)


@app.patch("/v1/territory-blocks/{block_id}")
def move_block(block_id: int, body: MoveBlockIn, conn: Conn, c: Writer) -> dict:
    """Hand one road block to another territory. The answer is the whole reshaped plan.

    Only plans built by /road-territories have blocks; the answer's "pieces" says whether a
    territory ended up in more than one piece.
    """
    return service.move_block(conn, c.org_id, block_id, body.territory_id)


@app.get("/v1/territory-plans/{plan_id}/export")
def export_plan(plan_id: int, conn: Conn, c: Reader,
                format: str = "geojson") -> Response:
    """The plan as one file: geojson, kml (Google My Maps, Earth) or csv. Attribution is inside."""
    filename, media, body = service.export_plan(conn, c.org_id, plan_id, format)
    return Response(body, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.post("/v1/buildings/{building_id}/validations", status_code=201)
def validate(building_id: int, body: ValidationIn, conn: Conn, c: Writer) -> dict:
    return service.validate_building(conn, c.org_id, building_id, body.status, body.user,
                                     body.geometry, body.note)


@app.get("/v1/buildings/{building_id}/history")
def history(building_id: int, conn: Conn, c: Reader) -> dict:
    return service.building_history(conn, c.org_id, building_id)


@app.get("/v1/tiles/buildings/{z}/{x}/{y}.mvt")
def building_tile(z: int, x: int, y: int, conn: Conn, _: Reader,
                  source: str = service.DEFAULT_BUILDING_SOURCE) -> Response:
    tile = service.building_tile(conn, z, x, y, source)
    return Response(tile, media_type="application/vnd.mapbox-vector-tile",
                    headers={"Cache-Control": "private, max-age=300"})
