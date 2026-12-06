-- The road blocks a grouped plan was built from, kept so a manager can hand one block to
-- another territory afterwards. Plans cut in straight lines have none.
CREATE TABLE territory_block (
    id            bigserial PRIMARY KEY,
    plan_id       bigint NOT NULL REFERENCES territory_plan(id) ON DELETE CASCADE,
    territory_id  bigint NOT NULL REFERENCES territory(id) ON DELETE CASCADE,
    idx           integer NOT NULL,
    geom          geometry(MultiPolygon, 4326) NOT NULL,
    weight_value  double precision NOT NULL,
    UNIQUE (plan_id, idx)
);

CREATE INDEX territory_block_territory_idx ON territory_block (territory_id);
CREATE INDEX territory_block_geom_idx ON territory_block USING gist (geom);
