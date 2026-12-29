package entity

// CompilationTemplateGroup mirrors the saved group read by the canvas list.
// Only a standalone Go database migrates this table. Python owns its schema in
// installations with Alembic.
type CompilationTemplateGroup struct {
	BaseModel
	ID          string    `gorm:"column:id;primaryKey;size:32"`
	TenantID    string    `gorm:"column:tenant_id;size:32;not null;uniqueIndex:uq_compilation_group_name"`
	Name        string    `gorm:"column:name;size:128;not null;uniqueIndex:uq_compilation_group_name"`
	Description string    `gorm:"column:description;size:1024;not null"`
	Scope       string    `gorm:"column:scope;size:16;not null"`
	Templates   JSONSlice `gorm:"column:templates;type:jsonb;not null"`
}

func (CompilationTemplateGroup) TableName() string { return "t_ai_compilation_template_groups" }

// KnowledgeCompileDoc is the last successfully ingested contribution of a
// document. A queued or failed replacement must not retire the previous one.
type KnowledgeCompileDoc struct {
	Revision  int64  `gorm:"column:revision;not null"`
	TenantID  string `gorm:"column:tenant_id;primaryKey;size:32"`
	DatasetID string `gorm:"column:dataset_id;primaryKey;size:32"`
	DocID     string `gorm:"column:doc_id;primaryKey;size:32"`
	Attempt   string `gorm:"column:attempt;size:64;not null"`
	Products  string `gorm:"column:products;type:json;not null"`
}

func (KnowledgeCompileDoc) TableName() string { return "knowledge_compile_docs" }

// KnowledgeCompileJob is the durable work queue, one row per tenant/dataset.
// A pending manifest is committed before the first index mutation, allowing
// another worker to undo an interrupted publication after the lease expires.
type KnowledgeCompileJob struct {
	// WikiState is the private extraction cache for Published only. A pending
	// index write never replaces it, including during crash recovery.
	WikiState       string `gorm:"column:wiki_state;type:text;not null;default:''" json:"-"`
	WikiTaskID      string `gorm:"column:wiki_task_id;size:32;not null;default:''"`
	WikiActor       string `gorm:"column:wiki_actor;size:32;not null;default:''"`
	NavApplied      int64  `gorm:"column:nav_applied;not null;default:0"`
	PendingRevision int64  `gorm:"column:pending_revision;not null;default:0"`
	TenantID        string `gorm:"column:tenant_id;primaryKey;size:32"`
	DatasetID       string `gorm:"column:dataset_id;primaryKey;size:32"`
	Revision        int64  `gorm:"column:revision;not null"`
	Applied         int64  `gorm:"column:applied;not null"`
	ClaimToken      string `gorm:"column:claim_token;size:32;not null"`
	ClaimUntil      int64  `gorm:"column:claim_until;not null;index:idx_compile_ready,priority:2"`
	RetryAt         int64  `gorm:"column:retry_at;not null;index:idx_compile_ready,priority:1"`
	Published       string `gorm:"column:published;type:json;not null"`
	Pending         string `gorm:"column:pending;type:json;not null"`
}

func (KnowledgeCompileJob) TableName() string { return "knowledge_compile_jobs" }
