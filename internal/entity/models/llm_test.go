package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
	"io"
	"multirag/internal/tokenizer"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/common"
)

type einoProbeDriver struct {
	DummyModel
	started chan struct{}
	stopped chan struct{}
	config  chan ChatConfig
}

func (d *einoProbeDriver) ChatWithMessages(ctx context.Context, _ string, messages []Message, api *APIConfig, cfg *ChatConfig, _ *common.ModelUsage) (*ChatResponse, error) {
	if err := api.Context.Err(); err != nil {
		return nil, err
	}
	d.config <- *cfg
	if len(messages) != 2 || messages[0].Role != "system" || messages[1].Role != "user" {
		return nil, errors.New("roles dropped")
	}
	answer, reason := "answer", "reason"
	return &ChatResponse{Answer: &answer, ReasoningContent: &reason}, nil
}
func (d *einoProbeDriver) ChatStreamlyWithSender(ctx context.Context, _ string, _ []Message, api *APIConfig, _ *ChatConfig, _ *common.ModelUsage, send func(*string, *string) error) error {
	close(d.started)
	defer close(d.stopped)
	<-api.Context.Done()
	return api.Context.Err()
}
func TestEinoAdapterOptionsAndUnsupportedTools(t *testing.T) {
	driver := &einoProbeDriver{config: make(chan ChatConfig, 1)}
	name := "authorized"
	cm := NewChatModel(driver, &name, &APIConfig{})
	adapter := NewEinoChatModel(cm, nil)
	msgs := []*schema.Message{{Role: schema.System, Content: "system"}, {Role: schema.User, Content: "hello"}}
	response, err := adapter.Generate(context.Background(), msgs, model.WithTemperature(0), model.WithTopP(0), model.WithMaxTokens(12))
	if err != nil || response.Content != "answer" || response.ReasoningContent != "reason" {
		t.Fatal(response, err)
	}
	cfg := <-driver.config
	if cfg.Temperature == nil || *cfg.Temperature != 0 || cfg.TopP == nil || *cfg.TopP != 0 || cfg.MaxTokens == nil || *cfg.MaxTokens != 12 {
		t.Fatal("options lost", cfg)
	}
	if cm.APIConfig.Context != nil || cm.ModelConfig.Temperature != nil {
		t.Fatal("shared state mutated")
	}
	if _, err := adapter.WithTools([]*schema.ToolInfo{{Name: "tool"}}); !errors.Is(err, ErrUnsupportedCapability) {
		t.Fatal("tool no-op accepted", err)
	}
	if _, err := adapter.Generate(context.Background(), msgs, model.WithModel("other")); err == nil {
		t.Fatal("authorized model overridden")
	}
	if _, err := adapter.Generate(context.Background(), []*schema.Message{{Role: schema.Tool, Content: "tool"}}); !errors.Is(err, ErrUnsupportedCapability) {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := adapter.Generate(ctx, msgs); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}
func TestEinoAdapterStreamCloseCancelsStalledProvider(t *testing.T) {
	driver := &einoProbeDriver{started: make(chan struct{}), stopped: make(chan struct{})}
	name := "authorized"
	adapter := NewEinoChatModel(NewChatModel(driver, &name, &APIConfig{}), nil)
	reader, err := adapter.Stream(context.Background(), []*schema.Message{{Role: schema.User, Content: "hello"}})
	if err != nil {
		t.Fatal(err)
	}
	select {
	case <-driver.started:
	case <-time.After(time.Second):
		t.Fatal("provider did not start")
	}
	reader.Close()
	select {
	case <-driver.stopped:
	case <-time.After(time.Second):
		t.Fatal("reader close leaked stalled provider")
	}
}

type einoCompletedDriver struct{ DummyModel }

func (d *einoCompletedDriver) ChatStreamlyWithSender(ctx context.Context, _ string, _ []Message, _ *APIConfig, _ *ChatConfig, _ *common.ModelUsage, send func(*string, *string) error) error {
	answer, done := "answer", "[DONE]"
	if err := send(nil, nil); err != nil {
		return err
	}
	if err := send(&answer, nil); err != nil {
		return err
	}
	literal := "text containing [DONE]"
	if err := send(&literal, nil); err != nil {
		return err
	}
	if err := send(nil, &done); err != nil {
		return err
	}
	return send(&done, nil)
}
func TestEinoAdapterStreamTerminal(t *testing.T) {
	name := "model"
	adapter := NewEinoChatModel(NewChatModel(&einoCompletedDriver{}, &name, &APIConfig{}), nil)
	reader, err := adapter.Stream(context.Background(), []*schema.Message{{Role: schema.User, Content: "hello"}})
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	first, err := reader.Recv()
	if err != nil || first.Content != "answer" {
		t.Fatal(first, err)
	}
	literal, err := reader.Recv()
	if err != nil || literal.Content != "text containing [DONE]" {
		t.Fatal("literal text changed", literal, err)
	}
	reason, err := reader.Recv()
	if err != nil || reason.ReasoningContent != "[DONE]" {
		t.Fatal("reasoning changed", reason, err)
	}
	if _, err := reader.Recv(); !errors.Is(err, io.EOF) {
		t.Fatal("terminal leaked", err)
	}
}

func TestEinoAdapterHTTPReaderCloseCancelsRequest(t *testing.T) {
	started, stopped := make(chan struct{}), make(chan struct{})
	release := make(chan struct{})
	defer close(release)
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if _, err := io.Copy(io.Discard, r.Body); err != nil {
			return
		}
		close(started)
		select {
		case <-r.Context().Done():
			close(stopped)
		case <-release:
		}
	}))

	driver, err := NewModelFactory().CreateModelDriver("OpenAI", map[string]string{"default": server.URL}, URLSuffix{Chat: "chat/completions"})
	if err != nil {
		t.Fatal(err)
	}
	name, key := "gpt-4o", "controlled"
	adapter := NewEinoChatModel(NewChatModel(driver, &name, &APIConfig{APIKey: &key}), nil)
	reader, err := adapter.Stream(context.Background(), []*schema.Message{{Role: schema.User, Content: "hello"}})
	if err != nil {
		t.Fatal(err)
	}
	select {
	case <-started:
	case <-time.After(time.Second):
		t.Fatal("provider HTTP did not start")
	}
	reader.Close()
	select {
	case <-stopped:
	case <-time.After(2 * time.Second):
		t.Fatal("provider HTTP leaked after close")
	}
}

