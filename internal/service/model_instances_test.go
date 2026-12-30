package service

import (
	"encoding/json"
	"fmt"
	"reflect"
	"testing"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/testsupport/scratch"
)

func TestProviderInstanceExtraAndDriverIsolation(t *testing.T) {
	for _, raw := range []string{"", "{}", `{"region":"  "}`, `{"region":"default","base_url":""}`} {
		extra, err := decodeProviderInstanceExtra(raw)
		if err != nil || extra.Region != "default" || extra.BaseURL != "" {
			t.Fatalf("%s: %v %v", raw, extra, err)
		}
	}
	for _, raw := range []string{"invalid", `{"base_url":"ftp://invalid"}`, `{"base_url":"https://user:secret@example.test"}`, `{"base_url":"https://example.test?key=secret"}`, `{"region":123}`} {
		if _, err := decodeProviderInstanceExtra(raw); err == nil {
			t.Fatalf("accepted %s", raw)
		}
	}
	original := map[string]string{"default": "http://catalog.invalid/v1"}
	provider := &models.Provider{Name: "vllm", URL: original, URLSuffix: models.URLSuffix{Chat: "chat/completions"}}
	for _, address := range []string{"http://one.invalid/v1", "http://two.invalid/v1"} {
		raw, err := EncodeProviderInstanceExtra("", " "+address+" ")
		if err != nil {
			t.Fatal(err)
		}
		driver, config, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", Extra: raw})
		if err != nil || driver.(*models.VLLMModel).BaseURL["default"] != address || *config.Region != "default" {
			t.Fatalf("%v %v %v", driver, config, err)
		}
	}
	if original["default"] != "http://catalog.invalid/v1" {
		t.Fatal("global URL changed")
	}
	if _, _, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "inactive", Extra: "{}"}); err == nil {
		t.Fatal("disabled instance resolved")
	}
}
func TestCustomModelTypesAndExtra(t *testing.T) {
	for raw, want := range map[string]entity.ModelType{"chat": entity.ModelTypeChat, "vision": entity.ModelTypeImage2Text, "asr": entity.ModelTypeSpeech2Text, "embedding": entity.ModelTypeEmbedding, "rerank": entity.ModelTypeRerank, "tts": entity.ModelTypeTTS, "ocr": entity.ModelTypeOCR} {
		typ, err := normalizeCustomModelType(raw)
		if err != nil || typ != want {
			t.Fatalf("%s: %v %v", raw, typ, err)
		}
	}
	if _, err := normalizeCustomModelType("qwen"); err == nil {
		t.Fatal("family accepted as capability")
	}
	for _, raw := range []string{"{}", `{"max_tokens":-1}`, `{"max_tokens":null}`, `{"max_tokens":1.5}`, `{"max_tokens":1,"thinking":"false"}`, "invalid"} {
		if _, err := decodeCustomModelExtra(raw); err == nil {
			t.Fatalf("accepted %s", raw)
		}
	}
	extra, err := decodeCustomModelExtra(`{"max_tokens":2048,"thinking":false}`)
	if err != nil || extra.Thinking == nil || *extra.Thinking {
		t.Fatalf("%v %v", extra, err)
	}
	raw, err := json.Marshal(extra)
	if err != nil || string(raw) != `{"max_tokens":2048,"max_dimension":0,"dimensions":null,"thinking":false}` {
		t.Fatalf("%s %v", raw, err)
	}
}

func TestCustomModelMultipleCapabilities(t *testing.T) {
	for _, test := range []struct {
		primary string
		types   []string
		want    []string
	}{
		{"chat", nil, []string{"chat"}},
		{"", []string{"vision", "chat", "asr"}, []string{"image2text", "chat", "speech2text"}},
		{"vision", []string{"image2text", "chat"}, []string{"image2text", "chat"}},
	} {
		got, err := normalizeCustomModelTypes(test.primary, test.types)
		if err != nil || !reflect.DeepEqual(got, test.want) {
			t.Fatalf("%v %v", got, err)
		}
	}
	for _, test := range []struct {
		primary string
		types   []string
	}{
		{"", nil}, {"", []string{}}, {"chat", []string{}}, {"chat", []string{"embedding", "chat"}},
		{"", []string{"vision", "image2text"}}, {"", []string{"qwen"}}, {"", []string{""}},
	} {
		if _, err := normalizeCustomModelTypes(test.primary, test.types); err == nil {
			t.Fatalf("invalid declaration accepted: %v", test)
		}
	}
}

