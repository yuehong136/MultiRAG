package handler_test

import (
	"database/sql"
	"fmt"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/service"
	"multirag/internal/testsupport"
)

func exerciseMistralOCR(t *testing.T, svc *service.ModelProviderService, db *sql.DB, request func(string, string, string, map[string]any) (int, map[string]any)) {
	t.Helper()
	const provider = "Mistral OCR"
	const model = "mistral-ocr-latest"
	const path = "/api/v1/providers/Mistral%20OCR"
	var calls atomic.Int32
	var denied atomic.Bool
	var rotated atomic.Bool
	vendor := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		want := "Bearer fixture-ocr"
		if rotated.Load() {
			want = "Bearer fixture-ocr-rotated"
		}
		if r.Method != "GET" || r.URL.RequestURI() != "/private/models" || r.ContentLength != 0 || r.Header.Get("Authorization") != want {
			t.Error("unexpected Mistral connection probe")
		}
		if denied.Load() {
			http.Error(w, "private supplier fixture-ocr", 401)
			return
		}
		fmt.Fprint(w, `{"data":[]}`)
	}))
	if code, err := svc.AddModelProvider(t.Context(), provider, "owner"); code != common.CodeSuccess || err != nil {
		t.Fatal("add Mistral OCR provider", code, err)
	}
	probe := map[string]any{"api_key": `{"api_key":{"api_key":"fixture-ocr","mistral_ocr_table_format":"markdown","mistral_ocr_keep_header_footer":false}}`, "base_url": vendor.URL + "/private", "model_ids": []string{model}}
	check := func(method, suffix, user string, body map[string]any, ok bool) {
		t.Helper()
		status, payload := request(method, path+suffix, user, body)
		if (payload["code"] == float64(common.CodeSuccess)) != ok || strings.Contains(fmt.Sprint(payload), "fixture-ocr") || strings.Contains(fmt.Sprint(payload), "private supplier") {
			t.Fatalf("Mistral OCR %s %s status %d code %v", method, suffix, status, payload["code"])
		}
	}
	check("POST", "/connection", "owner", probe, true)
	if calls.Load() != 1 {
		t.Fatal("draft check performed more than one request")
	}
	var count int
	if err := db.QueryRow("SELECT COUNT(*) FROM tenant_model WHERE model_name=$1", model).Scan(&count); err != nil || count != 0 {
		t.Fatal("draft persisted a model", err)
	}
	probe["instance_name"] = "ocr-probe"
	check("POST", "/instances", "owner", probe, true)
	var id, instance, status string
	var kind, maxTokens int
	if err := db.QueryRow(`SELECT m.id,m.instance_id,m.model_type,m.extra::jsonb->>'verify',(m.extra::jsonb->>'max_tokens')::int FROM tenant_model m JOIN tenant_model_provider p ON p.id=m.provider_id WHERE p.tenant_id='owner-tenant' AND m.model_name=$1`, model).Scan(&id, &instance, &kind, &status, &maxTokens); err != nil || kind != int(entity.ModelTypeOCR) || maxTokens != 8192 || status != "success" || calls.Load() != 2 {
		t.Fatal("wrong OCR registration", err, status, kind, maxTokens, calls.Load())
	}
	endpoint := "/instances/" + instance + "/connection?model_id=" + id
	check("GET", endpoint, "other", nil, false)
	if calls.Load() != 2 {
		t.Fatal("foreign user reached stored Mistral endpoint")
	}
	for _, key := range []string{"fixture-ocr-temp", `{"api_key":"fixture-ocr-rotated"}`} {
		check("PUT", "/instances/ocr-probe", "other", map[string]any{"api_key": key}, false)
		check("PUT", "/instances/ocr-probe", "owner", map[string]any{"api_key": key}, true)
		expected := "fixture-ocr-temp"
		if strings.HasPrefix(key, "{") {
			expected = "fixture-ocr-rotated"
		}
		var ok bool
		if err := db.QueryRow(`SELECT api_key::jsonb = jsonb_build_object('api_key',$1::text,'mistral_ocr_keep_header_footer',false,'mistral_ocr_table_format','markdown') FROM tenant_model_instance WHERE id=$2`, expected, instance).Scan(&ok); err != nil || !ok {
			t.Fatal("rotation lost OCR options or retained old secret", err)
		}
	}
	rotated.Store(true)
	denied.Store(true)
	check("GET", endpoint, "owner", nil, false)
	if err := db.QueryRow("SELECT extra::jsonb->>'verify' FROM tenant_model WHERE id=$1", id).Scan(&status); err != nil || status != "fail" || calls.Load() != 3 {
		t.Fatal("missing failed verification", err)
	}
	if _, err := db.Exec("UPDATE tenant_model_instance SET status='inactive' WHERE id=$1", instance); err != nil {
		t.Fatal(err)
	}
	check("GET", endpoint, "owner", nil, false)
	if calls.Load() != 3 {
		t.Fatal("disabled instance reached provider")
	}
}
