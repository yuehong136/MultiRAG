// Package component — Categorize unit tests (Phase 2 P0, plan §2.11.3 row 6).
package component

import (
	"context"
	"encoding/json"
	"errors"
	"github.com/cloudwego/eino/components/model"
	"multirag/internal/agent/runtime"
	"slices"
	"strings"
	"testing"

	"gorm.io/gorm"
)

func TestCategorize_ChosenCategory(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "support", Model: "stub"}}
	withStubInvoker(t, stub)

	c := NewCategorizeComponent(CategorizeParam{
		ModelID:         "stub",
		Categories:      []string{"sales", "support", "billing"},
		DefaultCategory: "support",
	})
	out, err := c.Invoke(context.Background(), nil, map[string]any{})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["category"], "support"; got != want {
		t.Errorf("category=%v, want %v", got, want)
	}
	scores, ok := out["scores"].(map[string]float64)
	if !ok {
		t.Fatalf("scores missing or wrong type: %T", out["scores"])
	}
	if scores["support"] != 1 {
		t.Errorf("support score=%v, want 1", scores["support"])
	}
	if scores["sales"] != 0 || scores["billing"] != 0 {
		t.Errorf("non-chosen categories should score 0; got %v", scores)
	}
	if _, present := out["_next"]; present {
		t.Fatal("classifier must not advertise fake routing")
	}
}

func TestCategorize_FallbackToDefault(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "totally not in the list", Model: "stub"}}
	withStubInvoker(t, stub)

	c := NewCategorizeComponent(CategorizeParam{
		ModelID:         "stub",
		Categories:      []string{"a", "b", "c"},
		DefaultCategory: "b",
	})
	out, err := c.Invoke(context.Background(), nil, map[string]any{})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["category"], "b"; got != want {
		t.Errorf("category=%v, want %v (default fallback)", got, want)
	}
}

func TestCategorize_DefaultDefaultsToFirstCategory(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "garbage", Model: "stub"}}
	withStubInvoker(t, stub)

	c := NewCategorizeComponent(CategorizeParam{
		ModelID:    "stub",
		Categories: []string{"alpha", "beta", "gamma"},
		// no default_category
	})
	out, err := c.Invoke(context.Background(), nil, map[string]any{})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["category"], "alpha"; got != want {
		t.Errorf("category=%v, want %v (auto-default to first)", got, want)
	}
}

func TestCategorize_CaseInsensitive(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "SUPPORT", Model: "stub"}}
	withStubInvoker(t, stub)

	c := NewCategorizeComponent(CategorizeParam{
		ModelID:         "stub",
		Categories:      []string{"sales", "support", "billing"},
		DefaultCategory: "sales",
	})
	out, err := c.Invoke(context.Background(), nil, map[string]any{})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["category"], "support"; got != want {
		t.Errorf("category=%v, want %v (case-insensitive match)", got, want)
	}
}

func TestCategorize_PromptListsCategories(t *testing.T) {
	// Verify the prompt passed to the invoker includes the categories
	// so a model choosing between A and B has the context to do so.
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "x", Model: "stub"}}
	withStubInvoker(t, stub)

	c := NewCategorizeComponent(CategorizeParam{
		ModelID:         "stub",
		Categories:      []string{"x", "y", "z"},
		DefaultCategory: "x",
		Items:           []string{"foo", "bar"},
	})
	_, err := c.Invoke(context.Background(), nil, map[string]any{})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if stub.captured == nil {
		t.Fatal("invoker not called")
	}
	var systemContent string
	for _, m := range stub.captured.Messages {
		if m.Role == "system" {
			systemContent = m.Content
		}
	}
	if systemContent == "" {
		t.Fatal("no system message in captured invoker request")
	}
	for _, want := range []string{"x", "y", "z", "foo", "bar"} {
		if !strings.Contains(systemContent, want) {
			t.Errorf("prompt missing %q; got: %s", want, systemContent)
		}
	}
}