func TestEinoDeepSeekBoundToolsAndHistory(t *testing.T) {
	checkBoundToolsAndHistory(t, "deepseek-chat", nil, func(url string) ModelDriver { return newDeepSeekForTest(url) })
}

func TestEinoProviderBoundToolsAndHistory(t *testing.T) {
	for _, provider := range []string{"moonshot", "minimax", "baidu", "openai"} {
		t.Run(provider, func(t *testing.T) {
			checkBoundToolsAndHistory(t, "deepseek-chat", nil, func(url string) ModelDriver {
				bases := map[string]string{"default": url}
				suffix := URLSuffix{Chat: "chat/completions"}
				switch provider {
				case "openai":
					return NewOpenAIModel(bases, suffix)
				case "moonshot":
					return NewMoonshotModel(bases, suffix)
				case "minimax":
					return NewMinimaxModel(bases, suffix)
				default:
					return NewBaiduModel(bases, suffix)
				}
			})
		})
	}
}

func TestGiteeVolcEngineZhipuBoundToolsAndHistory(t *testing.T) {
	t.Run("gitee", func(t *testing.T) {
		checkBoundToolsAndHistory(t, "qwen3", nil, func(url string) ModelDriver {
			return NewGiteeModel(map[string]string{"default": url}, URLSuffix{Chat: "chat"})
		})
	})
	t.Run("volcengine", func(t *testing.T) {
		checkBoundToolsAndHistory(t, "doubao", nil, func(url string) ModelDriver {
			return NewVolcEngine(map[string]string{"default": url}, URLSuffix{Chat: "chat"})
		})
	})
	t.Run("zhipu", func(t *testing.T) {
		checkBoundToolsAndHistory(t, "glm-4", nil, func(url string) ModelDriver {
			return NewZhipuAIModel(map[string]string{"default": url}, URLSuffix{Chat: "chat"})
		}, WithThinking(true))
	})
}
func checkBoundToolsAndHistory(t *testing.T, name string, infoModel *Model, driver func(string) ModelDriver, options ...model.Option) {
	t.Helper()
	checkBoundToolWire(t, name, infoModel, "reasoning_content", driver, options...)
}

