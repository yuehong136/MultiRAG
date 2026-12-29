package service

import (
	"encoding/json"
	"multirag/internal/entity"
	"testing"
)

func TestSoMarkOptionsStrictAndScoped(t *testing.T) {
	const raw = `{"model_name":"reports","model_types":["ocr"],"max_tokens":0,"extra":{"is_tools":false,"somark_enable_image_understanding":false,"somark_image_format":"base64"}}`
	var create ModelRequest
	if err := json.Unmarshal([]byte(raw), &create); err != nil || create.Tools == nil || *create.Tools || create.parser["somark_enable_image_understanding"] != false {
		t.Fatalf("create options lost: %v", err)
	}
	var draft CheckConnectionModelInfo
	if err := json.Unmarshal([]byte(raw), &draft); err != nil {
		t.Fatal(err)
	}
	selected, err := new(ModelProviderService).selectedModels("SoMark", CheckConnectionRequest{CustomModel: &draft})
	if err != nil || len(selected) != 1 || !selected[0].Extra.valid("SoMark", selected[0].Types) || selected[0].Extra.valid("SoMark", []string{"chat"}) || selected[0].Extra.valid("OpenAI", []string{"ocr"}) {
		t.Fatal("wrong registration scope")
	}
	for _, v := range []string{
		`{"somark_enable_table_image":"false"}`, `{"somark_enable_table_image":null}`,
		`{"somark_image_format":"inline"}`, `{"somark_cs_format":"url"}`, `{"somark_api_key":"secret"}`,
		`{"verify":"success"}`, `{"is_tools":false,"is_tools":true}`, `{"is_tools":0}`, `{"thinking":null}`,
	} {
		if json.Unmarshal([]byte(v), new(instanceModelOptions)) == nil {
			t.Fatalf("accepted %s", v)
		}
	}
}

func TestSoMarkProjectionPartialEditAndDefaults(t *testing.T) {
	provider := &entity.TenantModelProvider{ID: "p", ProviderName: "SoMark"}
	instance := &entity.TenantModelInstance{ID: "i", ProviderID: "p", APIKey: `{"api_key":{"somark_api_key":"secret","SOMARK_ENABLE_TABLE_IMAGE":"0","somark_enable_image_understanding":true,"somark_table_format":"markdown"}}`}
	model := &entity.TenantModel{ID: "m", InstanceID: "i", ProviderID: "p", ModelType: int(entity.ModelTypeOCR), Extra: `{"is_tools":false,"max_tokens":0,"verify":"success","somark_image_format":"base64","somark_enable_image_understanding":false,"opaque":"preserve","somark_api_key":"private","somark_formula_format":"invalid"}`}
	project := func() map[string]any {
		t.Helper()
		row, err := new(ModelProviderService).registeredModelProjection(provider, instance, model)
		if err != nil {
			t.Fatal(err)
		}
		return row["extra"].(map[string]any)
	}
	opts := project()
	if len(opts) != 6 || opts["verify"] != "success" || opts["somark_enable_table_image"] != false || opts["is_tools"] != false || opts["somark_enable_image_understanding"] != false || opts["somark_table_format"] != "markdown" || opts["somark_image_format"] != "base64" {
		t.Fatal("model projection leaked or lost settings")
	}
	changes := map[string]any{}
	patch := map[string]any{"extra": map[string]any{"somark_image_format": "none"}}
	if alterModelMetadata("OpenAI", model, patch, changes) == nil {
		t.Fatal("cross-provider update")
	}
	if err := alterModelMetadata("SoMark", model, patch, changes); err != nil {
		t.Fatal(err)
	}
	model.Extra = changes["extra"].(string)
	opts = project()
	var saved map[string]any
	if json.Unmarshal([]byte(model.Extra), &saved) != nil || saved["opaque"] != "preserve" || opts["verify"] != "unknown" || opts["somark_image_format"] != "none" || opts["somark_enable_image_understanding"] != false {
		t.Fatal("partial edit changed unrelated fields")
	}
}

func TestSoMarkEndpointDoesNotReuseSecrets(t *testing.T) {
	encoded, err := EncodeProviderInstanceExtra("default", "https://first.invalid")
	if err != nil {
		t.Fatal(err)
	}
	endpoint := "https://second.invalid"
	old := entity.TenantModelInstance{Extra: encoded, APIKey: "private-token", Status: "active"}
	row := old
	if (InstanceChange{BaseURL: &endpoint}).apply(&row, "SoMark", false) == nil {
		t.Fatal("old token reused after endpoint change")
	}
	row = old
	if (InstanceChange{BaseURL: &endpoint, Clear: true}).apply(&row, "SoMark", false) != nil || row.APIKey != "" {
		t.Fatal("private parser should permit keyless setup")
	}
	for _, endpoint := range []string{"https://somark.cn/api/v1", "https://api.somark.ai", "https://first.invalid?unsafe=1", "file:///path", ""} {
		if validSoMarkConnection(endpoint, "", false) {
			t.Fatalf("accepted invalid keyless endpoint %q", endpoint)
		}
	}
	if validSoMarkConnection("https://parser.invalid", `{"somark_api_key":"token"}`, true) {
		t.Fatal("new token accepted legacy envelope")
	}
}
