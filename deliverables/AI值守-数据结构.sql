-- AI 服务后端 数据结构（任务库）
-- 由 scripts/schema_ddl.py --full 从 app/common/task_db.py 的映射类现算，生成于 2026-11-22 09:24
-- 共 19 张表，只建表、不删表、不带数据。
-- 全新库按顺序整份执行即可；库里已有同名表时本脚本的语句会报「表已存在」，补列/补索引请用 python scripts/schema_ddl.py（不带 --full，它只列库里缺的那几句）。

CREATE TABLE flow_admin_accounts (
	tenant_id VARCHAR(32) NOT NULL COMMENT '租户ID（一家一个管理口令）', 
	username VARCHAR(64) COMMENT '管理员登录名（全局唯一，可空=只能按租户 ID 登）', 
	passcode_hash VARCHAR(160) NOT NULL COMMENT 'PBKDF2 加盐哈希，不可回读', 
	enabled INTEGER NOT NULL COMMENT '1=可登录 0=停用（数据保留）', 
	updated_by VARCHAR(64) COMMENT '设置人', 
	created_at DATETIME NOT NULL COMMENT '首次设置时间', 
	updated_at DATETIME NOT NULL COMMENT '最近一次改口令时间', 
	PRIMARY KEY (tenant_id), 
	CONSTRAINT uq_flow_admin_accounts_username UNIQUE (username)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='租户管理员账号表' COLLATE utf8mb4_general_ci;

CREATE TABLE flow_admin_sessions (
	token_hash VARCHAR(64) NOT NULL COMMENT '会话号的 SHA-256', 
	ref VARCHAR(16) NOT NULL COMMENT '短编号', 
	ua VARCHAR(200) COMMENT '浏览器串', 
	ip VARCHAR(64) COMMENT '来源地址', 
	created_at DATETIME NOT NULL COMMENT '登录时间', 
	last_seen_at DATETIME NOT NULL COMMENT '最近使用时间', 
	expires_at DATETIME NOT NULL COMMENT '过期时间', 
	revoked_at DATETIME COMMENT '撤销时间（空=还在登录状态）', 
	`role` VARCHAR(16) NOT NULL COMMENT '会话角色 admin|tenant', 
	tenant_id VARCHAR(32) COMMENT '所属租户（仅 tenant 角色）', 
	username VARCHAR(64) COMMENT '登录名（这次登录用的名字）', 
	account_id VARCHAR(32) COMMENT '登录账号ID（按人撤销会话用）', 
	PRIMARY KEY (token_hash), 
	UNIQUE (ref)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='后台登录会话表' COLLATE utf8mb4_general_ci;
CREATE INDEX ix_admin_sessions_account ON flow_admin_sessions (account_id);
CREATE INDEX ix_admin_sessions_expires ON flow_admin_sessions (expires_at);
CREATE INDEX ix_admin_sessions_tenant ON flow_admin_sessions (tenant_id);

CREATE TABLE flow_login_accounts (
	account_id VARCHAR(32) NOT NULL COMMENT '账号ID（ac_ + 十六进制）', 
	username VARCHAR(64) NOT NULL COMMENT '登录名（全局唯一，登录页第一格填的就是它）', 
	`role` VARCHAR(16) NOT NULL COMMENT 'admin=超管 tenant=租户账号', 
	tenant_id VARCHAR(32) COMMENT '归属租户（仅 tenant 角色）', 
	display_name VARCHAR(64) COMMENT '这个账号给谁用（如「运维-张三」「报表只读」）', 
	passcode_hash VARCHAR(160) NOT NULL COMMENT 'PBKDF2 加盐哈希，不可回读', 
	enabled INTEGER NOT NULL COMMENT '1=可登录 0=停用（数据保留）', 
	created_by VARCHAR(64) COMMENT '创建人', 
	updated_by VARCHAR(64) COMMENT '最近改动人', 
	created_at DATETIME NOT NULL COMMENT '创建时间', 
	updated_at DATETIME NOT NULL COMMENT '最近改密/改名时间', 
	PRIMARY KEY (account_id), 
	CONSTRAINT uq_flow_login_accounts_username UNIQUE (username)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='登录账号表（一家多个，超管也在里面）' COLLATE utf8mb4_general_ci;
CREATE INDEX ix_login_accounts_role ON flow_login_accounts (`role`, enabled);
CREATE INDEX ix_login_accounts_tenant ON flow_login_accounts (tenant_id, enabled);

CREATE TABLE flow_models (
	name VARCHAR(64) NOT NULL COMMENT '模型名', 
	label VARCHAR(64) COMMENT '中文名', 
	purpose VARCHAR(16) NOT NULL COMMENT '用途', 
	thinking VARCHAR(8) NOT NULL COMMENT '思考开关', 
	status VARCHAR(16) NOT NULL COMMENT '启用状态', 
	note VARCHAR(255) COMMENT '备注', 
	created_by VARCHAR(64) COMMENT '登记人', 
	created_at DATETIME NOT NULL COMMENT '创建时间', 
	updated_at DATETIME NOT NULL COMMENT '更新时间', 
	disabled_at DATETIME COMMENT '停用时间', 
	PRIMARY KEY (name)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='大模型清单表' COLLATE utf8mb4_general_ci;

CREATE TABLE flow_params (
	flow_type VARCHAR(64) NOT NULL COMMENT '流程类型', 
	name VARCHAR(64) NOT NULL COMMENT '参数名', 
	kind VARCHAR(16) NOT NULL COMMENT 'prompt/input/alias', 
	value TEXT NOT NULL COMMENT '预设值', 
	label VARCHAR(64) COMMENT '中文名', 
	note VARCHAR(255) COMMENT '说明', 
	binds_to VARCHAR(128) COMMENT '别名指向', 
	updated_by VARCHAR(64) COMMENT '修改人', 
	updated_at DATETIME NOT NULL COMMENT '修改时间', 
	PRIMARY KEY (flow_type, name)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='流程预设参数表' COLLATE utf8mb4_general_ci;

CREATE TABLE flow_prompt_docs (
	flow_type VARCHAR(64) NOT NULL COMMENT '流程类型', 
	doc_id VARCHAR(32) NOT NULL COMMENT '文档号', 
	state VARCHAR(16) NOT NULL COMMENT 'pending/applied/reverted/discarded', 
	raw LONGTEXT NOT NULL COMMENT '业务原文', 
	rendered LONGTEXT NOT NULL COMMENT '解析出的整份文档', 
	edits JSON COMMENT '要落的格子', 
	blocked JSON COMMENT '校验没过的行', 
	params JSON COMMENT '预设变量改动', 
	notes JSON COMMENT '需要改代码的说明', 
	`usage` JSON COMMENT 'token 账', 
	rollback JSON COMMENT '退回这一版的旧值', 
	model VARCHAR(64) COMMENT '解析用的模型', 
	error TEXT COMMENT '调用失败原因', 
	edit_count INTEGER NOT NULL COMMENT '改动行数', 
	blocked_count INTEGER NOT NULL COMMENT '被拦行数', 
	updated_by VARCHAR(64) COMMENT '操作人', 
	created_at DATETIME NOT NULL COMMENT '解析时间', 
	applied_at DATETIME COMMENT '生效时间', 
	PRIMARY KEY (flow_type, doc_id)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='提示词解析草稿表' COLLATE utf8mb4_general_ci;
CREATE INDEX ix_prompt_docs_state ON flow_prompt_docs (flow_type, state, created_at);

CREATE TABLE flow_prompt_override_hist (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	flow_type VARCHAR(64) NOT NULL COMMENT '流程类型', 
	node VARCHAR(64) NOT NULL COMMENT '节点名', 
	part VARCHAR(32) NOT NULL COMMENT '段落名', 
	action VARCHAR(8) NOT NULL COMMENT 'set/delete', 
	old_content LONGTEXT COMMENT '改之前', 
	new_content LONGTEXT COMMENT '改之后', 
	updated_by VARCHAR(64) COMMENT '操作人', 
	created_at DATETIME NOT NULL COMMENT '改动时间', 
	PRIMARY KEY (id)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='提示词覆盖改动流水表' COLLATE utf8mb4_general_ci;
CREATE INDEX ix_override_hist_target ON flow_prompt_override_hist (flow_type, node, part, created_at);

CREATE TABLE flow_prompt_overrides (
	flow_type VARCHAR(64) NOT NULL COMMENT '流程类型', 
	node VARCHAR(64) NOT NULL COMMENT '节点名', 
	part VARCHAR(32) NOT NULL COMMENT '段落名', 
	content TEXT NOT NULL COMMENT '覆盖内容', 
	updated_by VARCHAR(64) COMMENT '修改人', 
	updated_at DATETIME NOT NULL COMMENT '修改时间', 
	PRIMARY KEY (flow_type, node, part)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='提示词分段覆盖表' COLLATE utf8mb4_general_ci;

CREATE TABLE flow_settings (
	cfg_key VARCHAR(64) NOT NULL COMMENT '配置键', 
	cfg_value TEXT NOT NULL COMMENT '配置值', 
	updated_by VARCHAR(64) COMMENT '修改人', 
	updated_at DATETIME NOT NULL COMMENT '修改时间', 
	PRIMARY KEY (cfg_key)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='流程配置覆盖表' COLLATE utf8mb4_general_ci;

CREATE TABLE flow_task_events (
	id BIGINT NOT NULL COMMENT '事件ID' AUTO_INCREMENT, 
	task_id VARCHAR(32) NOT NULL COMMENT '任务ID', 
	step VARCHAR(64) COMMENT '步骤名', 
	status VARCHAR(16) NOT NULL COMMENT '事件类型', 
	data JSON COMMENT '附加数据', 
	created_at DATETIME NOT NULL COMMENT '事件时间', 
	PRIMARY KEY (id)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='流程进度事件表' COLLATE utf8mb4_general_ci;
CREATE INDEX ix_task_id_id ON flow_task_events (task_id, id);

CREATE TABLE flow_task_steps (
	task_id VARCHAR(32) NOT NULL COMMENT '任务ID', 
	step_name VARCHAR(64) NOT NULL COMMENT '步骤名', 
	valuetype VARCHAR(16) COMMENT '结果类型', 
	encoding VARCHAR(8) NOT NULL COMMENT '编码方式', 
	data LONGBLOB NOT NULL COMMENT '步骤正文', 
	raw_bytes INTEGER NOT NULL COMMENT '原始字节数', 
	stored_bytes INTEGER NOT NULL COMMENT '入库字节数', 
	preview TEXT COMMENT '预览截断', 
	truncated INTEGER NOT NULL COMMENT '预览是否截断', 
	created_at DATETIME NOT NULL COMMENT '写入时间', 
	updated_at DATETIME NOT NULL COMMENT '更新时间', 
	PRIMARY KEY (task_id, step_name)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='步骤结果表' COLLATE utf8mb4_general_ci;
CREATE INDEX ix_flow_task_steps_created ON flow_task_steps (created_at);

CREATE TABLE flow_tasks (
	task_id VARCHAR(32) NOT NULL COMMENT '任务ID', 
	flow_type VARCHAR(64) NOT NULL COMMENT '流程类型', 
	biz_key VARCHAR(128) COMMENT '业务键', 
	dedupe_key VARCHAR(128) COMMENT '幂等键', 
	session_id VARCHAR(64) COMMENT '会话ID', 
	user_id VARCHAR(64) COMMENT '用户ID', 
	tenant_id VARCHAR(32) COMMENT '租户ID', 
	status VARCHAR(16) NOT NULL COMMENT '任务状态', 
	priority INTEGER NOT NULL COMMENT '优先级', 
	input JSON NOT NULL COMMENT '入参', 
	trace JSON NOT NULL COMMENT '进度快照', 
	result JSON COMMENT '结果', 
	error TEXT COMMENT '错误信息', 
	usage_prompt_tokens INTEGER NOT NULL COMMENT '输入token', 
	usage_completion_tokens INTEGER NOT NULL COMMENT '输出token', 
	usage_cached_tokens INTEGER NOT NULL COMMENT '缓存命中token', 
	usage_calls INTEGER NOT NULL COMMENT '模型调用次数', 
	suspend_step VARCHAR(64) COMMENT '挂起步骤', 
	suspend_index INTEGER COMMENT '断点下标', 
	decision TEXT COMMENT '人工决策', 
	attempt INTEGER NOT NULL COMMENT '已执行次数', 
	max_attempts INTEGER NOT NULL COMMENT '最大执行次数', 
	next_retry_at DATETIME COMMENT '下次重试时间', 
	lease_expires_at DATETIME COMMENT '租约到期时间', 
	processing_node VARCHAR(64) COMMENT '执行节点', 
	heartbeat_at DATETIME COMMENT '心跳时间', 
	callback_url VARCHAR(512) COMMENT '回调地址', 
	callback_status VARCHAR(16) COMMENT '回调状态', 
	callback_attempts INTEGER NOT NULL COMMENT '回调重试次数', 
	callback_next_at DATETIME COMMENT '下次回调时间', 
	callback_code INTEGER COMMENT '回调响应码', 
	callback_last_error TEXT COMMENT '回调失败原因', 
	created_at DATETIME NOT NULL COMMENT '创建时间', 
	updated_at DATETIME NOT NULL COMMENT '更新时间', 
	started_at DATETIME COMMENT '开始时间', 
	finished_at DATETIME COMMENT '结束时间', 
	PRIMARY KEY (task_id), 
	CONSTRAINT uq_flow_tasks_dedupe_key UNIQUE (dedupe_key)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='流程任务表' COLLATE utf8mb4_general_ci;
CREATE INDEX ix_callback_status_next ON flow_tasks (callback_status, callback_next_at);
CREATE INDEX ix_flow_type_biz_key ON flow_tasks (flow_type, biz_key);
CREATE INDEX ix_session_id_created ON flow_tasks (session_id, created_at);
CREATE INDEX ix_status_lease ON flow_tasks (status, lease_expires_at);
CREATE INDEX ix_status_next_retry ON flow_tasks (status, next_retry_at);
CREATE INDEX ix_tenant_created ON flow_tasks (tenant_id, created_at);

CREATE TABLE flow_tenant_keys (
	key_id VARCHAR(32) NOT NULL COMMENT '钥匙ID', 
	tenant_id VARCHAR(32) NOT NULL COMMENT '归属租户', 
	label VARCHAR(64) COMMENT '用途说明（给谁用的）', 
	key_hash VARCHAR(64) NOT NULL COMMENT '密钥哈希，认钥匙就靠它', 
	key_hint VARCHAR(16) COMMENT '前缀，只用于认人', 
	status VARCHAR(16) NOT NULL COMMENT 'enabled|revoked', 
	created_by VARCHAR(64) COMMENT '发放人', 
	created_at DATETIME NOT NULL COMMENT '发放时间', 
	last_used_at DATETIME COMMENT '最近一次用这把钥匙的时间', 
	revoked_at DATETIME COMMENT '停用时间（空=还在用）', 
	PRIMARY KEY (key_id), 
	UNIQUE (key_hash)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='租户API Key表（一家多把）' COLLATE utf8mb4_general_ci;
CREATE INDEX ix_tenant_keys_tenant ON flow_tenant_keys (tenant_id, status);

CREATE TABLE flow_tenants (
	tenant_id VARCHAR(32) NOT NULL COMMENT '租户ID', 
	name VARCHAR(64) NOT NULL COMMENT '租户名', 
	key_hash VARCHAR(64) NOT NULL COMMENT '主密钥哈希（遗留镜像）', 
	key_hint VARCHAR(16) COMMENT '密钥前缀', 
	status VARCHAR(16) NOT NULL COMMENT '启用状态', 
	contact VARCHAR(128) COMMENT '对接人', 
	note VARCHAR(255) COMMENT '备注', 
	created_by VARCHAR(64) COMMENT '发放人', 
	created_at DATETIME NOT NULL COMMENT '创建时间', 
	updated_at DATETIME NOT NULL COMMENT '更新时间', 
	disabled_at DATETIME COMMENT '停用时间', 
	last_used_at DATETIME COMMENT '最近调用时间', 
	PRIMARY KEY (tenant_id), 
	CONSTRAINT uq_flow_tenants_key_hash UNIQUE (key_hash)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='租户表' COLLATE utf8mb4_general_ci;

CREATE TABLE pia_cases (
	case_id VARCHAR(32) NOT NULL COMMENT '案例号', 
	scenario VARCHAR(16) COMMENT '场景编号', 
	activity_type VARCHAR(64) COMMENT '活动类型', 
	title VARCHAR(128) COMMENT '标题', 
	facts JSON COMMENT '关键要素', 
	text LONGTEXT COMMENT '案例文本', 
	verdict VARCHAR(16) COMMENT '历史结论', 
	reason TEXT COMMENT '结论理由', 
	gold INTEGER NOT NULL COMMENT '金标准', 
	indexed INTEGER NOT NULL COMMENT '已向量化', 
	embed_model VARCHAR(64) COMMENT '向量化模型', 
	source_ref VARCHAR(255) COMMENT '原文出处', 
	demo INTEGER NOT NULL COMMENT '结构示例', 
	status VARCHAR(16) NOT NULL COMMENT '状态', 
	note VARCHAR(255) COMMENT '备注', 
	updated_by VARCHAR(64) COMMENT '最近修改人', 
	created_at DATETIME NOT NULL COMMENT '创建时间', 
	updated_at DATETIME NOT NULL COMMENT '更新时间', 
	PRIMARY KEY (case_id)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='PIA 历史案例表' COLLATE utf8mb4_general_ci;
CREATE INDEX ix_pia_cases_scenario ON pia_cases (scenario, gold);

CREATE TABLE pia_feedback (
	fb_id VARCHAR(32) NOT NULL COMMENT '反馈号', 
	task_id VARCHAR(32) COMMENT '来源任务', 
	form_id VARCHAR(64) COMMENT '表单实例', 
	item VARCHAR(32) NOT NULL COMMENT '问题项或规则号', 
	action VARCHAR(16) NOT NULL COMMENT '表态', 
	ai_answer VARCHAR(32) COMMENT 'AI 结论', 
	human_answer VARCHAR(32) COMMENT '人工结论', 
	reason TEXT COMMENT '理由', 
	root_cause VARCHAR(16) COMMENT '归因', 
	created_by VARCHAR(64) COMMENT '反馈人', 
	created_at DATETIME NOT NULL COMMENT '反馈时间', 
	PRIMARY KEY (fb_id)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='PIA 采纳回流标注表' COLLATE utf8mb4_general_ci;
CREATE INDEX ix_pia_feedback_item ON pia_feedback (item, action);

CREATE TABLE pia_questions (
	qno VARCHAR(16) NOT NULL COMMENT '问题编号', 
	group_key VARCHAR(32) NOT NULL COMMENT '主题组', 
	group_label VARCHAR(64) COMMENT '主题组名', 
	seq INTEGER NOT NULL COMMENT '组内顺序', 
	text TEXT NOT NULL COMMENT '问题原文', 
	criteria TEXT COMMENT '判定口径', 
	materials JSON COMMENT '材料映射', 
	position VARCHAR(64) COMMENT '表单位置', 
	scenarios JSON COMMENT '适用场景', 
	required INTEGER NOT NULL COMMENT '必答', 
	source_ref VARCHAR(255) COMMENT '原文出处', 
	status VARCHAR(16) NOT NULL COMMENT '状态', 
	version INTEGER NOT NULL COMMENT '版本号（与问题编号共同构成主键）', 
	demo INTEGER NOT NULL COMMENT '结构示例', 
	note VARCHAR(255) COMMENT '备注', 
	updated_by VARCHAR(64) COMMENT '最近修改人', 
	created_at DATETIME NOT NULL COMMENT '创建时间', 
	updated_at DATETIME NOT NULL COMMENT '更新时间', 
	PRIMARY KEY (qno, version)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='PIA 问题项表' COLLATE utf8mb4_general_ci;
CREATE INDEX ix_pia_questions_group ON pia_questions (group_key, status);

CREATE TABLE pia_rules (
	rid VARCHAR(32) NOT NULL COMMENT '规则号', 
	label VARCHAR(128) NOT NULL COMMENT '规则名', 
	scenarios JSON COMMENT '适用场景', 
	question_ids JSON COMMENT '关联问题项', 
	kind VARCHAR(16) NOT NULL COMMENT '检查级别', 
	grade VARCHAR(16) NOT NULL COMMENT '分级', 
	`check` JSON COMMENT '确定性比较式', 
	text TEXT COMMENT '规则正文', 
	action VARCHAR(16) NOT NULL COMMENT '命中动作', 
	source_ref VARCHAR(255) COMMENT '原文出处', 
	status VARCHAR(16) NOT NULL COMMENT '状态', 
	version INTEGER NOT NULL COMMENT '版本号（与规则号共同构成主键）', 
	demo INTEGER NOT NULL COMMENT '结构示例', 
	note VARCHAR(255) COMMENT '备注', 
	updated_by VARCHAR(64) COMMENT '最近修改人', 
	created_at DATETIME NOT NULL COMMENT '创建时间', 
	updated_at DATETIME NOT NULL COMMENT '更新时间', 
	PRIMARY KEY (rid, version)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='PIA 审查规则表' COLLATE utf8mb4_general_ci;
CREATE INDEX ix_pia_rules_kind ON pia_rules (kind, status);

CREATE TABLE pia_scenarios (
	code VARCHAR(16) NOT NULL COMMENT '场景编号', 
	label VARCHAR(64) NOT NULL COMMENT '场景名', 
	kind VARCHAR(16) NOT NULL COMMENT '适用方式', 
	enabled INTEGER NOT NULL COMMENT '是否纳入首期', 
	tree JSON COMMENT '决策树条件', 
	summary VARCHAR(255) COMMENT '一句话说明', 
	source_ref VARCHAR(255) COMMENT '原文出处', 
	status VARCHAR(16) NOT NULL COMMENT '状态', 
	version INTEGER NOT NULL COMMENT '版本号（与场景编号共同构成主键）', 
	demo INTEGER NOT NULL COMMENT '结构示例', 
	note VARCHAR(255) COMMENT '备注', 
	updated_by VARCHAR(64) COMMENT '最近修改人', 
	created_at DATETIME NOT NULL COMMENT '创建时间', 
	updated_at DATETIME NOT NULL COMMENT '更新时间', 
	PRIMARY KEY (code, version)
)CHARSET=utf8mb4 ENGINE=InnoDB COMMENT='PIA 场景表' COLLATE utf8mb4_general_ci;

