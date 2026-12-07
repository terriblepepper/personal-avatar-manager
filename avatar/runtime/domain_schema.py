"""Compose the registered PostgreSQL domain schemas."""
from avatar.core.schema_registry import SchemaRegistry


def domain_schema_registry():
    from avatar.accounts.schema import SCHEMA as accounts
    from avatar.conversation.schema import SCHEMA as conversation
    from avatar.files.schema import SCHEMA as files
    from avatar.knowledge.schema import SCHEMA as knowledge
    from avatar.models.schema import SCHEMA as models
    from avatar.profiles.schema import SCHEMA as profiles
    from avatar.protocols.schema import SCHEMA as protocols
    from avatar.rag.schema import SCHEMA as rag
    from avatar.runtime.ops_schema import SCHEMA as runtime
    from avatar.skills.schema import SCHEMA as skills

    return SchemaRegistry(accounts, profiles, models, skills, files, rag, knowledge,
                          conversation, protocols, runtime)


def install_domain_schema(connection):
    domain_schema_registry().install(connection)
