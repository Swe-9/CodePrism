-- Read-only verification queries. Run against database codeprism.
-- No credentials are stored in this file. app.cli inspect is the no-psql alternative.

SELECT version() AS postgresql,
       (SELECT extversion FROM pg_extension WHERE extname = 'vector') AS pgvector;

SELECT r.name AS repository,
       count(*) AS functions,
       count(*) * 3 AS stored_vectors,
       count(*) FILTER (
           WHERE length(btrim(c.behavior_text)) > 0
             AND length(btrim(c.errors_text)) > 0
             AND length(btrim(c.architecture_text)) > 0
             AND vector_dims(c.behavior_vector) = 1536
             AND vector_dims(c.errors_vector) = 1536
             AND vector_dims(c.architecture_vector) = 1536
             AND vector_norm(c.behavior_vector) > 0
             AND vector_norm(c.errors_vector) > 0
             AND vector_norm(c.architecture_vector) > 0
             AND c.annotation_profile_id = r.active_profile_id
       ) AS fully_annotated_functions
FROM assistant.code_units c
JOIN assistant.repositories r ON r.id = c.repository_id
GROUP BY r.name ORDER BY r.name;

SELECT c.file_path, c.qualname, c.start_line, c.end_line,
       c.behavior_text, c.errors_text, c.architecture_text,
       vector_dims(c.behavior_vector) AS behavior_dimensions,
       vector_dims(c.errors_vector) AS errors_dimensions,
       vector_dims(c.architecture_vector) AS architecture_dimensions,
       p.provider, p.embedding_model
FROM assistant.code_units c
JOIN assistant.repositories r ON r.id = c.repository_id
JOIN assistant.annotation_profiles p ON p.id = c.annotation_profile_id
WHERE r.name = 'sample_repo'
ORDER BY c.file_path, c.start_line;

SELECT c.source_code, c.source_sha256
FROM assistant.code_units c
JOIN assistant.repositories r ON r.id = c.repository_id
WHERE r.name = 'sample_repo' AND c.qualname = 'charge_order';
