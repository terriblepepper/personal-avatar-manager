# 模块说明：分身业务服务：协调草稿、审核快照、后台任务和分身生效数据，路由层负责调用者权限。
import json
import uuid
from contextlib import nullcontext
from time import perf_counter
from fastapi import HTTPException
from avatar.accounts.repository import AccountRepository
from avatar.accounts.roles import ADMIN_ROLES
from avatar.core.database_access import database_access
from avatar.core.db import dump, event, now
from avatar.contracts.db import AccountScope, PublicReadScope, ServiceScope
from avatar.core.performance import measure, record_duration
from avatar.profiles.schemas import Profile
from avatar.profiles.repository import ProfileRepository
from avatar.profiles.attachments_repository import remove_attachment_references
from avatar.files.library.attachments import AttachmentService
from avatar.contracts.profile_fields import catalog as profile_field_catalog, public_profile, FIXED_PUBLIC_FIELDS
from avatar.profiles.data_dictionaries import DataDictionaries
from avatar.contracts.registration import RegistrationFailure
from avatar.core.revisions import next_modified_at
from avatar.models.model_settings import ModelSettingsService
from avatar.profiles.identity import save_identity
from avatar.profiles.identity_repository import IdentityRepository
from avatar.profiles.hostname_repository import ReservedIdentityHostnames


