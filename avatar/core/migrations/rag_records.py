"""Move lexical and vector data into account partitions."""

from avatar.core.migrations import rag_record_types as rag
from avatar.core.migrations.auth_record_types import IDENTITY_INDEX
from avatar.core.migrations.user_data import PARENT, _copy_records, _install_views, _shape_constraint
from avatar.core.schema.performance import first_migration


def migrate_filename_revisions(connection):
    if not first_migration(connection, 'file-rag-filename-revisions-v1'):
        return
    # Old revisions omitted the filename. Use the name that was actually embedded.
    connection.execute("""UPDATE rag_publications p SET revision=p.revision||':'||
        encode(sha256(convert_to(v.metadata->>'filename', 'UTF8')), 'hex')
        FROM rag_vector_records v WHERE length(p.revision)=64 AND v.user_id=p.user_id
        AND v.collection=p.collection AND v.record_id=(p.record_ids::jsonb->>0)
        AND v.metadata->>'filename' IS NOT NULL""")
    connection.execute("""UPDATE file_rag_documents d SET revision=p.revision FROM rag_publications p
        JOIN (SELECT 'profile' AS source,id,user_id,filename FROM attachments
              UNION ALL SELECT 'chat',id,user_id,filename FROM chat_files) f
            ON (f.source,f.id,f.user_id)=(p.source,p.file_id,p.user_id)
        WHERE p.id=d.active_publication AND length(d.revision)=64
        AND p.revision=d.revision||':'||encode(sha256(convert_to(f.filename,'UTF8')),'hex')""")
    connection.execute("""UPDATE file_rag_documents SET status='queued',error='',generation=generation+1
        WHERE status='ready' AND length(revision)=64""")


LEGACY_LEXICAL = """CREATE TABLE IF NOT EXISTS rag_lexical_records(
      user_id TEXT NOT NULL,collection TEXT NOT NULL,record_id TEXT NOT NULL,
      file_id TEXT NOT NULL,source TEXT NOT NULL,text TEXT NOT NULL,metadata TEXT NOT NULL,tokens TEXT NOT NULL,
      UNIQUE(user_id,collection,record_id))"""


def rag_records_migrated(connection):
    return connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (rag.MIGRATION,)).fetchone() is not None


def install_rag_records(connection):
    if not rag_records_migrated(connection):
        connection.execute(LEGACY_LEXICAL)
        check = rag.VECTOR_CHECK.replace('rag_embedding', 'embedding')
        connection.execute(f"""
            CREATE TABLE IF NOT EXISTS {rag.VECTORS}(
                user_id text NOT NULL REFERENCES {IDENTITY_INDEX}(id) ON DELETE CASCADE,
                collection text NOT NULL,
                record_id text NOT NULL,
                document text NOT NULL,
                metadata jsonb NOT NULL,
                embedding real[] NOT NULL CHECK ({check}),
                PRIMARY KEY(user_id,collection,record_id)
            )
        """)
        if first_migration(connection, rag.MIGRATION):
            _migrate(connection)
    migrate_filename_revisions(connection)


def _migrate(connection):
    connection.execute(f"LOCK TABLE {PARENT},{rag.LEXICAL},{rag.VECTORS} IN ACCESS EXCLUSIVE MODE")
    columns = ','.join(f'ADD COLUMN {name} {kind}' for name, kind in rag.FIELDS.items())
    shape = _shape_constraint(account_records=True, identity_records=True, wire_records=True,
                              auth_records=True, aip_records=True, everos_records=True, rag_records=True)
    connection.execute(f"""ALTER TABLE {PARENT} {columns},
        ADD COLUMN rag_vector_owner_id text GENERATED ALWAYS AS
            (CASE WHEN record_kind='{rag.VECTORS}' THEN user_id END) STORED REFERENCES {IDENTITY_INDEX}(id) ON DELETE CASCADE,
        DROP CONSTRAINT avatar_user_record_shape, ADD CONSTRAINT avatar_user_record_shape CHECK ({shape})""")
    for table, (identifier, fields, _, _) in rag.RECORDS.items():
        _copy_records(connection, table, 'user_id', tuple(fields.split()), identifier)
        connection.execute(f'DROP TABLE {table}')
    _install_views(connection, rag.RECORDS)
    connection.execute(f"CREATE INDEX rag_vector_owner_fk ON {PARENT}(rag_vector_owner_id) WHERE rag_vector_owner_id IS NOT NULL")
    connection.execute(f"""CREATE INDEX rag_lexical_records_tokens ON {PARENT}
        USING gin (to_tsvector('simple',rag_tokens)) WHERE record_kind='{rag.LEXICAL}'""")
