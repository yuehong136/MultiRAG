package tree

import (
	"context"
	compilationtemplates "multirag/api/db/init_data/compilation_templates"
	"strings"
	"testing"

	settings "multirag/internal/common"
	"multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/tokenizer"
)

// fakeChat records the last request and returns scripted responses.
type fakeChat struct {
	calls   int
	lastReq common.ChatRequest
	// responses[i] is returned on the i-th call; nil entry means an error.
	responses []*common.ChatResponse
	errs      []error
}

func (f *fakeChat) Chat(_ context.Context, req common.ChatRequest) (*common.ChatResponse, error) {
	f.lastReq = req
	i := f.calls
	f.calls++
	if i < len(f.errs) && f.errs[i] != nil {
		return nil, f.errs[i]
	}
	if i < len(f.responses) {
		return f.responses[i], nil
	}
	return &common.ChatResponse{Content: "ok"}, nil
}

func depsWithChat(c common.ChatInvoker) common.Deps {
	return common.Deps{Chat: c, Embed: nil, TenantID: "t"}
}

func TestSummarizeTextsStripsThinkPreamble(t *testing.T) {
	f := &fakeChat{responses: []*common.ChatResponse{{Content: "<think>let me think...\n\n</think>Final summary title\nbody"}}}
	got, err := summarizeTexts(context.Background(), depsWithChat(f), "llm", "sys", "user")
	if err != nil {
		t.Fatalf("unexpected err: %v", err)
	}
	if strings.Contains(got, "<think>") || strings.Contains(got, "</think>") {
		t.Fatalf("think preamble not stripped: %q", got)
	}
	if !strings.Contains(got, "Final summary title") {
		t.Fatalf("body lost: %q", got)
	}
}

func TestSummarizeTextsStripsTruncationMarker(t *testing.T) {
	marker := strings.Repeat("·", 6) + "\n由于长度的原因，回答被截断了，要继续吗？"
	f := &fakeChat{responses: []*common.ChatResponse{{Content: "title\nbody " + marker}}}
	got, err := summarizeTexts(context.Background(), depsWithChat(f), "llm", "sys", "user")
	if err != nil {
		t.Fatalf("unexpected err: %v", err)
	}
	if strings.Contains(got, "回答被截断了") {
		t.Fatalf("truncation marker not stripped: %q", got)
	}
}

func TestSummarizeTextsRetriesOnErrorMarker(t *testing.T) {
	f := &fakeChat{
		responses: []*common.ChatResponse{
			{Content: "**ERROR** something broke"},
			{Content: "title\nclean summary"},
		},
	}
	got, err := summarizeTexts(context.Background(), depsWithChat(f), "llm", "sys", "user")
	if err != nil {
		t.Fatalf("unexpected err after retry: %v", err)
	}
	if got != "title\nclean summary" {
		t.Fatalf("expected clean summary after retry, got %q", got)
	}
	if f.calls != 2 {
		t.Fatalf("expected 2 calls (1 retry), got %d", f.calls)
	}
}

func TestSummarizeTextsFailsAfterMaxRetries(t *testing.T) {
	f := &fakeChat{responses: []*common.ChatResponse{
		{Content: "**ERROR** 1"}, {Content: "**ERROR** 2"}, {Content: "**ERROR** 3"},
	}}
	if _, err := summarizeTexts(context.Background(), depsWithChat(f), "llm", "sys", "user"); err == nil {
		t.Fatal("expected error after exhausting retries")
	}
	if f.calls != treeMaxRetries {
		t.Fatalf("expected %d attempts, got %d", treeMaxRetries, f.calls)
	}
}

func TestSummarizeTextsPassesMaxTokens(t *testing.T) {
	f := &fakeChat{responses: []*common.ChatResponse{{Content: "title\nbody"}}}
	if _, err := summarizeTexts(context.Background(), common.Deps{Chat: f, LLMMaxOutput: 32768}, "llm", "sys", "user"); err != nil {
		t.Fatalf("unexpected err: %v", err)
	}
	if f.lastReq.MaxTokens == nil || *f.lastReq.MaxTokens != 32768 {
		t.Fatalf("MaxTokens not passed through: %v", f.lastReq.MaxTokens)
	}
}