func TestCategorize_PromptIncludesRuntimeQuery(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "English", Model: "stub"}}
	withStubInvoker(t, stub)

	state := runtime.NewCanvasState("run-1", "task-1")
	state.Sys["query"] = "he who desires but acts not"
	ctx := runtime.WithState(context.Background(), state)

	c := NewCategorizeComponent(CategorizeParam{
		ModelID:    "stub",
		Query:      "sys.query",
		Categories: []string{"Number", "chinese", "English"},
		CategoryDescriptions: map[string]string{
			"Number":  "This query has only a number",
			"chinese": "this query only has chinese",
			"English": "this query has english letter",
		},
	})
	_, err := c.Invoke(ctx, nil, map[string]any{})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if stub.captured == nil {
		t.Fatal("invoker not called")
	}
	var userContent string
	for _, m := range stub.captured.Messages {
		if m.Role == "user" {
			userContent = m.Content
		}
	}
	if !strings.Contains(userContent, "he who desires but acts not") {
		t.Fatalf("user prompt = %q, want runtime query", userContent)
	}
	if strings.Contains(userContent, "Number") || strings.Contains(userContent, "chinese") {
		t.Fatalf("user prompt should carry real data only, got %q", userContent)
	}
}

func TestCategorize_PromptUsesInputQueryValue(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "chinese", Model: "stub"}}
	withStubInvoker(t, stub)

	c := NewCategorizeComponent(CategorizeParam{
		ModelID:    "stub",
		Query:      "sys.query",
		Categories: []string{"Number", "chinese", "English"},
	})
	_, err := c.Invoke(context.Background(), nil, map[string]any{"query": "测试"})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if stub.captured == nil {
		t.Fatal("invoker not called")
	}
	var userContent string
	for _, m := range stub.captured.Messages {
		if m.Role == "user" {
			userContent = m.Content
		}
	}
	if !strings.Contains(userContent, "测试") {
		t.Fatalf("user prompt = %q, want input query value", userContent)
	}
}

func TestCategorize_HistoryWindowRealData(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "English", Model: "stub"}}
	withStubInvoker(t, stub)

	state := runtime.NewCanvasState("run-1", "task-1")
	state.History = []map[string]any{
		{"role": "user", "content": "old user"},
		{"role": "assistant", "content": "prior answer"},
	}
	state.AppendCurrentUser("stale latest")
	ctx := runtime.WithState(context.Background(), state)

	c := NewCategorizeComponent(CategorizeParam{
		ModelID:                  "stub",
		Query:                    "sys.query",
		Categories:               []string{"Number", "chinese", "English"},
		MessageHistoryWindowSize: 2,
	})
	_, err := c.Invoke(ctx, nil, map[string]any{"query": "current question"})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	var userContent string
	for _, m := range stub.captured.Messages {
		if m.Role == "user" {
			userContent = m.Content
		}
	}
	if !strings.Contains(userContent, `ASSISTANT: "prior answer" | USER: "current question"`) {
		t.Fatalf("user prompt = %q, want bounded history plus current query", userContent)
	}
	if strings.Contains(userContent, "old user") || strings.Contains(userContent, "stale latest") {
		t.Fatalf("user prompt should truncate old history and overwrite latest content, got %q", userContent)
	}
}

