-- Runs once, when the local data volume is first created.
-- pg_stat_statements needs shared_preload_libraries (set in docker-compose.yml). In AWS it is
-- enabled through the RDS parameter group, not through application migrations.
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
