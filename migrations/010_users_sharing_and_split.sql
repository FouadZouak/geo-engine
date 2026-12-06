-- People who sign in with an email and a password, instead of pasting an API key.
-- A manager edits plans and the team; a viewer only looks. Emails are unique across the service,
-- because the email alone says which organisation someone belongs to when they sign in.
CREATE TABLE app_user (
    id             bigserial PRIMARY KEY,
    org_id         bigint NOT NULL REFERENCES organisation(id) ON DELETE CASCADE,
    email          text NOT NULL CHECK (char_length(email) BETWEEN 3 AND 320),
    name           text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 200),
    role           text NOT NULL CHECK (role IN ('manager', 'viewer')),
    password_hash  text NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    last_login_at  timestamptz
);
CREATE UNIQUE INDEX app_user_email_idx ON app_user (lower(email));
CREATE INDEX app_user_org_idx ON app_user (org_id);

-- A signed-in browser. Only a SHA-256 of the token is kept.
CREATE TABLE user_session (
    id          bigserial PRIMARY KEY,
    user_id     bigint NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    token_hash  text NOT NULL UNIQUE,
    created_at  timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL
);
CREATE INDEX user_session_user_idx ON user_session (user_id);

-- A read-only link to a saved plan, for one salesperson (their zones only) or for the whole plan.
-- Whoever holds the link sees the map; nothing else. Only a SHA-256 of the token is kept.
CREATE TABLE share_link (
    id          bigserial PRIMARY KEY,
    org_id      bigint NOT NULL REFERENCES organisation(id) ON DELETE CASCADE,
    plan_id     bigint NOT NULL REFERENCES territory_plan(id) ON DELETE CASCADE,
    member_id   bigint REFERENCES team_member(id) ON DELETE CASCADE,
    token_hash  text NOT NULL UNIQUE,
    created_at  timestamptz NOT NULL DEFAULT now(),
    revoked_at  timestamptz
);
CREATE INDEX share_link_plan_idx ON share_link (plan_id);

-- The pieces of a zone cut in two in the editor wait here, outside the plan, until it is saved.
-- A piece left behind by a draft that was never saved is removed after two days.
ALTER TABLE territory ADD COLUMN pending_since timestamptz;
