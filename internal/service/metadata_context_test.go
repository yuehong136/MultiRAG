package service

import (
	"context"
	"errors"
	"testing"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

func TestMetadataTenantContext(t *testing.T) {
	s := scratch.New(t)
	previous := dao.DB
	dao.DB = s.DB
	t.Cleanup(func() { dao.DB = previous })
	if err := s.DB.AutoMigrate(&entity.Knowledgebase{}); err != nil {
		t.Fatal(err)
	}
	status := "1"
	if err := s.DB.Create(&entity.Knowledgebase{ID: "selected", Name: "metadata", TenantID: "owner", CreatedBy: "owner", Status: &status}).Error; err != nil {
		t.Fatal(err)
	}
	svc := NewMetadataService()
	if owner, err := svc.GetTenantIDByKBID(t.Context(), "selected"); err != nil || owner != "owner" {
		t.Fatal(owner, err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := svc.GetTenantIDByKBID(ctx, "selected"); !errors.Is(err, context.Canceled) {
		t.Fatalf("single tenant lookup: %v", err)
	}
	if _, err := svc.GetTenantIDByKBIDs(ctx, []string{"selected"}); !errors.Is(err, context.Canceled) {
		t.Fatalf("batch tenant lookup: %v", err)
	}
}
