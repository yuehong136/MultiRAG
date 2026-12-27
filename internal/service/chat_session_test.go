package service

import (
	"context"
	"encoding/json"
	"errors"
	"gorm.io/gorm"
	"math"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/storage"
	"multirag/internal/testsupport/scratch"
	"strings"
	"testing"

	"multirag/internal/entity"
)

func TestSessionHistoryKeepsPrologueAndReferences(t *testing.T) {
	svc := &ChatSessionService{}
	for _, source := range []string{
		`[{"role":"assistant","content":"hello"},{"role":"user","id":"old"}]`,
		`{"messages":[{"role":"assistant","content":"hello"},{"role":"user","id":"old"}]}`,
	} {
		session := &entity.ChatSession{Message: json.RawMessage(source), Reference: json.RawMessage(`[{"chunks":[{"id":"a","document_id":"doc","dataset_id":"kb","content":"x","doc_type":"pdf","image_id":"img"}]},[]]`)}
		in := []map[string]any{{"role": "user", "id": "old"}, {"role": "assistant", "content": "answer"}, {"role": "user", "id": "new"}}
		withPrologue, err := svc.buildSessionMessages(session, in)
		if err != nil || len(withPrologue) != 4 || withPrologue[0]["content"] != "hello" {
			t.Fatal(withPrologue, err)
		}
		once, err := svc.buildSessionMessages(session, withPrologue)
		if err != nil || len(once) != 4 {
			t.Fatal(once, err)
		}
		replay, err := completionMessages(session, in[:1])
		if err != nil || len(replay) != 2 || replay[0]["content"] != "hello" {
			t.Fatal(replay, err)
		}
		payload, err := buildSessionPayload(session, nil)
		if err != nil || len(payload.Reference) != 2 {
			t.Fatal(payload, err)
		}
		chunks := payload.Reference[0].(map[string]any)["chunks"].([]map[string]any)
		if len(chunks) != 1 || chunks[0]["id"] != "a" || chunks[0]["doc_type"] != "pdf" || chunks[0]["dataset_id"] != "kb" || chunks[0]["image_id"] != "img" {
			t.Fatal(chunks)
		}
	}
	if _, err := parseMessages(json.RawMessage(`{"invalid":[]}`)); err == nil {
		t.Fatal("invalid history accepted")
	}
}

func TestChatSessionUploadOwnershipScratch(t *testing.T) {
	t.Setenv("MAX_FILE_NUM_PER_USER", "")
	f := scratch.New(t)
	factory := storage.GetStorageFactory()
	previous := factory.GetStorage()
	factory.SetStorage(f.Store)
	t.Cleanup(func() { factory.SetStorage(previous) })
	actor := f.Prefix
	infos, err := NewAttachmentService().UploadInfos(t.Context(), actor, agentUploadFileHeaders(t, "owned attachment"))
	if err != nil || len(infos) != 1 {
		t.Fatal(infos, err)
	}
	f.ReadObject(t, actor+"-downloads", infos[0].ID, []byte("owned attachment"))
	raw, err := json.Marshal(infos)
	if err != nil {
		t.Fatal(err)
	}
	var descriptors []any
	if err := json.Unmarshal(raw, &descriptors); err != nil {
		t.Fatal(err)
	}
	messages := []map[string]any{{"role": "user", "content": "question", "files": descriptors}}
	dialog := &entity.Chat{TenantID: actor, PromptConfig: entity.JSONMap{"system": "Use {knowledge}"}}
	svc := ChatPipelineService{}
	if _, err := svc.completionKnowledge(t.Context(), "foreign", dialog, messages, nil, nil); !errors.Is(err, ErrAgentFileUnavailable) {
		t.Fatal("foreign attachment accepted", err)
	}
	got, err := svc.completionKnowledge(t.Context(), actor, dialog, messages, map[string]any{"knowledge": "external"}, nil)
	if err != nil || len(got.history) != 2 || !strings.Contains(got.history[0].Content.(string), "Use external\nowned attachment") {
		t.Fatal(got, err)
	}
	if dialog.PromptConfig["system"] != "Use {knowledge}" {
		t.Fatal("attachment persisted on dialog")
	}
	f.Journal.Event("chat-upload-readback", map[string]any{"actor": actor, "attachment": infos[0].ID, "foreign_rejected": true})
}

type feedbackContextKey struct{}

type fakeFeedbackDocEngine struct {
	engine.DocEngine
	adjustCalls []struct {
		ctx       context.Context
		indexName string
		chunkID   string
		kbID      string
		delta     float64
		minWeight float64
		maxWeight float64
	}
}

