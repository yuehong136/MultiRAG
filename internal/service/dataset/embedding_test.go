package dataset

import (
	"context"
	"encoding/json"
	"math"
	"net/http"
	"reflect"
	"sync/atomic"
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
	"multirag/internal/testsupport"
	"multirag/internal/testsupport/modelhttp"
)

type sampledDatasetStore struct {
	*aggregateTagsMockEngine
	chunks map[string]map[string]any
}

func (s *sampledDatasetStore) GetChunk(ctx context.Context, index, id string, ids []string) (any, error) {
	if index != "multirag_team" || len(ids) != 1 || ids[0] != teamKB {
		return nil, coresvc.ErrDatasetAccessDenied
	}
	return s.chunks[id], nil
}

func TestDatasetServiceCheckEmbedding(t *testing.T) {
	t.Cleanup(modelhttp.RouteFixtures())
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}, &entity.TenantLLM{}); err != nil {
		t.Fatal(err)
	}
	var calls atomic.Int64
	endpoint := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var body struct {
			Model string
			Input []string
		}
		if r.URL.Path != "/embeddings" || r.Method != "POST" || json.NewDecoder(r.Body).Decode(&body) != nil || body.Model != "kb-model" || !reflect.DeepEqual(body.Input, []string{"Title", "question"}) {
			t.Errorf("unexpected embedding request %s %#v", r.URL.Path, body)
			w.WriteHeader(400)
			return
		}
		// The provider can return indexed embeddings out of order.
		json.NewEncoder(w).Encode(map[string]any{"data": []any{map[string]any{"index": 1, "embedding": []float64{1, 0}}, map[string]any{"index": 0, "embedding": []float64{0, 1}}}})
	}))
	extra, err := coresvc.EncodeProviderInstanceExtra("default", endpoint.URL)
	if err != nil {
		t.Fatal(err)
	}
	for _, item := range []any{
		&entity.TenantModelProvider{ID: "provider", TenantID: "team", ProviderName: "OpenAI-API-Compatible"},
		&entity.TenantModelInstance{ID: "instance", ProviderID: "provider", InstanceName: "default", APIKey: "fixture", Status: "active", Extra: extra},
		&entity.TenantModel{ID: "model", ProviderID: "provider", InstanceID: "instance", ModelName: "kb-model", ModelType: int(entity.ModelTypeEmbedding), Status: "active", Extra: "{}"},
	} {
		if err := f.DB.Create(item).Error; err != nil {
			t.Fatal(err)
		}
	}
	ctx := t.Context()
	s := NewDatasetService()
	store := &sampledDatasetStore{aggregateTagsMockEngine: &aggregateTagsMockEngine{rows: map[string][]map[string]any{}}, chunks: map[string]map[string]any{}}
	req := &coresvc.CheckEmbeddingRequest{EmbeddingID: "kb-model@default@OpenAI-API-Compatible"}
	check := func(want common.ErrorCode) *coresvc.EmbeddingCheckResponse {
		t.Helper()
		data, code, err := s.CheckEmbedding(ctx, "owner", teamKB, req, store)
		if code != want || (err == nil) != (code == common.CodeSuccess) {
			t.Fatalf("got code=%v data=%+v err=%v, want=%v", code, data, err, want)
		}
		return data
	}
	if _, code, err := s.CheckEmbedding(ctx, "owner", deniedKB, req, store); err == nil || code != common.CodeForbidden {
		t.Fatal(code, err)
	}
	for _, n := range []int{0, 101, -1} {
		req.CheckNum = &n
		check(common.CodeDataError)
	}
	req.CheckNum = nil
	if len(store.requests) > 0 {
		t.Fatal("invalid requests reached the index")
	}
	check(common.CodeDataError)
	if len(store.requests) != 1 || store.requests[0].IndexNames[0] != "multirag_team" || store.requests[0].Filter["available_int"] != 1 {
		t.Fatal("wrong sampling scope")
	}
	a := map[string]any{"id": "a", "kb_id": teamKB, "doc_id": "doc", "question_kwd": []string{"<table>question</table>"}, "content_with_weight": "ignored"}
	store.chunks["a"] = a
	store.rows["multirag_team"] = []map[string]any{{"id": "a", "kb_id": teamKB}}
	for _, bad := range []any{nil, []float64{0, 0}, []any{1, nil, 0}, []float64{1}, []float64{math.NaN(), 2}, "1\tbad\t0"} {
		a["q_2_vec"] = bad
		check(common.CodeDataError)
	}
	a["q_2_vec"] = []float64{1, 0}
	a["kb_id"] = otherKB
	check(common.CodeDataError)
	a["kb_id"] = teamKB
	a["q_3_vec"] = []float64{1, 0, 0}
	check(common.CodeDataError)
	if calls.Load() != 0 {
		t.Fatal("unverified sample reached provider")
	}
	delete(a, "q_2_vec")
	check(common.CodeDataError)
	delete(a, "q_3_vec")
	for _, score := range []float64{0.8999999, 0.9} {
		// A negative Y component keeps the title mix below the content score.
		a["q_2_vec"] = []float64{score, -math.Sqrt(1 - score*score)}
		code := common.CodeSuccess
		if score < 0.9 {
			code = common.CodeNotEffective
		}
		data := check(code)
		if data == nil || data.Summary.AvgCosSim != 0.9 || data.Summary.Valid != 1 || data.Summary.MatchMode != "content_only" {
			t.Fatal(data)
		}
	}
	a["q_2_vec"] = "1\t0"
	store.chunks["b"] = map[string]any{"id": "b", "kb_id": []any{teamKB}, "q_2_vec": []float32{9, 1}, "content_with_weight": "<td>question</td>"}
	store.rows["multirag_team"] = append(store.rows["multirag_team"], map[string]any{"id": "b", "kb_id": teamKB})
	got := check(common.CodeSuccess)
	if got.Summary.MatchMode != "mixed" || got.Summary.AvgCosSim != 1 || got.Summary.Valid != 2 || got.Summary.KBID != teamKB || len(got.Results) != 2 {
		t.Fatal(got)
	}
	var model string
	if err := f.Read.QueryRow("SELECT embd_id FROM t_ai_knowledgebases WHERE id=$1", teamKB).Scan(&model); err != nil || model != "" {
		t.Fatal("read-only check modified KB", model, err)
	}
}

func TestEmbeddingSampleSizeBeforeSearch(t *testing.T) {
	s := new(DatasetService)
	if _, err := s.sampleRandomChunksWithVectors(t.Context(), "t", "k", -1, nil); err == nil {
		t.Fatal("negative sample size")
	}
	if rows, err := s.sampleRandomChunksWithVectors(t.Context(), "t", "k", 0, nil); err != nil || len(rows) != 0 {
		t.Fatal(rows, err)
	}
}
