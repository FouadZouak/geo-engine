-- 004: a job loads only the source groups it was asked for. Cutting sectors needs the road
-- network and nothing else, which is a far smaller download than the building layers.

ALTER TABLE ingest_job ADD COLUMN groups text[] NOT NULL
    DEFAULT ARRAY['ms', 'google', 'overture'];

ALTER TABLE ingest_coverage DROP CONSTRAINT ingest_coverage_source_group_check;
ALTER TABLE ingest_coverage ADD CONSTRAINT ingest_coverage_source_group_check
    CHECK (source_group IN ('ms', 'google', 'overture', 'divisions', 'roads'));
