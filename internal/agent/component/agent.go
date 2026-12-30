// Package component — Agent (Phase 2 P0, plan §2.11.3 row 8).
//
// Multi-turn ReAct agent powered by eino's flow/agent/react package.
// Uses the RAGFlow model layer (models.EinoChatModel) as a
// ToolCallingChatModel, delegating the ReAct loop to eino's
// production-grade implementation.
//
// Public outputs (content / tool_calls / artifacts) match the
// plan-specified shape. The agent now wires AgentParam.Tools into
// eino's native react.AgentConfig.ToolsConfig; when no tools are
// configured the ReAct loop naturally degenerates to one model call.
package component

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"strings"

	einotool "github.com/cloudwego/eino/components/tool"
	"github.com/cloudwego/eino/compose"
	"github.com/cloudwego/eino/flow/agent/react"
	"github.com/cloudwego/eino/schema"
	"gorm.io/gorm"

	"github.com/cloudwego/eino/components/model"
	"multirag/internal/agent/component/prompts"
	"multirag/internal/agent/runtime"
	agenttool "multirag/internal/agent/tool"

	"go.uber.org/zap"
	"multirag/internal/common"
)

// AgentComponent is a multi-turn ReAct agent.
type AgentComponent struct {
	param AgentParam
}

// AgentParam captures the (resolved) DSL parameters for an Agent node.
type AgentParam struct {
	Thinking                 string
	VisualFiles              []string
	ModelID                  string
	SystemPrompt             string
	UserPrompt               string
	emptyUserPrompt          bool // An explicitly blank prompt after a form differs from an omitted prompt.
	Temperature              *float64
	TopP                     *float64
	Tools                    []string // Agent-visible tool names resolved into Eino BaseTool instances
	children                 []*childAgent
	ToolParams               map[string]map[string]any // node-level tool constructor params keyed by tool name
	MaxRounds                int
	Cite                     bool
	MessageHistoryWindowSize int
	OptimizeMultiTurn        bool
	OptimizeHistoryWindow    int
	Meta                     AgentMeta
	Driver                   string
	APIKey                   string
	BaseURL                  string
}

// AgentMeta describes the inputs exposed to callers inspecting an Agent.
type AgentMeta struct {
	Name        string
	Description string
	Parameters  map[string]AgentMetaParam
}

type AgentMetaParam struct {
	Type        string
	Description string
	Required    bool
}

// AgentOutput mirrors the outputs map (per plan §2.11.3 row 8):
//
//	"content"     string
//	"tool_calls"  []map[string]any  (one entry per tool call observed)
//	"artifacts"   []map[string]any  (collected from tool responses)
type AgentOutput struct {
	Thinking  string
	Content   string
	ToolCalls []map[string]any
	Artifacts []map[string]any
}

// agentRunner is the package-level ReAct runner. The production value
// delegates to eino's flow/agent/react. Tests replace it with a function
// that returns canned *schema.Message values.
var agentRunner = runEinoReActAgent

// A ReAct turn needs the complete assistant message to decide on tool
// dispatch. Stream the underlying provider once, then give ReAct its normal
// result. This keeps the existing tool future and artifact collector intact.
type streamingAgentModel struct {
	model.ToolCallingChatModel
	emit runtime.MessageEmitter
}

func (m *streamingAgentModel) WithTools(tools []*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	bound, err := m.ToolCallingChatModel.WithTools(tools)
	if err != nil {
		return nil, err
	}
	return &streamingAgentModel{ToolCallingChatModel: bound, emit: m.emit}, nil
}

func (m *streamingAgentModel) Generate(ctx context.Context, input []*schema.Message, opts ...model.Option) (*schema.Message, error) {
	return streamModelAnswer(ctx, m.ToolCallingChatModel, input, m.emit, opts...)
}

