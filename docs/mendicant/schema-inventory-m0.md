# Mendicant M0 schema inventory and physical/logical decisions

Authoritative audit of revision `0001_sqlite_baseline` (frozen) and mapping to `0002_platform_core`.
All facts below come from running the real `0001` migration on a fresh temporary SQLite file and reading `sqlite_master` plus PRAGMA reflection, cross-checked against `mendicant.db.models`.

## 1. Revision chain and migration organization

- Linear Alembic chain: `0001_sqlite_baseline -> 0002_platform_core` (`down_revision = "0001_sqlite_baseline"`, file `mendicant/alembic/versions/20261228_0002_platform_core.py`).
- PRD 14.1 names a `0003_platform_supporting` revision in its heading, but PRD 7.9 explicitly marks its supporting tables as included in `0002` and PRD 7.3 includes `mcp_servers`, `custom_tools`, and the rest of the new tables. All section 7.2 alterations, all section 7.3 new tables, and all section 7.9 supporting tables live in ONE migration, `0002_platform_core`. No `0003` revision is created by M0.
- `0001` now uses a frozen, standalone `MetaData` snapshot in `mendicant/alembic/baseline_0001.py` (`build_baseline_metadata()`). It never calls `Base.metadata.create_all` or `drop_all` on live models, and never imports `mendicant.db.models`. Upgrading to `0001_sqlite_baseline` alone produces only the 21 baseline ORM tables below plus `alembic_version` and the FTS5 objects, with none of the `0002` columns or tables.
- Baseline DDL verification: every frozen `0001` table and index DDL statement matches the pre-refactor baseline `sqlite_master` DDL byte-for-byte after whitespace normalization.

## 2. Authoritative `0001_sqlite_baseline` `sqlite_master` inventory

Real fresh `0001` database contains **28 rows of type `table`** in `sqlite_master`:

- 21 baseline ORM tables: `agents`, `asset_edges`, `asset_nodes`, `engagements`, `evidence`, `exploration_edges`, `fact_assets`, `facts`, `finding_assets`, `findings`, `goals`, `intent_assets`, `intents`, `llm_pools`, `llm_profiles`, `llm_usage_events`, `skill_governance`, `steering_events`, `tool_approvals`, `tool_executions`, `verification_records`.
- 1 Alembic bookkeeping table: `alembic_version`.
- 1 FTS5 virtual table `facts_fts` plus its 5 shadow tables: `facts_fts_config`, `facts_fts_content`, `facts_fts_data`, `facts_fts_docsize`, `facts_fts_idx`.
- `mcp_servers` and `custom_tools` are NOT in baseline `0001`, despite PRD 14.1's prose claiming they were present. They are created in `0002_platform_core` per PRD 7.3.

### 2.1 Table and column audit (`PRAGMA table_info` plus foreign keys and DDL)

#### `agents` (object of `agents`)

```sql
CREATE TABLE agents (
	name VARCHAR(128) NOT NULL, 
	role VARCHAR(64) NOT NULL, 
	system_prompt TEXT NOT NULL, 
	llm_profile_id VARCHAR(128), 
	allowed_mcp_categories JSON NOT NULL, 
	skill_tags JSON NOT NULL, 
	graph_permissions JSON NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (name)
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `name` | `VARCHAR(128)` | `True` | NULL | `1` |
| `role` | `VARCHAR(64)` | `True` | NULL | `0` |
| `system_prompt` | `TEXT` | `True` | NULL | `0` |
| `llm_profile_id` | `VARCHAR(128)` | `False` | NULL | `0` |
| `allowed_mcp_categories` | `JSON` | `True` | NULL | `0` |
| `skill_tags` | `JSON` | `True` | NULL | `0` |
| `graph_permissions` | `JSON` | `True` | NULL | `0` |
| `status` | `VARCHAR(16)` | `True` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |
| `updated_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

#### `alembic_version` (object of `alembic_version`)

