package service

import (
	"errors"
	"strconv"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

func TestMemoryUpdateDiffPreservesExplicitValues(t *testing.T) {
	zero := "0"
	empty := ""
	current := &entity.Memory{Name: "memory", Permissions: "me", LLMID: "llm", EmbdID: "embd", MemoryType: dao.CalculateMemoryType([]string{"raw", "semantic"}), TenantLLMID: &zero, Temperature: 0, Avatar: &empty, ForgettingPolicy: "FIFO"}
	same := map[string]any{"name": "memory", "permissions": "me", "llm_id": "llm", "embd_id": "embd", "tenant_llm_id": zero, "temperature": float64(0), "avatar": "", "forgetting_policy": "FIFO", "memory_type": []string{"semantic", "raw", "raw"}}
	if got := memoryUpdateDiff(current, same); len(got) != 0 {
		t.Fatal("same values changed memory", got)
	}
	for field, value := range map[string]any{"tenant_embd_id": zero, "description": "", "memory_size": int64(1), "temperature": float64(0.5)} {
		if got := memoryUpdateDiff(current, map[string]any{field: value}); len(got) != 1 {
			t.Fatal("explicit value omitted", field, got)
		}
	}
}

func TestTeamMemoryUpdateScope(t *testing.T) {
	f := scratch.New(t)
	original := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = original })
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Memory{}, &entity.TenantLLM{}); err != nil {
		t.Fatal(err)
	}
	owner, member, mid := f.Prefix+"owner", f.Prefix+"member", f.Prefix+"memory"
	active, kind, name := "1", entity.ModelTypeChat.String(), "shared-model"
	ids := map[string]string{}
	vectors := map[string]string{}
	embedding, vectorName := entity.ModelTypeEmbedding.String(), "shared-embedding"
	f.Journal.Event("reserve-memory-update", map[string]any{"tenant": owner, "actor": member, "memory": mid, "model_name": name})
	create := func(row any) {
		t.Helper()
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, id := range []string{owner, member} {
		create(&entity.User{ID: id, Email: id + "@example.test", Nickname: id, Status: &active})
		create(&entity.Tenant{ID: id, Status: &active})
		model := &entity.TenantLLM{TenantID: id, LLMFactory: "fixture", ModelType: &kind, LLMName: &name, Status: active}
		create(model)
		ids[id] = strconv.FormatInt(model.ID, 10)
		vector := &entity.TenantLLM{TenantID: id, LLMFactory: "fixture", ModelType: &embedding, LLMName: &vectorName, Status: active}
		create(vector)
		vectors[id] = strconv.FormatInt(vector.ID, 10)
	}
	create(&entity.UserTenant{ID: member, UserID: member, TenantID: owner, Role: "normal", Status: &active})
	create(&entity.Memory{ID: mid, TenantID: owner, Name: "memory", Permissions: "team"})
	s := NewMemoryService(nil)
	result, err := s.UpdateMemory(t.Context(), member, mid, &UpdateMemoryRequest{LLMID: &name})
	if err != nil || result.TenantLLMID == nil || *result.TenantLLMID != ids[owner] {
		t.Fatal("model did not resolve against owner", err)
	}
	foreign, changed := ids[member], "denied"
	for _, req := range []*UpdateMemoryRequest{{LLMID: &foreign, Description: &changed}, {TenantLLMID: &foreign, Description: &changed}} {
		if _, err := s.UpdateMemory(t.Context(), member, mid, req); !errors.Is(err, ErrMemoryAccessDenied) {
			t.Fatal("foreign ID accepted", err)
		}
	}

	// Embedding changes additionally require an empty message index. Check
	// the owner-scoped resolver independently of document storage here.
	if got, err := memoryTenantModelID(t.Context(), f.DB, owner, vectorName, nil, entity.ModelTypeEmbedding); err != nil || got != vectors[owner] {
		t.Fatal("embedding did not resolve against the owner", got, err)
	}
	if _, err := memoryTenantModelID(t.Context(), f.DB, owner, vectors[member], nil, entity.ModelTypeEmbedding); !errors.Is(err, errMemoryModelUnavailable) {
		t.Fatal("foreign embedding was accepted", err)
	}
	ownerName, memberName, same := "owner name", "member name", " TEAM "
	create(&entity.Memory{ID: mid + "-owner", TenantID: owner, Name: ownerName, Permissions: "me"})
	create(&entity.Memory{ID: mid + "-member", TenantID: member, Name: memberName, Permissions: "me"})
	for _, move := range []struct{ name, want string }{{memberName, memberName}, {ownerName, ownerName + "(1)"}} {
		got, err := s.UpdateMemory(t.Context(), member, mid, &UpdateMemoryRequest{Name: &move.name, Permissions: &same})
		if err != nil || got.Name != move.want || got.Permissions != "team" {
			t.Fatal("team update used the wrong tenant or permission", got, err)
		}
	}
	for _, denied := range []string{" Me ", " ", "invalid"} {
		if _, err := s.UpdateMemory(t.Context(), member, mid, &UpdateMemoryRequest{Permissions: &denied, Description: &changed}); err == nil || denied == " Me " && !errors.Is(err, ErrMemoryAccessDenied) {
			t.Fatal("invalid permission change", err)
		}
	}

	// Commit a revocation on an independent connection after preflight but
	// before the editor's locking SELECT. The memory itself remains unchanged.
	revoked := false
	if err := f.DB.Callback().Query().Before("gorm:query").Register("revoke_before_edit", func(tx *gorm.DB) {
		if _, locking := tx.Statement.Clauses["FOR"]; !locking || revoked || tx.Statement.Table != "t_ai_memories" {
			return
		}
		revoked = true
		if _, err := f.Read.Exec("UPDATE t_ai_user_tenants SET status='0' WHERE user_id=$1 AND tenant_id=$2", member, owner); err != nil {
			tx.AddError(err)
		}
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := s.UpdateMemory(t.Context(), member, mid, &UpdateMemoryRequest{Description: &changed}); !revoked || !errors.Is(err, ErrMemoryAccessDenied) {
		t.Fatal("edit after revocation", err)
	}
	var count int
	if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_memories WHERE id=$1 AND tenant_id=$2 AND tenant_llm_id=$3 AND permissions='team' AND name='owner name(1)' AND description IS NULL", mid, owner, ids[owner]).Scan(&count); err != nil || count != 1 {
		t.Fatal("memory SQL readback", count, err)
	}
}