// runEinoReActAgent creates an eino react agent and runs it against the
// model built from p.
func runEinoReActAgent(ctx context.Context, db *gorm.DB, p AgentParam) (*schema.Message, []map[string]any, error) {
	ctx = runtime.WithComponentDB(ctx, db)
	tools, err := buildAgentTools(ctx, p)
	if err != nil {
		return nil, nil, fmt.Errorf("build tools: %w", err)
	}
	chatModel, err := buildAgentChatModel(ctx, db, p)
	if err != nil {
		return nil, nil, fmt.Errorf("build model: %w", err)
	}

	var assistantContent, assistantReasoning strings.Builder
	emit := runtime.MessageEmitterFromContext(ctx)
	if emit != nil {
		chatModel = &streamingAgentModel{ToolCallingChatModel: chatModel, emit: func(content, reasoning string) error {
			assistantContent.WriteString(content)
			assistantReasoning.WriteString(reasoning)
			return emit(content, reasoning)
		}}
	}
	agent, err := react.NewAgent(ctx, &react.AgentConfig{
		ToolCallingModel: chatModel,
		ToolsConfig: compose.ToolsNodeConfig{
			Tools:               tools,
			ToolCallMiddlewares: agentInvocationMiddleware(ctx, p.Meta.Name),
		},
		MessageModifier: func(ctx context.Context, msgs []*schema.Message) []*schema.Message {
			if p.SystemPrompt != "" {
				return append([]*schema.Message{schema.SystemMessage(p.SystemPrompt)}, msgs...)
			}
			return msgs
		},
		// Each tool round is a model decision followed by a tool node.
		// Reserve the last model decision to consume the final result.
		MaxStep: p.MaxRounds*2 + 1,
	})
	if err != nil {
		return nil, nil, fmt.Errorf("create react agent: %w", err)
	}

	input := buildAgentInputMessages(ctx, p)
	options := thinkingOptions(p.Thinking)
	if p.Temperature != nil {
		options = append(options, model.WithTemperature(float32(*p.Temperature)))
	}
	if p.TopP != nil {
		options = append(options, model.WithTopP(float32(*p.TopP)))
	}
	if len(tools) == 0 {
		msg, err := agent.Generate(ctx, input, react.WithChatModelOptions(options...))
		return msg, []map[string]any{}, err
	}
	// The final assistant message omits tool responses. Drain this invocation's
	// future here, while the caller still has access to the ReAct run.
	opt, future := react.WithMessageFuture()
	msg, err := agent.Generate(ctx, input, opt, react.WithChatModelOptions(options...))
	if err != nil {
		return nil, nil, err
	}
	artifacts, err := collectArtifacts(future.GetMessages())
	if err != nil {
		return nil, nil, fmt.Errorf("collect tool artifacts: %w", err)
	}
	// Keep assistant preambles from tool rounds in the same order as their
	// live deltas. Tool replies remain private to ReAct and the artifact parser.
	if emit != nil && msg != nil {
		msg.Content = assistantContent.String()
		msg.ReasoningContent = assistantReasoning.String()
	}
	return msg, artifacts, nil
}

// buildAgentInputMessages mirrors Canvas.get_history(N)[:-1]. The current
// input is already in the Canvas, but the model should see its resolved prompt.
func buildAgentInputMessages(ctx context.Context, p AgentParam) []*schema.Message {
	current := buildMessagesWithImages("", p.UserPrompt, p.VisualFiles)
	var messages []schema.Message
	if p.MessageHistoryWindowSize > 0 {
		if state, _, err := runtime.GetStateFromContext[*runtime.CanvasState](ctx); err == nil && state != nil {
			prior := state.PriorHistorySnapshot()
			// Bound before doubling to avoid overflow on a very large DSL value.
			limit := len(prior)
			if p.MessageHistoryWindowSize <= limit/2 {
				limit = p.MessageHistoryWindowSize*2 - 1
			}
			messages = prependHistory(messages, prior, limit)
		}
	}
	if len(messages) > 0 && messages[len(messages)-1].Role == schema.User {
		messages = messages[:len(messages)-1]
	}
	return toEinoMessages(append(messages, current...))
}

func buildAgentTools(ctx context.Context, p AgentParam) ([]einotool.BaseTool, error) {
	for _, name := range p.Tools {
		switch agenttool.RegistryKey(name) {
		case "code_exec":
			if stub, ok := agenttool.GetSandboxClient().(interface{ IsStubSandboxClient() bool }); ok && stub.IsStubSandboxClient() {
				return nil, fmt.Errorf("%w: CodeExec has no configured Canvas sandbox", agenttool.ErrToolUnavailable)
			}
		case "retrieval":
			if _, ok := agenttool.GetRetrievalService().(*agenttool.NLPRetrievalAdapter); !ok {
				return nil, fmt.Errorf("%w: authorized retrieval is unavailable", agenttool.ErrToolUnavailable)
			}
		}
	}
	tools, err := agenttool.BuildAll(p.Tools, p.ToolParams)
	if err != nil {
		return nil, err
	}
	for i, t := range tools {
		if search, ok := t.(*agenttool.QueritTool); ok {
			tools[i] = queritAgentSearch{search}
		}
	}
	return bindAgentChildren(ctx, tools, p.children)
}

