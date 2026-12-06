# geo-engine — proof of concept

Building, boundary and territory intelligence for **any place in the world**, built from open,
commercially usable data with a licence on every feature. No imagery is bought. The PoC was measured
on Dubai, Abu Dhabi and Algiers, then checked on Nairobi and Lyon. Planning documents and architecture
decisions: `_bmad-output/geospatial-ai-engine/` in the DRC LeadGen v2 repository.

**Status: proof of concept.** Results in [`reports/POC_REPORT.md`](reports/POC_REPORT.md).

## What it does

- **Any area, on demand**: draw a rectangle on the map (or `POST /v1/aois`); the open data for it
  is loaded in the background (`GET /v1/aois/{id}/ingest` shows each step). Rectangles already
  loaded are reused, one failing source does not stop the others, and the area's default building
  layer is the permissive layer with the most buildings there, or Overture buildings (ODbL) where
  it holds at least twice as many as the best permissive layer. First load of a new place: 1–3 min.
- **Ingest** (bounding box only, nothing mirrored): Microsoft building footprints (CDLA-Permissive-2.0),
  Google Open Buildings v3 (CC BY 4.0 option; no UAE coverage), Overture places (permissive), and
  Overture buildings and roads (ODbL, kept in a separate licence domain).
- **Licence guard**: every row has `licence_domain`; a database trigger refuses a domain that differs
  from its source's; a red list refuses Google / Bing / Esri / Mapbox tiles, GADM and others.
- **Statistics** per area: building counts by source, sizes, density, built-up ratio, places by
  category, road length.
- **Territories**: k balanced territories by weighted recursive bisection (buildings, floor area or
  places). Deterministic, an exact partition of the area.
- **Territory planner for sales managers** (map workspace at `/`): a top bar (area › plan,
  undo/redo, save, team) and a left panel that shows one step at a time.
  1. *Area*: click a named place outlined on the map, or draw a rectangle.
  2. *New plan*: zones from named neighbourhoods (`POST /v1/aois/{id}/neighbourhood-zones`), one
     balanced territory per salesperson, or the blocks the roads cut.
  3. *Edit on the map*: click a zone for its menu (rename, salesperson, stats, **Merge with…**,
     **Delete**); `Ctrl`+click or `Shift`+drag to select several, then merge, assign or delete
     from the action bar; keys `M`, `Del`, `1`–`9`, `Ctrl+Z`, `Ctrl+S`, `?`. A merge shows the
     dissolved outline at once (`POST /v1/territory-plans/{id}/union-preview`). The floating
     workload panel compares people on km², buildings or businesses, against the average, and
     its 🖌 paints zones to a person by clicking or dragging. Nothing is stored until **Save
     plan** (`PUT /v1/territory-plans/{id}`, all or nothing). Plans can be reopened, exported
     (KML, CSV, GeoJSON) or deleted; the team (`/v1/team`) gives each person a map colour.
  4. *Cut a zone in two*: **✂ Split in two** (or `X`), click across the zone, `Enter`
     (`POST /v1/territory-plans/{id}/split`). Road blocks of a cut zone follow its pieces on save.
  5. *Even out*: **⚖ Even out** in the workload panel shares the zones between the team on the
     chosen measure, each person's zones touching, keeping who already holds what where it can
     (`POST .../rebalance`; nothing is written, one undo reverts it).
  6. *Versions*: **Save as a new version** copies a saved plan (`POST .../copy`); **Compare with
     another version** lists km² and zones per person before and after, and outlines on the map
     the ground that changed hands (`GET .../compare/{other_id}`).
  7. *Send salespeople their map*: a read-only link per person (or for the whole plan) opens
     `/s/<token>` on a phone without an account: their zones, KPIs, “Where am I?”, KML. Only a
     hash of the token is stored; a link is shown once and can be revoked.
- **Accounts**: a company signs up at `/` (first user is its manager); managers add people as
  `manager` (edits) or `viewer` (looks only) and get a temporary password to pass on. Sessions last
  30 days; 10 wrong passwords lock an email for 15 minutes. API keys still work. Set
  `GEO_ALLOW_SIGNUP=0` to close self sign-up.
- **Language**: English or French (button in the top bar, also on the phone page).
- **Validation**: accept, correct or reject a building per organisation; originals are never overwritten.
- **Evaluation**: compares footprint layers (IoU ≥ 0.5 one-to-one matching, coverage recall, size
  strata, offset estimation).
- **Interfaces**: REST API `/v1` (OpenAPI at `/docs`), vector tiles, ZIP export with
  `ATTRIBUTION.txt`, read-only MCP server (stdio), and a map workspace at `/`.

## Run locally

Requirements: Python 3.12+, PostgreSQL 16 + PostGIS 3.4+.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
export DATABASE_URL=postgresql://user:pass@localhost:5432/geo
python -m geo_engine.cli migrate
python -m geo_engine.cli create-org "My org"          # prints an API key once — store it safely
python -m geo_engine.cli ingest                       # the three pilot areas (~1 GB download, cached in data/)
python -m geo_engine.cli pilot-aois --org-id 1
uvicorn geo_engine.api:app --port 8000                # open http://localhost:8000 and create an account
```

A sign-in for an organisation made with `create-org`:
`python -m geo_engine.cli create-user --org-id 1 --email you@company.com --name "You" --role manager`
(asks for the password).

Docker: `cp .env.example .env`, set `POSTGRES_PASSWORD`, then `docker compose up -d --build` and
`docker compose run --rm api python -m geo_engine.cli migrate`.

MCP (for an AI assistant): `GEO_ENGINE_API_KEY=ge_... python -m geo_engine.mcp_server`.

## Other commands

| Command | Purpose |
|---|---|
| `python -m geo_engine.cli ingest-aoi ID` | Load open data for a saved area (same job as the API) |
| `python -m geo_engine.cli evaluate --out reports` | Compare footprint layers per pilot area |
| `python -m geo_engine.cli licence-check` | Fail if any feature's licence domain differs from its source |
| `python scripts/bench_vector.py --bbox … --country AE --org-id 1` | Vector-first timing (NFR-1) |
| `pip install -e ".[bench]" && python bench/unet_cpu.py` | CPU throughput of a U-Net (random weights, ONNX) |
| `pytest` | Tests (need a PostgreSQL server; see `tests/conftest.py`) |

## Licences of the data

| Layer | Licence | Domain |
|---|---|---|
| Microsoft footprints | CDLA-Permissive-2.0 | permissive |
| Google Open Buildings v3 | CC BY 4.0 | permissive |
| Overture places | CDLA-Permissive-2.0 (checked per record) | permissive |
| Overture buildings, roads | ODbL-1.0 | odbl — a derived database you publish must be offered under ODbL |

MapLibre GL JS is vendored in `web/vendor/maplibre-gl/` (BSD-3-Clause). The basemap style is
OpenFreeMap (OpenStreetMap data, attribution shown on the map); without network access the map
falls back to a blank background.

## Not in this PoC

Imagery (optional later, bring-your-own), model training and inference in production, change
detection, an external jobs queue (jobs run in a thread of the API process, one at a time), webhooks,
SSE, OAuth/SSO, password-reset e-mails, row-level security in PostgreSQL (isolation is enforced in the service layer and tested).