func TestLocalAIInstanceWithoutKey(t *testing.T) {
	provider := &models.Provider{Name: "LocalAI", URLSuffix: models.URLSuffix{Models: "models"}}
	for _, base := range []string{"http://one.invalid/v1", "http://two.invalid/v1"} {
		raw, err := EncodeProviderInstanceExtra("", base)
		if err != nil {
			t.Fatal(err)
		}
		driver, api, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", Extra: raw})
		if err != nil || driver.Name() != "LocalAI" || api.APIKey == nil || *api.APIKey != "" {
			t.Fatalf("%T %v %v", driver, api, err)
		}
		if driver.(*models.LocalAIModel).BaseURL["default"] != base {
			t.Fatal("instance URL lost")
		}
	}
	if _, _, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", Extra: "{}"}); err == nil {
		t.Fatal("missing tenant URL accepted")
	}
}

func TestMinerULocalInstanceWithoutKey(t *testing.T) {
	provider := &models.Provider{Name: "mineru_local", URLSuffix: models.URLSuffix{DocumentParse: "file_parse", Task: "tasks"}}
	for _, base := range []string{"http://one.invalid", "http://two.invalid"} {
		raw, err := EncodeProviderInstanceExtra("", base)
		if err != nil {
			t.Fatal(err)
		}
		driver, api, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", Extra: raw})
		if err != nil || driver.Name() != "mineru_local" || api.APIKey == nil || *api.APIKey != "" || driver.(*models.MinerULocalModel).BaseURL["default"] != base {
			t.Fatalf("%T %v %v", driver, api, err)
		}
		if _, ok := driver.(models.FileParser); !ok {
			t.Fatal("registered local parser does not implement FileParser")
		}
	}
	if _, _, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", Extra: "{}"}); err == nil {
		t.Fatal("missing local endpoint accepted")
	}
}

func TestPaddleOCRLocalInstanceWithoutKey(t *testing.T) {
	provider := &models.Provider{Name: "PaddleOCR_Local", URLSuffix: models.URLSuffix{OCR: "layout-parsing"}}
	for _, base := range []string{"http://one.invalid", "http://two.invalid"} {
		raw, err := EncodeProviderInstanceExtra("office", base)
		if err != nil {
			t.Fatal(err)
		}
		driver, api, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", Extra: raw})
		if err != nil || driver.Name() != "paddleocr_local" || api.APIKey == nil || *api.APIKey != "" || api.Region == nil || *api.Region != "office" {
			t.Fatalf("local OCR instance binding failed: %T %v", driver, err)
		}
		if _, ok := driver.(models.OCRDriver); !ok {
			t.Fatal("local OCR capability missing")
		}
	}
	if _, _, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", Extra: "{}"}); err == nil {
		t.Fatal("missing local endpoint accepted")
	}
	provider.Name = "PaddleOCR"
	raw, err := EncodeProviderInstanceExtra("", "http://hosted.invalid")
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", Extra: raw}); err == nil {
		t.Fatal("hosted provider without credentials accepted")
	}
}