// A standalone node exposes its full JSON. A model must see only the
// reference prompt, never provider extensions such as _ARTIFACTS.
type queritAgentSearch struct{ *agenttool.QueritTool }

func (t queritAgentSearch) InvokableRun(ctx context.Context, args string, options ...einotool.Option) (string, error) {
	raw, err := t.QueritTool.InvokableRun(ctx, args, options...)
	if err != nil {
		return "", err
	}
	response, err := parseToolEnvelope(raw)
	if err != nil {
		return "", err
	}
	if _, failed := response["_ERROR"]; failed {
		return raw, nil
	}
	chunks, docs := t.BuildReferences(ctx, response)
	if state, _, stateErr := runtime.GetStateFromContext[*runtime.CanvasState](ctx); stateErr == nil && state != nil {
		state.SetRetrievalReferences(chunks, docs)
	}
	prompt, _ := t.BuildComponentOutputs(response)["formalized_content"].(string)
	return prompt, nil
}

// Resolve aliases against the names actually exposed by the registry. Copies
// keep a shared graph immutable across simultaneous requests.
func bindAgentChildren(ctx context.Context, tools []einotool.BaseTool, children []*childAgent) ([]einotool.BaseTool, error) {
	used := make(map[string]bool, len(tools)+len(children))
	for _, item := range tools {
		info, err := item.Info(ctx)
		if err != nil {
			return nil, fmt.Errorf("agent tool info: %w", err)
		}
		if info == nil || strings.TrimSpace(info.Name) == "" {
			return nil, errors.New("agent tool info: missing name")
		}
		if used[info.Name] {
			return nil, fmt.Errorf("duplicate agent tool name %q", info.Name)
		}
		used[info.Name] = true
	}
	for _, child := range children {
		bound := *child
		bound.name = uniqueChildAlias(child.name, used)
		used[bound.name] = true
		tools = append(tools, &bound)
	}
	return tools, nil
}

// NewAgentComponent builds an AgentComponent from raw params.
func NewAgentComponent(p AgentParam) *AgentComponent {
	if p.MaxRounds <= 0 {
		p.MaxRounds = 5
	}
	return &AgentComponent{param: p}
}

// Name returns the registered component name.
func (c *AgentComponent) Name() string { return "Agent" }

// GetInputForm derives debug fields from prompt variables. Agent metadata
// describes the tool for a supervisor, not a field to send when debugging.
func (c *AgentComponent) GetInputForm() map[string]any {
	form := map[string]any{}
	for _, prompt := range []string{c.param.SystemPrompt, c.param.UserPrompt} {
		for _, ref := range runtime.ExtractRefs(prompt) {
			if ref == "sys.tenant_id" {
				continue
			}
			form[ref] = map[string]any{"name": ref, "type": "line", "optional": false}
		}
	}
	tools, err := buildAgentTools(context.Background(), c.param)
	if err != nil {
		return form
	}
	for _, tool := range tools {
		var fields map[string]any
		switch value := tool.(type) {
		case agenttool.ToolComponent:
			fields = value.ComponentSpec().InputForm
		case interface{ InputForm() map[string]any }:
			fields = value.InputForm()
		}
		if len(fields) > 0 {
			info, err := tool.Info(context.Background())
			if err == nil && info != nil && info.Name != "" && info.Name != "self" {
				form[info.Name] = fields
			}
		}
	}
	return form
}

// Reset resets tool instances that expose a reset operation.
func (c *AgentComponent) Reset() {
	tools, err := buildAgentTools(context.Background(), c.param)
	if err != nil {
		return
	}
	for _, tool := range tools {
		if resetter, ok := tool.(interface{ Reset() }); ok {
			resetter.Reset()
		}
	}
}

// Invoke runs the ReAct loop via the configured agentRunner and returns
// the output map.
func (c *AgentComponent) Invoke(ctx context.Context, db *gorm.DB, inputs map[string]any) (map[string]any, error) {
	return c.invoke(ctx, db, inputs, "")
}

