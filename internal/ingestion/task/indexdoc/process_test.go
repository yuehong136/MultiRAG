package indexdoc

import (
	"reflect"
	"testing"
	"time"
)

// =============================================================================
// TruncateTexts — Python: tiktoken.cl100k_base token-level truncation
// =============================================================================

func TestTruncateTexts_TokenLevel(t *testing.T) {
	// Python: enc.encode("hello world") → [15339, 1917] (2 tokens)
	// With maxLength=12, safeMax=2, both tokens fit → unchanged
	result := TruncateTexts([]string{"hello world"}, 12)
	if len(result) != 1 {
		t.Fatalf("len = %d, want 1", len(result))
	}
	if result[0] != "hello world" {
		t.Errorf("with safeMax=2, 'hello world' (2 tokens) should fit, got %q", result[0])
	}
}

func TestTruncateTexts_TruncatesByToken(t *testing.T) {
	// Python: with safeMax=1, keep only 1 token → shorter than original
	result := TruncateTexts([]string{"hello world"}, 11)
	// safeMax = 11-10 = 1, keeps only 1 token
	if len(result[0]) >= len("hello world") || len(result[0]) == 0 {
		t.Errorf("safeMax=1 should produce shorter output, got %q", result[0])
	}
}

func TestTruncateTexts_EmptyText(t *testing.T) {
	result := TruncateTexts([]string{""}, 100)
	if len(result) != 1 || result[0] != "" {
		t.Errorf("empty text should remain empty, got %q", result[0])
	}
}

func TestTruncateTexts_NilInput(t *testing.T) {
	result := TruncateTexts(nil, 100)
	if result != nil {
		t.Errorf("expected nil for nil input, got %v", result)
	}
}

func TestTruncateTexts_EmptySlice(t *testing.T) {
	result := TruncateTexts([]string{}, 100)
	if len(result) != 0 {
		t.Errorf("expected empty slice, got len=%d", len(result))
	}
}

func TestTruncateTexts_MultipleTexts(t *testing.T) {
	texts := []string{"hello world", "short"}
	result := TruncateTexts(texts, 100)
	if len(result) != 2 {
		t.Fatalf("len = %d, want 2", len(result))
	}
	if result[0] != "hello world" {
		t.Errorf("first text should be unchanged")
	}
	if result[1] != "short" {
		t.Errorf("second text should be unchanged")
	}
}

// =============================================================================
// RenameTextToContentWithWeight — Python processChunks logic
// =============================================================================

func TestRenameTextToContentWithWeight_Basic(t *testing.T) {
	chunk := map[string]any{"text": "hello world"}
	RenameTextToContentWithWeight(chunk)
	if _, exists := chunk["text"]; exists {
		t.Error("text key should be removed")
	}
	if chunk["content_with_weight"] != "hello world" {
		t.Errorf("content_with_weight = %q, want \"hello world\"", chunk["content_with_weight"])
	}
}

func TestRenameTextToContentWithWeight_PreservesExisting(t *testing.T) {
	chunk := map[string]any{"content_with_weight": "already set", "text": "hello"}
	RenameTextToContentWithWeight(chunk)
	if chunk["content_with_weight"] != "already set" {
		t.Errorf("preserved value should not be overwritten")
	}
	if _, exists := chunk["text"]; exists {
		t.Error("text should still be removed")
	}
}

func TestRenameTextToContentWithWeight_NoTextKey(t *testing.T) {
	chunk := map[string]any{"other": "value"}
	RenameTextToContentWithWeight(chunk)
	if _, exists := chunk["content_with_weight"]; exists {
		t.Error("should not add content_with_weight when no text key")
	}
}

// =============================================================================
// ProcessChunksForPipeline — Python: processChunks()
// =============================================================================

func TestProcessChunksForPipeline_SetsDocIDAndKBID(t *testing.T) {
	chunks := []map[string]any{{"text": "hello world"}}
	_ = mustProcessChunks(t, chunks, "doc-1", "kb-1", "test-doc.pdf", time.Now())

	if chunks[0]["doc_id"] != "doc-1" {
		t.Errorf("doc_id = %q, want \"doc-1\"", chunks[0]["doc_id"])
	}
	if kbIDs, ok := chunks[0]["kb_id"].([]string); ok {
		if len(kbIDs) != 1 || kbIDs[0] != "kb-1" {
			t.Errorf("kb_id = %v, want [\"kb-1\"]", chunks[0]["kb_id"])
		}
	} else {
		t.Errorf("kb_id should be []string, got %T", chunks[0]["kb_id"])
	}
}

