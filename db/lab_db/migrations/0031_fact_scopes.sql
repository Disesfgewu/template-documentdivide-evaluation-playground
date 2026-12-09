-- 0031: Question-scoped fact labels ('asked' vs 'context') for correctness scoring (Issue #218 item 1).
-- Frozen gold is never edited. A row here marks whether a fact in gold_answers.required_facts[fact_index]
-- is something the question actually asks ('asked') or background context ('context') to exclude from correctness
-- while keeping it in retrieval gold. Append-only: latest row per (question_id, fact_index) wins.
CREATE TABLE fact_scopes (
    id           uuid PRIMARY KEY,
    seq          bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    project_id   uuid NOT NULL,
    benchmark_id uuid NOT NULL,
    question_id  uuid NOT NULL,
    fact_index   integer NOT NULL CHECK (fact_index >= 0),
    scope        text NOT NULL CHECK (scope IN ('asked', 'context')),
    labelled_by  text NOT NULL CHECK (labelled_by IN ('validator', 'owner', 'labelling_job')),
    revision     text NOT NULL CHECK (length(btrim(revision)) BETWEEN 1 AND 128),
    actor_id     uuid NOT NULL REFERENCES actors(id) ON DELETE RESTRICT,
    created_at   timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (project_id, benchmark_id) REFERENCES benchmark_revisions(project_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (benchmark_id, question_id) REFERENCES questions(benchmark_id, id) ON DELETE RESTRICT
);
CREATE INDEX fact_scopes_latest ON fact_scopes (question_id, fact_index, seq DESC);
CREATE TRIGGER fact_scopes_append_only BEFORE UPDATE OR DELETE ON fact_scopes
    FOR EACH ROW EXECUTE FUNCTION append_only_guard();

CREATE FUNCTION fact_scopes_guard() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    raw_actor text;
    v_actor   uuid;
BEGIN
    raw_actor := NULLIF(current_setting('lab.actor_id', true), '');
    IF raw_actor IS NULL THEN
        RAISE EXCEPTION 'only an authenticated project owner or maintainer may label fact scopes' USING ERRCODE = 'insufficient_privilege';
    END IF;
    BEGIN
        v_actor := raw_actor::uuid;
    EXCEPTION WHEN invalid_text_representation THEN
        RAISE EXCEPTION 'only an authenticated project owner or maintainer may label fact scopes' USING ERRCODE = 'insufficient_privilege';
    END;
    IF v_actor <> NEW.actor_id OR NOT lab_can_write_gold(NEW.project_id) THEN
        RAISE EXCEPTION 'only an authenticated project owner or maintainer may label fact scopes' USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER fact_scopes_guard BEFORE INSERT ON fact_scopes
    FOR EACH ROW EXECUTE FUNCTION fact_scopes_guard();

ALTER TABLE fact_scopes ENABLE ROW LEVEL SECURITY;
ALTER TABLE fact_scopes FORCE ROW LEVEL SECURITY;
CREATE POLICY fact_scopes_select_gold ON fact_scopes
    FOR SELECT
    USING (lab_can_write_gold(project_id));
CREATE POLICY fact_scopes_insert_gold ON fact_scopes
    FOR INSERT
    WITH CHECK (lab_can_write_gold(project_id) AND NULLIF(current_setting('lab.actor_id', true), '') = actor_id::text);