func (c *AgentComponent) invoke(ctx context.Context, db *gorm.DB, inputs map[string]any, order string) (map[string]any, error) {
	if err := validateTemperature(inputs); err != nil {
		return nil, err
	}
	if _, present := inputs["message_history_window_size"]; present {
		if value, ok := intFrom(inputs, "message_history_window_size"); !ok || value < 0 {
			return nil, &ParamError{Field: "message_history_window_size", Reason: "must be a non-negative integer"}
		}
	}
	p := mergeAgentParam(c.param, inputs, true)
	if p.Driver != "" || p.APIKey != "" || p.BaseURL != "" {
		return nil, fmt.Errorf("DSL provider credentials and endpoints are not accepted")
	}
	if p.ModelID == "" {
		return nil, &ParamError{Field: "model_id", Reason: "required"}
	}
	if order != "" || shouldFallbackToSysQuery(p.UserPrompt) {
		p.UserPrompt = ""
	}
	if p.MaxRounds <= 0 || p.MaxRounds > 100 {
		return nil, &ParamError{Field: "max_rounds", Reason: "must be between 1 and 100"}
	}
	if _, present := inputs["top_p"]; present {
		value, ok := floatFrom(inputs, "top_p")
		if !ok || value < 0 || value > 1 {
			return nil, &ParamError{Field: "top_p", Reason: "must be between 0 and 1"}
		}
	}
	if p.TopP != nil && (*p.TopP < 0 || *p.TopP > 1) {
		return nil, &ParamError{Field: "top_p", Reason: "must be between 0 and 1"}
	}
	var err error
	promptCtx, attachmentText, images := promptAttachments(ctx, p.SystemPrompt, p.UserPrompt, p.VisualFiles)
	p.VisualFiles = images
	p.SystemPrompt, err = resolvePrompt(promptCtx, p.SystemPrompt)
	if err != nil {
		return nil, fmt.Errorf("Agent system prompt: %w", err)
	}
	if order != "" {
		// Supervisor input is literal text, not another saved DSL template.
		p.UserPrompt = order
	} else {
		p.UserPrompt, err = resolvePrompt(promptCtx, p.UserPrompt)
		if err != nil {
			return nil, fmt.Errorf("Agent user prompt: %w", err)
		}
	}
	state, _, _ := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
	// Never re-interpret the user's query as a template.
	if shouldFallbackToSysQuery(p.UserPrompt) {
		if state != nil && (!p.emptyUserPrompt || strings.TrimSpace(p.SystemPrompt) == "") {
			p.UserPrompt, _ = state.GetSys("query").(string)
		}
		if strings.TrimSpace(p.UserPrompt) == "" {
			p.UserPrompt = p.SystemPrompt
		}
	}
	if strings.TrimSpace(p.UserPrompt) == "" {
		return nil, &ParamError{Field: "user_prompt", Reason: "at least one of user_prompt, sys.query or system_prompt must be set"}
	}
	if v, ok := stringFrom(inputs, "user_prompt"); ok && !shouldFallbackToSysQuery(v) {
		p.UserPrompt = formatAgentRuntimePrompt(inputs, p.UserPrompt)
	}
	if p.OptimizeMultiTurn && state != nil {
		if question := optimizeMultiTurnQuestion(ctx, db, p, state.PriorHistorySnapshot()); question != "" {
			p.UserPrompt = question
		}
	}
	memoryPrompt := p.UserPrompt
	p.UserPrompt = appendUploadText(p.UserPrompt, attachmentText)
	// Child tool output belongs to its supervisor. A citation rewrite must
	// finish before any ungrounded text can reach the user.
	if order != "" || p.Cite {
		ctx = runtime.WithMessageEmitter(ctx, nil)
	}
	msg, artifacts, err := agentRunner(ctx, db, p)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if !errors.Is(err, context.Canceled) && !errors.Is(err, context.DeadlineExceeded) {
			// Only ReAct execution failures are routable. Provider text can
			// contain request data, so keep it out of the graph and history.
			switch {
			case errors.Is(err, compose.ErrExceedMaxSteps), err.Error() == "[GraphRunError] exceeds max steps":
				return map[string]any{"_ERROR": "**ERROR**: [GraphRunError] exceeds max steps"}, nil
			case strings.HasPrefix(err.Error(), "[GraphRunError] "):
				return map[string]any{"_ERROR": "**ERROR**: Agent execution failed."}, nil
			}
		}
		return nil, fmt.Errorf("component: Agent.Invoke: %w", err)
	}
	if msg == nil {
		common.Debug("agent.Invoke: msg is NIL after agentRunner", zap.Int("userPrompt_len", len(p.UserPrompt)))
		return nil, fmt.Errorf("component: Agent: model returned no response")
	}
	common.Debug("agent.Invoke: msg OK", zap.Int("content_len", len(msg.Content)))
	calls := extractToolCalls(msg)
	if state != nil && len(calls) > 0 {
		if summary := summarizeToolCalls(ctx, db, p, calls); summary != "" {
			state.AppendMemory(memoryPrompt, msg.Content, summary)
		}
	}
	out := map[string]any{
		"content":    msg.Content,
		"thinking":   msg.ReasoningContent,
		"tool_calls": calls,
		"artifacts":  artifacts,
	}
	if p.Cite {
		content, status := groundAgentAnswer(ctx, db, p, msg.Content, state.GetRetrievalChunks())
		out["content"] = content
		if status != "" {
			out["grounding_status"] = status
		}
	}
	content, _ := out["content"].(string)
	out["content"] = content + artifactMarkdown(artifacts, content)
	return out, nil
}