func TestCategorizeRegistered_DefaultHistoryWindow(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "English", Model: "stub"}}
	withStubInvoker(t, stub)

	state := runtime.NewCanvasState("run-1", "task-1")
	state.History = []map[string]any{
		{"role": "user", "content": "old user"},
		{"role": "assistant", "content": "stale latest"},
	}
	ctx := runtime.WithState(context.Background(), state)

	c, err := New("Categorize", map[string]any{
		"model_id":   "stub",
		"query":      "sys.query",
		"categories": []any{"Number", "chinese", "English"},
	})
	if err != nil {
		t.Fatalf("New(Categorize): %v", err)
	}
	_, err = c.Invoke(ctx, nil, map[string]any{"query": "current question"})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	var userContent string
	for _, m := range stub.captured.Messages {
		if m.Role == "user" {
			userContent = m.Content
		}
	}
	if !strings.Contains(userContent, `USER: "current question"`) {
		t.Fatalf("user prompt = %q, want default one-message history with current query", userContent)
	}
	if strings.Contains(userContent, "old user") || strings.Contains(userContent, "stale latest") {
		t.Fatalf("user prompt should only include default one-message window with overwritten content, got %q", userContent)
	}
}

func TestCategorize_HistoryWindowRejectsNegative(t *testing.T) {
	c := NewCategorizeComponent(CategorizeParam{
		ModelID:                  "stub",
		Categories:               []string{"Number", "chinese", "English"},
		MessageHistoryWindowSize: -1,
	})
	_, err := c.Invoke(context.Background(), nil, map[string]any{"query": "current question"})
	if err == nil {
		t.Fatal("expected negative message_history_window_size error")
	}
	if !strings.Contains(err.Error(), "message_history_window_size") {
		t.Fatalf("error = %v, want message_history_window_size", err)
	}
}

func TestCategorize_OtherInstructionOnlyWhenAllowed(t *testing.T) {
	withoutOther := buildCategorizeSystemPrompt(CategorizeParam{
		Categories: []string{"Number", "Chinese", "English"},
	})
	if strings.Contains(withoutOther, `Use "Other"`) {
		t.Fatalf("prompt should not mention Other when category is absent: %s", withoutOther)
	}

	withOther := buildCategorizeSystemPrompt(CategorizeParam{
		Categories: []string{"Number", "Other"},
	})
	if !strings.Contains(withOther, `Use "Other" only when no other category fits`) {
		t.Fatalf("prompt should mention Other when category exists: %s", withOther)
	}
}

func TestCategorize_Registered(t *testing.T) {
	c, err := New("Categorize", map[string]any{
		"model_id":         "stub",
		"categories":       []any{"a", "b"},
		"default_category": "a",
	})
	if err != nil {
		t.Fatalf("New(Categorize): %v", err)
	}
	if c.Name() != "Categorize" {
		t.Errorf("Name()=%q, want Categorize", c.Name())
	}
}
func TestCategorize_RoutesToSelectedCategoryHandle(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "Retrieval", Model: "stub"}}
	withStubInvoker(t, stub)

	c := NewCategorizeComponent(CategorizeParam{
		ModelID:         "stub",
		Categories:      []string{"打招呼", "Retrieval", "Other"},
		CategoryRoutes:  map[string][]string{"打招呼": {"a111"}, "Retrieval": {"b222"}, "Other": {"c333"}},
		DefaultCategory: "Other",
	})
	out, err := c.Invoke(context.Background(), nil, map[string]any{})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	next, ok := out["_next"].([]string)
	if !ok {
		t.Fatalf("_next missing or wrong type: %T", out["_next"])
	}
	if len(next) != 1 || next[0] != "b222" {
		t.Fatalf("_next=%v, want [\"b222\"]", next)
	}
}

func TestCategorize_RoutesFromCategoryDescriptionToList(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "Retrieval", Model: "stub"}}
	withStubInvoker(t, stub)

	c := NewCategorizeComponent(CategorizeParam{ModelID: "stub"})
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"category_description": map[string]any{
			"打招呼":       map[string]any{"description": "hello", "to": []any{"Message:CateLoop"}},
			"Retrieval": map[string]any{"description": "rag", "to": []any{"Message:CateRetrieval"}},
			"Other":     map[string]any{"description": "other", "to": []any{"Message:CateOther"}},
		},
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	next, ok := out["_next"].([]string)
	if !ok {
		t.Fatalf("_next missing or wrong type: %T", out["_next"])
	}
	if len(next) != 1 || next[0] != "Message:CateRetrieval" {
		t.Fatalf("_next=%v, want [\"Message:CateRetrieval\"]", next)
	}
}

