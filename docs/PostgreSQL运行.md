# PostgreSQL 部署、迁移与恢复

## 新部署

业务状态、系统 AIP 任务、资料向量和 EverOS 索引使用同一个 PostgreSQL 数据库。后端必须配置 `DATABASE_URL`。用 PostgreSQL 管理账户在 `psql` 中创建应用角色和数据库，按提示设置密码。

```sql
CREATE ROLE avatar_app LOGIN;
\password avatar_app
CREATE DATABASE avatar OWNER avatar_app;
```

在服务的私有 `.env` 中填写 `DATABASE_URL`。直接运行 CLI 或 Uvicorn时，须通过调用进程的环境显式传入。使用 psycopg 的原生 DSN，URL 中密码的特殊字符需要编码。示例使用已配置本机认证的数据库角色。

```bash
export DATABASE_URL='postgresql:///avatar?user=avatar_app'
```

服务脚本用同一条启动链路准备自管 PostgreSQL 16，数据位于 `AVATAR_DATA_DIR/pgsql`（默认 `data/pgsql`）。用户 systemd 可用时数据库由独立的 `personal-avatar-postgres-*.service` 管理。直接启动主 unit、开机自启和 `./service.sh start` 均可拉起数据库。停止或重启应用时保留 PostgreSQL、Redis 和 Kafka；外部 PostgreSQL 由其管理员管理。

默认启动会检查 Redis PING。AMP Kafka 在首次上报时建立连接，审计等待 broker 确认。使用默认相对套接字 `redis/redis.sock` 时，应用工作目录须为项目根目录；嵌入其他宿主时可指定绝对路径。仅需 PostgreSQL 的开发部署可显式设置 `redis.socket: ""`、`kafka.managed: false`、`kafka.bootstrap: ""` 与 `kafka.amp.brokers: ""`。

会话资料库搜索在 PostgreSQL 支持 ICU 时使用 Unicode 根排序规则折叠大小写，能匹配连字和希腊词尾等变体。缺少 ICU 时沿用数据库默认排序规则的大小写转换。

任务和通知继续在 PostgreSQL 提交后生效。数据库初始化时在当前 schema 安装事务内事件表和变更触发器。HTTP 应用运行转发器期间开启事务事件写入。独立 WIT 和 CLI 的写事务首次触发事件时，通过当前 schema 的建议锁检查转发器。监听在线时同样在提交后唤醒任务和订阅者，无监听时不积压事件。触发器同时发送当前 schema 专用的空载荷 NOTIFY。事务回滚会撤销事件与通知。单进程转发器先 LISTEN 再扫描，每批最多处理 128 行；空闲 8 秒复查一次，重连时继续读取已提交的积压。应用已启动后，Kafka 断线时任务仍走本地唤醒。Redis 失联时待审计数回源 PostgreSQL，通知订阅者接收本地提示。认证的会话和 OIDC 查询复用一次连接池借用。已核对的单账户写入使用账户锁。同一账户仍串行，跨账户事务继续使用 Schema 写入屏障。

连接池按进程配置。常规配置位于 config.yaml 的 database.pool 节。 `database.pool.min_size` 默认 1，`database.pool.max_size` 默认 10，`database.pool.timeout` 默认 30 秒。通过运行监控的连接申请等待和写锁等待指标判断瓶颈。

## PostgreSQL 行级安全

v19 按业务域安装独立表和行级策略。迁移所有者负责 DDL 和备份。普通运行与后台服务使用不同的登录角色，两者都应限制为 `NOSUPERUSER NOBYPASSRLS`，禁止拥有业务表、`CREATE` 或 `TRUNCATE` 权限。

    CREATE ROLE avatar_runtime LOGIN NOSUPERUSER NOBYPASSRLS;
    CREATE ROLE avatar_service LOGIN NOSUPERUSER NOBYPASSRLS;

