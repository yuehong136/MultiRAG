package service

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"

	"multirag/internal/entity"
)

func TestOwnerInstanceSettings(t *testing.T) {
	cases := []struct {
		provider   string
		credential string
		expected   map[string]any
	}{
		{"Google Cloud", `{"google_project_id":"private-project","google_service_account_key":"private-value"}`, map[string]any{"has_project": true}},
		{"Tencent Cloud", `{"TencentCloud_sid":"private-id","TencentCloud_sk":"private-value"}`, map[string]any{"has_secret_id": true}},
		{"Fish Audio", `{"fish_audio_refid":"voice","fish_audio_ak":"private-value"}`, map[string]any{"fish_audio_refid": "voice"}},
		{"XunFei Spark", `{"spark_app_id":"app","spark_api_key":"private-value","spark_api_secret":"private-value","spark_api_password":"private-value"}`, map[string]any{"spark_app_id": "app", "has_speech_credentials": true}},
		{"BaiduYiyan", `{"yiyan_ak":"private-id","yiyan_sk":"private-value"}`, map[string]any{"has_access_id": true}},
		{"MinerU", `{"api_key":{"mineru_backend":"pipeline","mineru_delete_output":"0","mineru_output_dir":"output","mineru_apiserver":"https://example.invalid","mineru_server_url":"https://private-value@example.invalid"}}`, map[string]any{"mineru_backend": "pipeline", "mineru_delete_output": false, "mineru_output_dir": "output", "mineru_apiserver": "https://example.invalid"}},
		{"MinerU", `{"mineru_delete_output":true,"mineru_apiserver":"https://example.invalid?token=private-value","mineru_backend":{"raw":"private-value"}}`, map[string]any{"mineru_delete_output": true}},
		{"PaddleOCR", `{"paddleocr_algorithm":"PP-OCRv6","paddleocr_api_url":"https://example.invalid/ocr","paddleocr_access_token":"private-value"}`, map[string]any{"paddleocr_algorithm": "PP-OCRv6", "paddleocr_api_url": "https://example.invalid/ocr", "has_token": true}},
		{"OpenDataLoader", `{"OPENDATALOADER_APISERVER":"https://example.invalid/ocr","OPENDATALOADER_API_KEY":"private-value","OPENDATALOADER_TIMEOUT":120}`, map[string]any{"opendataloader_apiserver": "https://example.invalid/ocr", "opendataloader_timeout": "120", "has_token": true}},
		{"OpenRouter", `{"api_key":"private-value","provider_order":["A","B"],"group_id":"private-value"}`, map[string]any{"provider_order": "A,B"}},
		{"MiniMax", `{"api_key":"private-value","group_id":"group"}`, map[string]any{"group_id": "group"}},
		{"Azure-OpenAI", `{"api_key":"private-value","api_version":"2025-01-01"}`, map[string]any{"api_version": "2025-01-01"}},
		{"Other", `{"api_version":"private-value"}`, nil},
		{"Fish Audio", "private-value", nil},
		{"Fish Audio", "[1]", nil},
		{"Fish Audio", "{", nil},
		{"Fish Audio", "", nil},
	}
	for _, tc := range cases {
		t.Run(tc.provider, func(t *testing.T) {
			row, err := instanceProjection(&entity.TenantModelProvider{ProviderName: tc.provider}, &entity.TenantModelInstance{APIKey: tc.credential, Extra: `{"region":"default","ignored":"private-value"}`})
			if err != nil {
				t.Fatal(err)
			}
			data, err := json.Marshal(row)
			if err != nil || strings.Contains(string(data), "private-") {
				t.Fatal("instance exposed private data or failed to encode")
			}
			settings, _ := row["provider_settings"].(map[string]any)
			if !reflect.DeepEqual(settings, tc.expected) {
				t.Fatal("wrong provider settings")
			}
		})
	}
}
