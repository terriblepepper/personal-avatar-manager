"""Compose owner-defined PostgreSQL access policies and restricted projections."""
from avatar.core.schema_registry import SchemaProjectionPlan, SchemaRegistry
from psycopg import sql

from avatar.accounts import schema as accounts
from avatar.conversation import schema as conversation
from avatar.core.schema_access import RoutineAccess, install_schema_access, verify_schema_access
from avatar.files import schema as files
from avatar.knowledge import schema as knowledge
from avatar.models import schema as models
from avatar.profiles import schema as profiles
from avatar.profiles.identity_repository import verify_public_account_status
from avatar.protocols import schema as protocols
from avatar.rag import schema as rag
from avatar.runtime import ops_schema
from avatar.skills import schema as skills


_DOMAINS = (accounts, profiles, models, skills, files, rag, knowledge, conversation, protocols, ops_schema)
_ACCESS = tuple(item for domain in _DOMAINS for item in domain.ACCESS)
_METADATA = ('avatar_schema_version', 'data_migrations')
_ROUTINES = (
    RoutineAccess('avatar_account_exists(text)', runtime=True),
    RoutineAccess('avatar_account_status(text)', runtime=True),
    RoutineAccess('avatar_usernames(text[])', runtime=True),
    RoutineAccess('avatar_public_identity(text,boolean)', runtime=True),
    RoutineAccess('avatar_console_avatar_catalog(text)', runtime=True),
    RoutineAccess('avatar_public_acs(text,text)'),
    RoutineAccess('avatar_public_directory_page(text,integer,integer)', runtime=True),
    RoutineAccess('avatar_public_directory_catalog(boolean)', runtime=True),
    RoutineAccess('avatar_admin_profile_labels()'),
    RoutineAccess('avatar_admin_approved_profile(text)'),
    RoutineAccess('avatar_available_entity_port(bigint,bigint)', runtime=True),
    RoutineAccess('avatar_embedding_configured(text)', runtime=True),
    RoutineAccess('avatar_model_fences(text[])', runtime=True),
    RoutineAccess('avatar_platform_model_reference(text,text)', runtime=True),
    RoutineAccess('avatar_peer_metadata_allowed(text,boolean)', runtime=True),
    RoutineAccess('avatar_public_url()', runtime=True),
    RoutineAccess('avatar_web_app_hostname_taken(text,text)', runtime=True),
    RoutineAccess('avatar_audit_event_rows(text,boolean,pg_snapshot)', runtime=True),
    RoutineAccess('avatar_emit(text[])'),
    RoutineAccess('avatar_aip_live_delivery(bigint,text)', runtime=True),
    RoutineAccess('avatar_aip_retained_delivery(bigint,text)'),
    RoutineAccess('avatar_aip_task_terminal(text,bigint)'),
    RoutineAccess('avatar_approved_soul_style(text,text)', runtime=True),
    RoutineAccess('avatar_file_search_key(text)', runtime=True),
    RoutineAccess('avatar_run_file_versions(text,text)', runtime=True),
    RoutineAccess('avatar_run_material_versions(text,text)', runtime=True),
    RoutineAccess('avatar_run_folder_versions(text,text)', runtime=True),
    RoutineAccess('avatar_run_file_fences(text,text,text)', runtime=True),
    RoutineAccess('avatar_run_skill_fences(text)', runtime=True),
    RoutineAccess('avatar_run_owner_profile_version(text)', runtime=True),
    RoutineAccess('avatar_workspace_messages(text,text,bigint[],boolean)', runtime=True),
    RoutineAccess('avatar_profile_file_revision(text)', runtime=True),
    RoutineAccess('avatar_profile_recent_calls(text)', runtime=True),
    RoutineAccess('avatar_profile_admin_accounts()'),
    RoutineAccess('avatar_profile_admin_user_count()'),
    RoutineAccess('avatar_profile_provision_jobs()'),
    RoutineAccess('avatar_files_migration_state(text)'),
    RoutineAccess('avatar_models_migration_state(text)'),
    RoutineAccess('avatar_conversation_migration_state(text)'),
    RoutineAccess('avatar_migration_conversations(text)'),
    RoutineAccess('avatar_migration_child_chat(text[])'),
    RoutineAccess('avatar_migration_external_caller(text)'),
    RoutineAccess('avatar_skills_migration_state(text)'),
    RoutineAccess('avatar_review_souls()'),
    RoutineAccess('avatar_auth_profile_draft(text)'),
    RoutineAccess('avatar_profile_migration_state(text)'),
    RoutineAccess('avatar_transfer_placeholder_audit(text,text)'),
)


