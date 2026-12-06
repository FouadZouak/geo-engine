-- 001_init: core schema for the geo-engine PoC.
-- Rule (ADR-007): every geographic feature carries a licence_domain equal to its source's domain.
-- ODbL data (Overture buildings / roads, OSM) never lands in the permissive tables' domain.

CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE organisation (
    id          bigserial PRIMARY KEY,
    name        text NOT NULL UNIQUE,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE api_key (
    id          bigserial PRIMARY KEY,
    org_id      bigint NOT NULL REFERENCES organisation(id) ON DELETE CASCADE,
    prefix      text NOT NULL UNIQUE,
    key_hash    text NOT NULL,
    scopes      text[] NOT NULL DEFAULT ARRAY['read'],
    created_at  timestamptz NOT NULL DEFAULT now(),
    revoked_at  timestamptz
);

CREATE TABLE dataset_source (
    id                     text PRIMARY KEY,
    name                   text NOT NULL,
    provider               text NOT NULL,
    licence                text NOT NULL,
    licence_domain         text NOT NULL CHECK (licence_domain IN ('permissive', 'odbl', 'tenant_private')),
    url                    text NOT NULL,
    attribution            text NOT NULL,
    release                text,
    ai_processing_allowed  boolean NOT NULL DEFAULT false,
    ai_training_allowed    boolean NOT NULL DEFAULT false,
    retrieved_at           timestamptz
);

-- Reference buildings (shared by all tenants). Corrections live in validation_record (copy-on-write).
CREATE TABLE building (
    id                 bigserial PRIMARY KEY,
    source_id          text NOT NULL REFERENCES dataset_source(id),
    source_feature_id  text NOT NULL,
    licence_domain     text NOT NULL CHECK (licence_domain IN ('permissive', 'odbl', 'tenant_private')),
    geom               geometry(MultiPolygon, 4326) NOT NULL,
    area_m2            double precision NOT NULL,
    height_m           double precision,
    confidence         real,
    source_date        date,
    UNIQUE (source_id, source_feature_id)
);
CREATE INDEX building_geom_idx ON building USING gist (geom);
CREATE INDEX building_domain_idx ON building (licence_domain, source_id);

CREATE TABLE place (
    id                 bigserial PRIMARY KEY,
    source_id          text NOT NULL REFERENCES dataset_source(id),
    source_feature_id  text NOT NULL,
    licence_domain     text NOT NULL CHECK (licence_domain IN ('permissive', 'odbl', 'tenant_private')),
    name               text,
    category           text,
    confidence         real,
    geom               geometry(Point, 4326) NOT NULL,
    UNIQUE (source_id, source_feature_id)
);
CREATE INDEX place_geom_idx ON place USING gist (geom);

CREATE TABLE road (
    id                 bigserial PRIMARY KEY,
    source_id          text NOT NULL REFERENCES dataset_source(id),
    source_feature_id  text NOT NULL,
    licence_domain     text NOT NULL CHECK (licence_domain IN ('permissive', 'odbl', 'tenant_private')),
    class              text,
    geom               geometry(MultiLineString, 4326) NOT NULL,
    UNIQUE (source_id, source_feature_id)
);
CREATE INDEX road_geom_idx ON road USING gist (geom);

-- Licence guard: a row's licence_domain must equal its source's domain.
CREATE FUNCTION enforce_licence_domain() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    expected text;
BEGIN
    SELECT licence_domain INTO expected FROM dataset_source WHERE id = NEW.source_id;
    IF expected IS NULL THEN
        RAISE EXCEPTION 'unknown dataset_source %', NEW.source_id;
    END IF;
    IF NEW.licence_domain IS DISTINCT FROM expected THEN
        RAISE EXCEPTION 'licence_domain % does not match source % (%)', NEW.licence_domain, NEW.source_id, expected;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER building_licence_guard BEFORE INSERT OR UPDATE ON building
    FOR EACH ROW EXECUTE FUNCTION enforce_licence_domain();
CREATE TRIGGER place_licence_guard BEFORE INSERT OR UPDATE ON place
    FOR EACH ROW EXECUTE FUNCTION enforce_licence_domain();
CREATE TRIGGER road_licence_guard BEFORE INSERT OR UPDATE ON road
    FOR EACH ROW EXECUTE FUNCTION enforce_licence_domain();

CREATE TABLE aoi (
    id          bigserial PRIMARY KEY,
    org_id      bigint NOT NULL REFERENCES organisation(id) ON DELETE CASCADE,
    name        text NOT NULL,
    geom        geometry(MultiPolygon, 4326) NOT NULL,
    area_km2    double precision NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX aoi_org_idx ON aoi (org_id);

CREATE TABLE validation_record (
    id           bigserial PRIMARY KEY,
    org_id       bigint NOT NULL REFERENCES organisation(id) ON DELETE CASCADE,
    building_id  bigint NOT NULL REFERENCES building(id),
    status       text NOT NULL CHECK (status IN ('accepted', 'corrected', 'rejected')),
    user_label   text NOT NULL,
    geom_after   geometry(MultiPolygon, 4326),
    note         text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    CHECK ((status = 'corrected') = (geom_after IS NOT NULL))
);
CREATE INDEX validation_building_idx ON validation_record (org_id, building_id, created_at DESC);

CREATE TABLE territory_plan (
    id          bigserial PRIMARY KEY,
    org_id      bigint NOT NULL REFERENCES organisation(id) ON DELETE CASCADE,
    aoi_id      bigint NOT NULL REFERENCES aoi(id) ON DELETE CASCADE,
    k           integer NOT NULL CHECK (k BETWEEN 1 AND 200),
    weight      text NOT NULL,
    params      jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE territory (
    id              bigserial PRIMARY KEY,
    plan_id         bigint NOT NULL REFERENCES territory_plan(id) ON DELETE CASCADE,
    idx             integer NOT NULL,
    name            text NOT NULL,
    geom            geometry(MultiPolygon, 4326) NOT NULL,
    building_count  integer NOT NULL,
    place_count     integer NOT NULL,
    weight_value    double precision NOT NULL,
    UNIQUE (plan_id, idx)
);