服务私有配置用 `DATABASE_URL` 指定普通角色，用 `AVATAR_PG_SERVICE_URL` 指定后台角色。操作命令从受保护的会话读取 `AVATAR_PG_MIGRATION_URL`。空库由迁移所有者初始化。

    .venv/bin/python -m avatar.runtime.schema --runtime-role avatar_runtime --service-role avatar_service

HTTP 会话完成认证和 CSRF 校验后绑定账户。个人协议入口使用已认证的分身所有者。仓储按账户、已授权的双方或后台作用域读写，公开作用域只读。事务级身份随提交或回滚释放。公开资料和 ACS 通过受限字段投影返回。后台状态迁移、调度与清理从相应权限的服务角色执行。

已有 v19 部署升级服务代码时，先停止应用与其他业务写入并备份，再以迁移所有者运行上述 schema 命令。该命令在一个事务内更新投影、约束和授权，并在重复执行时收敛到同一结构。数据库版本仍为 v19。策略、投影和例程授权的声明指纹随安装事务保存。启动时核对声明、数据库实际策略表达式和函数定义，并逐项检查应用角色的表级、列级和函数执行权限。指纹或权限不符时，以迁移所有者重跑 schema 命令。完成后切换应用和双前端。

公开目录按分身表的账户状态索引过滤。复合外键将分身状态绑定到账户当前状态。账户状态修改与公开可见性在同一事务生效。安装时重新同步旧的派生状态，保留账户、资料、证书和发布标记。

## PostgreSQL v1–v18 升级到 v19

1. 使用独立测试库恢复一份与应用版本匹配的旧库备份。运行校验模式，查看每张目标表的行数、规范化内容 SHA-256 和主键集合 SHA-256。校验模式完成验证后回滚。
2. 在隔离库执行正式模式，确认再次运行报告已是当前版本。按普通和后台身份分别测试登录、聊天、文件、协作、RAG、Soul 和系统协议。校验实际角色的访问范围与分区裁剪。
3. 停止应用及其他业务写入。在保持 PostgreSQL 在线的状态下导出完整数据库备份，同时保存应用版本、配置、密钥、用户文件和身份文件。核对备份的可恢复性。
4. 在停写窗口以迁移所有者运行升版。目标表和外键创建、逐表行数及内容核对、模式切换、角色授权和 `ANALYZE` 位于同一事务。出错会回滚。
5. 切换成套后端与双前端，验证数据库角色、会话访问、队列恢复、协作与个人和系统协议。需要回退时先停写并保存切换后的状态，再恢复匹配版本的数据库和文件备份。

    .venv/bin/python scripts/migrate_domain_storage.py --runtime-role avatar_runtime --service-role avatar_service --check
    .venv/bin/python scripts/migrate_domain_storage.py --runtime-role avatar_runtime --service-role avatar_service

命令默认升级迁移连接的当前 schema，可用 `--schema` 指定目标。核对输出的 `schema_version`、`rolled_back`、`already_current` 和 `relations`。输出包含摘要与计数。原业务内容保留在受保护的数据库和备份内。

旧 `chat_pending` 的快照和时间迁入 `conversation_pending_archive`。归档只向服务角色开放，并随同一账户的关联会话级联删除。聊天与模型调用保留原 `caller_id`，由真实本地账户匹配得到 `caller_user_id`。风格学习设置和运行历史保留原会话或构建标识。只在同一账户的父记录存在时建立外键，其余历史行保留原值并留空外键。删除构建会解除对应的历史运行关联。

归档 v18 PostgreSQL 备份在隔离恢复库中的校验模式通过。逐表核对覆盖 101 个关系、39,878 行目标数据，其中包含 9 条待处理快照归档。演练事务回滚至旧布局。随后在同一隔离库提交，逐表摘要一致，重复执行识别为当前版本。普通和后台角色读取通过。FastAPI 健康检查使用临时测试密钥，模型调用仍需用配套主密钥单独验证。

## 历史版本

