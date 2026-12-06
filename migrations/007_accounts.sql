-- The customer's own book of business, uploaded as a CSV. Their data, not an open dataset:
-- no licence, no attribution, and never leaves its organisation.
CREATE TABLE account (
    id         bigserial PRIMARY KEY,
    org_id     bigint NOT NULL REFERENCES organisation(id) ON DELETE CASCADE,
    name       text NOT NULL,
    value      double precision,
    geom       geometry(Point, 4326) NOT NULL,
    loaded_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX account_org_idx ON account (org_id);
CREATE INDEX account_geom_idx ON account USING gist (geom);