func TestProcessChunksForPipeline_SetsDocNameKwd(t *testing.T) {
	chunks := []map[string]any{{"text": "hello"}}
	_ = mustProcessChunks(t, chunks, "doc-1", "kb-1", "test-doc.pdf", time.Now())
	if chunks[0]["docnm_kwd"] != "test-doc.pdf" {
		t.Errorf("docnm_kwd = %q, want \"test-doc.pdf\"", chunks[0]["docnm_kwd"])
	}
}

func TestProcessChunksForPipeline_SetsTimeFields(t *testing.T) {
	now := time.UnixMicro(1_750_000_000_123_456)
	chunks := []map[string]any{{"text": "hello"}}
	_ = mustProcessChunks(t, chunks, "doc-1", "kb-1", "test-doc.pdf", now)

	if timeStr, ok := chunks[0]["create_time"].(string); ok {
		if timeStr != now.Format("2006-01-02 15:04:05") {
			t.Errorf("create_time = %q, want %q", timeStr, now.Format("2006-01-02 15:04:05"))
		}
	} else {
		t.Errorf("create_time should be string, got %T", chunks[0]["create_time"])
	}
	if ts, ok := chunks[0]["create_timestamp_flt"].(float64); ok {
		expected := float64(now.UnixMicro()) / 1e6
		if ts != expected {
			t.Errorf("create_timestamp_flt = %f, want %f", ts, expected)
		}
	} else {
		t.Errorf("create_timestamp_flt should be float64, got %T", chunks[0]["create_timestamp_flt"])
	}
}

func TestProcessChunksForPipeline_GeneratesID(t *testing.T) {
	chunks := []map[string]any{{"text": "hello"}}
	_ = mustProcessChunks(t, chunks, "doc-1", "kb-1", "test-doc.pdf", time.Now())
	id, ok := chunks[0]["id"].(string)
	if !ok || id != "c78ed26986eb46b1" {
		t.Errorf("chunk ID for hello + doc-1 should match Python, got %v", chunks[0]["id"])
	}
}

func mustProcessChunks(t *testing.T, chunks []map[string]any, doc, kb, name string, now time.Time) map[string]any {
	t.Helper()
	meta, err := ProcessChunksForPipeline(chunks, doc, kb, name, now)
	if err != nil {
		t.Fatal(err)
	}
	return meta
}

func TestProcessChunksForPipeline_InvalidTextDoesNotCreateAnID(t *testing.T) {
	for _, invalid := range []map[string]any{nil, {}, {"text": []any{"bad-shape"}}, {"text": " "}, {"text": nil}} {
		chunks := []map[string]any{{"text": "valid"}, invalid}
		if _, err := ProcessChunksForPipeline(chunks, "doc-1", "kb-1", "test-doc.pdf", time.Now()); err == nil || chunks[0]["id"] != nil || chunks[1]["id"] != nil {
			t.Fatalf("invalid input accepted or partly mutated: %v, %v", chunks, err)
		}
	}
}

func TestProcessChunksForPipeline_PreservesTokenizerFields(t *testing.T) {
	fields := map[string]any{"question_kwd": []string{"processed question"}, "question_tks": "Q", "important_kwd": []string{"selected"}, "important_tks": "K", "content_ltks": "L", "content_sm_ltks": "S"}
	chunk := map[string]any{"text": "hello", "keywords": "raw", "questions": "raw", "summary": "raw"}
	for key, v := range fields {
		chunk[key] = v
	}
	mustProcessChunks(t, []map[string]any{chunk}, "doc", "kb", "file", time.Now())
	for key, v := range fields {
		if !reflect.DeepEqual(chunk[key], v) {
			t.Fatalf("%s: got %v, want %v", key, chunk[key], v)
		}
	}
	for _, key := range []string{"questions", "keywords", "summary"} {
		if _, ok := chunk[key]; ok {
			t.Fatalf("raw field %s leaked", key)
		}
	}
}