def _declare_native_projections(connection):
    from avatar.accounts.public_schema import install_account_projections
    from avatar.models.access_repository import install_model_projections
    from avatar.files.access_repository import install_file_search
    from avatar.files.run_source_repository import install_run_file_projections
    from avatar.profiles.run_source_repository import install_run_profile_projection
    from avatar.skills.run_source_repository import install_run_skill_projection
    from avatar.conversation.collaboration.access_repository import install_peer_retention_access
    from avatar.knowledge.style_projection import install_soul_review_access, install_style_projection
    from avatar.profiles.public_schema import install_profile_projections
    from avatar.profiles.hostname_repository import install_hostname_lookup
    from avatar.accounts.profile_projection_repository import install_account_profile_projections
    from avatar.conversation.account_migration_repository import install_conversation_migration_projections
    from avatar.conversation.file_workspace_repository import install_file_message_projection
    from avatar.files.profile_projection_repository import install_filename_profile_projections
    from avatar.knowledge.review_projection_repository import install_soul_review_projections
    from avatar.models.profile_projection_repository import install_model_profile_projections
    from avatar.profiles.account_migration_repository import install_profile_migration_projections
    from avatar.skills.account_migration_repository import install_skill_migration_projection

    install_account_projections(connection)
    install_model_projections(connection)
    install_file_search(connection)
    install_run_file_projections(connection)
    install_run_profile_projection(connection)
    install_run_skill_projection(connection)
    install_soul_review_access(connection)
    install_profile_projections(connection)
    install_hostname_lookup(connection)
    install_account_profile_projections(connection)
    install_file_message_projection(connection)
    install_filename_profile_projections(connection)
    install_model_profile_projections(connection)
    install_conversation_migration_projections(connection)
    install_soul_review_projections(connection)
    install_profile_migration_projections(connection)
    install_skill_migration_projection(connection)
    protocols.install_protocol_projections(connection)
    ops_schema.install_public_settings_projection(connection)
    install_peer_retention_access(connection)
    ops_schema.install_dispatch_outbox(connection, tuple(rule for domain in (accounts, profiles, conversation, rag, knowledge) for rule in domain.DISPATCH_TRIGGERS))
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_peer_metadata_allowed(target text, allow_pending boolean DEFAULT false)
        RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE actor text := NULLIF(current_setting('avatar.user_id',true),''); live_aic text;
        BEGIN
            IF session_user=current_user THEN RETURN true; END IF;
            IF to_regclass('avatar_rls_configuration') IS NOT NULL AND
                EXISTS (SELECT FROM avatar_rls_configuration WHERE service_role=session_user) THEN
                RETURN true;
            END IF;
            IF actor IS NULL OR target IS NULL THEN RETURN false; END IF;
            IF actor=target THEN RETURN true; END IF;
            SELECT a.aic INTO live_aic FROM avatar_public_identity(target,true) a
                WHERE a.identity_status='active' AND a.account_status='active';
            IF live_aic IS NOT NULL AND target=NULLIF(current_setting('avatar.model_user_id',true),'') THEN
                RETURN true;
            END IF;
            RETURN avatar_conversation_metadata_allowed(actor,target,live_aic,allow_pending);
        END
        $body$
    """).format(schema))
    SchemaRegistry.install_objects(connection, 'REVOKE EXECUTE ON FUNCTION avatar_peer_metadata_allowed(text,boolean) FROM PUBLIC')
    install_style_projection(connection)


def install_native_projections(connection):
    plan = SchemaProjectionPlan(connection)
    _declare_native_projections(plan)
    plan.install()
    return plan.statements


def install_target_security(connection, runtime_role, service_role):
    projections = install_native_projections(connection)
    install_schema_access(connection, runtime_role, service_role, access=_ACCESS, routines=_ROUTINES,
                          metadata=_METADATA, projections=projections)


def verify_target_security(connection, runtime_role, service_role):
    plan = SchemaProjectionPlan(connection)
    _declare_native_projections(plan)
    verify_public_account_status(connection)
    verify_schema_access(connection, runtime_role, service_role, access=_ACCESS, routines=_ROUTINES,
                         metadata=_METADATA, projections=plan.statements)