func (f *fakeFeedbackDocEngine) Type() string { return "elasticsearch" }

func (f *fakeFeedbackDocEngine) AdjustChunkPagerank(ctx context.Context, indexName, chunkID, kbID string, delta, minWeight, maxWeight float64) error {
	f.adjustCalls = append(f.adjustCalls, struct {
		ctx       context.Context
		indexName string
		chunkID   string
		kbID      string
		delta     float64
		minWeight float64
		maxWeight float64
	}{ctx: ctx, indexName: indexName, chunkID: chunkID, kbID: kbID, delta: delta, minWeight: minWeight, maxWeight: maxWeight})
	return nil
}

type fakeInfinityFeedbackDocEngine struct {
	fakeFeedbackDocEngine
	getChunkCalled bool
}

func (f *fakeInfinityFeedbackDocEngine) Type() string { return string(engine.EngineInfinity) }

func (f *fakeInfinityFeedbackDocEngine) GetChunk(ctx context.Context, indexName, chunkID string, datasetIDs []string) (interface{}, error) {
	f.getChunkCalled = true
	return nil, errors.New("fallback should not be used")
}

type fakeFallbackFeedbackDocEngine struct {
	engine.DocEngine
	chunks      map[string]map[string]interface{}
	updateCalls []struct {
		ctx       context.Context
		condition map[string]interface{}
		newValue  map[string]interface{}
		indexName string
		kbID      string
	}
}

func (f *fakeFallbackFeedbackDocEngine) Type() string { return "elasticsearch" }

func (f *fakeFallbackFeedbackDocEngine) GetChunk(ctx context.Context, indexName, chunkID string, datasetIDs []string) (interface{}, error) {
	chunk, ok := f.chunks[chunkID]
	if !ok {
		return nil, gorm.ErrRecordNotFound
	}
	return chunk, nil
}

func (f *fakeFallbackFeedbackDocEngine) UpdateChunks(ctx context.Context, condition map[string]interface{}, newValue map[string]interface{}, indexName string, kbID string) error {
	f.updateCalls = append(f.updateCalls, struct {
		ctx       context.Context
		condition map[string]interface{}
		newValue  map[string]interface{}
		indexName string
		kbID      string
	}{ctx: ctx, condition: condition, newValue: newValue, indexName: indexName, kbID: kbID})
	return nil
}

func requireFloatClose(t *testing.T, got, want float64) {
	t.Helper()
	if math.Abs(got-want) > 1e-9 {
		t.Fatalf("got %v want %v", got, want)
	}
}
func TestApplyChunkFeedback_DisabledDoesNotTouchEngine(t *testing.T) {
	t.Setenv("CHUNK_FEEDBACK_ENABLED", "false")
	docEngine := &fakeFeedbackDocEngine{}
	svc := &ChatSessionService{docEngine: docEngine}

	result, err := svc.applyChunkFeedback(context.Background(), "tenant-1", map[string]interface{}{
		"chunks": []interface{}{map[string]interface{}{"id": "chunk-1", "kb_id": "kb-1"}},
	}, true)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if result["disabled"] != true {
		t.Fatalf("result=%#v", result)
	}
	if len(docEngine.adjustCalls) != 0 {
		t.Fatalf("adjust calls=%d", len(docEngine.adjustCalls))
	}
}

func TestApplyChunkFeedback_UniformSplitsOneVoteAcrossChunks(t *testing.T) {
	t.Setenv("CHUNK_FEEDBACK_ENABLED", "true")
	t.Setenv("CHUNK_FEEDBACK_WEIGHTING", "uniform")

	docEngine := &fakeFeedbackDocEngine{}
	svc := &ChatSessionService{docEngine: docEngine}

	result, err := svc.applyChunkFeedback(context.Background(), "tenant-1", map[string]interface{}{
		"chunks": []interface{}{
			map[string]interface{}{"id": "chunk-1", "kb_id": "kb-1"},
			map[string]interface{}{"id": "chunk-2", "kb_id": "kb-1"},
		},
	}, true)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if result["success_count"] != 2 {
		t.Fatalf("result=%#v", result)
	}
	if len(docEngine.adjustCalls) != 2 {
		t.Fatalf("adjust calls=%d", len(docEngine.adjustCalls))
	}
	requireFloatClose(t, docEngine.adjustCalls[0].delta, 0.5)
	requireFloatClose(t, docEngine.adjustCalls[1].delta, 0.5)
	requireFloatClose(t, docEngine.adjustCalls[0].delta+docEngine.adjustCalls[1].delta, 1)
}

