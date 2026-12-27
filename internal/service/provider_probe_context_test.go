package service

import (
	"context"
	"errors"
	"fmt"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
	"net/http"
	"sync/atomic"
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity/models"
	"multirag/internal/testsupport"
)

// Discovery is separate from the HTTP driver to exercise partially populated
// provider inventories without bypassing the real inference request.
type discoveryDriver struct {
	models.ModelDriver
	remote  []models.ListModelResponse
	lists   int
	failure error
}

func (d *discoveryDriver) ListModels(ctx context.Context, api *models.APIConfig) ([]models.ListModelResponse, error) {
	d.lists++
	if d.failure != nil {
		return nil, d.failure
	}
	return d.remote, ctx.Err()
}

func TestProviderDiscoveryFailureIsRedacted(t *testing.T) {
	logs, rec := observer.New(zap.WarnLevel)
	previous := common.Logger
	common.Logger = zap.New(logs)
	t.Cleanup(func() { common.Logger = previous })
	driver := &discoveryDriver{}
	api := &models.APIConfig{}
	for _, tc := range []struct {
		failure error
		reason  string
	}{
		{errors.New("private endpoint and response"), "provider"},
		{fmt.Errorf("private endpoint: %w", context.DeadlineExceeded), "timeout"},
		{context.Canceled, "canceled"},
	} {
		driver.failure = tc.failure
		result, code, err := verifyProviderModel(t.Context(), driver, api, "private label", nil)
		if result != nil || code != common.CodeDataError || err == nil || err.Error() != "No available model to verify." {
			t.Fatal("unexpected discovery response")
		}
		entries := rec.TakeAll()
		if len(entries) != 1 || entries[0].Message != "Failed to list remote models" || len(entries[0].Context) != 1 || entries[0].ContextMap()["reason"] != tc.reason {
			t.Fatal("expected a single classified warning without raw upstream fields")
		}
	}
	driver.failure = nil
	if _, code, err := verifyProviderModel(t.Context(), driver, api, "example", nil); err == nil || code != common.CodeDataError || rec.Len() != 0 {
		t.Fatal("an empty catalog must not log a transport failure")
	}
}

func TestProviderDiscoverySingleProbe(t *testing.T) {
	var calls atomic.Int32
	srv := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/embeddings" || r.Method != http.MethodPost {
			t.Errorf("unexpected probe: %s %s", r.Method, r.URL.Path)
		}
		calls.Add(1)
		http.Error(w, "no access", http.StatusForbidden)
	}))
	available := []models.ListModelResponse{
		{Name: " "}, {Name: "bad@ref"}, {Name: "unsupported", ModelTypes: []string{"unknown"}},
		{Name: "  bge-large "}, {Name: "never", ModelTypes: []string{"chat"}},
	}
	driver := &discoveryDriver{ModelDriver: models.NewVLLMModel(map[string]string{"default": srv.URL + "/v1"}, models.URLSuffix{Embedding: "embeddings"}), remote: available}
	key := "fixture"
	api := &models.APIConfig{APIKey: &key}
	report, code, err := verifyProviderModel(t.Context(), driver, api, "VLLM", nil)
	if err == nil || code != common.CodeDataError || report == nil || len(report.Results) != 1 || report.Results[0].ModelName != "bge-large" || report.Results[0].ModelType != "embedding" || report.Results[0].Verified || driver.lists != 1 || calls.Load() != 1 {
		t.Fatalf("rejected probe: %+v %v lists=%d calls=%d", report, err, driver.lists, calls.Load())
	}
	driver.remote = available[:3]
	if report, code, err := verifyProviderModel(t.Context(), driver, api, "VLLM", nil); report != nil || code != common.CodeDataError || err == nil || driver.lists != 2 || calls.Load() != 1 {
		t.Fatalf("unusable discovery: %+v %v", report, err)
	}
	if report, _, err := verifyProviderModel(t.Context(), driver, api, "VLLM", []InstanceModelInfo{probeTarget("explicit", "embedding")}); report == nil || err == nil || driver.lists != 2 || calls.Load() != 2 {
		t.Fatalf("explicit model selection: %+v %v", report, err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, _, err := verifyProviderModel(ctx, driver, api, "VLLM", nil); err != context.Canceled || driver.lists != 2 || calls.Load() != 2 {
		t.Fatal("canceled discovery reached provider")
	}
}

func TestProviderDocumentChecksDoNotUpload(t *testing.T) {
	var calls atomic.Int32
	srv := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Method != http.MethodGet || r.ContentLength != 0 || r.Header.Get("Authorization") != "Bearer fixture" {
			t.Errorf("unexpected %s request or credentials", r.Method)
		}
		switch r.URL.Path {
		case "/v1/models":
			fmt.Fprint(w, `{"data":[]}`)
		case "/v1/task":
			w.WriteHeader(http.StatusNotFound)
		default:
			t.Error("unexpected inference endpoint")
			w.WriteHeader(http.StatusBadRequest)
		}
	}))
	urls := map[string]string{"default": srv.URL + "/v1"}
	key := "fixture"
	for _, tc := range []struct {
		provider, kind string
		driver         models.ModelDriver
	}{
		{"Mistral OCR", "ocr", models.NewMistralOCRModel(urls, models.URLSuffix{Models: "models", OCR: "ocr"})},
		{"MinerU", "doc_parse", models.NewMinerUModel(urls, models.URLSuffix{DocumentParse: "task"})},
	} {
		report, code, err := verifyProviderModel(t.Context(), tc.driver, &models.APIConfig{APIKey: &key}, tc.provider, []InstanceModelInfo{probeTarget("selected", tc.kind)})
		if err != nil || code != common.CodeSuccess || report == nil || !report.Verified {
			t.Fatalf("%s %+v %v", tc.provider, report, err)
		}
	}
	if calls.Load() != 2 {
		t.Fatalf("expected one check per provider, got %d", calls.Load())
	}
}
