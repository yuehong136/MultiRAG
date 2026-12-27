package dataset

import (
	"errors"
	"slices"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/dao"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

func TestSearchCompletionScopeScratch(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Search{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	if err := f.DB.Create(&entity.User{ID: "owner", Email: "owner@test.invalid", Nickname: "owner", Status: &active}).Error; err != nil {
		t.Fatal(err)
	}
	for id, config := range map[string]entity.JSONMap{"allowed": {"kb_ids": []string{tagKB, teamKB}}, "denied": {"kb_ids": []string{tagKB, deniedKB}}, "body": {}} {
		if err := f.DB.Create(&entity.Search{ID: id, Name: id, TenantID: "owner", CreatedBy: "owner", Status: &active, SearchConfig: config}).Error; err != nil {
			t.Fatal(err)
		}
	}
	service := coresvc.NewSearchService()
	prepare := func(id string, ids ...string) (*coresvc.SearchCompletionPlan, error) {
		return service.PrepareCompletion(t.Context(), "owner", id, &coresvc.SearchCompletionsRequest{Question: "q", KBIDs: ids})
	}
	if plan, err := prepare("allowed", deniedKB); err != nil || !slices.Equal(plan.Request.KBIDs, []string{tagKB, teamKB}) {
		t.Fatalf("saved selection %v %v", plan, err)
	}
	if _, err := prepare("denied", tagKB); !errors.Is(err, coresvc.ErrSearchbotAccessDenied) {
		t.Fatalf("denied saved %v", err)
	}
	if _, err := prepare("body", tagKB, deniedKB); !errors.Is(err, coresvc.ErrSearchbotAccessDenied) {
		t.Fatalf("denied body %v", err)
	}
	if err := f.DB.Model(&entity.UserTenant{}).Where("tenant_id = ?", "team").Update("status", "0").Error; err != nil {
		t.Fatal(err)
	}
	if _, err := prepare("allowed"); !errors.Is(err, coresvc.ErrSearchbotAccessDenied) {
		t.Fatalf("revoked membership %v", err)
	}
	if err := dao.NewSearchDAO().DeleteByID(t.Context(), dao.DB, "foreign", "body"); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatalf("foreign delete %v", err)
	}
	if err := service.DeleteSearch(t.Context(), "owner", "body"); err != nil {
		t.Fatal(err)
	}
	if _, err := prepare("body", tagKB); !errors.Is(err, coresvc.ErrSearchbotAccessDenied) {
		t.Fatalf("deleted %v", err)
	}
}