func TestApplyChunkFeedback_RelevanceDistributesOneVoteBySignals(t *testing.T) {
	t.Setenv("CHUNK_FEEDBACK_ENABLED", "true")
	t.Setenv("CHUNK_FEEDBACK_WEIGHTING", "relevance")

	docEngine := &fakeFeedbackDocEngine{}
	svc := &ChatSessionService{docEngine: docEngine}

	result, err := svc.applyChunkFeedback(context.Background(), "tenant-1", map[string]interface{}{
		"chunks": []interface{}{
			map[string]interface{}{"id": "chunk-1", "kb_id": "kb-1", "similarity": 2.0},
			map[string]interface{}{"id": "chunk-2", "kb_id": "kb-1", "vector_similarity": 1.0},
			map[string]interface{}{"id": "chunk-3", "kb_id": "kb-1"},
		},
	}, false)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if result["success_count"] != 3 {
		t.Fatalf("result=%#v", result)
	}
	if len(docEngine.adjustCalls) != 3 {
		t.Fatalf("adjust calls=%d", len(docEngine.adjustCalls))
	}
	requireFloatClose(t, docEngine.adjustCalls[0].delta, -0.5)
	requireFloatClose(t, docEngine.adjustCalls[1].delta, -0.25)
	requireFloatClose(t, docEngine.adjustCalls[2].delta, -0.25)
	requireFloatClose(t, docEngine.adjustCalls[0].delta+docEngine.adjustCalls[1].delta+docEngine.adjustCalls[2].delta, -1)
}

func TestUpdateChunkWeight_InfinityUsesAtomicAdjuster(t *testing.T) {
	docEngine := &fakeInfinityFeedbackDocEngine{}
	svc := &ChatSessionService{docEngine: docEngine}

	if ok := svc.updateChunkWeight(context.Background(), "tenant-1", "chunk-1", "kb-1", 1); !ok {
		t.Fatal("expected updateChunkWeight to succeed")
	}
	if docEngine.getChunkCalled {
		t.Fatal("expected Infinity adjuster path, got GetChunk fallback")
	}
	if len(docEngine.adjustCalls) != 1 {
		t.Fatalf("adjust calls=%d", len(docEngine.adjustCalls))
	}
	call := docEngine.adjustCalls[0]
	if call.indexName != "multirag_tenant-1" || call.chunkID != "chunk-1" || call.kbID != "kb-1" {
		t.Fatalf("call=%#v", call)
	}
	requireFloatClose(t, call.delta, 1)
}

func TestApplyChunkFeedback_FallbackClampsAndRemovesPagerank(t *testing.T) {
	t.Setenv("CHUNK_FEEDBACK_ENABLED", "true")
	t.Setenv("CHUNK_FEEDBACK_WEIGHTING", "uniform")

	docEngine := &fakeFallbackFeedbackDocEngine{
		chunks: map[string]map[string]interface{}{
			"chunk-1": {common.PAGERANK_FLD: 0},
		},
	}
	svc := &ChatSessionService{docEngine: docEngine}

	result, err := svc.applyChunkFeedback(context.Background(), "tenant-1", map[string]interface{}{
		"chunks": []interface{}{map[string]interface{}{"id": "chunk-1", "kb_id": "kb-1"}},
	}, false)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if result["success_count"] != 1 {
		t.Fatalf("result=%#v", result)
	}
	if len(docEngine.updateCalls) != 1 {
		t.Fatalf("update calls=%d", len(docEngine.updateCalls))
	}
	call := docEngine.updateCalls[0]
	if call.indexName != "multirag_tenant-1" || call.kbID != "kb-1" {
		t.Fatalf("call=%#v", call)
	}
	if call.condition["id"] != "chunk-1" || call.newValue["remove"] != common.PAGERANK_FLD {
		t.Fatalf("call=%#v", call)
	}
}