func TestProcessChunksForPipeline_RemovesInternalPipelineFields(t *testing.T) {
	chunks := []map[string]any{{
		"text":           "hello",
		"_pdf_positions": []any{[]any{0, 1, 2, 3, 4}},
		"image":          "data:image/png;base64,abc",
	}}

	_ = mustProcessChunks(t, chunks, "doc-1", "kb-1", "test-doc.pdf", time.Now())
	if _, exists := chunks[0]["_pdf_positions"]; exists {
		t.Fatalf("_pdf_positions should be removed before indexing: %v", chunks[0]["_pdf_positions"])
	}
	if _, exists := chunks[0]["image"]; exists {
		t.Fatalf("image should be removed before indexing: %v", chunks[0]["image"])
	}
}

func TestProcessChunksForPipeline_PreservesExistingID(t *testing.T) {
	chunks := []map[string]any{{"text": "hello", "id": "existing-id"}}
	_ = mustProcessChunks(t, chunks, "doc-1", "kb-1", "test-doc.pdf", time.Now())
	if chunks[0]["id"] != "existing-id" {
		t.Errorf("existing id should be preserved, got %q", chunks[0]["id"])
	}
}

func TestProcessChunksForPipeline_QuestionsProcessing(t *testing.T) {
	chunks := []map[string]any{{"text": "hello", "questions": "Q1\nQ2\nQ3"}}
	_ = mustProcessChunks(t, chunks, "doc-1", "kb-1", "test-doc.pdf", time.Now())

	if _, exists := chunks[0]["questions"]; exists {
		t.Error("questions key should be removed")
	}
	kwd, ok := chunks[0]["question_kwd"].([]string)
	if !ok {
		t.Fatalf("question_kwd should be []string, got %T", chunks[0]["question_kwd"])
	}
	if len(kwd) != 3 {
		t.Errorf("question_kwd len = %d, want 3", len(kwd))
	}
	if _, ok := chunks[0]["question_tks"]; ok {
		t.Error("unexpected fallback tokenization for question_tks")
	}
}

func TestProcessChunksForPipeline_KeywordsProcessing(t *testing.T) {
	chunks := []map[string]any{{"text": "hello", "keywords": "kw1,kw2;kw3"}}
	_ = mustProcessChunks(t, chunks, "doc-1", "kb-1", "test-doc.pdf", time.Now())

	if _, exists := chunks[0]["keywords"]; exists {
		t.Error("keywords key should be removed")
	}
	kwd, ok := chunks[0]["important_kwd"].([]string)
	if !ok || len(kwd) == 0 {
		t.Errorf("important_kwd should be non-empty []string, got %v", chunks[0]["important_kwd"])
	}
	if _, ok := chunks[0]["important_tks"]; ok {
		t.Error("unexpected fallback tokenization for important_tks")
	}
}

func TestProcessChunksForPipeline_SummaryProcessing(t *testing.T) {
	chunks := []map[string]any{{"text": "hello", "summary": "This is a summary."}}
	_ = mustProcessChunks(t, chunks, "doc-1", "kb-1", "test-doc.pdf", time.Now())

	if _, exists := chunks[0]["summary"]; exists {
		t.Error("summary key should be removed")
	}
	if _, ok := chunks[0]["content_ltks"]; ok {
		t.Error("unexpected fallback tokenization for content_ltks")
	}
	if _, ok := chunks[0]["content_sm_ltks"]; ok {
		t.Error("unexpected fallback tokenization for content_sm_ltks")
	}
}

func TestProcessChunksForPipeline_TextRenamed(t *testing.T) {
	chunks := []map[string]any{{"text": "hello world"}}
	_ = mustProcessChunks(t, chunks, "doc-1", "kb-1", "test-doc.pdf", time.Now())

	if _, exists := chunks[0]["text"]; exists {
		t.Error("text key should be removed")
	}
	if chunks[0]["content_with_weight"] != "hello world" {
		t.Errorf("content_with_weight = %q, want \"hello world\"", chunks[0]["content_with_weight"])
	}
}