func checkBoundToolWire(t *testing.T, name string, infoModel *Model, reasoningField string, driver func(string) ModelDriver, options ...model.Option) {
	t.Helper()
	var requests atomic.Int32
	srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
			return
		}
		if body["model"] != name {
			t.Errorf("model=%v, want %s", body["model"], name)
		}
		if requests.Add(1) == 3 {
			if body["tools"] != nil || body["tool_choice"] != nil {
				t.Error("tool schema leaked into independent request")
			}
			io.WriteString(w, `{"choices":[{"message":{"content":"plain"}}]}`)
			return
		}
		tools, ok := body["tools"].([]any)
		if !ok || len(tools) != 1 || body["tool_choice"] != "auto" || body["temperature"] != float64(0) {
			t.Error("model options or tools missing")
			return
		}
		fn := tools[0].(map[string]any)["function"].(map[string]any)
		if fn["name"] != "search_my_dataset" || fn["description"] != "Search." || fn["parameters"].(map[string]any)["properties"].(map[string]any)["query"] == nil {
			t.Error("wrong tool definition")
		}
		if body["stream"] == true {
			msgs := body["messages"].([]any)
			assistant := msgs[1].(map[string]any)
			if len(msgs) != 3 || assistant[reasoningField] != "thinking" || len(assistant["tool_calls"].([]any)) != 1 || msgs[2].(map[string]any)["tool_call_id"] != "first" {
				t.Error("tool call history not preserved")
			}
			for _, line := range []string{
				`{"choices":[{"delta":{"content":"intro","tool_calls":[{"index":1,"id":"second","function":{"name":"search_my_dataset","arguments":"{\"query\":\"b"}}]}}]}`,
				`{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"first","function":{"name":"search_my_dataset","arguments":"{\"query\":\"a\"}"}}]}}]}`,
				`{"choices":[{"delta":{"tool_calls":[{"index":1,"function":{"arguments":"\"}"}}]},"finish_reason":"tool_calls"}]}`,
				`{"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}`,
				"[DONE]",
			} {
				fmt.Fprintf(w, "data: %s\n\n", line)
			}
			return
		}
		io.WriteString(w, `{"choices":[{"finish_reason":"tool_calls","message":{"reasoning_content":"\nthinking","content":null,"tool_calls":[{"type":"function","id":"first","function":{"name":"search_my_dataset","arguments":"{\"query\":\"a\"}"}}]}}],"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}`)
	}))
	key := "test"
	cm := NewChatModel(driver(srv.URL), &name, &APIConfig{APIKey: &key, ModelInfo: infoModel})
	base := NewEinoChatModel(cm, nil)
	info := &schema.ToolInfo{Name: "search_my_dataset", Desc: "Search.", ParamsOneOf: schema.NewParamsOneOfByParams(map[string]*schema.ParameterInfo{"query": {Type: schema.String, Required: true}})}
	bound, err := base.WithTools([]*schema.ToolInfo{info})
	if err != nil {
		t.Fatal(err)
	}
	info.Name = "changed"
	msgs := []*schema.Message{schema.UserMessage("question")}
	resp, err := bound.Generate(t.Context(), msgs, append(options, model.WithTemperature(0))...)
	if err != nil || len(resp.ToolCalls) != 1 || resp.ReasoningContent != "thinking" || resp.ResponseMeta.Usage.TotalTokens != 4 {
		t.Fatal(resp, err)
	}
	msgs = append(msgs, resp, &schema.Message{Role: schema.Tool, ToolCallID: "first", Content: "result"})
	stream, err := bound.Stream(t.Context(), msgs, model.WithTemperature(0))
	if err != nil {
		t.Fatal(err)
	}
	defer stream.Close()
	delta, err := stream.Recv()
	if err != nil || delta.Content != "intro" {
		t.Fatal(delta, err)
	}
	delta, err = stream.Recv()
	if err != nil || len(delta.ToolCalls) != 2 || delta.ToolCalls[0].ID != "first" || delta.ToolCalls[1].Function.Arguments != `{"query":"b"}` {
		t.Fatal(delta, err)
	}
	if _, err = stream.Recv(); err != io.EOF {
		t.Fatal(err)
	}
	plain, err := base.Generate(t.Context(), msgs[:1])
	if err != nil || plain.Content != "plain" || cm.ModelConfig.Tools != nil || cm.ModelConfig.ToolCallsResult != nil {
		t.Fatal(plain, err)
	}
	cm.APIConfig.ModelInfo = &Model{Tools: &ModelTools{Support: false}}
	if _, err = base.WithTools([]*schema.ToolInfo{info}); !errors.Is(err, ErrUnsupportedCapability) {
		t.Fatal("disabled tools accepted")
	}
}

