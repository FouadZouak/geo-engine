-- 003: named outlines (neighbourhoods, boroughs, localities) so an area can be PICKED instead of
-- drawn by hand. Overture divisions are ODbL, like the roads, so they live in the odbl domain.

CREATE TABLE division (
    id                 bigserial PRIMARY KEY,
    source_id          text NOT NULL REFERENCES dataset_source(id),
    source_feature_id  text NOT NULL,
    licence_domain     text NOT NULL CHECK (licence_domain IN ('permissive', 'odbl', 'tenant_private')),
    name               text NOT NULL,
    subtype            text NOT NULL,
    country            text,
    region             text,
    geom               geometry(MultiPolygon, 4326) NOT NULL,
    area_km2           double precision NOT NULL,
    UNIQUE (source_id, source_feature_id)
);
CREATE INDEX division_geom_idx ON division USING gist (geom);
CREATE INDEX division_subtype_idx ON division (subtype, area_km2 DESC);

CREATE TRIGGER division_licence_guard BEFORE INSERT OR UPDATE ON division
    FOR EACH ROW EXECUTE FUNCTION enforce_licence_domain();

-- Division outlines are downloaded for a map view, not for an AOI, so they get their own group.
ALTER TABLE ingest_coverage DROP CONSTRAINT ingest_coverage_source_group_check;
ALTER TABLE ingest_coverage ADD CONSTRAINT ingest_coverage_source_group_check
    CHECK (source_group IN ('ms', 'google', 'overture', 'divisions'));
