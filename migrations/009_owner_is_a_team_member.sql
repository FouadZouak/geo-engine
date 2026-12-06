-- One truth for who runs a zone: territory.assignee_id names a team member, and
-- territory.assignee is its cached name. Rows written through PATCH /v1/territories/{id} before
-- this carried free text and no team member, so the map lost their colour and the same person
-- could appear twice ("Sarah" and "sarah"). Adopt that free text into the team.

INSERT INTO team_member (org_id, name, color)
SELECT org_id, name,
       (ARRAY['#2563eb','#16a34a','#d97706','#dc2626','#7c3aed','#0891b2','#db2777',
              '#65a30d','#ea580c','#4f46e5','#0d9488','#b45309','#9333ea','#be123c'])
       [1 + (row_number() OVER (PARTITION BY org_id ORDER BY lower(name)) - 1) % 14]
FROM (
    SELECT DISTINCT ON (p.org_id, lower(btrim(t.assignee))) p.org_id, btrim(t.assignee) AS name
    FROM territory t JOIN territory_plan p ON p.id = t.plan_id
    WHERE t.assignee_id IS NULL AND btrim(coalesce(t.assignee, '')) <> ''
    ORDER BY p.org_id, lower(btrim(t.assignee)), t.id
) orphan
ON CONFLICT DO NOTHING;

UPDATE territory t SET assignee_id = m.id, assignee = m.name
FROM territory_plan p, team_member m
WHERE p.id = t.plan_id AND m.org_id = p.org_id AND t.assignee_id IS NULL
  AND lower(m.name) = lower(btrim(coalesce(t.assignee, '')));

-- And any cached name that had drifted from the member it points at.
UPDATE territory t SET assignee = m.name
FROM team_member m WHERE m.id = t.assignee_id AND t.assignee IS DISTINCT FROM m.name;