v1.5.0 直接使用已完成迁移的 PostgreSQL 与账户文件布局。已退役的 SQLite、Chroma 和 EverOS 导入工具及其操作说明保存在 Git 标签 `v1.4.5`。保留旧文件备份供恢复演练。
v18 及更早版本首次启动会在事务中执行其自有 PostgreSQL 升级。旧版会为缓存生成 `byte_size`、安装外键前导索引、回填历史文件有效期。建索引和计算存量缓存大小需要时间与磁盘余量；事务提交后，后续启动跳过这次数据回填。


## 备份与恢复

在停写窗口设置私有文件权限，使用已配置 libpq 认证的账户导出。以下路径表示项目外的受保护目录，恢复目标须预先创建为空库。

```bash
umask 077
pg_dump --dbname=avatar --format=custom --file=/secure/avatar-backup/avatar.dump
pg_restore --exit-on-error --single-transaction --dbname=avatar_restore /secure/avatar-backup/avatar.dump
```

数据库转储、`.env`、`config.yaml`、`model-secrets.key`、用户原件、EverOS 记忆目录及证书、ACS、ATR 文件必须来自同一停写窗口。核对校验和并在隔离环境试恢复，再连接恢复后的库启动匹配版本。Redis 不保存持久业务数据。回退到使用旧存储格式的版本时，恢复迁移前配套的数据库和文件；切换后新增的记录需先留存并核对。详见[操作手册](操作手册.md)。

## PostgreSQL v1–v18 历史布局

以下布局和命令用于匹配的旧版本、备份核对与恢复。

### 会话消息表迁移

旧共享消息表通过 `user-chat-message-tables-v1` 在初始化事务内迁入每账户的独立表。迁移验证原 ID、行数、会话归属与引用后移除旧表。发现孤儿消息或校验失败时，整次迁移回滚。

1. 停止应用及独立写入进程，保持 PostgreSQL 在线。按上节保存同一停写窗口的数据库和文件备份。
2. 将转储恢复到隔离数据库，使用候选版本初始化，核对迁移登记、历史分页与附件引用。
3. 演练通过后启动新版。核对 `chat_message_tables` 与 `users` 的计数一致，且 `to_regclass('chat_messages')` 为 NULL。抽查历史分页、附件、压缩、清理和发送。
4. 回退旧版前先停止写入并留存切换后的数据，再恢复迁移前的配套备份。

### 用户数据合并升级

`user-data-partitions-v1` 将历史消息表原地挂到 `avatar_user_data`，其他纳入数据按用户写入同一物理表。迁移为每个旧表锁定数据，比较新旧记录的完整字段和数量，完成校验后移除旧物理表。原表名继续提供 SQL 视图。任何不匹配都会回滚迁移事务。账户建表、登记和 RLS 授权随注册事务提交。

1. 停写并用迁移所有者创建完整备份。先恢复到隔离库，使用目标版本执行本文的迁移命令两次。
2. 验证 `pg_inherits` 中父表直接分区与 `chat_message_tables` 登记一致。确认迁移登记、模型配置回退、消息正 ID、会话级联、后台 RAG 认领和普通角色隔离。
3. 上线时保持停写并执行同一迁移。数据库账号和代码升级后恢复业务流量。
4. 回退存储布局须恢复停写快照及配套代码。若切换后已有新增修改，先留存当前数据并核对补录范围。RLS 的 `--rollback` 只处理角色策略。

### 私有数据与业务键升级

迁移 user-data-private-records-v2 把档案、通知、登录设备、小镇访客计数、协作意图和任务记忆、学习设置与记录、知识素材及技能写入现有用户分区。校验每类记录的字段和数量后替换原表。技能引用继续用外键。旧的全局唯一键由仅迁移所有者和受控触发器可访问的键表维护，业务正文只写用户分区。

角色策略新增档案提交、Soul 构建、模型计费、运行检查点、会话、OIDC 和 EverOS 的行边界。登录、会话验证和经审核的操作使用受控后台连接。普通角色只读取账户目录所需字段，不能读密码摘要、登录邮箱或手机号。用户数据视图限制协作元数据，仅允许已授权对端、已核验的分身调用目标和创建任务需要的轮次上限。审核通过的 Soul 仅提供任务使用的风格字段和版本。

