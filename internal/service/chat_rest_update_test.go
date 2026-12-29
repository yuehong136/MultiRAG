package service

import (
	"errors"
	"strings"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/testsupport/scratch"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
)

func setupChatRESTUpdateServiceTestDB(t *testing.T) *gorm.DB {
	t.Helper()

	db := scratch.New(t).DB
	if err := db.AutoMigrate(&entity.Chat{}, &entity.Tenant{}, &entity.Knowledgebase{}, &entity.UserTenant{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatalf("failed to migrate test schema: %v", err)
	}

	origDB := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = origDB })

	for _, row := range []any{
		&entity.TenantModelProvider{ID: "provider", TenantID: "user-1", ProviderName: "OpenAI"},
		&entity.TenantModelInstance{ID: "instance", ProviderID: "provider", InstanceName: "test", APIKey: "fixture", Status: "active", Extra: "{}"},
		&entity.TenantModel{ID: "1234567890abcdef1234567890abcdef", ProviderID: "provider", InstanceID: "instance", ModelName: "model-a", ModelType: int(entity.ModelTypeChat), Status: "active", Extra: "{}"},
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	status := string(entity.StatusValid)
	if err := db.Create(&entity.Tenant{
		ID:        "user-1",
		LLMID:     "model-a@test@OpenAI",
		EmbdID:    "embd-a",
		ASRID:     "asr-a",
		Img2TxtID: "img2txt-a",
		RerankID:  "rerank-a",
		ParserIDs: "naive",
		Status:    &status,
	}).Error; err != nil {
		t.Fatalf("failed to create tenant: %v", err)
	}

	return db
}

func createChatRESTUpdateServiceTestChat(t *testing.T, db *gorm.DB, id, tenantID string) {
	t.Helper()

	name := "chat-" + id
	status := string(entity.StatusValid)
	chat := &entity.Chat{
		ID:           id,
		TenantID:     tenantID,
		Name:         &name,
		LLMID:        "model-a",
		LLMSetting:   entity.JSONMap{"temperature": float64(0.1), "top_p": float64(0.9)},
		PromptType:   "simple",
		PromptConfig: entity.JSONMap{"system": "old system", "quote": true},
		KBIDs:        entity.JSONSlice{},
		Status:       &status,
	}
	if err := db.Create(chat).Error; err != nil {
		t.Fatalf("failed to create chat: %v", err)
	}
}

func TestChatServicePatchChatMergesPromptConfigAndLLMSetting(t *testing.T) {
	db := setupChatRESTUpdateServiceTestDB(t)
	createChatRESTUpdateServiceTestChat(t, db, "chat-1", "user-1")

	svc := NewChatService()
	resp, err := svc.PatchChat(t.Context(), "user-1", "chat-1", map[string]interface{}{
		"prompt_config": map[string]interface{}{"quote": false},
		"llm_setting":   map[string]interface{}{"temperature": float64(0.2)},
	})
	if err != nil {
		t.Fatalf("PatchChat failed: %v", err)
	}
	if _, ok := resp["kb_ids"]; ok {
		t.Fatalf("response must not expose kb_ids: %+v", resp)
	}
	if _, ok := resp["dataset_ids"]; !ok {
		t.Fatalf("response should expose dataset_ids: %+v", resp)
	}

	chat, err := svc.chatDAO.GetByID(t.Context(), dao.DB, "chat-1")
	if err != nil {
		t.Fatalf("failed to fetch updated chat: %v", err)
	}
	if chat.PromptConfig["system"] != "old system" {
		t.Fatalf("expected prompt_config.system to be preserved, got %+v", chat.PromptConfig)
	}
	if chat.PromptConfig["quote"] != false {
		t.Fatalf("expected prompt_config.quote to be patched, got %+v", chat.PromptConfig)
	}
	if chat.LLMSetting["top_p"] != float64(0.9) {
		t.Fatalf("expected llm_setting.top_p to be preserved, got %+v", chat.LLMSetting)
	}
	if chat.LLMSetting["temperature"] != float64(0.2) {
		t.Fatalf("expected llm_setting.temperature to be patched, got %+v", chat.LLMSetting)
	}
}

func TestChatServiceUpdateChatRejectsTenantID(t *testing.T) {
	db := setupChatRESTUpdateServiceTestDB(t)
	createChatRESTUpdateServiceTestChat(t, db, "chat-1", "user-1")

	svc := NewChatService()
	_, err := svc.UpdateChat(t.Context(), "user-1", "chat-1", map[string]interface{}{
		"tenant_id": "tenant-2",
	})
	if err == nil || err.Error() != "`tenant_id` must not be provided" {
		t.Fatalf("expected tenant_id error, got %v", err)
	}
}

