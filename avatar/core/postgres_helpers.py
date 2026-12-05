"""PostgreSQL helpers for application queries."""

from psycopg import sql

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
    system_defaults = 'avatar_system_write_platform_model_defaults'
    defaults = system_defaults if connection.execute('SELECT to_regclass(%s)', (system_defaults,)).fetchone()[0] else 'platform_model_defaults'
    # The view exposes revisions and hashes for peer checks. Config values stay in the protected table.
    connection.execute(f"""CREATE OR REPLACE VIEW avatar_model_sources WITH (security_barrier=true,security_invoker=false) AS
      SELECT u.id AS user_id,
        avatar_model_config_complete(e.config) OR pe.kind IS NOT NULL AS embedding_configured,
        coalesce('platform:'||pl.xmin::text,coalesce(m.source_xmin,m.xmin::text)) AS llm_row_version,
        coalesce('platform:'||pe.xmin::text,coalesce(e.source_xmin,e.xmin::text)) AS embedding_row_version,
        coalesce('platform:'||md5(pl.config),md5(m.model_config)) AS llm_checksum,
        coalesce('platform:'||md5(pe.config),md5(e.config)) AS embedding_checksum,
        coalesce('platform:'||pl.updated_at||':'||md5(pl.config),m.updated_at) AS llm_revision,
        coalesce('platform:'||pe.updated_at||':'||md5(pe.config),e.updated_at) AS embedding_revision,
        (CASE WHEN pl.kind IS NULL THEN '' ELSE 'platform:' END) ||
          encode(sha256(convert_to(coalesce(pl.config,m.model_config,'{{}}'),'UTF8')),'hex') AS llm_job_version,
        (CASE WHEN pe.kind IS NULL THEN '' ELSE 'platform:' END) ||
          encode(sha256(convert_to(coalesce(pe.config,e.config,'{{}}'),'UTF8')),'hex') AS embedding_job_version
      FROM users u
      LEFT JOIN avatar_user_data m ON m.user_id=u.id AND m.id=-9 AND m.record_kind='model_settings'
      LEFT JOIN avatar_user_data e ON e.user_id=u.id AND e.id=-10 AND e.record_kind='embedding_settings'
      LEFT JOIN {defaults} pl ON pl.kind='llm'
        AND avatar_model_config_complete(pl.config) AND NOT avatar_model_config_complete(m.model_config)
      LEFT JOIN {defaults} pe ON pe.kind='embedding'
        AND avatar_model_config_complete(pe.config) AND NOT avatar_model_config_complete(e.config)
    """)


def install_embedding_status(connection):
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_embedding_configured(account text) RETURNS boolean
        LANGUAGE plpgsql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE
            owner_table regclass := avatar_storage_partition(account);
            configured boolean;
        BEGIN
            IF owner_table IS NULL THEN RETURN false; END IF;
            EXECUTE format($read$
                SELECT EXISTS(SELECT FROM %1$s WHERE record_kind='users' AND user_id=$1 AND id=-17)
                  AND (EXISTS(SELECT FROM %1$s WHERE record_kind='embedding_settings'
                          AND user_id=$1 AND id=-10 AND avatar_model_config_complete(config))
                   OR EXISTS(SELECT FROM platform_model_defaults
                             WHERE kind='embedding' AND avatar_model_config_complete(config)))
            $read$, owner_table) INTO configured USING account;
            RETURN configured;
        END
        $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_embedding_configured(text) FROM PUBLIC')


def install_profile_overview(connection):
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_own_profile_overview(account text)
        RETURNS TABLE(profile jsonb, agent jsonb, is_admin boolean, files_modified_at text,
                      embedding_configured boolean, history jsonb, calls jsonb, bindings jsonb, registration jsonb)
        LANGUAGE plpgsql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE owner_table regclass := avatar_storage_partition(account);
        BEGIN
            IF account='' OR (account IS DISTINCT FROM nullif(current_setting('avatar.user_id',true),'')
                              AND NOT avatar_wire_service_access()) THEN
                RAISE insufficient_privilege USING MESSAGE='Profile owner mismatch';
            END IF;
            IF owner_table IS NULL THEN
                RETURN QUERY SELECT NULL::jsonb,NULL::jsonb,false,''::text,false,
                    '[]'::jsonb,'[]'::jsonb,'[]'::jsonb,NULL::jsonb;
                RETURN;
            END IF;
            RETURN QUERY EXECUTE format($read$
                SELECT (SELECT to_jsonb(p) FROM (
                           SELECT user_id,profile_draft AS draft,last_modified_at,profile_status AS status,
                                  profile_reason AS reason,updated_at,acs_input,acs_document,reuse_signed_acs,id,record_kind
                           FROM %1$s WHERE user_id=$1 AND id=-14 AND record_kind='profile_records'
                       ) p),
                       (SELECT to_jsonb(a) FROM (
                           SELECT user_id,avatar_aic AS aic,avatar_certificate AS certificate,avatar_profile AS profile,
                                  last_modified_at,created_at,updated_at,acs_input,acs_document,
                                  avatar_identity_status AS identity_status
                           FROM %1$s WHERE user_id=$1 AND id=-16 AND record_kind='avatar_records'
                       ) a),
                       (SELECT auth_role IN ('admin','super_admin') FROM %1$s
                         WHERE user_id=$1 AND id=-17 AND record_kind='users'),
                       coalesce((SELECT updated_at FROM %1$s
                           WHERE user_id=$1 AND id=-5 AND record_kind='attachment_collections'),''),
                       avatar_embedding_configured($1),
                       coalesce((SELECT jsonb_agg(to_jsonb(s) ORDER BY s.submitted_at DESC) FROM (
                           SELECT user_id,submission_id AS id,submission_last_modified_at AS last_modified_at,
                                  submission_snapshot AS snapshot,submission_status AS status,submission_reason AS reason,
                                  submission_reviewer AS reviewer,submission_submitted_at AS submitted_at,
                                  submission_reviewed_at AS reviewed_at,submission_acs_input AS acs_input,
                                  submission_acs_document AS acs_document,submission_reuse_signed_acs AS reuse_signed_acs
                           FROM %1$s WHERE user_id=$1 AND record_kind='profile_submissions'
                       ) s),'[]'::jsonb),
                       coalesce((SELECT jsonb_agg(to_jsonb(c) - 'id' ORDER BY c.id DESC) FROM (
                           SELECT usage_row_id AS id,usage_provider AS provider,usage_model AS model,
                                  usage_document AS usage,created_at,usage_purpose AS purpose
                           FROM %1$s WHERE user_id=$1 AND record_kind='model_calls' ORDER BY usage_row_id DESC LIMIT 20
                       ) c),'[]'::jsonb),
                       coalesce((SELECT jsonb_agg(to_jsonb(b)) FROM (
                           SELECT auth_platform AS platform,auth_account_id AS account_id,created_at
                           FROM %1$s WHERE user_id=$1 AND record_kind='platform_bindings'
                       ) b),'[]'::jsonb),
                       (SELECT to_jsonb(job) FROM (
                           SELECT j.auth_registration_phase AS registration_phase,j.auth_error AS error,j.auth_status AS status
                           FROM %1$s j WHERE j.user_id=$1 AND j.record_kind='provision_jobs'
                             AND EXISTS(SELECT FROM %1$s s WHERE s.user_id=$1 AND s.record_kind='profile_submissions'
                                                        AND s.submission_id=j.auth_submission_id)
                           ORDER BY j.auth_updated_at DESC LIMIT 1
                       ) job)
            $read$, owner_table) USING account;
        END
        $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_own_profile_overview(text) FROM PUBLIC')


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
