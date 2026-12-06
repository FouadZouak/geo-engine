-- On-demand ingest for any area in the world (no pre-loaded cities).
-- ingest_job:      one row per request; at most one queued/running job per AOI.
-- ingest_coverage: rectangles already loaded per source group, shared by all organisations,
--                  so the same place is never downloaded twice.

CREATE TABLE ingest_job (
    id           bigserial PRIMARY KEY,
    org_id       bigint NOT NULL REFERENCES organisation(id) ON DELETE CASCADE,
    aoi_id       bigint NOT NULL REFERENCES aoi(id) ON DELETE CASCADE,
    status       text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
    steps        jsonb NOT NULL DEFAULT '{}'::jsonb,
    error        text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    started_at   timestamptz,
    finished_at  timestamptz
);
CREATE UNIQUE INDEX ingest_job_one_active ON ingest_job (aoi_id) WHERE status IN ('queued', 'running');
CREATE INDEX ingest_job_aoi_idx ON ingest_job (aoi_id, id DESC);

CREATE TABLE ingest_coverage (
    id            bigserial PRIMARY KEY,
    source_group  text NOT NULL CHECK (source_group IN ('ms', 'google', 'overture')),
    geom          geometry(Polygon, 4326) NOT NULL,
    release       text,
    ingested_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ingest_coverage_geom_idx ON ingest_coverage USING gist (geom);

ALTER TABLE aoi ADD COLUMN default_building_source text REFERENCES dataset_source(id);