func groundAgentAnswer(ctx context.Context, db *gorm.DB, p AgentParam, content string, chunks []map[string]any) (string, string) {
	sources := make([]prompts.CitationSource, 0, len(chunks))
	for _, chunk := range chunks {
		id, _ := chunk["id"].(string)
		text, _ := chunk["content"].(string)
		if strings.TrimSpace(id) != "" && strings.TrimSpace(text) != "" {
			sources = append(sources, prompts.CitationSource{ID: id, Content: text})
		}
	}
	if len(sources) == 0 {
		return content, "no_chunks"
	}
	if strings.TrimSpace(content) == "" {
		return content, ""
	}
	system, _ := prompts.CitationPlusPrompt(sources)
	grounded, err := invokeAgentFollowUp(ctx, db, p, system, content)
	if err != nil {
		return content, "error: citation model unavailable"
	}
	if grounded == "" || grounded == content {
		return content, ""
	}
	return grounded, "applied"
}

func optimizeMultiTurnQuestion(ctx context.Context, db *gorm.DB, p AgentParam, history []map[string]any) string {
	if len(history) < 2 {
		return ""
	}
	window := p.OptimizeHistoryWindow
	if window <= 0 {
		window = 3
	}
	var previous strings.Builder
	for _, entry := range history[max(0, len(history)-window):] {
		role, _ := entry["role"].(string)
		content, _ := entry["content"].(string)
		if (role == "user" || role == "assistant") && content != "" {
			fmt.Fprintf(&previous, "%s: %s\n", role, content)
		}
	}
	if previous.Len() == 0 {
		return ""
	}
	question, _ := invokeAgentFollowUp(ctx, db, p,
		"Rewrite the user's latest input as a self-contained question using the conversation history. Output only the rewritten question.",
		"Conversation history:\n"+previous.String()+"\nUser's latest input:\n"+p.UserPrompt)
	return question
}

func summarizeToolCalls(ctx context.Context, db *gorm.DB, p AgentParam, calls []map[string]any) string {
	var transcript strings.Builder
	for _, call := range calls {
		fmt.Fprintf(&transcript, "%s(%v)\n", call["name"], call["arguments"])
	}
	summary, _ := invokeAgentFollowUp(ctx, db, p,
		"Summarize the assistant's tool calls for conversation history. Output only one sentence of at most 30 words.",
		transcript.String())
	return summary
}

func invokeAgentFollowUp(ctx context.Context, db *gorm.DB, p AgentParam, system, user string) (string, error) {
	response, err := chatInvokerFor(ctx).Invoke(ctx, db, ChatInvokeRequest{
		ModelName: p.ModelID, Messages: buildMessages(system, user), Temperature: p.Temperature, TopP: p.TopP,
	})
	if err != nil {
		return "", err
	}
	if response == nil {
		return "", fmt.Errorf("component: Agent follow-up returned no response")
	}
	return strings.TrimSpace(response.Content), nil
}

// Stream implements Component.Stream. Mirrors Invoke then pushes the
// single payload through the channel.
func (c *AgentComponent) Stream(ctx context.Context, db *gorm.DB, inputs map[string]any) (<-chan map[string]any, error) {
	out := make(chan map[string]any, 1)
	go func() {
		defer close(out)
		result, err := c.Invoke(ctx, db, inputs)
		if err != nil {
			out <- map[string]any{"error": err.Error()}
			return
		}
		out <- result
	}()
	return out, nil
}