```sql
CREATE TABLE alembic_version (
	version_num VARCHAR(32) NOT NULL, 
	CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `version_num` | `VARCHAR(32)` | `True` | NULL | `1` |

#### `asset_edges` (object of `asset_edges`)

```sql
CREATE TABLE asset_edges (
	id VARCHAR(36) NOT NULL, 
	src_id VARCHAR(36) NOT NULL, 
	dst_id VARCHAR(36) NOT NULL, 
	edge_type VARCHAR(64) NOT NULL, 
	metadata JSON NOT NULL, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(src_id) REFERENCES asset_nodes (id) ON DELETE CASCADE, 
	FOREIGN KEY(dst_id) REFERENCES asset_nodes (id) ON DELETE CASCADE
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `src_id` | `VARCHAR(36)` | `True` | NULL | `0` |
| `dst_id` | `VARCHAR(36)` | `True` | NULL | `0` |
| `edge_type` | `VARCHAR(64)` | `True` | NULL | `0` |
| `metadata` | `JSON` | `True` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |
| `updated_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

Foreign keys:
- `dst_id` -> `asset_nodes.id` (on update `NO ACTION`, on delete `CASCADE`, id `0`)
- `src_id` -> `asset_nodes.id` (on update `NO ACTION`, on delete `CASCADE`, id `1`)

#### `asset_nodes` (object of `asset_nodes`)

```sql
CREATE TABLE asset_nodes (
	id VARCHAR(36) NOT NULL, 
	node_type VARCHAR(32) NOT NULL, 
	value VARCHAR(512) NOT NULL, 
	metadata JSON NOT NULL, 
	source_intent_id VARCHAR(36), 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(source_intent_id) REFERENCES intents (id) ON DELETE SET NULL
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `node_type` | `VARCHAR(32)` | `True` | NULL | `0` |
| `value` | `VARCHAR(512)` | `True` | NULL | `0` |
| `metadata` | `JSON` | `True` | NULL | `0` |
| `source_intent_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |
| `updated_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

Foreign keys:
- `source_intent_id` -> `intents.id` (on update `NO ACTION`, on delete `SET NULL`, id `0`)

#### `engagements` (object of `engagements`)

```sql
CREATE TABLE engagements (
	id VARCHAR(36) NOT NULL, 
	name VARCHAR(256) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	retention_policy JSON NOT NULL, 
	started_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	closed_at DATETIME, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id)
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `name` | `VARCHAR(256)` | `True` | NULL | `0` |
| `status` | `VARCHAR(16)` | `True` | NULL | `0` |
| `retention_policy` | `JSON` | `True` | NULL | `0` |
| `started_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |
| `closed_at` | `DATETIME` | `False` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |
| `updated_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

#### `evidence` (object of `evidence`)

```sql
CREATE TABLE evidence (
	id VARCHAR(36) NOT NULL, 
	finding_id VARCHAR(36), 
	intent_id VARCHAR(36), 
	engagement_id VARCHAR(36), 
	tool_name VARCHAR(128) NOT NULL, 
	source VARCHAR(256), 
	acquired_at DATETIME, 
	sha256 VARCHAR(64), 
	retention VARCHAR(32) NOT NULL, 
	ref VARCHAR(1024), 
	content_preview TEXT, 
	metadata JSON NOT NULL, 
	correlation_id VARCHAR(36), 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(finding_id) REFERENCES findings (id) ON DELETE CASCADE, 
	FOREIGN KEY(intent_id) REFERENCES intents (id) ON DELETE SET NULL, 
	FOREIGN KEY(engagement_id) REFERENCES engagements (id) ON DELETE SET NULL
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `finding_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `intent_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `engagement_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `tool_name` | `VARCHAR(128)` | `True` | NULL | `0` |
| `source` | `VARCHAR(256)` | `False` | NULL | `0` |
| `acquired_at` | `DATETIME` | `False` | NULL | `0` |
| `sha256` | `VARCHAR(64)` | `False` | NULL | `0` |
| `retention` | `VARCHAR(32)` | `True` | NULL | `0` |
| `ref` | `VARCHAR(1024)` | `False` | NULL | `0` |
| `content_preview` | `TEXT` | `False` | NULL | `0` |
| `metadata` | `JSON` | `True` | NULL | `0` |
| `correlation_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

Foreign keys:
- `engagement_id` -> `engagements.id` (on update `NO ACTION`, on delete `SET NULL`, id `0`)
- `intent_id` -> `intents.id` (on update `NO ACTION`, on delete `SET NULL`, id `1`)
- `finding_id` -> `findings.id` (on update `NO ACTION`, on delete `CASCADE`, id `2`)

#### `exploration_edges` (object of `exploration_edges`)

```sql
CREATE TABLE exploration_edges (
	id VARCHAR(36) NOT NULL, 
	engagement_id VARCHAR(36) NOT NULL, 
	src_type VARCHAR(16) NOT NULL, 
	src_id VARCHAR(36) NOT NULL, 
	dst_type VARCHAR(16) NOT NULL, 
	dst_id VARCHAR(36) NOT NULL, 
	relation VARCHAR(24) NOT NULL, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(engagement_id) REFERENCES engagements (id) ON DELETE CASCADE
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `engagement_id` | `VARCHAR(36)` | `True` | NULL | `0` |
| `src_type` | `VARCHAR(16)` | `True` | NULL | `0` |
| `src_id` | `VARCHAR(36)` | `True` | NULL | `0` |
| `dst_type` | `VARCHAR(16)` | `True` | NULL | `0` |
| `dst_id` | `VARCHAR(36)` | `True` | NULL | `0` |
| `relation` | `VARCHAR(24)` | `True` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

Foreign keys:
- `engagement_id` -> `engagements.id` (on update `NO ACTION`, on delete `CASCADE`, id `0`)

#### `fact_assets` (object of `fact_assets`)

```sql
CREATE TABLE fact_assets (
	fact_id VARCHAR(36) NOT NULL, 
	asset_node_id VARCHAR(36) NOT NULL, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (fact_id, asset_node_id), 
	FOREIGN KEY(fact_id) REFERENCES facts (id) ON DELETE CASCADE, 
	FOREIGN KEY(asset_node_id) REFERENCES asset_nodes (id) ON DELETE CASCADE
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `fact_id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `asset_node_id` | `VARCHAR(36)` | `True` | NULL | `2` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

Foreign keys:
- `asset_node_id` -> `asset_nodes.id` (on update `NO ACTION`, on delete `CASCADE`, id `0`)
- `fact_id` -> `facts.id` (on update `NO ACTION`, on delete `CASCADE`, id `1`)

#### `facts` (object of `facts`)

```sql
CREATE TABLE facts (
	id VARCHAR(36) NOT NULL, 
	engagement_id VARCHAR(36) NOT NULL, 
	statement TEXT NOT NULL, 
	summary TEXT, 
	source_intent_id VARCHAR(36), 
	metadata JSON NOT NULL, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(engagement_id) REFERENCES engagements (id) ON DELETE CASCADE, 
	FOREIGN KEY(source_intent_id) REFERENCES intents (id) ON DELETE SET NULL
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `engagement_id` | `VARCHAR(36)` | `True` | NULL | `0` |
| `statement` | `TEXT` | `True` | NULL | `0` |
| `summary` | `TEXT` | `False` | NULL | `0` |
| `source_intent_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `metadata` | `JSON` | `True` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |
| `updated_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

Foreign keys:
- `source_intent_id` -> `intents.id` (on update `NO ACTION`, on delete `SET NULL`, id `0`)
- `engagement_id` -> `engagements.id` (on update `NO ACTION`, on delete `CASCADE`, id `1`)

#### `facts_fts` (object of `facts_fts`)

Virtual/shadow DDL:
```sql
CREATE VIRTUAL TABLE facts_fts USING fts5(fact_id UNINDEXED, engagement_id UNINDEXED, statement, summary, tokenize='unicode61')
```

#### `facts_fts_config` (object of `facts_fts_config`)

Virtual/shadow DDL:
```sql
CREATE TABLE 'facts_fts_config'(k PRIMARY KEY, v) WITHOUT ROWID
```

#### `facts_fts_content` (object of `facts_fts_content`)

Virtual/shadow DDL:
```sql
CREATE TABLE 'facts_fts_content'(id INTEGER PRIMARY KEY, c0, c1, c2, c3)
```

#### `facts_fts_data` (object of `facts_fts_data`)

Virtual/shadow DDL:
```sql
CREATE TABLE 'facts_fts_data'(id INTEGER PRIMARY KEY, block BLOB)
```

#### `facts_fts_docsize` (object of `facts_fts_docsize`)

Virtual/shadow DDL:
```sql
CREATE TABLE 'facts_fts_docsize'(id INTEGER PRIMARY KEY, sz BLOB)
```

#### `facts_fts_idx` (object of `facts_fts_idx`)

Virtual/shadow DDL:
```sql
CREATE TABLE 'facts_fts_idx'(segid, term, pgno, PRIMARY KEY(segid, term)) WITHOUT ROWID
```

#### `finding_assets` (object of `finding_assets`)

```sql
CREATE TABLE finding_assets (
	finding_id VARCHAR(36) NOT NULL, 
	asset_node_id VARCHAR(36) NOT NULL, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (finding_id, asset_node_id), 
	FOREIGN KEY(finding_id) REFERENCES findings (id) ON DELETE CASCADE, 
	FOREIGN KEY(asset_node_id) REFERENCES asset_nodes (id) ON DELETE CASCADE
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `finding_id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `asset_node_id` | `VARCHAR(36)` | `True` | NULL | `2` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

Foreign keys:
- `asset_node_id` -> `asset_nodes.id` (on update `NO ACTION`, on delete `CASCADE`, id `0`)
- `finding_id` -> `findings.id` (on update `NO ACTION`, on delete `CASCADE`, id `1`)

#### `findings` (object of `findings`)

```sql
CREATE TABLE findings (
	id VARCHAR(36) NOT NULL, 
	intent_id VARCHAR(36), 
	node_id VARCHAR(36), 
	title VARCHAR(512) NOT NULL, 
	description TEXT, 
	severity VARCHAR(16) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	engagement_id VARCHAR(36), 
	verified_by VARCHAR(128), 
	verified_at DATETIME, 
	verification_id VARCHAR(36), 
	retracted_by VARCHAR(128), 
	retraction_reason TEXT, 
	retracted_at DATETIME, 
	supersedes_id VARCHAR(36), 
	metadata JSON NOT NULL, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(intent_id) REFERENCES intents (id) ON DELETE SET NULL, 
	FOREIGN KEY(node_id) REFERENCES asset_nodes (id) ON DELETE SET NULL, 
	FOREIGN KEY(engagement_id) REFERENCES engagements (id) ON DELETE SET NULL, 
	CONSTRAINT fk_findings_verification_id FOREIGN KEY(verification_id) REFERENCES verification_records (id) ON DELETE SET NULL
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `intent_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `node_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `title` | `VARCHAR(512)` | `True` | NULL | `0` |
| `description` | `TEXT` | `False` | NULL | `0` |
| `severity` | `VARCHAR(16)` | `True` | NULL | `0` |
| `status` | `VARCHAR(16)` | `True` | NULL | `0` |
| `engagement_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `verified_by` | `VARCHAR(128)` | `False` | NULL | `0` |
| `verified_at` | `DATETIME` | `False` | NULL | `0` |
| `verification_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `retracted_by` | `VARCHAR(128)` | `False` | NULL | `0` |
| `retraction_reason` | `TEXT` | `False` | NULL | `0` |
| `retracted_at` | `DATETIME` | `False` | NULL | `0` |
| `supersedes_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `metadata` | `JSON` | `True` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |
| `updated_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

Foreign keys:
- `verification_id` -> `verification_records.id` (on update `NO ACTION`, on delete `SET NULL`, id `0`)
- `engagement_id` -> `engagements.id` (on update `NO ACTION`, on delete `SET NULL`, id `1`)
- `node_id` -> `asset_nodes.id` (on update `NO ACTION`, on delete `SET NULL`, id `2`)
- `intent_id` -> `intents.id` (on update `NO ACTION`, on delete `SET NULL`, id `3`)

#### `goals` (object of `goals`)

```sql
CREATE TABLE goals (
	id VARCHAR(36) NOT NULL, 
	parent_id VARCHAR(36), 
	title VARCHAR(512) NOT NULL, 
	description TEXT, 
	status VARCHAR(32) NOT NULL, 
	completion_criteria JSON NOT NULL, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(parent_id) REFERENCES goals (id) ON DELETE SET NULL
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `parent_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `title` | `VARCHAR(512)` | `True` | NULL | `0` |
| `description` | `TEXT` | `False` | NULL | `0` |
| `status` | `VARCHAR(32)` | `True` | NULL | `0` |
| `completion_criteria` | `JSON` | `True` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |
| `updated_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

Foreign keys:
- `parent_id` -> `goals.id` (on update `NO ACTION`, on delete `SET NULL`, id `0`)

#### `intent_assets` (object of `intent_assets`)

```sql
CREATE TABLE intent_assets (
	intent_id VARCHAR(36) NOT NULL, 
	asset_node_id VARCHAR(36) NOT NULL, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (intent_id, asset_node_id), 
	FOREIGN KEY(intent_id) REFERENCES intents (id) ON DELETE CASCADE, 
	FOREIGN KEY(asset_node_id) REFERENCES asset_nodes (id) ON DELETE CASCADE
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `intent_id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `asset_node_id` | `VARCHAR(36)` | `True` | NULL | `2` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

Foreign keys:
- `asset_node_id` -> `asset_nodes.id` (on update `NO ACTION`, on delete `CASCADE`, id `0`)
- `intent_id` -> `intents.id` (on update `NO ACTION`, on delete `CASCADE`, id `1`)

#### `intents` (object of `intents`)

```sql
CREATE TABLE intents (
	id VARCHAR(36) NOT NULL, 
	goal_id VARCHAR(36), 
	engagement_id VARCHAR(36), 
	instruction TEXT NOT NULL, 
	status VARCHAR(32) NOT NULL, 
	priority INTEGER NOT NULL, 
	worker_id VARCHAR(128), 
	attempts INTEGER NOT NULL, 
	max_attempts INTEGER NOT NULL, 
	skill_tags JSON NOT NULL, 
	allowed_mcp_categories JSON NOT NULL, 
	started_at DATETIME, 
	finished_at DATETIME, 
	error TEXT, 
	correlation_id VARCHAR(36), 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(goal_id) REFERENCES goals (id) ON DELETE SET NULL, 
	FOREIGN KEY(engagement_id) REFERENCES engagements (id) ON DELETE SET NULL
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `goal_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `engagement_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `instruction` | `TEXT` | `True` | NULL | `0` |
| `status` | `VARCHAR(32)` | `True` | NULL | `0` |
| `priority` | `INTEGER` | `True` | NULL | `0` |
| `worker_id` | `VARCHAR(128)` | `False` | NULL | `0` |
| `attempts` | `INTEGER` | `True` | NULL | `0` |
| `max_attempts` | `INTEGER` | `True` | NULL | `0` |
| `skill_tags` | `JSON` | `True` | NULL | `0` |
| `allowed_mcp_categories` | `JSON` | `True` | NULL | `0` |
| `started_at` | `DATETIME` | `False` | NULL | `0` |
| `finished_at` | `DATETIME` | `False` | NULL | `0` |
| `error` | `TEXT` | `False` | NULL | `0` |
| `correlation_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |
| `updated_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

Foreign keys:
- `engagement_id` -> `engagements.id` (on update `NO ACTION`, on delete `SET NULL`, id `0`)
- `goal_id` -> `goals.id` (on update `NO ACTION`, on delete `SET NULL`, id `1`)

#### `llm_pools` (object of `llm_pools`)

```sql
CREATE TABLE llm_pools (
	id VARCHAR(64) NOT NULL, 
	name VARCHAR(128) NOT NULL, 
	strategy VARCHAR(32) NOT NULL, 
	members JSON NOT NULL, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (name)
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(64)` | `True` | NULL | `1` |
| `name` | `VARCHAR(128)` | `True` | NULL | `0` |
| `strategy` | `VARCHAR(32)` | `True` | NULL | `0` |
| `members` | `JSON` | `True` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |
| `updated_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

#### `llm_profiles` (object of `llm_profiles`)

```sql
CREATE TABLE llm_profiles (
	id VARCHAR(64) NOT NULL, 
	name VARCHAR(128) NOT NULL, 
	provider VARCHAR(64) NOT NULL, 
	model VARCHAR(192) NOT NULL, 
	base_url VARCHAR(512), 
	api_key_env VARCHAR(128), 
	secret_ref VARCHAR(256), 
	temperature FLOAT, 
	max_tokens INTEGER, 
	timeout_s FLOAT NOT NULL, 
	max_concurrent INTEGER NOT NULL, 
	context_window_k INTEGER, 
	keep_alive VARCHAR(32), 
	extra_params JSON NOT NULL, 
	health VARCHAR(16) NOT NULL, 
	cooldown_until DATETIME, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (name)
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(64)` | `True` | NULL | `1` |
| `name` | `VARCHAR(128)` | `True` | NULL | `0` |
| `provider` | `VARCHAR(64)` | `True` | NULL | `0` |
| `model` | `VARCHAR(192)` | `True` | NULL | `0` |
| `base_url` | `VARCHAR(512)` | `False` | NULL | `0` |
| `api_key_env` | `VARCHAR(128)` | `False` | NULL | `0` |
| `secret_ref` | `VARCHAR(256)` | `False` | NULL | `0` |
| `temperature` | `FLOAT` | `False` | NULL | `0` |
| `max_tokens` | `INTEGER` | `False` | NULL | `0` |
| `timeout_s` | `FLOAT` | `True` | NULL | `0` |
| `max_concurrent` | `INTEGER` | `True` | NULL | `0` |
| `context_window_k` | `INTEGER` | `False` | NULL | `0` |
| `keep_alive` | `VARCHAR(32)` | `False` | NULL | `0` |
| `extra_params` | `JSON` | `True` | NULL | `0` |
| `health` | `VARCHAR(16)` | `True` | NULL | `0` |
| `cooldown_until` | `DATETIME` | `False` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |
| `updated_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

#### `llm_usage_events` (object of `llm_usage_events`)

```sql
CREATE TABLE llm_usage_events (
	id INTEGER NOT NULL, 
	profile_id VARCHAR(64) NOT NULL, 
	pool_id VARCHAR(64), 
	agent_name VARCHAR(128), 
	priority INTEGER NOT NULL, 
	ok BOOLEAN NOT NULL, 
	error_class VARCHAR(32), 
	input_tokens INTEGER NOT NULL, 
	output_tokens INTEGER NOT NULL, 
	cached_tokens INTEGER NOT NULL, 
	latency_ms FLOAT NOT NULL, 
	cost_usd FLOAT, 
	correlation_id VARCHAR(36), 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id)
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `INTEGER` | `True` | NULL | `1` |
| `profile_id` | `VARCHAR(64)` | `True` | NULL | `0` |
| `pool_id` | `VARCHAR(64)` | `False` | NULL | `0` |
| `agent_name` | `VARCHAR(128)` | `False` | NULL | `0` |
| `priority` | `INTEGER` | `True` | NULL | `0` |
| `ok` | `BOOLEAN` | `True` | NULL | `0` |
| `error_class` | `VARCHAR(32)` | `False` | NULL | `0` |
| `input_tokens` | `INTEGER` | `True` | NULL | `0` |
| `output_tokens` | `INTEGER` | `True` | NULL | `0` |
| `cached_tokens` | `INTEGER` | `True` | NULL | `0` |
| `latency_ms` | `FLOAT` | `True` | NULL | `0` |
| `cost_usd` | `FLOAT` | `False` | NULL | `0` |
| `correlation_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

#### `skill_governance` (object of `skill_governance`)

```sql
CREATE TABLE skill_governance (
	id VARCHAR(36) NOT NULL, 
	name VARCHAR(128) NOT NULL, 
	version VARCHAR(64) NOT NULL, 
	origin VARCHAR(256) NOT NULL, 
	trust VARCHAR(32) NOT NULL, 
	permissions JSON NOT NULL, 
	source VARCHAR(256) NOT NULL, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (name)
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `name` | `VARCHAR(128)` | `True` | NULL | `0` |
| `version` | `VARCHAR(64)` | `True` | NULL | `0` |
| `origin` | `VARCHAR(256)` | `True` | NULL | `0` |
| `trust` | `VARCHAR(32)` | `True` | NULL | `0` |
| `permissions` | `JSON` | `True` | NULL | `0` |
| `source` | `VARCHAR(256)` | `True` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |
| `updated_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

#### `steering_events` (object of `steering_events`)

```sql
CREATE TABLE steering_events (
	id VARCHAR(36) NOT NULL, 
	operator_input TEXT NOT NULL, 
	classification VARCHAR(32) NOT NULL, 
	action JSON NOT NULL, 
	confirmed BOOLEAN NOT NULL, 
	applied BOOLEAN NOT NULL, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id)
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `operator_input` | `TEXT` | `True` | NULL | `0` |
| `classification` | `VARCHAR(32)` | `True` | NULL | `0` |
| `action` | `JSON` | `True` | NULL | `0` |
| `confirmed` | `BOOLEAN` | `True` | NULL | `0` |
| `applied` | `BOOLEAN` | `True` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

#### `tool_approvals` (object of `tool_approvals`)

```sql
CREATE TABLE tool_approvals (
	id VARCHAR(36) NOT NULL, 
	intent_id VARCHAR(36), 
	tool_name VARCHAR(128) NOT NULL, 
	args JSON NOT NULL, 
	args_sha256 VARCHAR(64), 
	policy_revision INTEGER, 
	correlation_id VARCHAR(36), 
	metadata JSON NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	decided_by VARCHAR(128), 
	decided_at DATETIME, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(intent_id) REFERENCES intents (id) ON DELETE SET NULL
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `intent_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `tool_name` | `VARCHAR(128)` | `True` | NULL | `0` |
| `args` | `JSON` | `True` | NULL | `0` |
| `args_sha256` | `VARCHAR(64)` | `False` | NULL | `0` |
| `policy_revision` | `INTEGER` | `False` | NULL | `0` |
| `correlation_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `metadata` | `JSON` | `True` | NULL | `0` |
| `status` | `VARCHAR(16)` | `True` | NULL | `0` |
| `decided_by` | `VARCHAR(128)` | `False` | NULL | `0` |
| `decided_at` | `DATETIME` | `False` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

Foreign keys:
- `intent_id` -> `intents.id` (on update `NO ACTION`, on delete `SET NULL`, id `0`)

#### `tool_executions` (object of `tool_executions`)

```sql
CREATE TABLE tool_executions (
	id VARCHAR(36) NOT NULL, 
	intent_id VARCHAR(36), 
	approval_id VARCHAR(36), 
	tool_name VARCHAR(128) NOT NULL, 
	args JSON NOT NULL, 
	duration_ms FLOAT NOT NULL, 
	exit_status VARCHAR(16) NOT NULL, 
	blocked_by_scope BOOLEAN NOT NULL, 
	correlation_id VARCHAR(36), 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(intent_id) REFERENCES intents (id) ON DELETE SET NULL, 
	FOREIGN KEY(approval_id) REFERENCES tool_approvals (id) ON DELETE SET NULL
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `intent_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `approval_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `tool_name` | `VARCHAR(128)` | `True` | NULL | `0` |
| `args` | `JSON` | `True` | NULL | `0` |
| `duration_ms` | `FLOAT` | `True` | NULL | `0` |
| `exit_status` | `VARCHAR(16)` | `True` | NULL | `0` |
| `blocked_by_scope` | `BOOLEAN` | `True` | NULL | `0` |
| `correlation_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

Foreign keys:
- `approval_id` -> `tool_approvals.id` (on update `NO ACTION`, on delete `SET NULL`, id `0`)
- `intent_id` -> `intents.id` (on update `NO ACTION`, on delete `SET NULL`, id `1`)

#### `verification_records` (object of `verification_records`)

```sql
CREATE TABLE verification_records (
	id VARCHAR(36) NOT NULL, 
	finding_id VARCHAR(36) NOT NULL, 
	engagement_id VARCHAR(36), 
	reviewer VARCHAR(128) NOT NULL, 
	method VARCHAR(32) NOT NULL, 
	evidence_ids JSON NOT NULL, 
	claim_sha256 VARCHAR(64), 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(finding_id) REFERENCES findings (id) ON DELETE CASCADE, 
	FOREIGN KEY(engagement_id) REFERENCES engagements (id) ON DELETE SET NULL
)
```

| Column | Type | Not null | Default | PK position |
|---|---|---|---|---|
| `id` | `VARCHAR(36)` | `True` | NULL | `1` |
| `finding_id` | `VARCHAR(36)` | `True` | NULL | `0` |
| `engagement_id` | `VARCHAR(36)` | `False` | NULL | `0` |
| `reviewer` | `VARCHAR(128)` | `True` | NULL | `0` |
| `method` | `VARCHAR(32)` | `True` | NULL | `0` |
| `evidence_ids` | `JSON` | `True` | NULL | `0` |
| `claim_sha256` | `VARCHAR(64)` | `False` | NULL | `0` |
| `created_at` | `DATETIME` | `True` | `CURRENT_TIMESTAMP` | `0` |

Foreign keys:
- `engagement_id` -> `engagements.id` (on update `NO ACTION`, on delete `SET NULL`, id `0`)
- `finding_id` -> `findings.id` (on update `NO ACTION`, on delete `CASCADE`, id `1`)

### 2.2 Index names from `sqlite_master`

Total `type = 'index'` rows in `sqlite_master` at `0001`: **60** (36 named explicit indexes with DDL plus 24 implicit `sqlite_autoindex_*` entries).

| Index name (`sqlite_master.name`) | Table | Origin / DDL |
|---|---|---|
| `ix_agents_status` | `agents` | `CREATE INDEX ix_agents_status` |
| `ix_asset_nodes_node_type` | `asset_nodes` | `CREATE INDEX ix_asset_nodes_node_type` |
| `ix_engagements_status` | `engagements` | `CREATE INDEX ix_engagements_status` |
| `ix_evidence_correlation_id` | `evidence` | `CREATE INDEX ix_evidence_correlation_id` |
| `ix_evidence_engagement_id` | `evidence` | `CREATE INDEX ix_evidence_engagement_id` |
| `ix_evidence_finding_id` | `evidence` | `CREATE INDEX ix_evidence_finding_id` |
| `ix_evidence_intent_id` | `evidence` | `CREATE INDEX ix_evidence_intent_id` |
| `ix_exploration_edges_dst` | `exploration_edges` | `CREATE INDEX ix_exploration_edges_dst` |
| `ix_exploration_edges_engagement_id` | `exploration_edges` | `CREATE INDEX ix_exploration_edges_engagement_id` |
| `ix_exploration_edges_engagement_relation` | `exploration_edges` | `CREATE INDEX ix_exploration_edges_engagement_relation` |
| `ix_facts_engagement_created` | `facts` | `CREATE INDEX ix_facts_engagement_created` |
| `ix_facts_engagement_id` | `facts` | `CREATE INDEX ix_facts_engagement_id` |
| `ix_facts_source_intent_id` | `facts` | `CREATE INDEX ix_facts_source_intent_id` |
| `ix_findings_engagement_id` | `findings` | `CREATE INDEX ix_findings_engagement_id` |
| `ix_findings_intent_id` | `findings` | `CREATE INDEX ix_findings_intent_id` |
| `ix_findings_severity` | `findings` | `CREATE INDEX ix_findings_severity` |
| `ix_findings_status` | `findings` | `CREATE INDEX ix_findings_status` |
| `ix_goals_parent_id` | `goals` | `CREATE INDEX ix_goals_parent_id` |
| `ix_goals_status` | `goals` | `CREATE INDEX ix_goals_status` |
| `ix_intents_claim` | `intents` | `CREATE INDEX ix_intents_claim` |
| `ix_intents_correlation_id` | `intents` | `CREATE INDEX ix_intents_correlation_id` |
| `ix_intents_engagement_id` | `intents` | `CREATE INDEX ix_intents_engagement_id` |
| `ix_intents_goal_id` | `intents` | `CREATE INDEX ix_intents_goal_id` |
| `ix_llm_usage_events_agent_created` | `llm_usage_events` | `CREATE INDEX ix_llm_usage_events_agent_created` |
| `ix_llm_usage_events_correlation_id` | `llm_usage_events` | `CREATE INDEX ix_llm_usage_events_correlation_id` |
| `ix_llm_usage_events_profile_created` | `llm_usage_events` | `CREATE INDEX ix_llm_usage_events_profile_created` |
| `ix_steering_events_confirmed_created` | `steering_events` | `CREATE INDEX ix_steering_events_confirmed_created` |
| `ix_tool_approvals_correlation_id` | `tool_approvals` | `CREATE INDEX ix_tool_approvals_correlation_id` |
| `ix_tool_approvals_status` | `tool_approvals` | `CREATE INDEX ix_tool_approvals_status` |
| `ix_tool_executions_correlation_id` | `tool_executions` | `CREATE INDEX ix_tool_executions_correlation_id` |
| `ix_tool_executions_intent_id` | `tool_executions` | `CREATE INDEX ix_tool_executions_intent_id` |
| `ix_verification_records_engagement_id` | `verification_records` | `CREATE INDEX ix_verification_records_engagement_id` |
| `ix_verification_records_finding_id` | `verification_records` | `CREATE INDEX ix_verification_records_finding_id` |
| `sqlite_autoindex_agents_1` | `agents` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_alembic_version_1` | `alembic_version` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_asset_edges_1` | `asset_edges` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_asset_nodes_1` | `asset_nodes` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_engagements_1` | `engagements` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_evidence_1` | `evidence` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_exploration_edges_1` | `exploration_edges` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_fact_assets_1` | `fact_assets` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_facts_1` | `facts` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_finding_assets_1` | `finding_assets` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_findings_1` | `findings` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_goals_1` | `goals` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_intent_assets_1` | `intent_assets` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_intents_1` | `intents` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_llm_pools_1` | `llm_pools` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_llm_pools_2` | `llm_pools` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_llm_profiles_1` | `llm_profiles` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_llm_profiles_2` | `llm_profiles` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_skill_governance_1` | `skill_governance` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_skill_governance_2` | `skill_governance` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_steering_events_1` | `steering_events` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_tool_approvals_1` | `tool_approvals` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_tool_executions_1` | `tool_executions` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `sqlite_autoindex_verification_records_1` | `verification_records` | implicit autoindex (UNIQUE constraint or non-INTEGER PRIMARY KEY) |
| `uq_asset_edges_src_dst_type` | `asset_edges` | `CREATE UNIQUE INDEX uq_asset_edges_src_dst_type` |
| `uq_asset_nodes_type_value` | `asset_nodes` | `CREATE UNIQUE INDEX uq_asset_nodes_type_value` |
| `uq_exploration_edge` | `exploration_edges` | `CREATE UNIQUE INDEX uq_exploration_edge` |

### 2.3 Triggers and FTS5 DDL at `0001`

- Trigger `facts_ad` on `facts`: `CREATE TRIGGER facts_ad AFTER DELETE ON facts BEGIN DELETE FROM facts_fts WHERE rowid = old.rowid; END`
- Trigger `facts_ai` on `facts`: `CREATE TRIGGER facts_ai AFTER INSERT ON facts BEGIN INSERT INTO facts_fts(rowid, fact_id, engagement_id, statement, summary) VALUES (new.rowid, new.id, new.engagement_id, new.statement, COALESCE(new.summary, '')); END`
- Trigger `facts_au` on `facts`: `CREATE TRIGGER facts_au AFTER UPDATE ON facts BEGIN DELETE FROM facts_fts WHERE rowid = old.rowid; INSERT INTO facts_fts(rowid, fact_id, engagement_id, statement, summary) VALUES (new.rowid, new.id, new.engagement_id, new.statement, COALESCE(new.summary, '')); END`

## 3. Logical PRD names vs physical names and table counts

| PRD logical reference | Physical baseline / head name | Decision |
|---|---|---|
| `companies` (PRD 14.1 prose) | No table in `0001`; company scoping uses `company VARCHAR(256)` on `engagements`, `asset_nodes`, `asset_edges` | Do not invent a `companies` table not specified in PRD 7.2/7.3. Company dimension is the `company` string column per 7.2. |
| `approvals` / `agent_runs` / `traffic_flows` (14.1 prose) | `tool_approvals`, `intents` (+ `worker_steps` for runs), `traffic_interactions` | Use physical PRD section 7 names matching models 1:1. |
| `Asset` / asset table | `asset_nodes` (edges `asset_edges`) | Keep baseline physical table names, no rename needed. |
| `mcp_servers`, `custom_tools` (14.1 wrongly lists in baseline) | Created in `0002_platform_core` | Exact columns per PRD 7.3. Existing `mendicant/tools/custom_mcp.py` runtime code untouched. |
| `metadata` JSON columns (`asset_nodes`, `worker_steps`, etc.) | Physical DB column `metadata`, ORM attribute `metadata_json` | `metadata` is reserved on Declarative `Base`. Mapping via `mapped_column("metadata", JSON, ...)` keeps 1:1 physical name parity. |

Table counts:

- `0001_sqlite_baseline`: 21 ORM tables (plus `alembic_version` and FTS5 objects).
- `0002_platform_core` (head): **43 ORM tables**, consisting of the 21 retained baseline tables plus **22 new tables**: `activity_events`, `admin_users`, `app_settings`, `artifact_blobs`, `artifacts`, `audit_log`, `auth_sessions`, `chat_messages`, `chat_runs`, `chat_sessions`, `custom_tools`, `engagement_assets`, `finding_evidence`, `finding_retests`, `llm_call_records`, `mcp_servers`, `role_configs`, `steering_actions`, `task_plans`, `traffic_interactions`, `trusted_rules`, `worker_steps`.
- Physical `sqlite_master` table rows at head: **56** = 43 model tables + `alembic_version` + 6 rows for `facts_fts` (virtual + 5 shadows) + 6 rows for `worker_steps_fts` (virtual + 5 shadows).
- `Base.metadata.create_all` fresh databases and Alembic-migrated databases are verified equal on: table sets, column names/types/nullability/PK flags/server defaults, FK column/target/ondelete specs, index names/columns/unique flags/partial predicates, unique constraints, and CHECK constraints. `alembic check` also reports zero diffs.

## 4. Physical / behavioral decisions and PRD reconciliations

1. **`tool_executions.engagement_id` stays NULLABLE (`VARCHAR(36)` FK `engagements.id` ON DELETE SET NULL).** PRD 14.1 item 4 says set NOT NULL after backfill, but PRD 4.1 and 7.2 specify standalone chat tool runs and explicitly ask for nullable `engagement_id`. `0002` backfills from `intents.engagement_id` via `intent_id` where `intent_id` is non-NULL; rows with NULL `intent_id` (standalone runs) and intents without an engagement stay NULL. Documented here as the authoritative choice.
2. **`engagements.status` Python default is `'draft'`, DB server default is unchanged (none).** Legacy ORM callers such as `open_engagement` (`Engagement(name=...)`) and `build_runtime` create engagements without a status and pass all existing tests. The new Python default aligns new ORM rows with the PRD task lifecycle without altering existing column DDL. Legacy status mapping in `0002`:

| Legacy `engagements.status` value | Condition | Mapped status |
|---|---|---|
| `archived` | always | `archived` |
| `active` | has intent in `('queued', 'running')` | `paused` |
| `active` | no open intent | `draft` |
| `draft`, `queued`, `starting`, `running`, `pausing`, `paused`, `stopping`, `completed`, `stopped`, `failed`, `interrupted` | always | unchanged |
| any other legacy value | always | `draft` |

   Legacy `intents.status` values are left unchanged (not rewritten to `draft`/`failed` or `last_error`); `0002` does not add `last_error` to `intents` because PRD 7.2 does not list that column, and TaskEngine only dispatches `running` tasks so legacy `queued` intents never auto-start.

3. **Batch-added foreign keys have explicit constraint names.** Alembic `batch_alter_table` raises `ValueError: Constraint must have a name` for unnamed FKs passed via `add_column`. Named FKs used in both model and migration: `fk_goals_engagement_id`, `fk_facts_superseded_by_id`, `fk_evidence_artifact_id`, `fk_evidence_traffic_interaction_id`, `fk_tool_executions_artifact_id`, `fk_tool_executions_engagement_id`. Existing `fk_findings_verification_id` on `findings.verification_id` is preserved by batch recreate.
4. **FK `ondelete` choices where PRD leaves it open:** `worker_steps.engagement_id` ON DELETE CASCADE (per M0 task spec); `worker_steps.artifact_id` ON DELETE SET NULL; `traffic_interactions.engagement_id` ON DELETE CASCADE; `traffic_interactions.req_body_artifact_id` and `res_body_artifact_id` ON DELETE SET NULL; `llm_call_records.request_artifact_id` and `response_artifact_id` ON DELETE SET NULL. `tool_approvals.engagement_id` and `llm_usage_events.engagement_id` are plain nullable indexed `VARCHAR(36)` columns without FKs, matching PRD 7.2's column list (no FK specified there). `engagement_id` and `session_id` on `activity_events` likewise have indexes (composite with `id`) and no FK, matching PRD 7.3.
5. **Asset uniqueness and `credential` legacy handling:** `uq_asset_nodes_type_value` is dropped and replaced by `uq_asset_nodes_company_type_value` on `(company, node_type, value)`, with non-unique index `ix_asset_nodes_company_node_type` on `(company, node_type)`. `asset_nodes.company` defaults to `''` (`server_default=''`, `in_scope` defaults to `1`). Dedupe runs before creating the new unique index, chooses the lowest-`rowid` node as survivor, re-inserts remapped edges with `INSERT OR IGNORE` (avoiding `uq_asset_edges_src_dst_type` collisions), merges `intent_assets`/`fact_assets`/`finding_assets` via `INSERT OR IGNORE` plus loser delete, updates `findings.node_id`, deletes loser nodes, and logs the merge count through Python logging (no stdout print, keeping CLI JSON output clean). `ASSET_NODE_TYPES` is exactly the 10 PRD values; `'credential'` is excluded from `upsert_node` new inserts and existing `'credential'` rows stay readable. Canonical value stays in `value`, `upsert_node` copies and merges caller metadata cleanly via SQL `json_patch` and refreshes `last_seen_at`.
6. **Reverse indexes and index names:** explicit reverse indexes `ix_intent_assets_asset`, `ix_fact_assets_asset`, `ix_finding_assets_asset` on `asset_node_id` (composite PKs retained). Composite and partial indexes carry explicit names in both `__table_args__` and migration DDL so `alembic check` and reflection match exactly.
7. **`server_default` policy:** new columns with PRD defaults specify both ORM `default` and SQLAlchemy `server_default` (`text(...)` for literals, `func.now()` for timestamps), so non-ORM inserts, batch backfills, and `create_all` agree. `compare_server_default=True` and `compare_type=True` are enabled in `env.py` with zero reported diffs (real default and type drift is not hidden).
8. **Server side `role_configs` / `auth_sessions` / `app_settings` timestamps:** `role_configs` and `app_settings` have only `updated_at` (no `created_at`); `auth_sessions` has only `created_at` (no `updated_at`); `role_configs.updated_at` and `app_settings.updated_at` use `server_default=func.now()`. `admin_users` has `CheckConstraint('id = 1', name='ck_admin_users_single_row')` in both model and migration, verified via reflection and `IntegrityError` test.

## 5. SQLite FTS5 and `alembic check` exclusion policy

- `mendicant/alembic/env.py` configures `render_as_batch=True`, `compare_type=True`, `compare_server_default=True`, and `include_object` / `include_name` hooks. `_is_fts_name` excludes exactly these base names and each base name plus `_data`, `_idx`, `_docsize`, `_config`, `_content`:
  - `facts_fts` (created in `0001` and `0002`, shadow tables `facts_fts_data`, `facts_fts_idx`, `facts_fts_docsize`, `facts_fts_config`, `facts_fts_content`).
  - `worker_steps_fts` (created in `0002` with `summary`, `engagement_id UNINDEXED`, `intent_id UNINDEXED`, `kind UNINDEXED`, `tokenize='unicode61'`, triggers `ws_ai`, `ws_ad`, `ws_au` syncing by `rowid`).
  - `findings_fts` (not created in M0, name reserved/pre-filtered so future optional findings FTS never produces false `remove_table` diffs).
- PRD 14.1 mentions optional `findings`/`traffic_flows` FTS indexes, while authoritative PRD 7.4 and M0 deliverables specify `facts_fts` and `worker_steps_fts`. Only those two FTS indexes are created in `0002`.
- Because batch recreation drops triggers on rebuilt tables, `facts` batch rebuild is followed by dropping and recreating `facts_fts` and `facts_ai`/`facts_ad`/`facts_au` (guarded by `_has_fts5(bind)`), executing `INSERT INTO facts_fts(facts_fts) VALUES('rebuild')`, and backfilling any missing FTS rows from `facts` (`rowid` keyed). `downgrade()` drops all `0002` tables/columns/indexes/FTS objects, restores `uq_asset_nodes_type_value` and baseline `facts_fts` triggers, and passes `downgrade -> upgrade -> check`.
- `alembic check` runs clean both via `alembic_config(url)` (absolute `script_location` and `version_locations`, works from `/` or any CWD) and via `alembic -c alembic.ini upgrade head` / `alembic -c alembic.ini check` from `mendicant/`. `upgrade_database` and `check_database_drift(url)` provide programmatic APIs.

## 6. Pre-migration backup and transaction safety

- `upgrade_database(url)` (and `async_upgrade_database(url)` via thread) keeps returning `None`. Before Alembic DDL, for an existing SQLite file with non-empty `alembic_version` and user tables whose revision set differs from target heads: checks `PRAGMA integrity_check` (`ok`), checks disk free space >= `max(2.5 * db_size, db_size + 1 MiB)` via `shutil.disk_usage(db_dir).free`, and runs the online SQLite backup API (`src.backup(dst)`) into `<db_dir>/backups/pre-migrate-<from_rev>-to-head-<UTC YYYYMMDDTHHMMSSffffffZ>.db`, then verifies `PRAGMA integrity_check` on the backup. Any failure aborts before DDL and removes partial backup files. The backup path is logged via Python `logging`.
- `env.py` turns `PRAGMA foreign_keys=OFF` before starting the migration transaction so SQLite batch table swaps cannot cascade-delete or block on referencing child rows, then restores `PRAGMA foreign_keys=ON`. `make_engine` still sets `PRAGMA foreign_keys=ON` on every application connection. After `command.upgrade` to `head`, `upgrade_database` verifies `PRAGMA integrity_check` and `PRAGMA foreign_key_check` (empty required, otherwise raises `RuntimeError`).
- Existing schema parity tests and migration fixtures run on real file-backed SQLite under `tmp_path` with zero skips.
