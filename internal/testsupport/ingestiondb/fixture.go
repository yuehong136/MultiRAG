package ingestiondb

import (
	"testing"

	"github.com/glebarez/sqlite"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
)

func Open(t *testing.T) *gorm.DB {
	t.Helper()
	db, err := gorm.Open(sqlite.Open(":memory:"), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal(err)
	}
	raw, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	raw.SetMaxOpenConns(1)
	previous := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = previous; raw.Close() })
	if err := db.AutoMigrate(&entity.IngestionTask{}, &entity.IngestionTaskLog{}, &entity.User{}); err != nil {
		t.Fatal(err)
	}
	for _, sql := range []string{
		"CREATE TABLE t_ai_knowledgebases(id text,tenant_id text,status text,created_by text,permission text)",
		"INSERT INTO t_ai_knowledgebases VALUES ('kb-1','tenant','1','user-1','me')",
		"CREATE TABLE t_ai_tenants(id text,status text)",
		"INSERT INTO t_ai_tenants VALUES('tenant','1')",
		"CREATE TABLE t_ai_user_tenants(tenant_id text,user_id text,role text,status text)",
		"INSERT INTO t_ai_user_tenants VALUES('tenant','user-1','owner','1')",
	} {
		if err := db.Exec(sql).Error; err != nil {
			t.Fatal(err)
		}
	}
	return db
}

func InsertTask(t *testing.T, id, userID, docID, kbID string) *entity.IngestionTask {
	t.Helper()
	row := &entity.IngestionTask{ID: id, UserID: userID, DocumentID: docID, DatasetID: kbID, Status: common.IngestionTaskCreated}
	if err := dao.DB.Create(row).Error; err != nil {
		t.Fatal(err)
	}
	return row
}
