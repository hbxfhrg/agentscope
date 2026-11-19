-- AI 值守 · 11-19 增量升级语句（一家租户多把 API Key + 租户管理员登录名）
-- 整份在 DMS 里对目标库执行；开发库 demo_dev_gp 用 dl 执行 ALTER 会被 1142 拒（它只有 CREATE），
-- 宏视那台 hsai 的 hsai_rw 有全部权限、重启时会自己建表，但 username 的唯一索引
-- _ensure_schema 认不到（具名唯一约束不在 indexes 里），所以两边都要跑第 3 节那两句。
-- 全部语句幂等性说明：重复执行第 1/2 节会报「表已存在 / 重复索引」，不影响已有数据；
-- 第 3 节的 ALTER 重复执行会报「列已存在」，同样无副作用。

-- 1) 新表：租户的钥匙（一行一把，一家可以多把）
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

-- 2) 新表的查询索引（「这一家有哪些钥匙、还在用的是哪把」按这两列筛）
CREATE INDEX ix_tenant_keys_tenant ON flow_tenant_keys (tenant_id, status);

-- 3) 租户管理员账号表：加登录名列 + 全局唯一索引
ALTER TABLE flow_admin_accounts ADD COLUMN username VARCHAR(64) NULL COMMENT '管理员登录名（全局唯一，可空=只能按租户 ID 登）';
CREATE UNIQUE INDEX uq_flow_admin_accounts_username ON flow_admin_accounts (username);

-- 4) 可选收尾：老列 key_hash / key_hint 现在只是遗留镜像（读路径已不看它）。
--    等确认没有旧版本进程还在跑同一张库时再执行，先留着不碍事：
-- ALTER TABLE flow_tenants DROP INDEX uq_flow_tenants_key_hash;
-- ALTER TABLE flow_tenants DROP COLUMN key_hash, DROP COLUMN key_hint;
