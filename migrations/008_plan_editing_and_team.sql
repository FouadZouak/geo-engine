-- A sales manager edits a plan (merge, delete, rename, assign), then saves it under a name.
-- The team is the customer's own list of salespeople; a territory points to one of them.

ALTER TABLE territory_plan ADD COLUMN name text;
ALTER TABLE territory_plan ADD COLUMN saved_at timestamptz;
ALTER TABLE territory_plan ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now();

CREATE TABLE team_member (
    id          bigserial PRIMARY KEY,
    org_id      bigint NOT NULL REFERENCES organisation(id) ON DELETE CASCADE,
    name        text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 200),
    email       text CHECK (email IS NULL OR char_length(email) <= 320),
    color       text NOT NULL CHECK (color ~ '^#[0-9a-fA-F]{6}$'),
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX team_member_org_name_idx ON team_member (org_id, lower(name));

-- ON DELETE SET NULL: removing someone from the team leaves their zones unassigned, not deleted.
ALTER TABLE territory ADD COLUMN assignee_id bigint REFERENCES team_member(id) ON DELETE SET NULL;
CREATE INDEX territory_assignee_idx ON territory (assignee_id);