func TestCategorize_ExplicitCategoriesKeepCategoryDescriptionMetadata(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "English", Model: "stub"}}
	withStubInvoker(t, stub)

	c := NewCategorizeComponent(CategorizeParam{ModelID: "stub"})
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"categories": []any{"Number", "chinese", "English"},
		"category_description": map[string]any{
			"Number":  map[string]any{"description": "This query has only a number", "examples": []any{"4321"}, "to": []any{"Message:Number"}},
			"chinese": map[string]any{"description": "this query only has chinese", "examples": []any{"测试"}, "to": []any{"Message:Chinese"}},
			"English": map[string]any{"description": "this query has english letter", "examples": []any{"hello"}, "to": []any{"Message:English"}},
		},
		"query": "hello",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	next, ok := out["_next"].([]string)
	if !ok {
		t.Fatalf("_next missing or wrong type: %T", out["_next"])
	}
	if len(next) != 1 || next[0] != "Message:English" {
		t.Fatalf("_next=%v, want [\"Message:English\"]", next)
	}
	var systemContent string
	for _, m := range stub.captured.Messages {
		if m.Role == "system" {
			systemContent = m.Content
		}
	}
	for _, want := range []string{"this query has english letter", `USER: "hello" -> English`} {
		if !strings.Contains(systemContent, want) {
			t.Fatalf("system prompt missing %q; got %s", want, systemContent)
		}
	}
}

func TestCategorizeRegistered_ExplicitCategoriesKeepCategoryDescriptionMetadata(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "English", Model: "stub"}}
	withStubInvoker(t, stub)

	c, err := New("Categorize", map[string]any{
		"model_id":   "stub",
		"categories": []any{"Number", "chinese", "English"},
		"category_description": map[string]any{
			"Number":  map[string]any{"description": "This query has only a number", "examples": []any{"4321"}, "to": []any{"Message:Number"}},
			"chinese": map[string]any{"description": "this query only has chinese", "examples": []any{"测试"}, "to": []any{"Message:Chinese"}},
			"English": map[string]any{"description": "this query has english letter", "examples": []any{"hello"}, "to": []any{"Message:English"}},
		},
	})
	if err != nil {
		t.Fatalf("New(Categorize): %v", err)
	}
	out, err := c.Invoke(context.Background(), nil, map[string]any{"query": "hello"})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	next, ok := out["_next"].([]string)
	if !ok {
		t.Fatalf("_next missing or wrong type: %T", out["_next"])
	}
	if len(next) != 1 || next[0] != "Message:English" {
		t.Fatalf("_next=%v, want [\"Message:English\"]", next)
	}
	var systemContent string
	for _, m := range stub.captured.Messages {
		if m.Role == "system" {
			systemContent = m.Content
		}
	}
	for _, want := range []string{"this query has english letter", `USER: "hello" -> English`} {
		if !strings.Contains(systemContent, want) {
			t.Fatalf("system prompt missing %q; got %s", want, systemContent)
		}
	}
}

