"""PostgreSQL helpers for application queries."""

STATEMENTS = [
    """CREATE OR REPLACE FUNCTION json_extract(document text, path text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
      SELECT CASE WHEN path LIKE '$.%' THEN document::jsonb #>> string_to_array(substr(path, 3), '.') END
    $$""",
    """CREATE OR REPLACE FUNCTION json_valid(document text) RETURNS bigint LANGUAGE plpgsql IMMUTABLE AS $$
      BEGIN PERFORM document::jsonb; RETURN 1; EXCEPTION WHEN invalid_text_representation THEN RETURN 0; END
    $$""",
    """CREATE OR REPLACE FUNCTION json_each(document text) RETURNS TABLE(value text) LANGUAGE sql IMMUTABLE AS $$
      SELECT CASE WHEN jsonb_typeof(item) = 'string' THEN item #>> '{}' ELSE item::text END
      FROM jsonb_array_elements(document::jsonb) AS items(item)
    $$""",
    """CREATE OR REPLACE FUNCTION avatar_model_config_complete(document text) RETURNS boolean
      LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
      SELECT nullif(config->>'model','') IS NOT NULL
         AND nullif(config->>'base_url','') IS NOT NULL
         AND nullif(config->>'encrypted_key','') IS NOT NULL
      FROM (SELECT document::jsonb AS config) parsed
    $$""",
    """CREATE INDEX IF NOT EXISTS rag_lexical_records_tokens ON rag_lexical_records
      USING gin (to_tsvector('simple', tokens))""",
    """CREATE OR REPLACE FUNCTION datetime(value text, modifier text DEFAULT NULL) RETURNS text
      LANGUAGE plpgsql STABLE SET TIME ZONE 'UTC' AS $$
      DECLARE result timestamptz;
      BEGIN
        result := CASE WHEN value = 'now' THEN CURRENT_TIMESTAMP ELSE value::timestamptz END;
        IF modifier IS NOT NULL THEN result := result + modifier::interval; END IF;
        RETURN to_char(result AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS');
      EXCEPTION WHEN invalid_datetime_format OR datetime_field_overflow THEN RETURN NULL; END
    $$""",
]


def install_model_sources(connection):
    # The view exposes revisions and hashes for peer checks. Config values stay in the protected table.
    connection.execute("""CREATE OR REPLACE VIEW avatar_model_sources WITH (security_barrier=true,security_invoker=false) AS
      SELECT u.id AS user_id,
        avatar_model_config_complete(e.config) OR pe.kind IS NOT NULL AS embedding_configured,
        coalesce('platform:'||pl.xmin::text,coalesce(m.source_xmin,m.xmin::text)) AS llm_row_version,
        coalesce('platform:'||pe.xmin::text,coalesce(e.source_xmin,e.xmin::text)) AS embedding_row_version,
        coalesce('platform:'||md5(pl.config),md5(m.model_config)) AS llm_checksum,
        coalesce('platform:'||md5(pe.config),md5(e.config)) AS embedding_checksum,
        coalesce('platform:'||pl.updated_at||':'||md5(pl.config),m.updated_at) AS llm_revision,
        coalesce('platform:'||pe.updated_at||':'||md5(pe.config),e.updated_at) AS embedding_revision,
        (CASE WHEN pl.kind IS NULL THEN '' ELSE 'platform:' END) ||
          encode(sha256(convert_to(coalesce(pl.config,m.model_config,'{}'),'UTF8')),'hex') AS llm_job_version,
        (CASE WHEN pe.kind IS NULL THEN '' ELSE 'platform:' END) ||
          encode(sha256(convert_to(coalesce(pe.config,e.config,'{}'),'UTF8')),'hex') AS embedding_job_version
      FROM users u
      LEFT JOIN avatar_user_data m ON m.user_id=u.id AND m.id=-9 AND m.record_kind='model_settings'
      LEFT JOIN avatar_user_data e ON e.user_id=u.id AND e.id=-10 AND e.record_kind='embedding_settings'
      LEFT JOIN platform_model_defaults pl ON pl.kind='llm'
        AND avatar_model_config_complete(pl.config) AND NOT avatar_model_config_complete(m.model_config)
      LEFT JOIN platform_model_defaults pe ON pe.kind='embedding'
        AND avatar_model_config_complete(pe.config) AND NOT avatar_model_config_complete(e.config)
    """)


def install_file_search_key(connection):
    row=connection.execute("""SELECT collname FROM pg_catalog.pg_collation
        WHERE collnamespace='pg_catalog'::regnamespace AND collprovider='i'
        AND collname IN ('unicode','und-x-icu') ORDER BY collname='unicode' DESC LIMIT 1""").fetchone()
    expression="replace(lower(value),'ß','ss')"
    if row:
        collation=f'pg_catalog."{row[0]}"'
        # Root-locale upper(lower()) matches folded text in uppercase except that dotless ı must stay distinct.
        expression=f"""CASE WHEN strpos(value,'ı')=0 THEN upper(lower(value COLLATE {collation}))
            ELSE (SELECT string_agg(upper(lower(part COLLATE {collation})),'ı' ORDER BY pos)
                FROM unnest(string_to_array(value,'ı')) WITH ORDINALITY AS parts(part,pos)) END"""
    connection.execute(f"""CREATE OR REPLACE FUNCTION avatar_file_search_key(value text) RETURNS text
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $body$ SELECT {expression} $body$""")