// Inputs returns parameter metadata for tooling.
func (c *AgentComponent) Inputs() map[string]string {
	return map[string]string{
		"model_id":                "Authorized tenant model ID",
		"system_prompt":           "Optional system prompt",
		"user_prompt":             "User prompt; supports {{cpn_id@param}} references",
		"tools":                   "List of tool names to make available to the ReAct agent.",
		"tool_params":             "Optional node-level tool constructor params keyed by tool name (e.g. execute_sql DB config).",
		"max_rounds":              "Maximum ReAct rounds (default 5).",
		"thinking":                "Reasoning mode: enabled, disabled or provider default.",
		"top_p":                   "Optional nucleus sampling cutoff between 0 and 1.",
		"cite":                    "Ground the final answer using retrieved chunks.",
		"optimize_multi_turn":     "Rewrite the question using the current conversation history.",
		"optimize_history_window": "Number of recent history entries supplied to the question rewriter.",
		"driver":                  "Provider selected by the authorized tenant binding.",
		"api_key":                 "Credentials come from the authorized tenant binding.",
	}
}

// Outputs returns output metadata.
func (c *AgentComponent) Outputs() map[string]string {
	return map[string]string{
		"content":          "Final assistant content (after the ReAct loop terminates)",
		"thinking":         "Reasoning returned separately by the assistant.",
		"tool_calls":       "One entry per tool call observed during the run",
		"artifacts":        "Reserved output for tool artifacts.",
		"grounding_status": "Citation grounding result, when enabled.",
	}
}

type agentChatResolverKey struct{}

// WithAgentChatResolver allows Agent nodes to resolve saved instance aliases.
// Other model consumers retain their own strict selector contracts.
func WithAgentChatResolver(ctx context.Context, resolve ModelResolver) context.Context {
	return context.WithValue(ctx, agentChatResolverKey{}, resolve)
}

// buildAgentChatModel constructs an EinoChatModel from AgentParam by
// resolving the driver through the RAGFlow provider manager.
func buildAgentChatModel(ctx context.Context, db *gorm.DB, p AgentParam) (model.ToolCallingChatModel, error) {
	if p.Driver != "" || p.APIKey != "" || p.BaseURL != "" {
		return nil, fmt.Errorf("DSL provider credentials and endpoints are not accepted")
	}
	if resolve, ok := ctx.Value(agentChatResolverKey{}).(ModelResolver); ok && resolve != nil {
		return resolve(ctx, db, p.ModelID)
	}
	return resolveChatModel(ctx, db, p.ModelID)
}

// extractToolCalls converts eino ToolCalls from a message into the
// output map format.
func extractToolCalls(msg *schema.Message) []map[string]any {
	if msg == nil || len(msg.ToolCalls) == 0 {
		return nil
	}
	calls := make([]map[string]any, 0, len(msg.ToolCalls))
	for _, tc := range msg.ToolCalls {
		calls = append(calls, map[string]any{
			"id":        tc.ID,
			"type":      tc.Type,
			"name":      tc.Function.Name,
			"arguments": tc.Function.Arguments,
		})
	}
	return calls
}

const (
	agentUserPromptSchemaDefault         = "This is the order you need to send to the agent."
	defaultAgentMessageHistoryWindowSize = 13
)

// promptMessagesFromParams extracts the Python DSL `prompts` list into
// the single system/user prompt shape supported by the Go ReAct runner.
func promptMessagesFromParams(params map[string]any) (systemPrompt, userPrompt string, hasUser bool) {
	raw, exists := params["prompts"]
	if !exists {
		return "", "", false
	}
	switch v := raw.(type) {
	case string:
		return "", v, true
	case []any:
		var systems, users []string
		for _, item := range v {
			m, ok := item.(map[string]any)
			if !ok {
				continue
			}
			content, ok := stringFrom(m, "content")
			if !ok {
				continue
			}
			role, _ := stringFrom(m, "role")
			switch strings.ToLower(strings.TrimSpace(role)) {
			case "system":
				systems = append(systems, content)
			case "user", "":
				users = append(users, content)
			}
		}
		if len(systems) == 0 && len(users) == 0 {
			return "", "", false
		}
		return strings.Join(systems, "\n"), strings.Join(users, "\n"), len(users) > 0
	case []map[string]any:
		items := make([]any, 0, len(v))
		for _, item := range v {
			items = append(items, item)
		}
		return promptMessagesFromParams(map[string]any{"prompts": items})
	}
	return "", "", false
}

