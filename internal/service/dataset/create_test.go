package dataset

import (
	"strings"
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"

	"gorm.io/gorm"
)

func TestCreateDatasetRejectsDuplicateName(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}); err != nil {
		t.Fatal(err)
	}
	s := NewDatasetService()
	create := func(name, tenant string) string {
		t.Helper()
		got, code, err := s.CreateDataset(t.Context(), &coresvc.CreateDatasetRequest{Name: name}, tenant)
		if err != nil || code != common.CodeSuccess || got["name"] != strings.TrimSpace(name) {
			t.Fatalf("create %q: %v %v %v", name, got, code, err)
		}
		return got["id"].(string)
	}
	first := create(" Sales ", "owner")
	create("Sales", "team")
	for _, name := range []string{"Sales", "sALES", " sales "} {
		got, code, err := s.CreateDataset(t.Context(), &coresvc.CreateDatasetRequest{Name: name}, "owner")
		if got != nil || code != common.CodeDataError || err == nil || err.Error() != "Dataset name '"+strings.TrimSpace(name)+"' already exists" {
			t.Fatalf("duplicate %q: %v %v %v", name, got, code, err)
		}
	}
	rename := "SALES"
	if _, code, err := s.UpdateDataset(t.Context(), otherKB, "owner", coresvc.UpdateDatasetRequest{Name: &rename}, nil); err == nil || code != common.CodeDataError || !strings.Contains(err.Error(), "already exists") {
		t.Fatal(code, err)
	}
	if _, code, err := s.UpdateDataset(t.Context(), first, "owner", coresvc.UpdateDatasetRequest{Name: &rename}, nil); err != nil || code != common.CodeSuccess {
		t.Fatal(code, err)
	}
	if err := f.DB.Model(&entity.Knowledgebase{}).Where("id = ?", first).Update("status", "0").Error; err != nil {
		t.Fatal(err)
	}
	create("sales", "owner")
	var total, active int
	if err := f.Read.QueryRow("SELECT count(*), count(*) FILTER (WHERE status = '1') FROM t_ai_knowledgebases WHERE tenant_id = 'owner' AND lower(name) LIKE 'sales%'").Scan(&total, &active); err != nil || total != 2 || active != 1 {
		t.Fatal(total, active, err)
	}
}

func TestCreateDatasetConcurrentNameConflict(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.Exec("CREATE UNIQUE INDEX idx_kb_tenant_name_ci ON t_ai_knowledgebases (tenant_id, lower(name)) WHERE status = '1'").Error; err != nil {
		t.Fatal(err)
	}
	s := NewDatasetService()
	// Simulate a competing transaction committing after the preflight read.
	if err := f.DB.Callback().Create().Before("gorm:create").Register("test:concurrent-dataset", func(tx *gorm.DB) {
		if tx.Statement.Table == "t_ai_knowledgebases" {
			_, err := f.Read.Exec("INSERT INTO t_ai_knowledgebases (id,tenant_id,created_by,name,status,embd_id,parser_id) VALUES ('winner','owner','owner','sales','1','','naive')")
			if err != nil {
				tx.AddError(err)
			}
		}
	}); err != nil {
		t.Fatal(err)
	}
	got, code, err := s.CreateDataset(t.Context(), &coresvc.CreateDatasetRequest{Name: "Sales"}, "owner")
	if got != nil || err == nil || code != common.CodeDataError || err.Error() != "Dataset name 'Sales' already exists" {
		t.Fatal(got, code, err)
	}
	var id string
	if err := f.Read.QueryRow("SELECT id FROM t_ai_knowledgebases WHERE tenant_id='owner' AND lower(name)='sales' AND status='1'").Scan(&id); err != nil || id != "winner" {
		t.Fatal(id, err)
	}
}
