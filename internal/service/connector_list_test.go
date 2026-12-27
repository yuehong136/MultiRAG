package service

import (
	"context"
	"strings"
	"testing"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

func TestPersonalConnectorList(t *testing.T) {
	f := scratch.New(t)
	previous := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = previous })
	svc := NewConnectorService()
	for _, invalid := range []string{"", " \n\t "} {
		if result, err := svc.ListConnectors(t.Context(), invalid); err == nil || result != nil || !strings.Contains(err.Error(), "authorization") {
			t.Fatal(result, err)
		}
	}
	// Before migration, the query must fail without leaking SQL or returning a successful empty list.
	if result, err := svc.ListConnectors(t.Context(), "owner"); err == nil || result != nil || strings.Contains(err.Error(), "t_ai_connectors") {
		t.Fatal(result, err)
	}
	if err := f.DB.AutoMigrate(&entity.Connector{}); err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{"owner", "foreign"} {
		if err := f.DB.Create(&entity.Connector{ID: id, TenantID: id, Name: id, Source: "rest-api", Status: "5", InputType: "poll", Config: entity.JSONMap{"auth": "private"}}).Error; err != nil {
			t.Fatal(err)
		}
	}
	result, err := svc.ListConnectors(t.Context(), "  owner\n")
	if err != nil || len(result.Connectors) != 1 || result.Connectors[0].ID != "owner" {
		t.Fatal(result, err)
	}
	cancelled, cancel := context.WithCancel(t.Context())
	cancel()
	if result, err := svc.ListConnectors(cancelled, "owner"); err == nil || result != nil || strings.Contains(err.Error(), "t_ai_connectors") {
		t.Fatalf("cancelled list returned data or exposed SQL: %+v %v", result, err)
	}
	empty, err := svc.ListConnectors(t.Context(), "stranger")
	if err != nil || empty.Connectors == nil || len(empty.Connectors) != 0 {
		t.Fatal(empty, err)
	}
}