func TestDeepSeekRejectsIncompleteCalls(t *testing.T) {
	for _, body := range []string{
		`{"choices":[{"delta":{"tool_calls":[{"index":1,"id":"gap","function":{"name":"query","arguments":"{}"}}]},"finish_reason":"tool_calls"}]}`,
		`{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"partial","function":{"name":"query","arguments":"{"}}]},"finish_reason":"tool_calls"}]}`,
		`{"choices":[{"delta":{},"finish_reason":"tool_calls"}]}`,
		`{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"cut","function":{"name":"query","arguments":"{}"}}]},"finish_reason":"length"}]}`,
	} {
		cfg := &ChatConfig{Tools: []map[string]any{{"type": "function"}}}
		err := readLegacyChatWithTools(strings.NewReader("data: "+body+"\n\ndata: [DONE]\n\n"), &APIConfig{}, false, func(*string, *string) error { t.Fatal("invalid result emitted"); return nil }, cfg, nil)
		if err == nil || cfg.ToolCallsResult != nil {
			t.Fatal("invalid call accepted")
		}
	}
}

func TestProviderToolDefaultsAndErrors(t *testing.T) {
	cfg := &ChatConfig{Tools: []any{map[string]any{"type": "function"}}}
	for _, test := range []struct {
		name  string
		build func(string, []Message, *ChatConfig, bool) (map[string]any, error)
	}{
		{"minimax", minimaxChatBody}, {"moonshot", moonshotChatBody}, {"baidu", baiduChatBody},
	} {
		body, err := test.build("fixture", []Message{{Role: "user", Content: "question"}}, cfg, true)
		if err != nil || body["tools"] == nil || body["tool_choice"] != "auto" || body["temperature"] != nil {
			t.Fatal(test.name, err, body)
		}
	}
	invalid := `{"base_resp":{"status_code":1001},"choices":[{"message":{"content":"rejected"}}]}`
	if _, err := HandleNonStreamingResponse(strings.NewReader(invalid), true, OpenAIParserConfig); err == nil {
		t.Fatal("provider error accepted")
	}
	if err := readLegacyChatWithTools(strings.NewReader("data: "+invalid+"\n\ndata: [DONE]\n\n"), &APIConfig{}, true, func(*string, *string) error { return nil }, cfg, nil); err == nil {
		t.Fatal("provider stream error accepted")
	}
}

