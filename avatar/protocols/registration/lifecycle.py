"""Personal identity registration and certificate-maintenance adapter."""
import json

from avatar.core.config import public_url
from avatar.protocols.identity.acs import build_acs, endpoint_alt_names, resolve_input, same_endpoint_identity
from avatar.protocols.identity.acs import public_base_url as configured_base_url
from avatar.protocols.identity.errors import identity_error_detail
from avatar.protocols.identity.ontology import avatar_ontology_paths
from avatar.protocols.identity.web_app import resolve_web_app_url, web_app_host
from avatar.protocols.registration.direct import (
    DirectRegistrationRunner, active_input, direct_candidate, personal_input,
    require_profile, signed_input, verify_existing,
)
from avatar.protocols.registration.entity import EntityRegistrationRunner, staged_entity_metadata
from avatar.protocols.registration.maintenance import (
    RENEWAL_SCAN_SECONDS, maintain_entity, remove_retired_identity,
)
from avatar.protocols.transport.endpoints import entity_endpoint, entity_endpoints, entity_port_pool, preview_entity_urls


class RegistrationLifecycle:
    renewal_scan_seconds = RENEWAL_SCAN_SECONDS

    resolve_input = staticmethod(resolve_input)
    validate_acs_input = staticmethod(resolve_input)
    build_acs = staticmethod(build_acs)
    resolve_web_app_url = staticmethod(resolve_web_app_url)
    web_app_host = staticmethod(web_app_host)
    avatar_ontology_paths = staticmethod(avatar_ontology_paths)
    personal_input = staticmethod(personal_input)
    active_input = staticmethod(active_input)
    signed_input = staticmethod(signed_input)
    require_profile = staticmethod(require_profile)
    entity_endpoint = staticmethod(entity_endpoint)
    entity_endpoints = staticmethod(entity_endpoints)
    endpoint_alt_names = staticmethod(endpoint_alt_names)
    same_endpoint_identity = staticmethod(same_endpoint_identity)
    staged_entity_metadata = staticmethod(staged_entity_metadata)
    entity_port_pool = staticmethod(entity_port_pool)
    preview_entity_urls = staticmethod(preview_entity_urls)
    identity_error_detail = staticmethod(identity_error_detail)
    maintain_entity = staticmethod(maintain_entity)
    remove_retired_identity = staticmethod(remove_retired_identity)

    def __init__(self, database, provider=None, settings=None, *, setting=None):
        self.database = database
        self.provider = provider
        self.settings = settings or getattr(getattr(provider, 'runner', None), 'settings', None)
        self.setting = setting

    @property
    def mode(self):
        return getattr(self.provider, 'mode', '')

    def direct_runner(self, settings=None):
        return DirectRegistrationRunner(settings or self.settings, self.database)

    def entity_runner(self, settings=None):
        return EntityRegistrationRunner(settings or self.settings, self.database)

    async def run_entity_registration(self, user_id, profile, previous, *, acs_input, web_app_url):
        options = {'acs_input': acs_input, 'web_app_url': web_app_url} if self.mode == 'acps-direct' else {}
        return await self.provider.provision(user_id, profile, previous, **options)

    async def verify_existing(self, user_id, previous):
        return await verify_existing(self.settings, user_id, previous)

    def ensure_registration_candidate(self, user_id, profile, acs_input, *, web_app_url):
        return direct_candidate(self.settings, user_id, profile, acs_input,
                                database=self.database, web_app_url=web_app_url)

    async def maintain_entity_cert(self, user_id, aic, operation):
        return await self.maintain_entity(self.settings, user_id, aic, operation)

    def cleanup_retired_identity(self, user_id):
        return self.remove_retired_identity(self.settings.data_dir, user_id)

    def public_base_url(self, db=None, *, fallback=None):
        if db is not None:
            return configured_base_url(db, fallback=fallback)
        value = self.setting('public_url') if self.setting is not None else None
        return (json.loads(value) if value else '') or (public_url() if fallback is None else fallback)

    def build_acs_document(self, content, user_id, aic):
        return self.build_acs(content, user_id, self.public_base_url(), aic)
