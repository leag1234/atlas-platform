-- Permanent supervisor: one row per person, their switches, one small record
-- per conversation followed, and the journal. Explicit repeatable migration.
CREATE TABLE IF NOT EXISTS atlas_projects.supervisors (
 org_id uuid NOT NULL, member_id uuid NOT NULL,
 enabled boolean NOT NULL DEFAULT false, record jsonb NOT NULL DEFAULT '{}',
 PRIMARY KEY(org_id,member_id),
 FOREIGN KEY(org_id,member_id) REFERENCES atlas_projects.members(org_id,id)
);
ALTER TABLE atlas_projects.supervisors ENABLE ROW LEVEL SECURITY;
ALTER TABLE atlas_projects.supervisors FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS own_supervisor ON atlas_projects.supervisors;
CREATE POLICY own_supervisor ON atlas_projects.supervisors FOR ALL USING
(org_id=atlas_projects.org() AND member_id=atlas_projects.member() AND atlas_projects.active())
WITH CHECK (org_id=atlas_projects.org() AND member_id=atlas_projects.member() AND atlas_projects.active());
GRANT SELECT,INSERT,UPDATE,DELETE ON atlas_projects.supervisors TO atlas_project_app;
-- Who has it on: routing metadata only, as scheduled_candidates().
CREATE OR REPLACE FUNCTION atlas_projects.supervised_members()
RETURNS TABLE(org_id uuid,member_id uuid,subject text,membership_revision bigint,policy_revision bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
 SELECT s.org_id,s.member_id,m.subject,m.revision,o.revision
 FROM atlas_projects.supervisors s
 JOIN atlas_projects.members m ON m.org_id=s.org_id AND m.id=s.member_id AND m.status='active'
 JOIN atlas_projects.organizations o ON o.org_id=s.org_id
 WHERE s.enabled ORDER BY s.org_id,s.member_id
$$;
REVOKE ALL ON FUNCTION atlas_projects.supervised_members() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION atlas_projects.supervised_members() TO atlas_project_app;
