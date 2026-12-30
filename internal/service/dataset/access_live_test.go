//go:build integration

package dataset

import (
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"testing"

	"fmt"
	"multirag/internal/common"
	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

type rankWriteProbe struct {
	engine.DocEngine
	t       *testing.T
	writes  []int64
	failure error
}

func (p *rankWriteProbe) SupportsPageRank() bool { return true }

func (p *rankWriteProbe) UpdateChunks(ctx context.Context, filter, change map[string]any, index, id string) error {
	p.t.Helper()
	if _, ok := ctx.Deadline(); !ok || id != teamKB || filter["kb_id"] != id || index != "multirag_team" {
		p.t.Fatalf("unbounded or unscoped rank write: %v %s %s", filter, index, id)
	}
	value, ok := change[common.PAGERANK_FLD].(int64)
	if !ok && (change["remove"] != common.PAGERANK_FLD || filter["exists"] != common.PAGERANK_FLD) {
		p.t.Fatalf("invalid removal: %v %v", filter, change)
	}
	p.writes = append(p.writes, value)
	if p.failure != nil {
		return p.failure
	}
	if value == 17 {
		return errors.New("controlled lost acknowledgement")
	}
	return nil
}

func TestDatasetTeamSettingsTransactions(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.File{}, &entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}); err != nil {
		t.Fatal(err)
	}
	for _, tenant := range []string{"team", "owner"} {
		if err := f.DB.Create(&entity.Connector{ID: tenant + "-source", TenantID: tenant, Name: "Source", Source: "s3", InputType: "poll", Config: entity.JSONMap{}}).Error; err != nil {
			t.Fatal(err)
		}
	}
	svc := NewDatasetService()
	ctx := t.Context()
	rank := &rankWriteProbe{t: t}
	actor := "owner" // active normal member of tenant "team" in datasetScratch
	desc, other, private := "member edit", "denied", "me"
	value := int64(8)
	req := coresvc.UpdateDatasetRequest{Description: &desc, Pagerank: &value, Connectors: &[]coresvc.DatasetConnectorRequest{{ID: "team-source", AutoParse: "0"}}}
	if _, code, err := svc.UpdateDataset(ctx, " "+teamKB+" ", " "+actor+" ", req, rank); err != nil || code != common.CodeSuccess {
		t.Fatal(code, err)
	}
	check := func() {
		t.Helper()
		var got, name string
		var stored int64
		if err := f.Read.QueryRow("SELECT k.description,k.pagerank,c.connector_id FROM t_ai_knowledgebases k JOIN t_ai_connector2kb c ON k.id=c.kb_id WHERE k.id=$1 AND k.permission='team' AND k.tenant_id='team' AND c.auto_parse='0'", teamKB).Scan(&got, &stored, &name); err != nil || got != desc || name != "team-source" || stored != 8 {
			t.Fatal("incorrect committed state", err, got, stored, name)
		}
	}
	check()
	t.Run("rename follows dataset owner and transaction", func(t *testing.T) {
		active := "1"
		if err := f.DB.Create(&entity.Knowledgebase{
			ID: "sibling", TenantID: "team", CreatedBy: "team", Name: "Actual Conflict",
			Status: &active, ParserID: "naive", ParserConfig: entity.JSONMap{},
		}).Error; err != nil {
			t.Fatal(err)
		}
		for _, row := range []entity.File{
			{ID: "managed", TenantID: "team", SourceType: "knowledgebase", Type: "folder"},
			{ID: "other-tenant", TenantID: actor, SourceType: "knowledgebase", Type: "folder"},
			{ID: "ordinary", TenantID: "team", Type: "folder"},
			{ID: "same-name-document", TenantID: "team", SourceType: "knowledgebase", Type: "doc"},
		} {
			row.CreatedBy, row.ParentID, row.Name = row.TenantID, row.TenantID, teamKB
			if err := f.DB.Create(&row).Error; err != nil {
				t.Fatal(err)
			}
		}
		checkRename := func(expected string) {
			t.Helper()
			var name, folder string
			var untouched int
			if err := f.Read.QueryRow("SELECT name FROM t_ai_knowledgebases WHERE id=$1", teamKB).Scan(&name); err != nil || name != expected {
				t.Fatal("dataset rename", name, err)
			}
			if err := f.Read.QueryRow("SELECT name FROM t_ai_files WHERE id='managed'").Scan(&folder); err != nil || folder != expected {
				t.Fatal("managed folder", folder, err)
			}
			if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_files WHERE id<>'managed' AND name=$1", teamKB).Scan(&untouched); err != nil || untouched != 3 {
				t.Fatal("unrelated entries changed", untouched, err)
			}
		}
		conflict, target := "actual conflict", tagKB // The member already owns a dataset matching target.
		for _, invalid := range []coresvc.UpdateDatasetRequest{
			{Name: &conflict},
			{Name: &target, Connectors: &[]coresvc.DatasetConnectorRequest{{ID: "owner-source"}}},
		} {
			if _, code, err := svc.UpdateDataset(ctx, teamKB, actor, invalid, nil); err == nil || code != common.CodeDataError {
				t.Fatal("invalid rename accepted", code, err)
			}
			checkRename(teamKB)
		}
		if _, code, err := svc.UpdateDataset(ctx, teamKB, actor, coresvc.UpdateDatasetRequest{Name: &target}, nil); err != nil || code != common.CodeSuccess {
			t.Fatal(code, err)
		}
		checkRename(target)
	})
	enabled := true
	if _, code, err := svc.UpdateMetadataConfig(ctx, teamKB, actor, coresvc.MetadataConfigRequest{Metadata: json.RawMessage(`[{"key":"topic","type":"string"}]`), Enabled: &enabled}); err != nil || code != common.CodeSuccess {
		t.Fatal(code, err)
	}
	if cfg, code, err := svc.GetMetadataConfig(ctx, teamKB, actor); err != nil || code != common.CodeSuccess || cfg["enabled"] != true {
		t.Fatal(code, err, cfg)
	}
	fail := int64(17)
	for _, bad := range []coresvc.UpdateDatasetRequest{
		{Description: &other, Permission: &private},
		{Description: &other, Connectors: &[]coresvc.DatasetConnectorRequest{{ID: "owner-source"}}},
		{Description: &other, Pagerank: &fail, Connectors: &[]coresvc.DatasetConnectorRequest{}},
	} {
		if _, code, err := svc.UpdateDataset(ctx, teamKB, actor, bad, rank); err == nil || code == common.CodeSuccess {
			t.Fatal("invalid update accepted", code)
		}
		check()
	}
	if !reflect.DeepEqual(rank.writes, []int64{8, 17, 8}) {
		t.Fatal("missing compensation", rank.writes)
	}
	for _, state := range []struct{ role, status string }{{"normal", "0"}, {"invite", "1"}} {
		if err := f.DB.Model(&entity.UserTenant{}).Where("tenant_id=? AND user_id=?", "team", actor).Updates(map[string]any{"status": state.status, "role": state.role}).Error; err != nil {
			t.Fatal(err)
		}
		if _, code, err := svc.UpdateDataset(ctx, teamKB, actor, req, rank); err == nil || code == common.CodeSuccess {
			t.Fatal("inactive actor wrote", state)
		}
		if _, code, err := svc.GetMetadataConfig(ctx, teamKB, actor); err == nil || code != common.CodeForbidden {
			t.Fatal("inactive actor read", state)
		}
		if _, code, err := svc.UpdateMetadataConfig(ctx, teamKB, actor, coresvc.MetadataConfigRequest{Enabled: &enabled}); err == nil || code != common.CodeForbidden {
			t.Fatal("inactive actor changed metadata", state)
		}
		check()
	}
	if err := f.DB.Model(&entity.UserTenant{}).Where("tenant_id=? AND user_id=?", "team", actor).Updates(map[string]any{"status": "1", "role": "admin"}).Error; err != nil {
		t.Fatal(err)
	}
	for _, permission := range []string{"me", "unknown"} {
		if err := f.DB.Model(&entity.Knowledgebase{}).Where("id=?", teamKB).Update("permission", permission).Error; err != nil {
			t.Fatal(err)
		}
		if _, code, err := svc.UpdateDataset(ctx, teamKB, actor, req, rank); err == nil || code == common.CodeSuccess {
			t.Fatal("private settings changed by a non-owner", permission)
		}
		if _, code, err := svc.GetMetadataConfig(ctx, teamKB, actor); err == nil || code != common.CodeForbidden {
			t.Fatal("private settings exposed to a non-owner", permission)
		}
	}
	if len(rank.writes) != 3 {
		t.Fatal("denied update reached store")
	}
}