// An answer after a tool must reach the reader before the producer can finish.
// The usage frame can follow finish_reason and belongs to this request alone.
func TestEinoToolStreamDeliversBeforeTerminal(t *testing.T) {
	for _, mode := range []string{"success", "cancel", "failure"} {
		t.Run(mode, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(tokenizer.WithRunUsage(t.Context()), 5*time.Second)
			defer cancel()
			next := make(chan struct{})
			stopped := make(chan struct{})
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				defer close(stopped)
				var body struct {
					Stream   bool
					Tools    []any
					Messages []Message
				}
				if json.NewDecoder(r.Body).Decode(&body) != nil || !body.Stream || len(body.Tools) != 1 || len(body.Messages) != 3 || body.Messages[2].ToolCallID != "call-1" {
					t.Error("expected a streaming tool follow-up")
					return
				}
				fmt.Fprint(w, "data: "+`{"choices":[{"delta":{"content":"first"}}]}`+"\n\n")
				w.(http.Flusher).Flush()
				select {
				case <-r.Context().Done():
					return
				case <-next:
				case <-time.After(3 * time.Second):
					t.Error("reader neither resumed nor cancelled the HTTP request")
					return
				}
				if mode == "failure" {
					fmt.Fprint(w, "data: "+`{"error":{"message":"private-fixture"}}`+"\n\n")
					return
				}
				fmt.Fprint(w, "data: "+`{"choices":[{"delta":{"content":"second"},"finish_reason":"stop"}]}`+"\n\ndata: "+`{"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}`+"\n\ndata: [DONE]\n\n")
			}))
			name, key := "chat", "key"
			driver := NewOpenAIModel(map[string]string{"default": srv.URL}, URLSuffix{Chat: "chat/completions"})
			model := NewEinoChatModel(NewChatModel(driver, &name, &APIConfig{APIKey: &key}), nil)
			bound, err := model.WithTools([]*schema.ToolInfo{{Name: "search"}})
			if err != nil {
				t.Fatal(err)
			}
			stream, err := bound.Stream(ctx, []*schema.Message{schema.UserMessage("question"), {Role: schema.Assistant, ToolCalls: []schema.ToolCall{{ID: "call-1", Type: "function", Function: schema.FunctionCall{Name: "search", Arguments: "{}"}}}}, {Role: schema.Tool, ToolCallID: "call-1", Content: "result"}})
			if err != nil {
				t.Fatal(err)
			}
			defer stream.Close()
			if msg, err := stream.Recv(); err != nil || msg.Content != "first" {
				t.Fatal(msg, err)
			}
			if mode == "cancel" {
				cancel()
				select {
				case <-stopped:
				case <-time.After(2 * time.Second):
					t.Fatal("request survived cancellation")
				}
				if _, err := stream.Recv(); !errors.Is(err, context.Canceled) {
					t.Fatal(err)
				}
			} else {
				close(next)
				msg, err := stream.Recv()
				if mode == "failure" {
					if err == nil || err == io.EOF || strings.Contains(err.Error(), "private-fixture") {
						t.Fatal(msg, err)
					}
				} else {
					if err != nil || msg.Content != "second" {
						t.Fatal(msg, err)
					}
					if _, err = stream.Recv(); err != io.EOF {
						t.Fatal(err)
					}
				}
			}
			p, c, total, calls := tokenizer.GetRunUsage(ctx).Snapshot()
			if mode == "success" && (p != 3 || c != 2 || total != 5 || calls != 1) || mode != "success" && (total != 0 || calls != 0) {
				t.Fatal(p, c, total, calls)
			}
		})
	}
}

func TestEinoContextAndGenerationCeilingAreIndependent(t *testing.T) {
	driver := &einoProbeDriver{config: make(chan ChatConfig, 1)}
	name := "authorized"
	bound := NewChatModel(driver, &name, &APIConfig{})
	bound.ModelConfig = ChatConfig{ContextLength: 200000, MaxOutput: 64000}
	generation := 100000
	adapter := NewEinoChatModel(bound, &ChatConfig{MaxTokens: &generation})
	input := []*schema.Message{{Role: schema.System, Content: "rules"}, {Role: schema.User, Content: "question"}}
	for _, requested := range []int{128, 90000, 0, -1} {
		var options []model.Option
		expect := 64000
		if requested >= 0 {
			options = append(options, model.WithMaxTokens(requested))
			expect = min(requested, 64000)
		}
		if _, err := adapter.Generate(t.Context(), input, options...); err != nil {
			t.Fatal(err)
		}
		cfg := <-driver.config
		if cfg.MaxTokens == nil || *cfg.MaxTokens != expect || adapter.ContextWindow() != 200000 || bound.ModelConfig.MaxTokens != nil || generation != 100000 {
			t.Fatal(cfg)
		}
	}
}