在隔离库检查新旧布局、启动、账户登录、协作投递、技能引用级联和后台运行，再按本文停写、备份、迁移与重启流程上线。回退存储布局使用迁移前同批备份与代码。

### 分身身份、目录与协作记录升级

`user-data-account-records-v3` 在停写迁移中锁定用户分区及九张源表，双向比较全部业务字段与记录数，再替换为保留原列名、顺序、类型和默认值的视图。实体仍按 `user_id` 分区。旧库升级与新部署使用同一条迁移路径。已迁移的库重跑升级不会重建旧表。

| 原关系 | 键与完整性 | 运行角色访问 |
| --- | --- | --- |
| `avatar_entity_ports` | 每用户一个端口。全局唯一，范围 1024–65535 | 本人读写。分配通过仅返回下一空闲端口的函数。后台查询全部端口及状态 |
| `avatar_identity_changes` | 旧 AIC 与新 AIC 各自全局唯一 | 本人可读，后台写入 |
| `avatar_identity_jobs` | 作业 ID 全局唯一。每个用户最多一个活动作业 | 本人可读，后台认领、重试及通知 |
| `identity_migration_previews` | 令牌摘要全局唯一。保留操作人与目标账户引用 | 根管理员接口经后台连接读取与写入 |
| `agent_dialogue_controls`、`agent_request_receipts` | 原复合键不变。对应任务删除时级联 | 参与者只读写本人的记录 |
| `agent_pending_inputs` | 保留全局 ID、序列和请求去重。对应任务删除时级联 | 参与者可读并消费待处理输入。本人提交输入 |
| `agent_peer_auto_accept` | 本人与对端唯一。保持两端账户的级联关系 | 本人设置，对端可读 |
| `material_folders` | 每用户路径唯一。和知识文件夹保持独立 | 本人读写，登录后可读取明确标记公开的目录 |

升级前用所有者角色制作完整停写恢复点。先在隔离库恢复、执行升级并重跑一次。验证真实运行角色的本人和对端操作、后台事件、端口冲突与任务级联。上线期间保持入口停写，迁移失败时事务会回滚。旧版上线须配套恢复旧布局。已对外开放写入时，先保存当前数据并在隔离库核对新记录的补录，避免恢复早期快照时覆盖写入。

### 分身身份、审核、审计与协议控制升级

`user-data-identity-records-v4` 将分身身份、历史账户审核、审计事件和协作控制写入用户分区。控制记录的物理归属来自任务发起方，任务外键级联保留，双方可读控制状态，后台负责重试和状态推进。身份 AIC、审核号和审计号保留全局唯一性。无用户归属的历史审核及审计记录存于受限系统分区，兼容视图保留原有 NULL 归属。

普通角色仅访问自身分身的完整身份数据。分身发现使用公开资料投影，公开 ACS 仅提供当前可用的正式身份文档。审计写入按调用方归属限制；审核和脱离用户归属的管理操作使用后台连接。

应用停写后用迁移所有者执行 schema 升级。隔离验收核对完整字段、全局键、空归属、协作控制及角色权限。回退使用对应旧布局恢复点，存在切换后写入时先恢复到隔离库核对并回填。

### 协作协议账本升级

`user-data-wire-records-v5` 将协作回执、结果、命令时间、委托结果和协议审计五张表迁入用户分区。用当前及历史 AIC 推导本地归属，归属不明确时终止本批事务。旧关系名、列顺序、幂等键、结果序号及最新委托结果的唯一约束保留。系统管理账本仍使用自身关系。

运行角色只访问本方账本。兼容旧命令时，仅对本方仍缺少指纹的原命令返回对应反向回执的指纹。后台负责跨用户的调度、审计重发和保留期清理。用户暂停对方当前命令前仍须通过会话及任务成员校验。

升级前保留停写恢复点，并在隔离库对照所有列和全局键。已经发生新版写入时，回退前另存最新数据，在隔离库复原旧布局并核对回填。

### 用户数据归属与迁移清单