func TestSessionMessageOwnershipReferencesAndFeedback(t *testing.T) {
	db := setupChatRESTUpdateServiceTestDB(t)
	if err := db.AutoMigrate(&entity.ChatSession{}); err != nil {
		t.Fatal(err)
	}
	createChatRESTUpdateServiceTestChat(t, db, "chat-1", "user-1")
	createChatRESTUpdateServiceTestChat(t, db, "chat-2", "user-1")
	t.Setenv("CHUNK_FEEDBACK_ENABLED", "true")
	ctx := context.WithValue(context.Background(), feedbackContextKey{}, "marker")
	for _, prologue := range []bool{false, true} {
		name := "with"
		messages := []map[string]any{{"role": "assistant", "content": "hi"}}
		if !prologue {
			name = "without"
			messages = nil
		}
		for _, id := range []string{"one", "two", "three"} {
			for _, role := range []string{"user", "assistant"} {
				messages = append(messages, map[string]any{"role": role, "id": id, "content": id})
			}
		}
		raw, _ := json.Marshal(map[string]any{"messages": messages})
		row := entity.ChatSession{ID: name, DialogID: "chat-1", Message: raw, Reference: json.RawMessage(`[null,{"chunks":[{"id":"target","dataset_id":"kb"}]}, {"chunks":[],"doc_aggs":["preserved"]}]`)}
		if err := db.Create(&row).Error; err != nil {
			t.Fatal(err)
		}
		svc := NewChatSessionService()
		store := &fakeFeedbackDocEngine{}
		svc.docEngine = store
		duplicate, _ := json.Marshal(append(messages, map[string]any{"role": "assistant", "id": "two"}))
		if err := db.Model(&row).Update("message", json.RawMessage(duplicate)).Error; err != nil {
			t.Fatal(err)
		}
		if _, _, err := svc.DeleteSessionMessage(ctx, "user-1", "chat-1", name, "two"); err == nil {
			t.Fatal("duplicate answer ID was deleted")
		}
		if _, _, err := svc.UpdateMessageFeedback(ctx, "user-1", "chat-1", name, "two", map[string]any{"thumbup": true}); err == nil {
			t.Fatal("ambiguous vote accepted")
		}
		if err := db.Model(&row).Update("message", json.RawMessage(raw)).Error; err != nil {
			t.Fatal(err)
		}
		for _, bad := range [][3]string{{"other", "chat-1", "two"}, {"user-1", "chat-2", "two"}, {"user-1", "chat-1", "missing"}} {
			if _, _, err := svc.DeleteSessionMessage(ctx, bad[0], bad[1], name, bad[2]); err == nil {
				t.Fatal("invalid deletion succeeded")
			}
			if _, _, err := svc.UpdateMessageFeedback(ctx, bad[0], bad[1], name, bad[2], map[string]any{"thumbup": true}); err == nil {
				t.Fatal("invalid feedback succeeded")
			}
		}
		if _, _, err := svc.UpdateMessageFeedback(ctx, "user-1", "chat-1", name, "two", map[string]any{"thumbup": "true"}); err == nil {
			t.Fatal("non-boolean accepted")
		}
		if len(store.adjustCalls) > 0 {
			t.Fatal("denied request changed weight")
		}
		for _, vote := range []bool{false, false, true} {
			got, code, err := svc.UpdateMessageFeedback(ctx, "user-1", "chat-1", name, "two", map[string]any{"thumbup": vote, "feedback": "bad answer"})
			if err != nil || code != common.CodeSuccess || got.Messages[len(messages)-3]["thumbup"] != vote {
				t.Fatal(err, code)
			}
		}
		if len(store.adjustCalls) != 3 {
			t.Fatal("unexpected adjustments", len(store.adjustCalls))
		}
		for i, want := range []float64{-1, 1, 1} {
			c := store.adjustCalls[i]
			if c.chunkID != "target" || c.indexName != "multirag_user-1" || c.kbID != "kb" || c.delta != want || c.ctx.Value(feedbackContextKey{}) != "marker" {
				t.Fatal("wrong vote", c)
			}
		}
		if _, code, err := svc.DeleteSessionMessage(ctx, "user-1", "chat-1", name, "two"); err != nil || code != common.CodeSuccess {
			t.Fatal(err, code)
		}
		saved, err := dao.NewChatSessionDAO().GetByID(t.Context(), dao.DB, name)
		if err != nil {
			t.Fatal(err)
		}
		remaining, err := parseMessages(saved.Message)
		if err != nil || len(remaining) != len(messages)-2 || remaining[len(remaining)-1]["id"] != "three" {
			t.Fatal(remaining, err)
		}
		refs, err := parseReferenceList(saved.Reference)
		if err != nil || len(refs) != 2 || refs[0] != nil || !strings.Contains(string(saved.Reference), "preserved") || strings.Contains(string(saved.Reference), "target") {
			t.Fatal(refs, err)
		}
	}
}