func TestChatServiceUpdateChatRejectsInvalidLLMSetting(t *testing.T) {
	db := setupChatRESTUpdateServiceTestDB(t)
	createChatRESTUpdateServiceTestChat(t, db, "chat-1", "user-1")

	svc := NewChatService()
	_, err := svc.UpdateChat(t.Context(), "user-1", "chat-1", map[string]interface{}{
		"llm_setting": "invalid",
	})
	if err == nil || err.Error() != "`llm_setting` should be an object" {
		t.Fatalf("expected llm_setting error, got %v", err)
	}

	chat, err := svc.chatDAO.GetByID(t.Context(), dao.DB, "chat-1")
	if err != nil {
		t.Fatalf("failed to fetch chat: %v", err)
	}
	if chat.LLMSetting["temperature"] != float64(0.1) {
		t.Fatalf("expected llm_setting to remain unchanged, got %+v", chat.LLMSetting)
	}
}

func TestChatServiceUpdateChatAcceptsMetaDataFilterObject(t *testing.T) {
	db := setupChatRESTUpdateServiceTestDB(t)
	createChatRESTUpdateServiceTestChat(t, db, "chat-1", "user-1")

	svc := NewChatService()
	_, err := svc.UpdateChat(t.Context(), "user-1", "chat-1", map[string]interface{}{
		"name": "chat-chat-1",
		"meta_data_filter": map[string]interface{}{
			"method": "disabled",
			"manual": []interface{}{},
		},
	})
	if err != nil {
		t.Fatalf("UpdateChat failed: %v", err)
	}

	chat, err := svc.chatDAO.GetByID(t.Context(), dao.DB, "chat-1")
	if err != nil {
		t.Fatalf("failed to fetch chat: %v", err)
	}
	if chat.MetaDataFilter == nil || (*chat.MetaDataFilter)["method"] != "disabled" {
		t.Fatalf("expected meta_data_filter to be persisted, got %+v", chat.MetaDataFilter)
	}
}

func TestChatServicePatchChatIgnoresTenantIDAndUpdatesName(t *testing.T) {
	db := setupChatRESTUpdateServiceTestDB(t)
	createChatRESTUpdateServiceTestChat(t, db, "chat-1", "user-1")

	svc := NewChatService()
	_, err := svc.PatchChat(t.Context(), "user-1", "chat-1", map[string]interface{}{
		"tenant_id": "tenant-2",
		"name":      "  renamed chat  ",
	})
	if err != nil {
		t.Fatalf("PatchChat failed: %v", err)
	}

	chat, err := svc.chatDAO.GetByID(t.Context(), dao.DB, "chat-1")
	if err != nil {
		t.Fatalf("failed to fetch updated chat: %v", err)
	}
	if chat.TenantID != "user-1" {
		t.Fatalf("expected tenant_id to remain user-1, got %s", chat.TenantID)
	}
	if chat.Name == nil || *chat.Name != "renamed chat" {
		t.Fatalf("expected trimmed name, got %+v", chat.Name)
	}
}

func assertEmptyMetaDataFilter(t *testing.T, value interface{}) {
	t.Helper()

	switch typed := value.(type) {
	case entity.JSONMap:
		if len(typed) != 0 {
			t.Fatalf("expected empty meta_data_filter, got %+v", typed)
		}
	case map[string]interface{}:
		if len(typed) != 0 {
			t.Fatalf("expected empty meta_data_filter, got %+v", typed)
		}
	default:
		t.Fatalf("expected meta_data_filter object, got %T: %+v", value, value)
	}
}

func TestChatServiceCreateDefaultsMetaDataFilter(t *testing.T) {
	setupChatRESTUpdateServiceTestDB(t)

	svc := NewChatService()
	resp, code, err := svc.Create(t.Context(), "user-1", map[string]interface{}{
		"name": "created chat",
	})
	if err != nil {
		t.Fatalf("Create failed: %v", err)
	}
	if code != common.CodeSuccess {
		t.Fatalf("unexpected code: %v", code)
	}
	assertEmptyMetaDataFilter(t, resp["meta_data_filter"])

	chatID, ok := resp["id"].(string)
	if !ok || chatID == "" {
		t.Fatalf("expected created chat id, got %+v", resp["id"])
	}
	chat, err := svc.chatDAO.GetByID(t.Context(), dao.DB, chatID)
	if err != nil {
		t.Fatalf("failed to fetch created chat: %v", err)
	}
	if chat.MetaDataFilter == nil {
		t.Fatal("expected persisted meta_data_filter to be non-nil")
	}
	assertEmptyMetaDataFilter(t, *chat.MetaDataFilter)
}