func TestCategorizeBoundInputsPreserveModelAndRoutes(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: `{"category_name":"Support"}`}}
	withStubInvoker(t, stub)
	state := runtime.NewCanvasState("run", "task")
	state.SetVar("source", "question", "current\nquestion")
	state.AppendHistory("user", "old question")
	state.AppendHistory("assistant", "prior answer")
	ctx := runtime.WithState(t.Context(), state)
	c, err := New("Categorize", map[string]any{
		"query": "source@question", "llm_id": json.Number("9007199254740993"),
		"message_history_window_size": 2,
		"category_description": map[string]any{
			"Other":   "general",
			"Support": map[string]any{"description": "service", "examples": []any{"example\nline", ""}, "to": []any{"a", "b"}},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	forwarded := map[string]any{"__cpn_id__": "source", "llm_id": "different", "query": "unselected", "categories": []string{"bad"}, "category_description": map[string]any{"Support": map[string]any{"to": []any{"bad"}}}}
	for range 2 {
		out, err := c.Invoke(ctx, nil, forwarded)
		if err != nil {
			t.Fatal(err)
		}
		if out["category_name"] != "Support" || !slices.Equal(out["_next"].([]string), []string{"a", "b"}) {
			t.Fatalf("classification: %v", out)
		}
		out["_next"].([]string)[0] = "changed"
		req := stub.captured
		if req.ModelName != "9007199254740993" || !strings.Contains(req.Messages[0].Content, `USER: "example    line" -> Support`) || !strings.Contains(req.Messages[1].Content, `ASSISTANT: "prior answer" | USER: "currentquestion"`) || strings.Contains(req.Messages[1].Content, "old question") {
			t.Fatalf("incorrect classification request: %v", req)
		}
	}
	if state.HistorySnapshot()[1]["content"] != "prior answer" {
		t.Fatal("mutated history")
	}
	if c.(*CategorizeComponent).GetInputForm()["query"].(map[string]any)["type"] != "line" {
		t.Fatal("missing debug input")
	}
}

func TestCategorizeRejectsInvalidConfig(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "anything"}}
	withStubInvoker(t, stub)
	c := NewCategorizeComponent(CategorizeParam{ModelID: "stub", Categories: []string{"A", "B"}})
	for _, value := range []any{-1, false, "1", nil, 0.5, json.Number("1.2")} {
		if _, err := c.Invoke(t.Context(), nil, map[string]any{"message_history_window_size": value}); err == nil {
			t.Fatalf("window %v accepted", value)
		}
	}
	for _, key := range []string{"api_key", "base_url", "driver", "default_category"} {
		if _, err := c.Invoke(t.Context(), nil, map[string]any{key: "forbidden"}); err == nil {
			t.Fatalf("%s accepted", key)
		}
	}
	if stub.captured != nil {
		t.Fatal("invalid request reached provider")
	}
	state := runtime.NewCanvasState("run", "task")
	state.AppendHistory("assistant", "hidden")
	out, err := c.Invoke(runtime.WithState(t.Context(), state), nil, map[string]any{"query": "now", "message_history_window_size": 0})
	if err != nil || out["category"] != "A" || strings.Contains(stub.captured.Messages[1].Content, "hidden") {
		t.Fatalf("fallback = %v, %v", out, err)
	}
}

func TestCategorizeAuthorizedModelErrors(t *testing.T) {
	calls := 0
	denied := errors.New("unavailable model")
	ctx := WithModelResolver(t.Context(), func(_ context.Context, _ *gorm.DB, id string) (model.ToolCallingChatModel, error) {
		calls++
		if id == "inactive" {
			return nil, nil
		}
		return nil, denied
	})
	for _, id := range []string{"", "inactive", "not-mine"} {
		_, err := resolveChatModel(ctx, nil, id)
		if err == nil || (id == "not-mine" && !errors.Is(err, denied)) {
			t.Fatalf("id %q: %v", id, err)
		}
	}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := resolveChatModel(canceled, nil, "other"); !errors.Is(err, context.Canceled) || calls != 2 {
		t.Fatalf("calls=%d, err=%v", calls, err)
	}
}

func TestCategorizePriorUnansweredUserIsPreserved(t *testing.T) {
	state := runtime.NewCanvasState("run", "canvas")
	state.AppendHistory("user", "question")
	ctx := runtime.WithState(t.Context(), state)
	for _, marked := range []bool{false, true} {
		if marked {
			state.AppendCurrentUser("question")
		}
		got := categorizeHistory(ctx, 3, "question")
		if len(got) != 2 || got[0].Content != "question" || got[1].Content != "question" {
			t.Fatal(marked, got)
		}
	}
}