func TestApplyChunkFeedbackInfinityIntegerAllocation(t *testing.T) {
	t.Setenv("CHUNK_FEEDBACK_ENABLED", "true")
	reference := map[string]any{"chunks": []any{
		map[string]any{"id": "a", "kb_id": "kb", "similarity": 0.1},
		map[string]any{"id": "b", "kb_id": "kb", "similarity": 0.9},
		map[string]any{"id": "c", "kb_id": "kb", "similarity": 0.9},
	}}
	for _, weighting := range []string{"relevance", "uniform"} {
		t.Setenv("CHUNK_FEEDBACK_WEIGHTING", weighting)
		store := &fakeInfinityFeedbackDocEngine{}
		svc := &ChatSessionService{docEngine: store}
		result, err := svc.applyChunkFeedback(t.Context(), "owner", reference, false)
		want := []string{"b"}
		if weighting == "uniform" {
			want = []string{"a", "b", "c"}
		}
		if err != nil || len(store.adjustCalls) != len(want) || result["success_count"] != len(want) {
			t.Fatalf("%s: %v %v", weighting, result, err)
		}
		for i, call := range store.adjustCalls {
			if call.chunkID != want[i] || call.delta != -1 {
				t.Fatalf("%s: %v", weighting, call)
			}
		}
	}
}

func TestParseCollectionsDistinguishNullAndCorruptData(t *testing.T) {
	for _, raw := range []string{"", "null", "[]", `{"messages":null}`, `{"messages":[]}`} {
		if got, err := parseMessages([]byte(raw)); err != nil || got == nil || len(got) != 0 {
			t.Errorf("expected empty messages for %q", raw)
		}
	}
	for _, raw := range []string{"not-json", "[] []", `{"unexpected":[]}`} {
		if _, err := parseMessages([]byte(raw)); err == nil {
			t.Errorf("accepted messages %q", raw)
		}
		if _, err := parseReferenceList([]byte(raw)); err == nil {
			t.Errorf("accepted references %q", raw)
		}
	}
}

func TestChunksFormatWeightedContentAndFiniteScores(t *testing.T) {
	raw := map[string]any{"chunk_id": "raw", "content": "fallback", "content_with_weight": "weighted", "docnm_kwd": "document", "kb_id": "kb", "doc_id": "doc", "similarity": math.NaN(), "term_similarity": math.Inf(1), "vector_similarity": float32(math.Inf(-1)), "vector": []float64{42}}
	public := map[string]any{"id": "public", "content": "plain", "dataset_id": "kb", "document_id": "doc", "document_name": "document", "similarity": 0.0, "term_similarity": 0.25, "vector_similarity": 1.0}
	for _, rows := range []any{[]any{nil, "ignored", raw, public}, []map[string]any{raw, public}} {
		chunks := formatReferenceChunks(map[string]any{"chunks": rows})
		if len(chunks) != 2 || chunks[0]["content"] != "weighted" || chunks[0]["id"] != "raw" || chunks[1]["content"] != "plain" || chunks[1]["id"] != "public" {
			t.Fatal(chunks)
		}
		for _, key := range []string{"similarity", "term_similarity", "vector_similarity"} {
			if chunks[0][key] != nil || chunks[1][key] != public[key] {
				t.Fatal(key, chunks)
			}
		}
		for _, chunk := range chunks {
			if chunk["dataset_id"] != "kb" || chunk["document_name"] != "document" || chunk["document_id"] != "doc" || chunk["vector"] != nil {
				t.Fatal(chunk)
			}
		}
		if _, err := json.Marshal(chunks); err != nil {
			t.Fatal(err)
		}
	}
	for _, v := range []any{nil, 3, []any{}, []any{true}} {
		if got := formatReferenceChunks(map[string]any{"chunks": v}); got == nil || len(got) != 0 {
			t.Fatal(got)
		}
	}
}

func TestChatSessionRejectsConflictingAttachments(t *testing.T) {
	svc := ChatSessionService{}
	file := map[string]any{"id": "document"}
	for _, files := range [][]any{{}, {file}} {
		message := map[string]any{"role": "user", "content": "q", "files": files}
		_, _, err := svc.normalizeCompletionMessages([]map[string]any{message}, "", files)
		if err != nil {
			t.Fatal(err)
		}
		other := []any{file}
		if len(files) > 0 {
			other = []any{}
		}
		if _, _, err := svc.normalizeCompletionMessages([]map[string]any{message}, "", other); !errors.Is(err, ErrRetrievalArgument) {
			t.Fatal("conflicting files accepted", err)
		}
	}
}