以 v5 后的 39 张实体表及 `users` 账号字段为清单。每批以旧表及新分区的逐列对照、键和约束、实际角色验收作为切换依据。文件原件与 Markdown 仍由用户文件目录管理。

| 批次 | 旧关系与物理归属 |
| --- | --- |
| 账号与认证（v6，6 张及 `users`） | `users`、`platform_bindings`、`oidc_identities`、`oidc_identity_links`、`sessions` 按账户归属。 `platform_entry_tokens` 在签发或消费确认账户时归入用户，未确认时在系统分区。 `provision_jobs` 跟随审核提交归属。 |
| 聊天（7 张） | `chat_conversations`、`chat_generation_jobs`、`chat_files`、`conversation_diagrams`、`chat_file_usages`、`chat_message_materials`、`chat_session_skills` 保留会话和文件所有者、队列号及引用完整性。 |
| 协作与执行（9 张） | `agent_peer_sessions` 归创建者，`agent_dialogues` 归发起者，`agent_session_members`、`agent_task_members` 归对应成员。 `agent_dialogue_messages`、`agent_task_files`、`agent_shared_workspaces` 归会话或任务。 `agent_loop_runs` 按 owner，`agent_loop_chunks` 归父运行记录。 |
| AIP（v7，3 张） | `avatar_aip_tasks`、`avatar_aip_task_commands`、`avatar_direct_receipts` 使用已核验的本地 AIC，系统身份需明确标记。核对任务全局键、检查点外键、状态戳与重放。 |
| 资料、RAG、档案与用量（9 张） | `attachments`、`file_rag_documents`、`file_rag_nodes`、`rag_publications`、`rag_lexical_records`、`rag_vector_records`、`profile_submissions`、`soul_builds`、`model_calls` 按用户归属，保留公开与共享授权、索引、审核与 NULL 归属。 |
| EverOS（v8，5 张） | `everos_queue`、`everos_vectors`、`everos_archive_rows`、`everos_archive_blobs`、`everos_vector_stage` 按明确匹配的 owner_hash，保留租约、代次、重试与归档摘要。 |

#### 账号和认证存储

`user-data-auth-records-v6` 将账号资料及六张认证、绑定和配置任务关系迁入用户分区。原账号关系的主键留在 `avatar_account_ids`，原有引用通过关系重命名保留级联和外键。新账户在同一事务建立全局 ID、分区及账号记录。用户名、邮箱、手机号和认证唯一键使用只供授权函数访问的带密钥摘要，原始字段仍在分区内。

普通角色沿用受限账号元数据列，账号私有字段由认证服务读取。会话记录可由本人撤销，签发和跨账户处理由认证入口完成。用户分区和兼容视图均限制这些记录。已识别账户的新限流记录随账户保存。登录前限流、无法辨别归属的旧计数及 OIDC 临时状态使用受限系统关系，只有后台认证路径访问。旧计数继续生效至自然过期或写入确认归属的计数。切回 v5 须先恢复旧布局，并在隔离库用切换后的新增记录复演查找、撤销和重复消费。

#### 个人 AIP 任务、命令与回执

`user-data-aip-records-v7` 按当前与历史本地 AIC 的唯一对应关系迁入个人任务正文。命令和回执使用父任务归属。确定归属失败或父任务范围不匹配会回滚。系统管理任务沿用自己的账本。

`avatar_aip_task_keys` 保留任务序列、唯一键与属主。任务删除时，命令、回执和执行检查点按任务号与属主级联删除。原关系名以调用者权限访问，普通角色受事务身份与分区 RLS 约束。公共文件下载凭现有任务令牌获取限定文件清单，核对期限和当前分身身份，不读取完整任务正文。

#### EverOS 队列、向量与归档

`user-data-everos-records-v8` 将五张 EverOS 关系迁入用户分区。以内部账户 ID 的 UTF-8 SHA-256 核对归属。无法唯一匹配的记录会阻止升级，原事务回滚。核对完整字段和行数后替换原物理表。保留原作用域键、租约、向量代次、REAL[]、归档内容和摘要。队列和向量索引随分区安装。