func TestDatasetPagerankWithoutChunks(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}); err != nil {
		t.Fatal(err)
	}
	svc := NewDatasetService()
	probe := &rankWriteProbe{t: t, failure: fmt.Errorf("empty tenant: %w", types.ErrIndexNotFound)}
	for _, value := range []int64{19, 0} {
		if _, code, err := svc.UpdateDataset(t.Context(), teamKB, "owner", coresvc.UpdateDatasetRequest{Pagerank: &value}, probe); err != nil || code != common.CodeSuccess {
			t.Fatal(err, code)
		}
		var actual int64
		if err := f.Read.QueryRow("SELECT pagerank FROM t_ai_knowledgebases WHERE id=$1", teamKB).Scan(&actual); err != nil || actual != value {
			t.Fatal(actual, err)
		}
	}
	probe.failure = errors.New("not found: access denied")
	if _, code, err := svc.UpdateDataset(t.Context(), teamKB, "owner", coresvc.UpdateDatasetRequest{Pagerank: new(int64(7))}, probe); err == nil || code == common.CodeSuccess {
		t.Fatal("untyped failure committed")
	}
	var actual int64
	if err := f.Read.QueryRow("SELECT pagerank FROM t_ai_knowledgebases WHERE id=$1", teamKB).Scan(&actual); err != nil || actual != 0 {
		t.Fatal(actual, err)
	}
	if !reflect.DeepEqual(probe.writes, []int64{19, 0, 7, 0}) {
		t.Fatal("unexpected rank writes", probe.writes)
	}
}