func TestCustomModelBoundaryBeforeDatabase(t *testing.T) {
	service := &ModelProviderService{}
	for _, request := range []*ModelRequest{nil, {}, {ProviderName: "OpenAI", InstanceName: "default", ModelName: "valid", ModelTypes: []string{}, MaxTokens: 0}, {ProviderName: "OpenAI", InstanceName: "default", ModelName: " valid ", ModelTypes: []string{"chat"}, MaxTokens: 0}} {
		if code, err := service.AddCustomModel(t.Context(), request, "owner"); err == nil || code != common.CodeBadRequest {
			t.Fatalf("invalid request reached database: %v %v", code, err)
		}
	}
	for _, raw := range []string{`{"model_name":"valid","model_types":["ocr"]}`, `{"max_tokens":null}`, `{"max_tokens":1.1}`, `{"max_tokens":"1"}`} {
		var request ModelRequest
		if err := json.Unmarshal([]byte(raw), &request); err == nil {
			t.Fatalf("accepted malformed token limit: %s", raw)
		}
	}
	var request ModelRequest
	if err := json.Unmarshal([]byte(`{"model_name":"valid","model_types":["ocr"],"max_tokens":0}`), &request); err != nil || request.MaxTokens != 0 {
		t.Fatalf("rejected legal zero: %v", err)
	}
	if extra, err := decodeCustomModelExtra(`{"max_tokens":0,"model_types":["ocr"]}`); err != nil || extra.MaxTokens != 0 {
		t.Fatalf("zero did not survive stored metadata: %v", err)
	}
}

func TestCustomModelRejectsNullAndDuplicateInventories(t *testing.T) {
	for _, raw := range []string{
		`{"model_name":"x","model_type":"chat","model_types":null,"max_tokens":0}`,
		`{"model_name":"x","model_type":"chat","model_type":"embedding","max_tokens":0}`,
		`{"model_name":null,"model_type":"chat","max_tokens":0}`,
		`{"model_name":"x","model_types":["chat"],"max_tokens":0,"max_tokens":1}`,
	} {
		var request ModelRequest
		if json.Unmarshal([]byte(raw), &request) == nil {
			t.Fatal("accepted ambiguous declaration", raw)
		}
	}
}

func TestModelInfoWithTenantExtraCopiesMetadata(t *testing.T) {
	maxDimension := 128
	base := &models.Model{
		Name: "fixture", MaxTokens: 8192, MaxDimension: &maxDimension, Dimensions: []int{64, 128},
		Alias: []string{"alias"}, ModelTypes: []string{"embedding", "chat"},
		ModelTypeMap: map[string]bool{"embedding": true, "chat": true},
		Thinking:     &models.ModelThinking{DefaultValue: true},
	}
	registered := &entity.TenantModel{
		ModelType: int(entity.ModelTypeEmbedding),
		Extra:     `{"max_tokens":1024,"max_dimension":64,"dimensions":[32,64],"model_types":["embedding"],"thinking":false}`,
	}
	merged, err := modelInfoWithTenantExtra(base, registered)
	if err != nil {
		t.Fatal(err)
	}
	if merged.MaxTokens != 1024 || *merged.MaxDimension != 64 || !reflect.DeepEqual(merged.Dimensions, []int{32, 64}) ||
		!reflect.DeepEqual(merged.ModelTypes, []string{"embedding"}) || merged.ModelTypeMap["chat"] || merged.Thinking.DefaultValue {
		t.Fatalf("wrong merged metadata: %#v", merged)
	}
	merged.Dimensions[0] = 4
	merged.ModelTypes[0] = "chat"
	merged.Alias[0] = "changed"
	merged.Thinking.DefaultValue = true
	delete(merged.ModelTypeMap, "embedding")
	if base.MaxTokens != 8192 || *base.MaxDimension != 128 || base.Dimensions[0] != 64 || base.ModelTypes[0] != "embedding" ||
		base.Alias[0] != "alias" || !base.Thinking.DefaultValue || !base.ModelTypeMap["embedding"] {
		t.Fatalf("catalog metadata changed: %#v", base)
	}
}

func TestCatalogRepairRequiresUniqueRegionalDeclaration(t *testing.T) {
	manager := &models.ProviderManager{Providers: []models.Provider{
		{Name: "SiliconFlow", Models: []*models.Model{
			{Name: "default", ModelTypes: []string{"speech2text"}},
			{Name: "duplicate", ModelTypes: []string{"vision"}},
			{Name: "duplicate", ModelTypes: []string{"chat"}},
			{Name: "partial", ModelTypes: []string{"unknown", "asr"}},
		}},
		{Name: "siliconflow_intl", Models: []*models.Model{{Name: "default", ModelTypes: []string{"chat", "vision"}}}},
	}}
	svc := NewModelProviderServiceWithCatalog(manager, nil)
	for _, row := range []struct {
		model, extra string
		want         entity.ModelType
	}{
		{"default", "{}", 4}, {"default", `{"region":"intl"}`, 9}, {"partial", "{}", 0},
		{"duplicate", "{}", 0}, {"other", "{}", 0}, {"default", "malformed", 0}, {"default", `{"region":"bad"}`, 0},
	} {
		if got := svc.catalogRepairMask("SiliconFlow", row.model, row.extra); got != row.want {
			t.Fatal(row.model, got)
		}
	}
	manager.Providers = append(manager.Providers, manager.Providers[0])
	if got := svc.catalogRepairMask("SiliconFlow", "default", "{}"); got != 0 {
		t.Fatal("ambiguous provider", got)
	}
}

