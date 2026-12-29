package entity

// MemoryTask contains the standalone ingestor's execution state. The public
// Task record is a progress projection. Conversation text stays in the store.
type MemoryTask struct {
	TaskID     string `gorm:"primaryKey;size:32"`
	TenantID   string `gorm:"not null;size:32"`
	ActorID    string `gorm:"not null;size:32"`
	MemoryID   string `gorm:"not null;size:32;uniqueIndex:memory_source"`
	SourceID   int64  `gorm:"not null;uniqueIndex:memory_source"`
	SourceHash string `gorm:"not null;size:64"`
	State      string `gorm:"not null;size:16;index:memory_due,priority:1"`
	Checkpoint string `gorm:"not null;type:text"`
	Attempts   int    `gorm:"not null"`
	Owner      string `gorm:"not null;size:32"`
	LeaseUntil int64  `gorm:"not null;index:memory_due,priority:3"`
	RetryAt    int64  `gorm:"not null;index:memory_due,priority:2"`
}

func (MemoryTask) TableName() string { return "memory_tasks" }

const (
	MemoryPending   = "pending"
	MemoryExtracted = "extracted"
	MemoryCompleted = "completed"
	MemoryFailed    = "failed"
)