func TestChatServiceCreateAcceptsNilMetaDataFilter(t *testing.T) {
	setupChatRESTUpdateServiceTestDB(t)

	svc := NewChatService()
	resp, code, err := svc.Create(t.Context(), "user-1", map[string]interface{}{
		"name":             "created chat",
		"meta_data_filter": nil,
	})
	if err != nil {
		t.Fatalf("Create failed: %v", err)
	}
	if code != common.CodeSuccess {
		t.Fatalf("unexpected code: %v", code)
	}
	assertEmptyMetaDataFilter(t, resp["meta_data_filter"])
}

func TestChatServiceCreateRejectsInvalidMetaDataFilter(t *testing.T) {
	setupChatRESTUpdateServiceTestDB(t)

	svc := NewChatService()
	_, code, err := svc.Create(t.Context(), "user-1", map[string]interface{}{
		"name":             "created chat",
		"meta_data_filter": []interface{}{"invalid"},
	})
	if err == nil || err.Error() != "`meta_data_filter` should be an object" {
		t.Fatalf("expected meta_data_filter error, got %v", err)
	}
	if code != common.CodeDataError {
		t.Fatalf("unexpected code: %v", code)
	}
}

func TestChatServiceUpdateChatBackfillsNilMetaDataFilter(t *testing.T) {
	db := setupChatRESTUpdateServiceTestDB(t)
	createChatRESTUpdateServiceTestChat(t, db, "chat-1", "user-1")

	svc := NewChatService()
	resp, err := svc.UpdateChat(t.Context(), "user-1", "chat-1", map[string]interface{}{
		"name": "chat-chat-1",
	})
	if err != nil {
		t.Fatalf("UpdateChat failed: %v", err)
	}
	assertEmptyMetaDataFilter(t, resp["meta_data_filter"])

	chat, err := svc.chatDAO.GetByID(t.Context(), dao.DB, "chat-1")
	if err != nil {
		t.Fatalf("failed to fetch chat: %v", err)
	}
	if chat.MetaDataFilter == nil {
		t.Fatal("expected meta_data_filter to be backfilled")
	}
	assertEmptyMetaDataFilter(t, *chat.MetaDataFilter)
}

func TestChatSessionUpdateTimestampsAndScope(t *testing.T) {
	db := setupChatRESTUpdateServiceTestDB(t)
	if err := db.AutoMigrate(&entity.ChatSession{}); err != nil {
		t.Fatal(err)
	}
	createChatRESTUpdateServiceTestChat(t, db, "chat-1", "user-1")
	name := "title"
	old := int64(1)
	row := entity.ChatSession{ID: "session-1", DialogID: "chat-1", Name: &name, BaseModel: entity.BaseModel{UpdateTime: &old}}
	if err := db.Create(&row).Error; err != nil {
		t.Fatal(err)
	}
	sessions := dao.NewChatSessionDAO()
	for _, updates := range []map[string]any{nil, {"name": name}} {
		if err := sessions.UpdateByID(t.Context(), dao.DB, row.ID, updates); err != nil {
			t.Fatal(err)
		}
	}
	got, err := sessions.GetByID(t.Context(), dao.DB, row.ID)
	if err != nil || got.UpdateTime == nil || *got.UpdateTime <= 1 || got.UpdateDate == nil || got.Name == nil || *got.Name != name {
		t.Fatalf("row after two updates: %+v %v", got, err)
	}
	if !errors.Is(sessions.UpdateByID(t.Context(), dao.DB, "missing", nil), gorm.ErrRecordNotFound) {
		t.Fatal("missing session accepted")
	}
	chats := dao.NewChatDAO()
	if err := chats.UpdateByID(t.Context(), dao.DB, "chat-1", "user-1", nil); err != nil {
		t.Fatal(err)
	}
	if !errors.Is(chats.UpdateByID(t.Context(), dao.DB, "chat-1", "other", nil), gorm.ErrRecordNotFound) {
		t.Fatal("wrong tenant accepted")
	}
}