func TestBuildClusterContentJoinsWithSingleNewline(t *testing.T) {
	// delimiter must be "\n" to match Python's "\n".join, not "\n\n".
	out := buildClusterContent([]string{"a", "b", "c"}, []int{0, 1, 2}, common.DefaultLLMContextLength, 512)
	if out != "a\nb\nc" {
		t.Fatalf("expected single-newline join, got %q", out)
	}
}

func TestBuildClusterContentTruncatesPerChunk(t *testing.T) {
	// A long text must be truncated to the per-chunk token budget so the
	// cluster fits the LLM context window (Python len_per_chunk).
	long := strings.Repeat("hello world ", 200)
	out := buildClusterContent([]string{long}, []int{0}, 544, 512)
	per := 32
	if tokenizer.NumTokensFromString(out) > per {
		t.Fatalf("output exceeded per-chunk budget: %d > %d", tokenizer.NumTokensFromString(out), per)
	}
}

// TestBuildTreeNoPanicWhenAllSummariesFail guards the divide-by-zero that
// occurred when every deepest cluster failed: buildClusterContent divides by
// len(idxs), and the root synthesis built a cluster from allIndices(0) when
// topLevelTexts was empty. The failure must not publish a partial tree.
func TestBuildTreeNoPanicWhenAllSummariesFail(t *testing.T) {
	errs := make([]error, 16)
	for i := range errs {
		errs[i] = context.DeadlineExceeded
	}
	f := &fakeChat{errs: errs}
	deps := common.Deps{Chat: f, Embed: nil, TenantID: "t"}
	// Pre-computed vectors so the tree never needs to call the embedder.
	chunks := []common.Chunk{
		{Text: "alpha", Vector: []float32{1, 0, 0, 0}},
		{Text: "beta", Vector: []float32{0, 1, 0, 0}},
	}
	var products []common.Product
	if err := buildTree(context.Background(), deps, "llm", "t", "d", chunks, settings.RaptorSettings{MaxToken: 512, MaxErrors: 3, Prompt: "{cluster_content}"}, &products); err == nil {
		t.Fatal("all summaries failed without an error")
	}
	if len(products) != 0 {
		t.Fatalf("expected no products when every summary fails, got %d", len(products))
	}
}

type observedEmbedding struct {
	calls     [][]string
	failAfter int
}

func (m *observedEmbedding) Dimensions() int { return 2 }
func (m *observedEmbedding) Encode(_ context.Context, texts []string) ([][]float32, error) {
	m.calls = append(m.calls, texts)
	if m.failAfter > 0 && len(m.calls) > m.failAfter {
		return nil, context.DeadlineExceeded
	}
	vectors := make([][]float32, len(texts))
	for i := range texts {
		vectors[i] = []float32{1, 0}
	}
	return vectors, nil
}
func TestTreeSourceVectorsAndRootCoverage(t *testing.T) {
	for _, missing := range []bool{false, true} {
		chat := &fakeChat{responses: []*common.ChatResponse{{Content: "<think>one</think:6124c78e>Same\nbody"}, {Content: "Same\nbody"}, {Content: "Overview\nDetails"}}}
		emb := &observedEmbedding{}
		source := []common.Chunk{{ID: "a", Text: "First", Vector: []float32{1, 0}}, {ID: "blank", Text: "  "}, {ID: "b", Content: "Second", Vector: []float32{0, 1}}}
		if missing {
			source[2].Vector = nil
		}
		out, err := Run(t.Context(), common.Deps{Embed: emb, Chat: chat, TenantID: "t"}, common.Param{Extra: map[string]any{"prompt": "Extract: {cluster_content}", "max_token": 1024}}, common.Inputs{DocID: "doc", Chunks: source})
		if err != nil || len(out.Products) != 3 {
			t.Fatal(err, out)
		}
		a, b, root := out.Products[0], out.Products[1], out.Products[2]
		if a.ID == b.ID || a.ParentID != root.ID || b.ParentID != root.ID || root.Meta["title"] != "Overview" || a.Meta["title"] != "Same" || a.Meta["source_chunk_ids"].([]string)[0] != "a" || b.Meta["source_chunk_ids"].([]string)[0] != "b" {
			t.Fatal(out)
		}
		if !strings.HasSuffix(chat.lastReq.UserPrompt, "Extract: Same\nbody\nSame\nbody") || !strings.Contains(chat.lastReq.SystemPrompt, "1024 tokens") || chat.lastReq.MaxTokens != nil || strings.Join(root.Meta["source_chunk_ids"].([]string), ",") != "a,b" {
			t.Fatal(chat.lastReq)
		}
		if missing && (len(emb.calls) != 4 || strings.Join(emb.calls[0], ",") != "First,Second") || !missing && len(emb.calls) != 3 {
			t.Fatalf("unexpected embedding calls: %v", emb.calls)
		}
	}
}