func appendPromptText(base, extra string) string {
	if strings.TrimSpace(extra) == "" {
		return base
	}
	if strings.TrimSpace(base) == "" {
		return extra
	}
	return base + "\n" + extra
}

func shouldFallbackToSysQuery(prompt string) bool {
	p := strings.TrimSpace(prompt)
	return p == "" || p == agentUserPromptSchemaDefault
}

func formatAgentRuntimePrompt(inputs map[string]any, userPrompt string) string {
	var b strings.Builder
	if reasoning, ok := stringFrom(inputs, "reasoning"); ok && reasoning != "" {
		fmt.Fprintf(&b, "\nREASONING:\n%s\n", reasoning)
	}
	if contextText, ok := stringFrom(inputs, "context"); ok && contextText != "" {
		fmt.Fprintf(&b, "\nCONTEXT:\n%s\n", contextText)
	}
	if b.Len() == 0 {
		return userPrompt
	}
	fmt.Fprintf(&b, "\nQUERY:\n%s\n", userPrompt)
	return b.String()
}

// mergeAgentParam layers raw inputs over the receiver's default param set.
//
// v1 aliases accepted alongside the v2 names: "llm_id" → "model_id",
// "sys_prompt" → "system_prompt", "base_url" → "BaseURL". v1 fixtures
// use the short forms; without these aliases the v1→v2 conversion
// step would have to run before the factory builds the component.
func mergeAgentParam(base AgentParam, inputs map[string]any, runtimeInputs bool) AgentParam {
	p := base
	if v, ok := inputs["thinking"].(string); ok && (v == "enabled" || v == "disabled") {
		p.Thinking = v
	}
	if v, ok := stringFrom(inputs, "model_id"); ok {
		p.ModelID = v
	} else if v, ok := stringFrom(inputs, "llm_id"); ok {
		p.ModelID = v
	}
	if v, ok := stringFrom(inputs, "system_prompt"); ok {
		p.SystemPrompt = v
	} else if v, ok := stringFrom(inputs, "sys_prompt"); ok {
		p.SystemPrompt = v
	}
	// Configured prompts take precedence over the legacy user_prompt.
	// A runtime user_prompt overrides either form for a delegated task.
	sys, user, hasUser := promptMessagesFromParams(inputs)
	p.SystemPrompt = appendPromptText(p.SystemPrompt, sys)
	if hasUser {
		p.emptyUserPrompt = strings.TrimSpace(user) == ""
		if p.emptyUserPrompt || !shouldFallbackToSysQuery(user) {
			p.UserPrompt = user
		}
	}
	if v, ok := stringFrom(inputs, "user_prompt"); ok && !shouldFallbackToSysQuery(v) && (runtimeInputs || (!p.emptyUserPrompt && shouldFallbackToSysQuery(user))) {
		p.UserPrompt = v
	}
	if v, ok := intFrom(inputs, "message_history_window_size"); ok {
		p.MessageHistoryWindowSize = v
	}
	if v, ok := intFrom(inputs, "max_rounds"); ok {
		p.MaxRounds = v
	}
	p.Temperature = mergeTemperature(p.Temperature, inputs)
	if v, ok := floatFrom(inputs, "top_p"); ok {
		p.TopP = &v
	}
	if v, ok := boolFrom(inputs, "cite"); ok {
		p.Cite = v
	}
	if v, ok := boolFrom(inputs, "optimize_multi_turn"); ok {
		p.OptimizeMultiTurn = v
	}
	if v, ok := intFrom(inputs, "optimize_history_window"); ok {
		p.OptimizeHistoryWindow = v
	}
	// A predecessor emits data, never transport credentials or a new set
	// of model-callable tools. Direct invocation can configure both.
	if _, forwarded := inputs["__cpn_id__"]; runtimeInputs && forwarded {
		return p
	}
	if v, ok := stringFrom(inputs, "driver"); ok {
		p.Driver = v
	}
	if v, ok := stringFrom(inputs, "api_key"); ok {
		p.APIKey = v
	}
	if v, ok := stringFrom(inputs, "base_url"); ok {
		p.BaseURL = v
	}
	if tools, params, ok := agentToolsFrom(inputs, "tools"); ok {
		p.Tools = tools
		p.ToolParams = mergeToolParams(p.ToolParams, params)
	}
	if overrides, ok := nestedMapFrom(inputs, "tool_params"); ok {
		p.ToolParams = mergeToolParams(p.ToolParams, overrides)
	}
	return p
}