旧名视图沿用调用者的 RLS。应用写入视图支持原子冲突更新，并核对账户与哈希一致。后台清理使用原服务角色。Markdown 和其他原件仍在用户目录。回退使用停写恢复点，单独留存并补录升级后写入。

#### RAG 词法与向量索引

`user-data-rag-search-v9` 将词法和向量记录按用户迁入分区，保留记录键、JSONB 元数据、有限的一维 REAL[] 及词法 GIN。旧关系名的读写继续执行调用者 RLS。公开或共享检索仍复核原文件、节点及发布状态。缓存使用实际行版本，分区迁移不会复用旧缓存。应用连接使用原生分区裁剪，跳过宽行约束的额外规划检查。数据库照常校验写入。

#### 模型用量

`user-data-model-usage-v10` 将模型调用记录按计量账户迁入分区，无归属调用保留在受限系统分区。全局调用 ID、序列、账户外键和旧关系名保留。本人可管理自身历史。代调用方可记录用量，查询及管理权限由计量账户和服务角色控制。原记录与迁入记录逐列对照后切换。

#### 聊天文件与资料引用

`user-data-chat-references-v11` 将聊天文件使用和资料引用按原件所有者迁入用户分区。保留消息与原件归属校验、复合键、消息和原件删除时的清理、资料顺序。旧名以调用者权限访问。已获准查看共享聊天文件的成员可读对应使用记录，写入仍限原件所有者。

#### 会话技能授权

`user-data-session-skills-v12` 将会话技能授权写入会话所有者分区。保留技能与会话归属校验、授权值、全局技能引用和级联。执行缓存读取实际行版本。旧关系仍暴露相同业务列与调用者权限。

#### 执行检查点与草稿分片

`user-data-loop-checkpoints-v13` 将运行检查点和分片按账户归属迁入用户分区。运行 UUID 仍全局唯一。保留聊天、协作及 AIP 引用、运行租约、回执字节偏移、二进制内容与清理级联。旧关系以调用者权限提供相同业务列。领取和写入使用带账户作用域的可更新视图。

#### 档案审核提交

`user-data-profile-submissions-v14` 将档案审核记录写入所属账户分区，无归属历史记录保留在受限系统分区。保留原快照和 ACS 字段、审核人关联、待审索引及通知。配置任务经受限全局键继续引用原提交 ID。旧关系以调用者权限读取和写入。

#### Soul 构建

`user-data-soul-builds-v15` 将构建、访谈和审核历史按用户迁入分区。保留全局构建 ID、待构建队列、审核人引用和当前生效版本的同账户外键。旧名视图执行调用者 RLS。获授权的分身仍可经受限视图读取已审核的风格字段及实际行版本。

#### 会话图表

`user-data-conversation-diagrams-v16` 将图表按会话所属账户迁入分区。保留字节图像、SVG、全局 ID、缓存键、会话删除级联、附件清除及共享工作区有效期。旧接口执行调用者 RLS。

#### 聊天、协作与资料索引

`user-data-business-records-v17` 迁入聊天 3 表、协作 7 表和资料及 RAG 4 表。全局受限目录维护原业务键，历史序列保留高水位。旧名保留调用者权限视图，底层约束承接外键、级联、置空和幂等写入。聊天工作区按成员授权，协作数据仅存一份。已保存公开资料与获授权且未过期的聊天文件仍可用于检索。文件原件留在原用户目录。

v17 之后，协作与用户记录共用父表策略。若需回退协作的存储或 RLS，先停写并留存新增数据，再按恢复点切回旧布局和匹配代码。

## 本机认证

自管 PostgreSQL 使用 0700 的专用 socket 目录和 socket 权限。服务和迁移所有者分别使用既有身份。普通运行角色和后台角色通过回环 TCP 使用 SCRAM。迁移或备份可用明确的 PostgreSQL `peer` 映射，将部署系统账号映射到指定数据库所有者。复制也必须验证身份。