func TestGetChatResolvesEachDatasetOnce(t *testing.T) {
	db := setupChatRESTUpdateServiceTestDB(t)
	createChatRESTUpdateServiceTestChat(t, db, "chat-1", "user-1")
	active := "1"
	if err := db.Create(&entity.UserTenant{ID: "m", TenantID: "user-1", UserID: "user-1", Role: "owner", Status: &active}).Error; err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{"first", "second"} {
		if err := db.Create(&entity.Knowledgebase{ID: id, Name: "kb-" + id, TenantID: "user-1", CreatedBy: "user-1", ParserConfig: entity.JSONMap{}, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := db.Model(&entity.Chat{}).Where("id=?", "chat-1").Update("kb_ids", entity.JSONSlice{"first", "missing", "second"}).Error; err != nil {
		t.Fatal(err)
	}
	chat, err := NewChatService().GetChat(t.Context(), "user-1", "chat-1")
	if err != nil || len(chat.DatasetIDs) != 2 || len(chat.KBNames) != 2 || chat.DatasetIDs[0] != "first" || chat.DatasetIDs[1] != "second" || chat.KBNames[0] != "kb-first" || chat.KBNames[1] != "kb-second" {
		t.Fatal(chat, err)
	}
}

func TestChatRESTNamesAndNumericSettings(t *testing.T) {
	db := setupChatRESTUpdateServiceTestDB(t)
	svc := NewChatService()
	createChatRESTUpdateServiceTestChat(t, db, "one", "user-1")
	createChatRESTUpdateServiceTestChat(t, db, "two", "user-1")
	for _, tc := range []struct {
		fields map[string]any
		want   string
	}{
		{map[string]any{"name": " "}, "`name` is required"},
		{map[string]any{"name": 123}, "chat name must be a string"},
		{map[string]any{"name": strings.Repeat("名", 86)}, "chat name length is 258 which is larger than 255"},
		{map[string]any{"name": "CHAT-ONE"}, "duplicated chat name in creating chat"},
		{map[string]any{"name": "typed", "top_n": -1}, "Invalid top_n"},
		{map[string]any{"name": "typed", "top_n": 0.1}, "Invalid top_n"},
		{map[string]any{"name": "typed", "top_n": 1 << 31}, "Invalid top_n"},
		{map[string]any{"name": "typed", "do_refer": []any{false}}, "Invalid do_refer"},
		{map[string]any{"name": "typed", "tenant_id": "user-2"}, "`tenant_id` must not be provided"},
		{map[string]any{"name": "typed", "prompt_config": nil}, "`prompt_config` should be an object"},
	} {
		_, code, err := svc.Create(t.Context(), "user-1", tc.fields)
		if code != common.CodeDataError || err == nil || err.Error() != tc.want {
			t.Fatalf("create expected %q got %v %v", tc.want, code, err)
		}
	}
	for _, tc := range []struct {
		fields map[string]any
		want   string
	}{
		{map[string]any{"name": " CHAT-ONE "}, "duplicated chat name"},
		{map[string]any{"name": " "}, "`name` cannot be empty"},
		{map[string]any{"name": 12}, "chat name must be a string"},
		{map[string]any{"name": strings.Repeat("x", 256)}, "chat name length is 256 which is larger than 255"},
		{map[string]any{"meta_data_filter": "not an object"}, "`meta_data_filter` should be an object"},
		{map[string]any{"prompt_config": []any{false}}, "`prompt_config` should be an object"},
	} {
		if _, err := svc.PatchChat(t.Context(), "user-1", "two", tc.fields); err == nil || err.Error() != tc.want {
			t.Fatalf("patch expected %q got %v", tc.want, err)
		}
	}
	if _, err := svc.UpdateChat(t.Context(), "user-1", "two", map[string]any{"name": "  "}); err == nil || err.Error() != "`name` is required" {
		t.Fatal(err)
	}
	if row, err := svc.chatDAO.GetByID(t.Context(), dao.DB, "two"); err != nil || row.Name == nil || *row.Name != "chat-two" {
		t.Fatalf("failed updates changed stored name: %+v %v", row, err)
	}
}

func TestChatRESTConcurrentNameReservation(t *testing.T) {
	db := setupChatRESTUpdateServiceTestDB(t)
	createChatRESTUpdateServiceTestChat(t, db, "rename", "user-1")
	svc := NewChatService()
	start := make(chan struct{})
	results := make(chan error, 2)
	go func() {
		<-start
		_, _, err := svc.Create(t.Context(), "user-1", map[string]any{"name": "Same"})
		results <- err
	}()
	go func() {
		<-start
		_, err := svc.PatchChat(t.Context(), "user-1", "rename", map[string]any{"name": "SAME"})
		results <- err
	}()
	close(start)
	a, b := <-results, <-results
	if a == nil {
		a, b = b, a
	}
	if a == nil || b != nil || (a.Error() != "duplicated chat name" && a.Error() != "duplicated chat name in creating chat") {
		t.Fatalf("create/rename errors: %v, %v", a, b)
	}
	var count int64
	if err := db.Model(&entity.Chat{}).Where("tenant_id = ? AND LOWER(name) = ?", "user-1", "same").Count(&count).Error; err != nil || count != 1 {
		t.Fatal(count, err)
	}
}

func TestChatServiceModelBindings(t *testing.T) {
	db := setupChatRESTUpdateServiceTestDB(t)
	const primary = "1234567890abcdef1234567890abcdef"
	vision, other, rerank := strings.Repeat("a", 32), strings.Repeat("b", 32), strings.Repeat("c", 32)
	if err := db.Create(&entity.TenantModelInstance{ID: "second", ProviderID: "provider", InstanceName: "second", APIKey: "fixture", Status: "active", Extra: "{}"}).Error; err != nil {
		t.Fatal(err)
	}
	for _, row := range []entity.TenantModel{
		{ID: vision, ProviderID: "provider", InstanceID: "instance", ModelName: "camera", ModelType: int(entity.ModelTypeImage2Text), Status: "active", Extra: "{}"},
		{ID: other, ProviderID: "provider", InstanceID: "second", ModelName: "camera", ModelType: int(entity.ModelTypeImage2Text), Status: "active", Extra: "{}"},
		{ID: rerank, ProviderID: "provider", InstanceID: "instance", ModelName: "rank", ModelType: int(entity.ModelTypeRerank), Status: "active", Extra: "{}"},
	} {
		if err := db.Create(&row).Error; err != nil {
			t.Fatal(err)
		}
	}
	svc := NewChatService()
	chat, code, err := svc.Create(t.Context(), "user-1", map[string]any{"name": "models", "llm_id": primary, "rerank_id": rerank, "tenant_llm_id": other, "tenant_rerank_id": other})
	if err != nil || code != common.CodeSuccess {
		t.Fatalf("create: %d %v", code, err)
	}
	id := chat["id"].(string)
	check := func(want, rank string) {
		t.Helper()
		row, err := svc.chatDAO.GetByID(t.Context(), db, id)
		if err != nil {
			t.Fatal(err)
		}
		matches := func(formal string, column *string, expected string) bool {
			return formal == expected && (column == nil && expected == "" || column != nil && *column == expected)
		}
		if !matches(row.LLMID, row.TenantLLMID, want) || !matches(row.RerankID, row.TenantRerankID, rank) {
			t.Fatalf("unexpected references %q %q", row.LLMID, row.RerankID)
		}
	}
	check(primary, rerank)
	if _, err := svc.PatchChat(t.Context(), "user-1", id, map[string]any{"tenant_llm_id": other, "tenant_rerank_id": other, "description": "unchanged models"}); err != nil {
		t.Fatal(err)
	}
	check(primary, rerank)
	if _, err := svc.UpdateChat(t.Context(), "user-1", id, map[string]any{"llm_id": vision, "llm_setting": map[string]any{"model_type": []any{"vision"}, "temperature": 0}, "tenant_llm_id": primary}); err != nil {
		t.Fatal(err)
	}
	check(vision, rerank)
	if _, err := svc.PatchChat(t.Context(), "user-1", id, map[string]any{"llm_id": other, "llm_setting": map[string]any{"top_p": 0}, "rerank_id": ""}); err != nil {
		t.Fatal(err)
	}
	check(other, "")
	if err := db.Model(&entity.TenantModelInstance{}).Where("id = ?", "instance").Update("status", "inactive").Error; err != nil {
		t.Fatal(err)
	}
	for _, input := range []map[string]any{{"llm_id": vision}, {"llm_id": false}, {"rerank_id": 0}, {"llm_setting": map[string]any{"model_type": "chat"}}, {"llm_id": primary}} {
		if _, err := svc.PatchChat(t.Context(), "user-1", id, input); err == nil {
			t.Fatalf("accepted invalid fields %v", input)
		}
		check(other, "")
	}
	if _, err := svc.UpdateChat(t.Context(), "user-1", id, map[string]any{"llm_id": nil, "llm_setting": nil, "rerank_id": nil, "tenant_llm_id": primary}); err != nil {
		t.Fatal(err)
	}
	check("", "")
}