func TestTreeRejectsPartialOrCancelledResults(t *testing.T) {
	chunks := []common.Chunk{{ID: "1", Text: "first", Vector: []float32{1, 0}}}
	for _, test := range []string{"root-embedding", "cancel", "wrong-dimension"} {
		ctx, cancel := context.WithCancel(t.Context())
		emb := &observedEmbedding{failAfter: 1}
		chat := &fakeChat{}
		if test == "cancel" {
			cancel()
		}
		if test == "wrong-dimension" {
			chunks[0].Vector = []float32{1}
		}
		out, err := Run(ctx, common.Deps{Embed: emb, Chat: chat}, common.Param{}, common.Inputs{Chunks: chunks})
		cancel()
		if err == nil || len(out.Products) > 0 || (test != "root-embedding" && chat.calls != 0) {
			t.Fatal(test, err, out)
		}
	}
}

func TestSummaryPromptMatchesCatalog(t *testing.T) {
	tpl, err := compilationtemplates.Lookup("tree")
	if err != nil {
		t.Fatal(err)
	}
	want := tpl["config"].(map[string]any)["raptor"].(map[string]any)["prompt"]
	opts, err := settings.ParseTreeRaptor(nil)
	if err != nil || opts.Prompt != want || opts.ClusteringThreshold != 0.3 || opts.ClusteringRatio != 0.5 || opts.MaxToken != 512 {
		t.Fatal(err, opts)
	}
	opts, err = settings.ParseTreeRaptor(map[string]any{"prompt": "custom"})
	if err != nil || opts.Prompt != "custom" {
		t.Fatal(err, opts)
	}
}

func TestTreeRejectsInvalidOptionsBeforeModel(t *testing.T) {
	for _, extra := range []map[string]any{{"tree_order": 4}, {"threshold": 0.1}, {"max_token": 511}, {"clustering_ratio": false}, {"max_token": 1.2}, {"clustering_threshold": 1.1}, {"clustering_ratio": -1.0}} {
		chat := &fakeChat{}
		emb := &observedEmbedding{}
		out, err := Run(t.Context(), common.Deps{Chat: chat, Embed: emb}, common.Param{Extra: extra}, common.Inputs{DocID: "doc", Chunks: []common.Chunk{{ID: "1", Text: "one"}}})
		if err == nil || len(out.Products) > 0 || chat.calls != 0 || len(emb.calls) != 0 {
			t.Fatal(extra, err, out)
		}
	}
	chat := &fakeChat{}
	_, err := summarizeCluster(t.Context(), common.Deps{Chat: chat, LLMMaxLength: 512}, "model", []string{"one"}, []int{0}, settings.RaptorSettings{MaxToken: 512})
	if err == nil || chat.calls != 0 {
		t.Fatal(err)
	}
}
