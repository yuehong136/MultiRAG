package component

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/cloudwego/eino/components/model"
	eschema "github.com/cloudwego/eino/schema"
	"gorm.io/gorm"

	"multirag/internal/entity"
	"multirag/internal/testsupport"
)

func TestExtractorCatalogEndpointAndTaskIsolation(t *testing.T) {
	var calls atomic.Int32
	instance := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var input struct {
			Model    string
			Stream   bool
			Messages []struct{ Role, Content string }
		}
		if r.URL.Path != "/private/api/chat" || r.Method != http.MethodPost || json.NewDecoder(r.Body).Decode(&input) != nil || input.Model != "local-test" || input.Stream || len(input.Messages) == 0 {
			t.Errorf("unexpected provider contract: %s %s", r.Method, r.URL.Path)
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"done":true,"message":{"role":"assistant","content":"catalog result"}}`))
	}))
	previous := getExtractorChatTargetResolverOverride()
	SetExtractorChatTargetResolverOverride(func(id string) (string, string, string, string, bool) {
		return "", "local-test@oLLaMa", "", instance.URL + "/private///", true
	})
	t.Cleanup(func() { SetExtractorChatTargetResolverOverride(previous) })
	c, err := NewExtractorComponent(map[string]any{"field_name": "summary", "llm_id": "local-test@west@Ollama", "prompt": "Summarize"})
	if err != nil {
		t.Fatal(err)
	}
	input := map[string]any{"chunks": []map[string]any{{"text": "input"}}}
	out, err := c.Invoke(t.Context(), nil, input)
	if err != nil {
		t.Fatal(err)
	}
	if out["chunks"].([]map[string]any)[0]["summary"] != "catalog result" || calls.Load() != 1 {
		t.Fatalf("standalone: %v", out)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if resp, err := (&einoExtractorChatInvoker{}).Chat(ctx, extractorChatRequest{ModelName: "local-test@Ollama", BaseURL: instance.URL}); resp != nil || !errors.Is(err, context.Canceled) {
		t.Fatal("cancelled call dispatched")
	}

	db := withFileComponentTestDB(t)
	for _, stmt := range []string{
		"CREATE TABLE t_ai_knowledgebases(id text, tenant_id text, permission text, created_by text, status text)",
		"INSERT INTO t_ai_knowledgebases VALUES('kb','tenant','team','owner','1')",
		"CREATE TABLE t_ai_tenants(id text,status text)",
		"INSERT INTO t_ai_tenants VALUES('tenant','1')",
		"CREATE TABLE t_ai_user_tenants(tenant_id text,user_id text,status text,role text)",
		"INSERT INTO t_ai_user_tenants VALUES('tenant','reader','1','normal')",
	} {
		if err := db.Exec(stmt).Error; err != nil {
			t.Fatal(err)
		}
	}
	status := "1"
	if err := db.Create(&entity.Document{ID: "doc", KbID: "kb", Status: &status, ParserConfig: entity.JSONMap{}}).Error; err != nil {
		t.Fatal(err)
	}
	denied := errors.New("model unavailable")
	var resolutions atomic.Int32
	resolver := func(_ context.Context, resolved *gorm.DB, tenant, ref string) (model.ToolCallingChatModel, error) {
		if resolved != db {
			t.Fatal("chat resolver lost the component database")
		}
		resolutions.Add(1)
		if tenant != "tenant" || ref != "local-test@west@Ollama" {
			t.Errorf("wrong binding: %q %q", tenant, ref)
		}
		return nil, denied
	}
	if _, err := c.Invoke(WithTaskDocument(t.Context(), "reader", "kb", "doc", resolver), db, input); !errors.Is(err, denied) {
		t.Fatalf("unauthorized model: %v", err)
	}
	if _, err := c.Invoke(WithTaskDocument(t.Context(), "other", "kb", "doc", resolver), db, input); err == nil {
		t.Fatal("unauthorized document accepted")
	}
	if resolutions.Load() != 1 || calls.Load() != 1 {
		t.Fatal("tenant checks bypassed or standalone credentials reused")
	}
}

func TestExtractorRealRetryAndParallelGeneration(t *testing.T) {
	requireTokenizerPool(t)
	var observed atomic.Int32
	var arrivals atomic.Int32
	ready := make(chan struct{})
	instance := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var in struct {
			Options  struct{ Temperature *float64 }
			Messages []struct{ Role, Content string }
			Model    string
		}
		if err := json.NewDecoder(r.Body).Decode(&in); err != nil || len(in.Messages) != 2 || in.Model != "extract" {
			t.Error("provider request", err)
			http.Error(w, "bad", 400)
			return
		}
		observed.Add(1)
		sys := in.Messages[0].Content
		answer := "word"
		if strings.Contains(sys, "## Role") {
			if in.Options.Temperature == nil || math.Abs(*in.Options.Temperature-.2) > .00001 {
				t.Error("generation temperature")
			}
			n := arrivals.Add(1)
			if n == 2 {
				close(ready)
			}
			select {
			case <-ready:
			case <-time.After(3 * time.Second):
				http.Error(w, "not concurrent", 400)
				return
			}
			if n == 1 {
				http.Error(w, "private error", http.StatusTooManyRequests)
				return
			}
			if strings.Contains(sys, "questions") {
				answer = "Where?"
			}
		} else {
			if in.Options.Temperature != nil && math.Abs(*in.Options.Temperature-.2) < .00001 {
				t.Error("field generation inherited sampling options")
			}
			if sys != "read {title}/0" || in.Messages[1].Content != `topic {rank} {"b":true} {unknown}` {
				t.Errorf("templates %v", in.Messages)
			}
			answer = `<think>one</think><think>two</think>{"keep":"</think>"}`
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"done": true, "message": map[string]string{"role": "assistant", "content": answer}})
	}))
	old := getExtractorChatTargetResolverOverride()
	SetExtractorChatTargetResolverOverride(func(string) (string, string, string, string, bool) {
		return "Ollama", "extract", "", instance.URL, true
	})
	t.Cleanup(func() { SetExtractorChatTargetResolverOverride(old) })
	c, err := NewExtractorComponent(map[string]any{"field_name": "answer", "auto_keywords": 1, "auto_questions": 1, "sys_prompt": "read {text}/{rank}", "prompt": "topic {title} {extra} {unknown}"})
	if err != nil {
		t.Fatal(err)
	}
	row := map[string]any{"content_with_weight": "{title}", "title": "{rank}", "rank": 0, "extra": map[string]any{"b": true}}
	got, err := c.Invoke(t.Context(), nil, map[string]any{"chunks": []map[string]any{row}})
	if err != nil {
		t.Fatal(err)
	}
	r := got["chunks"].([]map[string]any)[0]
	if fmt.Sprint(r["important_kwd"]) != "[word]" || fmt.Sprint(r["question_kwd"]) != "[Where?]" || fmt.Sprint(r["answer"]) != "map[keep:</think>]" || len(row) != 4 || observed.Load() != 4 {
		t.Fatal(r, observed.Load())
	}
}

type retryingTaskChat struct {
	model.ToolCallingChatModel
	calls    int
	problems []error
}

func (m *retryingTaskChat) Generate(_ context.Context, _ []*eschema.Message, _ ...model.Option) (*eschema.Message, error) {
	m.calls++
	if len(m.problems) > 0 {
		err := m.problems[0]
		m.problems = m.problems[1:]
		return nil, err
	}
	return &eschema.Message{Content: "done"}, nil
}

func TestExtractorBoundModelRetry(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		node := new(ExtractorComponent)
		for _, text := range []string{"400 Bad Request", "401 Unauthorized", "403 forbidden", "404 Not Found", "405 Method Not Allowed", "422 Unprocessable Entity"} {
			failure := errors.New(text + " confidential")
			bound := &retryingTaskChat{problems: []error{failure}}
			if _, err := node.call(t.Context(), nil, extractorInputs{chat: bound}, ""); !errors.Is(err, failure) || strings.Contains(err.Error(), "confidential") || bound.calls != 1 {
				t.Fatal(text, bound.calls, err)
			}
		}
		bound := &retryingTaskChat{problems: []error{errors.New("connection lost after 4000"), errors.New("429"), errors.New("HTTP 500")}}
		if res, err := node.call(t.Context(), nil, extractorInputs{chat: bound}, ""); err != nil || res != "done" || bound.calls != 4 {
			t.Fatal(res, err, bound.calls)
		}
		ctx, cancel := context.WithTimeout(t.Context(), time.Second)
		defer cancel()
		bound = &retryingTaskChat{problems: []error{errors.New("429")}}
		if _, err := node.call(ctx, nil, extractorInputs{chat: bound}, ""); !errors.Is(err, context.DeadlineExceeded) || bound.calls != 1 {
			t.Fatal(err, bound.calls)
		}
	})
}