在 `pg_ident.conf` 填写实际系统账号和数据库所有者。在 `pg_hba.conf` 将该映射放在一般本地规则之前，并保留所需的回环 TCP 规则。以下为占位示例。

```text
# pg_ident.conf
avatar_local_owner deploy_account avatar_app

# pg_hba.conf
local avatar avatar_app peer map=avatar_local_owner
local replication all scram-sha-256
local all all scram-sha-256
host avatar avatar_runtime,avatar_service 127.0.0.1/32 scram-sha-256
```

在 `postgresql.conf` 配置 `unix_socket_directories` 与 `unix_socket_permissions=0700`。启动前创建指定目录并设为 0700。选择简短且仅部署账号可访问的绝对路径。保留现有管理身份所需规则。

先保存配置和可恢复的数据库备份，通过临时实例验证角色连接与回退。规则重载后确认所有者通过 peer 登录，两种应用角色均须使用凭据。切换目录与权限时停应用并重启 PostgreSQL。备份和迁移命令使用新 socket，应用的回环 TCP DSN 继续使用。重启后验证原 socket 已移除、复制无 trust 规则及应用健康。

普通角色仅可读取系统设置和平台模型默认值。调度事件和系统管理账本由服务角色访问。业务事务中的调度触发器按固定事件契约发出通知。 事务身份由已认证的应用入口设置，普通登录角色的凭据与任意 SQL 执行权限仍需受控。

## 开发与测试隔离

先创建仅供测试的数据库并允许测试管理角色创建独立 schema 和临时登录角色。默认 API 集成夹具使用普通运行和后台角色，测试准备及迁移可显式使用 schema 所有者。`TEST_POSTGRES_URL` 须显式指定库名，`test` 必须是由开头、结尾、下划线或连字符分隔的完整词，如 `avatar_test`。

```bash
export TEST_POSTGRES_URL='postgresql:///avatar_test'
.venv/bin/python scripts/run_tests.py --jobs 4 all -q
(cd frontend && npm run test:browser)
```

CI 的专用 PostgreSQL 设置 `jit=off`，与生产一致，并设置 `max_locks_per_transaction=1024`，支持测试进程并发创建和回收独立 schema。v19 的分区数固定。生产按并发事务与实际锁数评估容量，在停写窗口调整并重启 PostgreSQL。

测试后端实例使用独立的 `avatar_test_<uuid>` schema，原件使用 `data/test/run-*` 私有工作区。正常结束时各自清理。异常中断后，下次运行检查所属角色、测试标记、数据库锁及活动连接，再回收已停用的 schema；文件工作区按运行标记清理。Vitest 和前端静态构建可独立运行。

## 系统记录和全局键目录

本节描述 v18 的旧布局，供升版源库、迁移演练和旧版恢复使用。

登录前限流及 OIDC 一次性状态、系统任务与回执、派发队列、协议版本、监控分钟统计和公共配置存入受限系统分区。原业务名作为类型化视图保留。管理写入和系统账本由后台角色访问。普通角色可查询平台配置和题库。已知账户的登录限流仍写入其用户分区。

`avatar_user_record_keys` 维护账户 ID、聊天分区注册和个人 AIP 任务键。原有唯一键、引用和级联仍由数据库执行。应用登录角色通过受限视图和函数访问所需记录。个人任务序列接续迁移前的位置。密钥种子和版本登记存入 `avatar_schema_metadata`。启动只读取必要的角色与版本字段，密钥仅由受控摘要函数使用。

迁移在同一事务内对照每批源记录及目标字段，再切换兼容视图。停写后先验证完整恢复点。升级后检查实际运行角色的登录、通知、协作、协议重放和后台认领。回退前保留切换后快照，核对业务 ID、行数、引用和序列。已新增或移除的账户还须核对聊天分区登记。

使用 v17 架构恢复切换后新增的账户时，先创建旧格式分区并装入该账户的记录。恢复外键前，为新分区挂接父表索引，主键和唯一索引须有对应的子约束。完成后重建消息视图及触发器、应用分区 RLS，并核对新账户的消息和原有引用。
