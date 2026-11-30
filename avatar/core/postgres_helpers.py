"""SQLite-compatible scalar helpers needed by existing application queries."""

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
