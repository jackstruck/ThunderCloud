-- concurrent-index: run_candidate_group_id_idx
-- Foreign-key cascades from submission_face_group need this leading key.
CREATE INDEX CONCURRENTLY run_candidate_group_id_idx ON run_candidate(group_id);
