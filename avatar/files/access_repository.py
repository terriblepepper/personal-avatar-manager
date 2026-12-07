"""Install Unicode file-name folding with the database's root collation."""
from avatar.core.schema_registry import SchemaRegistry
from psycopg import sql


def install_file_search(connection):
    collation = connection.execute("""SELECT collname FROM pg_catalog.pg_collation
        WHERE collnamespace='pg_catalog'::regnamespace AND collprovider='i'
        AND collname IN ('unicode','und-x-icu') ORDER BY collname='unicode' DESC LIMIT 1""").fetchone()
    expression = sql.SQL("replace(lower(value),'ß','ss')")
    if collation:
        # Fold ICU text without changing the distinct Turkish dotless letter.
        expression = sql.SQL("""CASE WHEN strpos(value,'ı')=0 THEN upper(lower(value COLLATE {collation}))
            ELSE (SELECT string_agg(upper(lower(part COLLATE {collation})),'ı' ORDER BY position)
                FROM unnest(string_to_array(value,'ı')) WITH ORDINALITY AS items(part, position)) END""").format(
            collation=sql.Identifier('pg_catalog', collation[0]),
        )
    SchemaRegistry.install_objects(connection, sql.SQL("""CREATE OR REPLACE FUNCTION avatar_file_search_key(value text) RETURNS text
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE SET search_path TO pg_catalog AS $body$
        SELECT {} $body$""").format(expression))
    SchemaRegistry.install_objects(connection, 'REVOKE EXECUTE ON FUNCTION avatar_file_search_key(text) FROM PUBLIC')