func TestProcessChunksForPipeline_PreservesContentWithWeight(t *testing.T) {
	chunks := []map[string]any{{"content_with_weight": "already set", "text": "hello"}}
	_ = mustProcessChunks(t, chunks, "doc-1", "kb-1", "test-doc.pdf", time.Now())
	if chunks[0]["content_with_weight"] != "already set" {
		t.Errorf("content_with_weight = %q, want \"already set\"", chunks[0]["content_with_weight"])
	}
}

func TestProcessChunksForPipeline_MetadataExtraction(t *testing.T) {
	chunks := []map[string]any{
		{"text": "hello", "metadata": map[string]any{"author": "Alice", "year": "2024"}},
	}
	meta := mustProcessChunks(t, chunks, "doc-1", "kb-1", "test-doc.pdf", time.Now())

	if _, exists := chunks[0]["metadata"]; exists {
		t.Error("metadata key should be removed from chunk")
	}
	if meta["author"] != "Alice" {
		t.Errorf("metadata[\"author\"] = %q, want \"Alice\"", meta["author"])
	}
}

func TestProcessChunksForPipeline_MetadataMergeAcrossChunks(t *testing.T) {
	chunks := []map[string]any{
		{"text": "chunk1", "metadata": map[string]any{"author": "Alice"}},
		{"text": "chunk2", "metadata": map[string]any{"year": "2024"}},
	}
	meta := mustProcessChunks(t, chunks, "doc-1", "kb-1", "test-doc.pdf", time.Now())

	if meta["author"] != "Alice" {
		t.Errorf("author = %q, want \"Alice\"", meta["author"])
	}
	if meta["year"] != "2024" {
		t.Errorf("year = %v, want \"2024\"", meta["year"])
	}
}

func TestProcessChunksForPipeline_NilChunks(t *testing.T) {
	meta := mustProcessChunks(t, nil, "doc-1", "kb-1", "test-doc.pdf", time.Now())
	if len(meta) != 0 {
		t.Errorf("metadata should be empty for nil chunks, got %v", meta)
	}
}

func TestProcessChunkPositionsAlwaysDropsPDFCoordinates(t *testing.T) {
	for _, value := range []any{nil, "bad", []float64{5, 1, 2, 3, 4}} {
		chunk := map[string]any{"_pdf_positions": []any{[]any{4, 1, 2, 3, 4}}}
		if value != nil {
			chunk["positions"] = value
		}
		processChunkPositions(chunk)
		if _, found := chunk["_pdf_positions"]; found {
			t.Fatalf("left PDF coordinates in %+v", chunk)
		}
		if _, found := chunk["positions"]; found {
			t.Fatalf("left raw positions in %+v", chunk)
		}
	}
}

func TestPipelineRejectsNullCanvasTextBeforeBatchMutation(t *testing.T) {
	first := map[string]any{"text": "valid", "metadata": map[string]any{"score": 0}}
	second := map[string]any{"text": nil, "content_with_weight": "canvas alias"}
	rows := []map[string]any{first, second}
	if _, err := ProcessChunksForPipeline(rows, "doc", "kb", "file", time.Now()); err == nil {
		t.Fatal("a canvas must supply text even when a storage alias is present")
	}
	if _, ok := first["id"]; ok || first["text"] != "valid" || first["metadata"] == nil {
		t.Fatal("partial batch mutation", first)
	}
}

func TestProcessChunkPositionsPreservesPDFPages(t *testing.T) {
	for _, key := range []string{"positions", "_pdf_positions"} {
		row := map[string]any{key: [][]float64{{1, 2, 3, 4, 5}, {4, 3, 4, 5, 6}}}
		processChunkPositions(row)
		nums, ok := row["page_num_int"].([]int)
		if !ok || len(nums) != 2 || nums[0] != 1 || nums[1] != 4 || row[key] != nil {
			t.Fatalf("%s: %v", key, row)
		}
	}
}

func TestLegacyFlatPositionsRemainZeroBasedAtReader(t *testing.T) {
	for _, key := range []string{"positions", "_pdf_positions"} {
		values := []float64{0, 1, 2, 3, 4, 1, 1, 2, 3, 4, 3, 1, 2, 3, 4}
		row := map[string]any{key: values}
		processChunkPositions(row)
		if !reflect.DeepEqual(row["page_num_int"], []int{1, 2, 4}) || values[0] != 0 || values[10] != 3 {
			t.Fatalf("legacy: %#v input: %v", row, values)
		}
	}
}