func TestRegisteredInventoryMissingProviderRank(t *testing.T) {
	db := scratch.New(t).DB
	if err := db.AutoMigrate(&entity.Tenant{}, &entity.UserTenant{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	old := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = old })
	create := func(row any) {
		t.Helper()
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	active := "1"
	create(&entity.Tenant{ID: "owner", Status: &active})
	create(&entity.UserTenant{ID: "membership", UserID: "reader", TenantID: "owner", InvitedBy: "owner", Role: "normal", Status: &active})
	service := NewModelProviderServiceWithCatalog(&models.ProviderManager{Providers: []models.Provider{
		{Name: "First", Rank: 900}, {Name: "Equal", Rank: 500}, {Name: "Low", Rank: 100}, {Name: "AZero", Rank: 0},
	}}, nil)
	for i, name := range []string{"Unknown", "Low", "Equal", "First", "AZero"} {
		create(&entity.TenantModelProvider{ID: name, ProviderName: name, TenantID: "owner"})
		create(&entity.TenantModelInstance{ID: name, ProviderID: name, InstanceName: "fixture", Status: "active", Extra: "{}"})
		create(&entity.TenantModel{ID: fmt.Sprintf("%032x", i+1), ProviderID: name, InstanceID: name, ModelName: "custom", ModelType: int(entity.ModelTypeChat), Status: "active", Extra: "{}"})
	}
	items, err := service.ListRegisteredModels(t.Context(), "reader", "chat", "owner", true)
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	for _, row := range items {
		got = append(got, row["provider_name"].(string))
	}
	if want := []string{"First", "Equal", "Unknown", "Low", "AZero"}; !reflect.DeepEqual(got, want) {
		t.Fatalf("provider order %q, want %q", got, want)
	}
	if _, err := service.ListRegisteredModels(t.Context(), "foreign", "chat", "owner", true); err != ErrModelInventoryDenied {
		t.Fatalf("unrelated tenant granted access: %v", err)
	}
}

func TestSingleRegistrationFiltersCapabilitiesWithoutWeakeningBatch(t *testing.T) {
	for _, raw := range []string{`{"model_name":"m","max_tokens":0}`, `{"model_name":"m","model_type":[],"max_tokens":0}`, `{"model_name":"m","model_type":["future"," "],"max_tokens":0}`} {
		var req ModelRequest
		if err := json.Unmarshal([]byte(raw), &req); err != nil {
			t.Fatal(err)
		}
		if types, err := registrationTypes(req, true); err != nil || len(types) != 0 {
			t.Fatal(types, err)
		}
		if _, err := registrationTypes(req, false); err == nil {
			t.Fatal("incomplete batch accepted")
		}
	}
	if _, err := registrationTypes(ModelRequest{ModelTypes: []string{"chat", "chat"}}, true); err == nil {
		t.Fatal("duplicate type accepted")
	}
	if types, err := registrationTypes(ModelRequest{ModelTypes: []string{"chat", "", "future", "embedding"}}, true); err != nil || !reflect.DeepEqual(types, []string{"chat", "embedding"}) {
		t.Fatal(types, err)
	}
	for _, bad := range []string{`[null]`, `[7]`, `false`, `null`} {
		var req ModelRequest
		if err := json.Unmarshal([]byte(`{"model_name":"m","model_type":`+bad+`,"max_tokens":0}`), &req); err == nil {
			t.Fatal("accepted invalid type", bad)
		}
	}
}