# 职责：协调个人资料、审核、任务、分身和平台设置业务。
# 输入：注入数据库、注册适配器和密钥保险库，路由层负责调用者身份与管理员权限检查。
# 结果与约束：草稿与审核快照、当前生效分身分离；通过事务维护状态，返回配置时隐藏凭据。
class AvatarService:
    # 职责：保存服务所需的数据库、注册器和密钥管理器。
    # 输入：database 为存储接口，provider 为注册适配器，vault 为 SecretVault。
    # 结果与约束：仅组合依赖，不触发注册或模型调用。
    def __init__(self, database, provider, vault, model_changed, *, identity_registration, system_settings, dependent_owners, refresh_index, register_file, drop_files, refresh_file, detach_source_attachments, knowledge_original_locations):
        self.database, self.provider = database, provider
        self.vault = vault
        self.identity_registration = identity_registration
        self.system_settings = system_settings
        self.data_dictionaries = DataDictionaries(database, system_settings)
        self.attachments = AttachmentService(
            database, avatar_revision=ProfileRepository.avatar_revision, avatar_aic=ProfileRepository.avatar_aic,
            public_avatar_owner=ProfileRepository.public_avatar_owner,
            remove_profile_references=remove_attachment_references, refresh_index=refresh_index,
            register_file=register_file, drop_files=drop_files, refresh_file=refresh_file,
            detach_source_attachments=detach_source_attachments, knowledge_original_locations=knowledge_original_locations,
        )
        self.models = ModelSettingsService(database, vault, model_changed, dependent_owners=dependent_owners)

    def _read_owner(self, user_id, db=None):
        if db is not None:
            return nullcontext(db)
        scope = ServiceScope('Read scoped profile for internal service') if database_access()[1] else AccountScope(user_id)
        return self.database.read(scope, repeatable_read=True)

    # 职责：判断个人 ACS 是否采用本体继承的正式模式。
    # 输入：user_id 可指定既有正式分身账户。
    # 结果与约束：正式派生注册器或既有正式 AIC 均启用继承；不依据浏览器声明改变正式技能。
    def inherited_acs(self, user_id=None, db=None):
        if getattr(self.provider,'mode','demo')=='acps-direct':return False
        if user_id:
            with self._read_owner(user_id, db) as db:
                row = ProfileRepository.avatar_aic(db, user_id)
            return bool(row and not row['aic'].startswith('DEMO-'))
        return False

    def personal_acs(self,stored,profile):
        if getattr(self.provider,'mode','demo')=='acps-direct':
            return self.identity_registration.personal_input(stored,profile)
        return self.identity_registration.resolve_input(stored,profile)

    def deployment_acs(self, document, user_id, db, *, allocate=True, required=False):
        """草稿即保留固定端口；正式监听仍须审核和证书核验。"""
        settings=getattr(getattr(self.provider,'runner',None),'settings',None)
        if getattr(self.provider,'mode','demo')!='acps-direct' or settings is None:
            return document
        try:
            endpoint = self.identity_registration.entity_endpoint(
                settings, user_id, db=db, allocate=allocate, required=required,
            )
        except RegistrationFailure as exc:
            raise HTTPException(409, str(exc)) from None
        document={**document,'endPoints':[endpoint] if endpoint else []}
        document['entityMeta']={**document.get('entityMeta',{}),'environment':'1.0.0'}
        if endpoint:
            names = self.identity_registration.endpoint_alt_names([endpoint['url']])
            document['certificate']={**document['certificate'],'altNames':names}
        return document

    def _web_app_url(self, db, user_id, content, name):
        if getattr(self.provider, 'mode', 'demo') != 'acps-direct':
            return None, '', ''
        settings = self.provider.runner.settings
        template = settings.web_app_base_domain
        url, error = self.identity_registration.resolve_web_app_url(
            template, name, content.web_app_url_prefix,
            ReservedIdentityHostnames(db, user_id),
        )
        return url, error, template

    def _draft_acs(self, db, user_id, record, agent):
        profile = dict(record) if record else {}
        draft = json.loads(profile.get('draft','{}'))
        # 当前公开策略覆盖历史私密标记，仅规范化返回副本，不篡改旧草稿及审核记录。
        draft['visibility'] = {**draft.get('visibility',{}), **{key:'public' for key in FIXED_PUBLIC_FIELDS}}
        content = self.personal_acs(json.loads(profile.get('acs_input','{}')),draft)
        document = json.loads(profile.get('acs_document','{}'))
        url, url_error, template = self._web_app_url(db, user_id, content, draft.get('name', ''))
        if not document:
            document = self.identity_registration.build_acs(content,user_id,self.identity_registration.public_base_url(db),agent['aic'] if agent else '',
                                 profile.get('updated_at'),web_app_url=url)
        if url is not None:
            if url:
                document['webAppUrl'] = url
            else:
                document.pop('webAppUrl', None)
        errors = content.errors()
        if url_error:
            errors.append(url_error)
        if record:
            try:
                document=self.deployment_acs(document,user_id,db,allocate=False)
            except HTTPException as exc:
                errors.append(str(exc.detail))
        return draft,content,document,{'valid':not errors,'errors':errors,
                                       'web_app_url_error': url_error, 'web_app_url_template': template}

    # 职责：汇总本人资料、分身、申请记录、事件和模型用量。
    # 输入：user_id 必须由已授权调用方提供。
    # 结果与约束：返回前端个人中心数据，隐藏 Key；上次修改时间直接读取资料日期，不受审核状态改变影响。
    def overview(self, user_id, *, access_scope="full", db=None):
        with self._read_owner(user_id, db) as db:
            with measure('profile_overview'):
                base = ProfileRepository.owner_overview(db, user_id)
            p, agent, history = base['profile'], base['agent'], base['history']
            reviewers = list({row['reviewer'] for row in history if row['reviewer']})
            names = AccountRepository.usernames(db, reviewers)
            for row in history:
                row['reviewer_name'] = names.get(row['reviewer'])
            admin = access_scope == 'full' and bool(base['is_admin'])
            with measure('profile_audit'):
                events = ProfileRepository.recent_events(db, user_id, admin)
            calls, bindings = base['calls'], base['bindings']
            embedding_configured = base['embedding_configured']
            with measure('profile_models'):
                model_settings = self.models.get(user_id, db)
            with measure('profile_attachments'):
                files = self.attachments.inventory(user_id, db=db)
            by_id = {item['id']: item for item in files}
            files_modified_at = base['files_modified_at']
            with measure('profile_acs'):
                draft,content,document,validation=self._draft_acs(db,user_id,p,agent)
            job = base['registration']
        assemble_started = perf_counter()
        profile = dict(p) if p else {"draft": "{}", "last_modified_at": "", "status": "draft", "reason": ""}
        profile['registration'] = dict(job) if job else None
        profile["draft"] = draft
        profile["model_config"] = model_settings['model_config']
        stored_input = json.loads(profile.get('acs_input', '{}'))
        profile['acs_input'] = content.model_dump()
        profile['acs_generated_description']=self.personal_acs({},profile['draft']).description
        profile['acs_online']=bool(agent and agent['identity_status']=='active')
        profile['acs_active_document']=json.loads(agent['acs_document']) if profile['acs_online'] else None
        profile['acs_active_input']=None
        if profile['acs_online']:
            active = json.loads(agent['acs_input']) or content.model_dump()
            profile['acs_active_input'] = self.identity_registration.signed_input(active,profile['acs_active_document'] or {})
        profile['acs_editing'] = bool(profile['acs_online'] and profile['status']!='active' and
            (profile.get('reuse_signed_acs')==0 or (profile.get('reuse_signed_acs') is None and
             profile['acs_active_input'].get('name')!=content.name and stored_input.get('name'))))
        inherited = bool(agent and getattr(self.provider,'mode','demo')!='acps-direct' and not agent['aic'].startswith('DEMO-'))
        visible_input = profile['acs_active_input'] if profile['acs_online'] and not profile['acs_editing'] else profile['acs_input']
        if visible_input and visible_input.get('name') and not inherited:
            profile['draft']['avatar_name'] = visible_input['name']
            if not profile['acs_editing']:
                profile['acs_input']['name'] = visible_input['name']
        if profile['acs_active_document']:
            profile['acs_active_document']['entityMeta']={**profile['acs_active_document'].get('entityMeta',{}),'environment':'1.0.0'}
            profile['acs_active_document']['active']=True
        profile['acs_document'] = document
        profile['acs_direct'] = getattr(self.provider,'mode','demo')=='acps-direct'
        if inherited:
            paths = self.identity_registration.avatar_ontology_paths(self.database.data_dir)
            path = paths.acs
            try:
                template = json.loads(path.read_text())
            except (OSError, ValueError):
                template = {}
            formal = json.loads(agent['acs_document']) if agent and not agent['aic'].startswith('DEMO-') else {}
            profile['acs_inheritance'] = {'enabled': True, 'document': formal or template, 'registered': bool(formal)}
        profile['attachments'] = self.attachments.resolve_refs(by_id, profile['draft'].get('attachments', []))
        profile['files'] = files
        profile['acs_validation'] = validation
        agent_view = self.decode_agent(agent)
        if agent_view is not None:
            agent_view.update(model_config=model_settings['model_config'], attachments=profile['files'])
        overview = {"profile": profile, "agent": agent_view, 'model_settings':model_settings,'embedding_configured':embedding_configured,
                "files":profile['files'],"files_modified_at":files_modified_at,
                "history": [self._submission(s, by_id=by_id) for s in history],
                "events": [dict(e) for e in events],
                "model_calls": [{**dict(c), "usage": json.loads(c["usage"])} for c in calls],
                'platform_bindings':[dict(r) for r in bindings]}
        record_duration('profile_assembly', perf_counter() - assemble_started)
        return overview

    # 职责：按 AIC 查询分身可公开资料。
    # 输入：aic 为目标分身身份。
    # 结果与约束：返回 AIC 与经过逐字段隐私过滤的资料；不存在返回 404，不暴露 Key、私密字段或会话历史。
    def public_avatar(self, aic, *, db=None):
        with (nullcontext(db) if db is not None else self.database.read(PublicReadScope())) as db:
            row = ProfileRepository.public_profile(db, aic)
            if not row:raise HTTPException(404, "分身不存在")
            files=self.attachments.public_context(row['user_id'],db=db,target_aic=aic)
        visible=public_profile(json.loads(row['profile']))
        visible['attachments']=[{**item,'download_url':'/api/avatars/'+aic+'/attachments/'+item['id']} for item in files]
        return {'aic':aic,'profile':visible}

    # 职责：解析数据库分身记录，排除旧模型配置副本。
    # 输入：row 为可选 SQLite Row。
    # 结果与约束：存在时返回证书和资料字典；不存在返回 None；当前模型配置由账户设置服务另行读取。
    @staticmethod
    def decode_agent(row):
        if not row:
            return None
        data=dict(row)
        data.pop('model_config',None)
        return {**data, "certificate": json.loads(row["certificate"]), "profile": json.loads(row["profile"]),
                "acs_input": json.loads(row["acs_input"]), "acs_document": json.loads(row["acs_document"])}

    # 职责：解析审核快照并脱敏模型配置。
    # 输入：row 为提交记录，包含 snapshot JSON 与审核元数据。
    # 结果与约束：返回适合前端展示的字典，保留审核元数据，不返回 API Key 明文或密文。
    @staticmethod
    def decode_submission(row):
        data=dict(row)
        data.pop('model_config',None)
        return {**data, "snapshot": json.loads(row["snapshot"]),
                "acs_input": json.loads(row["acs_input"]), "acs_document": json.loads(row["acs_document"])}

    # 职责：保存本人资料草稿。
    # 输入：user 为当前账户，request 含资料日期及 Profile。
    # 结果与约束：检查状态及修改日期，允许本人选择资料身份；姓名和分身名称固定公开且文字可编辑，既有学号不自动合并；加密 Key 后更新草稿，返回最新概览。
    def profile_fields(self):
        return profile_field_catalog({'teacher_team': self.data_dictionaries.enabled_options('teacher_team')})

    def save_draft(self, user, request):
        enabled_teams = (
            self.data_dictionaries.enabled_options('teacher_team')
            if request.profile.person_type == 'teacher' and request.profile.teacher_team
            else ()
        )
        # 固定端口池跨账户分配，需要与其他分配者串行。
        lock_key = 'profiles:entity-reservations' if getattr(self.provider, 'mode', 'demo') == 'acps-direct' else None
        with self.database.write(AccountScope(user['id']), advisory_lock_key=lock_key) as db:
            p = ProfileRepository.draft(db, user["id"])
            if not p:
                raise HTTPException(409, "账户资料尚未初始化，请联系管理员")
            if p["status"] in ("pending", "updating", "creating", "failed"):
                raise HTTPException(409, "当前申请正在处理，请等待审核或重试结果")
            if p["last_modified_at"] != request.last_modified_at:
                raise HTTPException(409, "资料已变更，请刷新后重新编辑")
            profile = request.profile
            if profile.attachments:
                raise HTTPException(422,'资料文件请在侧栏独立保存，无需提交资料审核')
            # 即使请求省略 visibility，保存的姓名和分身名称也明确标为公开；不限制文字编辑。
            profile.visibility.update({key: 'public' for key in FIXED_PUBLIC_FIELDS})
            save_identity(db, user, profile)
            saved = json.loads(p['draft'])
            agent = self.decode_agent(ProfileRepository.avatar(db, user["id"]))
            if profile.person_type == 'teacher' and profile.teacher_team:
                preserved = {
                    val for val in (
                        saved.get('teacher_team'),
                        (agent['profile'] if agent else {}).get('teacher_team'),
                    ) if isinstance(val, str) and val
                }
                self.data_dictionaries.validate_teacher_team(profile.teacher_team, enabled_teams, preserved=preserved)
            previous = self.personal_acs(json.loads(p['acs_input']), saved)
            fields = request.acs_input.model_dump() if request.acs_input else previous.model_dump()
            baseline = saved.get('avatar_name') or previous.name
            name = profile.avatar_name if 'avatar_name' in profile.model_fields_set else saved.get('avatar_name','')
            if request.acs_input and request.acs_input.name not in (baseline,name):
                if name and name!=baseline:
                    raise HTTPException(422,'同一草稿的分身名称与 ACS 名称不一致，请刷新后重试')
                name = request.acs_input.name
            fields['name'] = name
            content = self.personal_acs(fields, profile.model_dump())
            profile.avatar_name = content.name
            url, url_error, _ = self._web_app_url(db, user['id'], content, profile.name)
            if url_error and content.web_app_url_prefix is not None:
                raise HTTPException(422, url_error)
            reuse = None
            if agent and agent['identity_status']=='active' and getattr(self.provider,'mode','demo')=='acps-direct':
                active = self.identity_registration.active_input(agent)
                if request.acs_edit and request.acs_input is not None:
                    reuse = int(content.model_copy(update={'web_app_url_prefix': active.web_app_url_prefix}) == active
                                and self.identity_registration.web_app_host(url) == self.identity_registration.web_app_host(agent['acs_document'].get('webAppUrl')))
                else:
                    original = self.personal_acs(previous.model_dump(),profile.model_dump())
                    if request.acs_input is not None and content != original.model_copy(update={'name':content.name}):
                        raise HTTPException(409,'上线 ACS 默认只读，请先点击修改')
                    # 已保存的 ACS 修改可稍后提交；锁定的表单不因改姓名或组织而意外换证。
                    reuse = p['reuse_signed_acs'] if p['status']!='active' else 1
                    if reuse is None:reuse = int(previous == active)
                    if content.name != active.name:reuse = 0
            modified = next_modified_at(p['last_modified_at'])
            document = self.identity_registration.build_acs(content, user['id'], self.identity_registration.public_base_url(db), agent['aic'] if agent else '', modified,
                                 web_app_url=url)
            document=self.deployment_acs(document,user['id'],db)
            if reuse and request.acs_edit and request.acs_input is not None:
                reuse = int(self.identity_registration.same_endpoint_identity(document, agent['acs_document']))
            ProfileRepository.save_draft(db, user['id'], dump(profile.model_dump(exclude={'attachments'})),
                                         dump(content.model_dump()), dump(agent['acs_document'] if reuse else document),
                                         reuse, modified)
            event(db, user["id"], user["username"], "保存资料草稿", actor_id=user['id'])
        return self.overview(user["id"], access_scope=user.get("access_scope", "full"))

    # 职责：将当前修改日期对应资料生成不可变审核申请。
    # 输入：user 为当前激活账户，last_modified_at 为前端读取的资料日期。
    # 结果与约束：校验日期、状态和完整性；申请使用随机 ID，提交不改变资料日期，重复或并发提交仍受状态约束。
    def submit(self, user, last_modified_at):
        if user["account_status"] != "active":
            raise HTTPException(403, "当前账户无法提交分身申请")
        # 固定端口池跨账户分配，需要与其他分配者串行。
        lock_key = 'profiles:entity-reservations' if getattr(self.provider, 'mode', 'demo') == 'acps-direct' else None
        with self.database.write(AccountScope(user['id']), advisory_lock_key=lock_key) as db:
            p = ProfileRepository.draft(db, user["id"])
            if not p:
                raise HTTPException(403, "管理员不能申请分身")
            if p["status"] not in ("draft", "rejected") or p["last_modified_at"] != last_modified_at:
                raise HTTPException(409, "资料状态或修改时间已变化，请刷新")
            draft = json.loads(p['draft'])
            draft['visibility'] = {**draft.get('visibility', {}), **{key: 'public' for key in FIXED_PUBLIC_FIELDS}}
            validated = Profile(**draft)
            content = self.personal_acs(json.loads(p['acs_input']), draft)
            validated.avatar_name = content.name
            validated.validate_submission()
            if getattr(self.provider,'mode','demo')=='acps-direct':
                self.identity_registration.require_profile(validated.model_dump())
            if content.errors() and not self.inherited_acs(user['id'], db):
                raise HTTPException(422, '；'.join(content.errors()))
            current = ProfileRepository.avatar(db, user["id"])
            reuse = p['reuse_signed_acs'] if current and current['identity_status']=='active' else None
            submitted_input=content.model_dump()
            if reuse:
                document=json.loads(current['acs_document'])
                submitted_input=self.identity_registration.signed_input(json.loads(current['acs_input']),document)
                validated.avatar_name=submitted_input.get('name') or validated.avatar_name
            else:
                url, url_error, _ = self._web_app_url(db, user['id'], content, validated.name)
                if url_error:
                    raise HTTPException(422, url_error)
                document = self.identity_registration.build_acs(content, user['id'], self.identity_registration.public_base_url(db), current['aic'] if current else '',
                                     web_app_url=url)
                document = self.deployment_acs(document, user['id'], db, required=True)
            ProfileRepository.insert_submission(db, str(uuid.uuid4()), user['id'], p['last_modified_at'],
                                                dump(validated.model_dump(exclude={'attachments'})),
                                                dump(submitted_input), dump(document), reuse)
            ProfileRepository.mark_submitted(db, user['id'], 'updating' if current else 'pending', dump(document))
            event(db, user["id"], user["username"], "提交更新审核" if current else "提交创建审核", f"资料修改于 {p['last_modified_at']}", actor_id=user['id'])
        return self.overview(user["id"], access_scope=user.get("access_scope", "full"))

    # 职责：审核一条待处理分身资料快照。
    # 输入：user 为管理员，submission_id 为申请，decision 为通过或驳回及原因。
    # 结果与约束：拒绝重复审核；通过时同事务写入 queued 任务，驳回时保留原分身；返回申请状态，权限由路由保证。
    def review(self, user, submission_id, decision,db=None):
        reason = decision.reason.strip()
        if not decision.approve and not reason:
            raise HTTPException(422, "驳回时必须填写原因")
        with (nullcontext(db) if db is not None else self.database.write(ServiceScope('Review avatar application'))) as db:
            s = ProfileRepository.submission(db, submission_id, lock=True)
            if not s:
                raise HTTPException(404, "申请不存在")
            if s["status"] != "pending":
                raise HTTPException(409, "该申请已审核")
            if decision.approve:
                content = self.personal_acs(json.loads(s['acs_input']), json.loads(s['snapshot']))
                if content.errors() and not self.inherited_acs(s['user_id'], db):
                    raise HTTPException(422, '；'.join(content.errors()))

            status = "approved" if decision.approve else "rejected"
            ProfileRepository.review_submission(db, submission_id, user['id'], status, reason)
            ProfileRepository.set_draft_status(db, s['user_id'], 'creating' if decision.approve else 'rejected', reason)
            if decision.approve:
                AccountRepository.enqueue_provisioning(db, str(uuid.uuid4()), submission_id, s['user_id'])
            event(db, s["user_id"], user["username"], "审核通过" if decision.approve else "审核驳回", reason, actor_id=user['id'])
        return {"status": status}

    # 职责：将等待中或失败的创建与更新任务重新加入队列。
    # 输入：user 为管理员，job_id 指定任务。
    # 结果与约束：仅 waiting/failed 任务可手动检查或重试，清理错误、同步资料状态为 creating 并记录事件；不直接调用注册器。
    def retry(self, user, job_id):
        with self.database.write(ServiceScope('Retry avatar provisioning')) as db:
            job = AccountRepository.provision_job(db, job_id, lock=True)
            if not job:
                raise HTTPException(404, "任务不存在")
            if job["status"] not in ("failed", "waiting"):
                raise HTTPException(409, "只能刷新等待中的任务或重试失败任务")
            AccountRepository.retry_provisioning(db, job_id, job['user_id'])
            ProfileRepository.mark_retry(db, job['user_id'], job['submission_id'])
            event(db, job["user_id"], user["username"], "重试创建任务", actor_id=user['id'])
        return {"status": "queued"}

    # 职责：调用注册适配器更新指定分身证书。
    # 输入：user 为管理员，user_id 为分身所有人，路由负责授权。
    # 结果与约束：保存更新后的证书和事件并返回证书；Demo 元数据可同步续期；正式证书拒绝此同步接口，必须使用独立配置的 wit 工具。
    def renew(self, user, user_id):
        with self.database.write(ServiceScope('Renew demo avatar certificate')) as db:
            AccountRepository.lock_oidc_account(db, user_id)
            row = ProfileRepository.avatar(db, user_id)
            if not row:
                raise HTTPException(404, "分身不存在")
            if ProfileRepository.identity_job_active(db, user_id):
                raise HTTPException(409, '分身身份维护中，请等待任务完成')
            certificate = self.provider.renew(json.loads(row["certificate"]))
            IdentityRepository.replace_avatar(db, row, row['aic'], certificate,
                                              json.loads(row['acs_document']), row['identity_status'])
            event(db, user_id, user["username"], "更新演示证书", f"证书代次 {certificate['generation']}", actor_id=user['id'])
        return certificate

    # 职责：持久化管理员填写的平台服务 URL 设置。
    # 输入：user 为管理员，settings 为经过格式校验的 PlatformSettings。
    # 结果与约束：按键更新 settings 表并记录事件，返回配置；保存 URL 不代表已启用真实注册或 ACPS 通信。
    def save_settings(self, user, settings):
        with self.database.write(ServiceScope('Save platform URL settings'),
                                 advisory_lock_key='profiles:entity-reservations') as db:
            self.system_settings.save_settings_in(db, {key: dump(value) for key, value in settings.model_dump().items()})
            event(db, user["id"], user["username"], "更新平台 URL 配置", actor_id=user['id'])
        return settings.model_dump()

    # 职责：生成本人当前未保存 ACS 表单的校验预览。
    # 输入：user 为已认证账户，request 包含 ACS 内容与当前资料修改日期。
    # 结果与约束：修改日期变化返回 409，无写入、注册或模型调用；返回完整候选及可展示必填错误。
    def preview_acs(self, user, request):
        with self._read_owner(user['id']) as db:
            profile = ProfileRepository.draft(db, user['id'])
            if not profile or profile['last_modified_at'] != request.last_modified_at:
                raise HTTPException(409, '资料已变更，请刷新后重新预览')
            agent = ProfileRepository.avatar_aic(db, user['id'])
            values = json.loads(profile['draft'])
            if request.profile_name is not None:
                values['name'] = request.profile_name.strip()
            if request.name_visibility is not None:
                values['visibility'] = {**values.get('visibility', {}), 'name': request.name_visibility}
            for key in ('avatar_name','bio','organization'):
                value=getattr(request,'profile_'+key)
                if value is not None:values[key]=value.strip()
            for key in ('bio','organization'):
                value=getattr(request,key+'_visibility')
                if value is not None:values['visibility']={**values.get('visibility',{}),key:value}
            content = self.personal_acs(request.acs_input.model_dump(), values)
            url, url_error, template = self._web_app_url(db, user['id'], content, values.get('name', ''))
            document = self.identity_registration.build_acs(content, user['id'], self.identity_registration.public_base_url(db), agent['aic'] if agent else '',
                                 web_app_url=url)
            document=self.deployment_acs(document,user['id'],db,allocate=False)
        errors = content.errors()
        if url_error:
            errors.append(url_error)
        return {'document': document,'generated_description':self.personal_acs({},values).description,
                'validation': {'valid': not errors, 'errors': errors, 'web_app_url_error': url_error,
                               'web_app_url_template': template},
                'mode': getattr(self.provider, 'mode', 'demo')}

    # 职责：获取本人已保存草稿或已生效分身的 ACS，供预览和下载。
    # 输入：user 为已认证账户，source 为 draft 或 approved。
    # 结果与约束：不按外部 user_id 获取其他人的内容；旧分身无文档时提示提交更新，不临时公开或改写正式 ACS。
    def saved_acs(self, user, source, *, db=None):
        with self._read_owner(user['id'], db) as db:
            if source == 'draft':
                profile=ProfileRepository.draft(db, user['id'])
                agent=ProfileRepository.avatar_aic(db, user['id'])
                _,_,document,validation=self._draft_acs(db,user['id'],profile,agent)
                return {'document':document,'validation':validation,'mode':getattr(self.provider,'mode','demo'),'source':source}
            row = ProfileRepository.avatar_acs(db, user['id'])
        if not row or not json.loads(row['acs_document']):
            raise HTTPException(409, '当前分身尚无已审核 ACS，请在个人资料中保存并提交更新')
        return {'document': json.loads(row['acs_document']), 'validation': {'valid': True, 'errors': []}, 'mode': getattr(self.provider, 'mode', 'demo'), 'source': source}

    # 职责：为分身展示附加本人或管理员可查看的文件元数据。
    # 输入：row 为分身行，admin 仅由已授权管理概览传入。
    # 结果与约束：文件清单来自独立设置，不从审核快照恢复；文件路径不返回，Worker 可继续调用纯静态解码器。
    def _agent(self, row, admin=False):
        data = self.decode_agent(row)
        if data:
            with self._read_owner(row['user_id']) as db:
                data['model_config'] = self.models.get(row['user_id'],db)['model_config']
                data['attachments'] = self.attachments.inventory(row['user_id'],admin=admin,db=db)
        return data

    # 职责：把审核快照中的附件引用解析为可查看摘要。
    # 输入：row 为不可变申请行，admin 选择管理下载路由。
    # 结果与约束：只查询该快照指定的文件，不混入后续草稿附件或修改原件内容。
    def _submission(self, row, admin=False, by_id=None):
        data = self.decode_submission(row)
        refs = data['snapshot'].get('attachments', [])
        data['attachments'] = (self.attachments.resolve_refs(by_id, refs) if by_id is not None
                               else self.attachments.metadata(row['user_id'], refs, admin))
        return data

    def submission_page(self, db, rows, admin):
        by_owner = {}
        ids = {ref['id'] for row in rows for ref in json.loads(row['snapshot']).get('attachments', [])}
        if ids:
            owners = list({row['user_id'] for row in rows})
            for file in self.attachments.submission_summaries(db, list(ids), owners):
                summary = self.attachments._summary(file, admin)
                by_owner.setdefault(summary.pop('user_id'), {})[file['id']] = summary
        return [self._submission(row, admin, by_owner.get(row['user_id'], {})) for row in rows]