// agentToolsFrom extracts the Agent tools list. The Go-native shape is
// []string; the canvas DSL shape stores tool component objects with
// component_name and params.
func agentToolsFrom(inputs map[string]any, name string) ([]string, map[string]map[string]any, bool) {
	v, ok := inputs[name]
	if !ok {
		return nil, nil, false
	}
	switch x := v.(type) {
	case []string:
		return append([]string(nil), x...), nil, true
	case []any:
		out := make([]string, 0, len(x))
		configs := make([]map[string]any, 0, len(x))
		for _, item := range x {
			switch tool := item.(type) {
			case string:
				if strings.TrimSpace(tool) == "" {
					continue
				}
				out = append(out, strings.TrimSpace(tool))
				configs = append(configs, nil)
			case map[string]any:
				// Child agents are bound separately by agentFromDSL.
				if isChildAgent(tool) {
					continue
				}
				toolName, toolParams, ok := agentToolObject(tool)
				if !ok {
					continue
				}
				out = append(out, toolName)
				configs = append(configs, toolParams)
			}
		}
		params := make(map[string]map[string]any)
		for i, key := range agenttool.InstanceKeys(out) {
			if key != "" {
				// Do not let an empty Retrieval inherit a sibling's datasets.
				params[key] = configs[i]
			} else if len(configs[i]) != 0 {
				params[strings.ToLower(out[i])] = configs[i]
			}
		}
		return out, params, true
	}
	return nil, nil, false
}

func agentToolObject(item map[string]any) (string, map[string]any, bool) {
	toolName, ok := stringFrom(item, "component_name")
	if !ok || strings.TrimSpace(toolName) == "" {
		toolName, ok = stringFrom(item, "tool_name")
	}
	if !ok || strings.TrimSpace(toolName) == "" {
		toolName, ok = stringFrom(item, "name")
	}
	if !ok || strings.TrimSpace(toolName) == "" {
		return "", nil, false
	}
	toolName = strings.TrimSpace(toolName)

	rawParams, _ := item["params"].(map[string]any)
	toolParams := maps.Clone(rawParams)
	if fn, ok := stringFrom(item, "function_name"); ok && strings.TrimSpace(fn) != "" {
		if toolParams == nil {
			toolParams = make(map[string]any)
		}
		toolParams["function_name"] = strings.TrimSpace(fn)
	}
	return toolName, toolParams, true
}

// BuildAll looks up normalized tool names first. Give explicit tool_params
// the same precedence regardless of the case used in the saved graph.
func mergeToolParams(base, overrides map[string]map[string]any) map[string]map[string]any {
	if len(base) == 0 && len(overrides) == 0 {
		return nil
	}
	merged := make(map[string]map[string]any, len(base)+len(overrides))
	for _, group := range []map[string]map[string]any{base, overrides} {
		for name, params := range group {
			if key := strings.ToLower(strings.TrimSpace(name)); key != "" {
				merged[key] = maps.Clone(params)
			}
		}
	}
	return merged
}

// sliceFrom extracts []string from inputs[name].
func sliceFrom(inputs map[string]any, name string) ([]string, bool) {
	v, ok := inputs[name]
	if !ok {
		return nil, false
	}
	switch x := v.(type) {
	case []string:
		return x, true
	case []any:
		out := make([]string, 0, len(x))
		for _, item := range x {
			if s, ok := item.(string); ok {
				out = append(out, s)
			}
		}
		return out, true
	}
	return nil, false
}

// nestedMapFrom extracts map[string]map[string]any from inputs[name].
func nestedMapFrom(inputs map[string]any, name string) (map[string]map[string]any, bool) {
	v, ok := inputs[name]
	if !ok {
		return nil, false
	}
	raw, ok := v.(map[string]any)
	if !ok {
		return nil, false
	}
	out := make(map[string]map[string]any, len(raw))
	for k, child := range raw {
		m, ok := child.(map[string]any)
		if !ok {
			continue
		}
		out[k] = m
	}
	return out, true
}

// init registers AgentComponent with the orchestrator-owned registry.
func init() {
	Register("Agent", func(params map[string]any) (Component, error) {
		return agentFromDSL(params, 0)
	})
}
