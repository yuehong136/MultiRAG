//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package cli

import (
	"bytes"
	"encoding/json"
	"fmt"
	"sort"
	"strings"
)

// ResponseIf is the unified result of a command execution. Command functions
// return a ResponseIf and the central loop calls PrintOut to render it, instead
// of each command printing inline.
type ResponseIf interface {
	Type() string
	PrintOut()
	TimeCost() float64
	SetOutputFormat(format OutputFormat)
}

// CommonResponse carries a list payload (e.g. LIST commands).
type CommonResponse struct {
	Code         int                      `json:"code"`
	Data         []map[string]interface{} `json:"data"`
	Message      string                   `json:"message"`
	Duration     float64
	outputFormat OutputFormat
}

func (r *CommonResponse) Type() string                        { return "common" }
func (r *CommonResponse) TimeCost() float64                   { return r.Duration }
func (r *CommonResponse) SetOutputFormat(format OutputFormat) { r.outputFormat = format }

func (r *CommonResponse) PrintOut() {
	if r.Code == 0 {
		PrintTableSimpleByFormat(r.Data, r.outputFormat)
	} else {
		fmt.Println("ERROR")
		fmt.Printf("%d, %s\n", r.Code, r.Message)
	}
}

// CommonDataResponse carries a single-object payload (e.g. SHOW / GENERATE).
type CommonDataResponse struct {
	Code         int                    `json:"code"`
	Data         map[string]interface{} `json:"data"`
	Message      string                 `json:"message"`
	Duration     float64
	outputFormat OutputFormat
}

func (r *CommonDataResponse) Type() string                        { return "show" }
func (r *CommonDataResponse) TimeCost() float64                   { return r.Duration }
func (r *CommonDataResponse) SetOutputFormat(format OutputFormat) { r.outputFormat = format }

func (r *CommonDataResponse) PrintOut() {
	if r.Code == 0 {
		if r.outputFormat == OutputFormatJSON {
			PrintTableSimpleByFormat([]map[string]interface{}{r.Data}, r.outputFormat)
			return
		}
		PrintTableSimpleByFormat(objectFieldRows(r.Data), r.outputFormat)
	} else {
		fmt.Println("ERROR")
		fmt.Printf("%d, %s\n", r.Code, r.Message)
	}
}

// objectFieldRows keeps SHOW output compact and ordered without changing JSON.
func objectFieldRows(data map[string]interface{}) []map[string]interface{} {
	keys := make([]string, 0, len(data))
	for key := range data {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	rows := make([]map[string]interface{}, 0, len(keys))
	for _, key := range keys {
		rows = append(rows, map[string]interface{}{"field": key, "value": data[key]})
	}
	return rows
}

// SimpleResponse carries no payload (e.g. DROP / GRANT / ALTER).
type SimpleResponse struct {
	Code         int    `json:"code"`
	Message      string `json:"message"`
	Duration     float64
	outputFormat OutputFormat
}

func (r *SimpleResponse) Type() string                        { return "simple" }
func (r *SimpleResponse) TimeCost() float64                   { return r.Duration }
func (r *SimpleResponse) SetOutputFormat(format OutputFormat) { r.outputFormat = format }

func (r *SimpleResponse) PrintOut() {
	if r.Code == 0 {
		fmt.Println("SUCCESS")
	} else {
		fmt.Println("ERROR")
		fmt.Printf("%d, %s\n", r.Code, r.Message)
	}
}

type NonStreamResponse struct {
	Code             int    `json:"code"`
	ReasoningContent string `json:"reasoning_content"`
	Answer           string `json:"answer"`
	Message          string `json:"message"`
	Duration         float64
	outputFormat     OutputFormat
}

func (r *NonStreamResponse) Type() string                        { return "non_stream_message" }
func (r *NonStreamResponse) TimeCost() float64                   { return r.Duration }
func (r *NonStreamResponse) SetOutputFormat(format OutputFormat) { r.outputFormat = format }

func (r *NonStreamResponse) PrintOut() {
	if r.Code == 0 {
		if r.ReasoningContent != "" {
			fmt.Printf("Thinking: %s\n", r.ReasoningContent)
		}
		fmt.Printf("Answer: %s\n", r.Answer)
	} else {
		fmt.Println("ERROR")
		fmt.Printf("%d, %s\n", r.Code, r.Message)
	}
}

type StreamMessageResponse struct {
	Code         int    `json:"code"`
	Message      string `json:"message"`
	Duration     float64
	outputFormat OutputFormat
}

func (r *StreamMessageResponse) Type() string {
	return "stream_message"
}

func (r *StreamMessageResponse) TimeCost() float64 {
	return r.Duration
}

func (r *StreamMessageResponse) SetOutputFormat(format OutputFormat) {
	r.outputFormat = format
}

func (r *StreamMessageResponse) PrintOut() {
	if r.Code == 0 {
		fmt.Printf("Time: %f\n", r.Duration)
	} else {
		fmt.Println("ERROR")
		fmt.Printf("%d, %s\n", r.Code, r.Message)
	}
}

// RegisterResponse is the result of REGISTER USER.
type RegisterResponse struct {
	Code         int    `json:"code"`
	Message      string `json:"message"`
	Duration     float64
	outputFormat OutputFormat
}

func (r *RegisterResponse) Type() string                        { return "register" }
func (r *RegisterResponse) TimeCost() float64                   { return r.Duration }
func (r *RegisterResponse) SetOutputFormat(format OutputFormat) { r.outputFormat = format }

func (r *RegisterResponse) PrintOut() {
	if r.Code == 0 {
		fmt.Println("Register successfully")
	} else {
		fmt.Println("ERROR")
		fmt.Printf("%d, %s\n", r.Code, r.Message)
	}
}

// BenchmarkResponse is the result of a benchmarked command.
type BenchmarkResponse struct {
	Code         int     `json:"code"`
	Duration     float64 `json:"duration"`
	SuccessCount int     `json:"success_count"`
	FailureCount int     `json:"failure_count"`
	Concurrency  int
	outputFormat OutputFormat
}

func (r *BenchmarkResponse) Type() string                        { return "benchmark" }
func (r *BenchmarkResponse) TimeCost() float64                   { return r.Duration }
func (r *BenchmarkResponse) SetOutputFormat(format OutputFormat) { r.outputFormat = format }

func (r *BenchmarkResponse) PrintOut() {
	if r.Code != 0 {
		fmt.Printf("ERROR, Code: %d\n", r.Code)
		return
	}

	iterations := r.SuccessCount + r.FailureCount
	if r.Concurrency <= 1 {
		if iterations <= 1 {
			fmt.Printf("Latency: %fs\n", r.Duration)
		} else {
			fmt.Printf("Latency: %fs, QPS: %.1f, SUCCESS: %d, FAILURE: %d\n", r.Duration, float64(iterations)/r.Duration, r.SuccessCount, r.FailureCount)
		}
	} else {
		fmt.Printf("Concurrency: %d, Latency: %fs, QPS: %.1f, SUCCESS: %d, FAILURE: %d\n", r.Concurrency, r.Duration, float64(iterations)/r.Duration, r.SuccessCount, r.FailureCount)
	}
}

// BenchmarkRawResponse carries the raw per-iteration responses produced by
// RequestWithIterations. It satisfies ResponseIf so command functions can
// return it in benchmark mode; the benchmark runner consumes ResponseList /
// Duration directly and computes its own stats, so PrintOut is a no-op.
type BenchmarkRawResponse struct {
	Duration     float64
	ResponseList []*Response
	outputFormat OutputFormat
}

func (r *BenchmarkRawResponse) Type() string                        { return "benchmark_raw" }
func (r *BenchmarkRawResponse) TimeCost() float64                   { return r.Duration }
func (r *BenchmarkRawResponse) SetOutputFormat(format OutputFormat) { r.outputFormat = format }
func (r *BenchmarkRawResponse) PrintOut()                           {}

// KeyValueResponse carries a single key/value pair (e.g. SHOW VARIABLE).
type KeyValueResponse struct {
	Code         int    `json:"code"`
	Key          string `json:"key"`
	Value        string `json:"data"`
	Duration     float64
	outputFormat OutputFormat
}

func (r *KeyValueResponse) Type() string                        { return "data" }
func (r *KeyValueResponse) TimeCost() float64                   { return r.Duration }
func (r *KeyValueResponse) SetOutputFormat(format OutputFormat) { r.outputFormat = format }

func (r *KeyValueResponse) PrintOut() {
	if r.Code == 0 {
		PrintTableSimpleByFormat([]map[string]interface{}{{
			"key":   r.Key,
			"value": r.Value,
		}}, r.outputFormat)
	} else {
		fmt.Println("ERROR")
		fmt.Printf("%d\n", r.Code)
	}
}

// MessageResponse prints the server's acknowledged command confirmation.
type MessageResponse struct {
	Code         int    `json:"code"`
	Message      string `json:"message"`
	outputFormat OutputFormat
}

func (r *MessageResponse) Type() string                        { return "message" }
func (r *MessageResponse) TimeCost() float64                   { return 0 }
func (r *MessageResponse) SetOutputFormat(format OutputFormat) { r.outputFormat = format }
func (r *MessageResponse) PrintOut() {
	if r.outputFormat == OutputFormatJSON {
		PrintTableSimpleByFormat([]map[string]any{{"code": r.Code, "message": r.Message}}, r.outputFormat)
		return
	}
	fmt.Println(r.Message)
}

// DefaultModelsResponse keeps the typed default envelope separate from inventories.
type DefaultModelsResponse struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
	Data    struct {
		Models []map[string]any `json:"models"`
	} `json:"data"`
	Duration     float64
	outputFormat OutputFormat
}

func (r *DefaultModelsResponse) Type() string                        { return "default_models" }
func (r *DefaultModelsResponse) TimeCost() float64                   { return r.Duration }
func (r *DefaultModelsResponse) SetOutputFormat(format OutputFormat) { r.outputFormat = format }
func (r *DefaultModelsResponse) PrintOut()                           { PrintTableSimpleByFormat(r.Data.Models, r.outputFormat) }

func (r *DefaultModelsResponse) UnmarshalJSON(data []byte) error {
	var wire struct {
		Code    *int   `json:"code"`
		Message string `json:"message"`
		Data    *struct {
			Models *[]map[string]any `json:"models"`
		} `json:"data"`
	}
	if err := json.Unmarshal(data, &wire); err != nil {
		return err
	}
	if wire.Code == nil {
		return fmt.Errorf("missing default-model response code")
	}
	r.Code, r.Message = *wire.Code, wire.Message
	if r.Code != 0 {
		return nil
	}
	if wire.Data == nil || wire.Data.Models == nil {
		return fmt.Errorf("missing default-model inventory")
	}
	r.Data.Models = *wire.Data.Models
	return nil
}

// FileSystemResponse carries the rendered output of a filesystem command.
type FileSystemResponse struct {
	Output string
}

func (r *FileSystemResponse) Type() string                 { return "filesystem" }
func (r *FileSystemResponse) TimeCost() float64            { return 0 }
func (r *FileSystemResponse) SetOutputFormat(OutputFormat) {}
func (r *FileSystemResponse) PrintOut()                    { fmt.Print(r.Output) }

type OpenAIChatResponse struct {
	Code         int             `json:"code,omitempty"`
	Data         *openAIChatData `json:"data,omitempty"`
	Message      string          `json:"message,omitempty"`
	Duration     float64         `json:"-"`
	OutputFormat OutputFormat    `json:"-"`
	// Reasoning from the model's chain-of-thought.
	Reasoning string `json:"-"`
	// streamed skips the "Answer:" line in PrintOut to avoid duplication.
	streamed bool
	// raw HTTP body for the "raw" output format.
	raw []byte
}

type openAIChatData struct {
	ID               string             `json:"id"`
	Object           string             `json:"object"`
	Created          int64              `json:"created"`
	Model            string             `json:"model"`
	Choices          []openAIChatChoice `json:"choices"`
	Usage            *openAIChatUsage   `json:"usage"`
	ReferencePayload json.RawMessage    `json:"reference,omitempty"`
}

type openAIChatChoice struct {
	Index        int               `json:"index"`
	FinishReason string            `json:"finish_reason"`
	Logprobs     interface{}       `json:"logprobs"`
	Message      openAIChatMessage `json:"message"`
}

type openAIChatMessage struct {
	FinalContent     *string         `json:"final_content,omitempty"`
	Role             string          `json:"role"`
	Content          string          `json:"content"`
	Reference        json.RawMessage `json:"reference,omitempty"`
	ReasoningContent string          `json:"reasoning_content,omitempty"`
}

type openAIChatUsage struct {
	PromptTokens            int `json:"prompt_tokens"`
	CompletionTokens        int `json:"completion_tokens"`
	TotalTokens             int `json:"total_tokens"`
	CompletionTokensDetails *struct {
		ReasoningTokens          int `json:"reasoning_tokens"`
		AcceptedPredictionTokens int `json:"accepted_prediction_tokens"`
		RejectedPredictionTokens int `json:"rejected_prediction_tokens"`
	} `json:"completion_tokens_details"`
}

func (r *OpenAIChatResponse) Type() string                   { return "openai_chat" }
func (r *OpenAIChatResponse) TimeCost() float64              { return r.Duration }
func (r *OpenAIChatResponse) SetOutputFormat(f OutputFormat) { r.OutputFormat = f }
func (r *OpenAIChatResponse) Raw() []byte                    { return r.raw }

func (r *OpenAIChatResponse) SetRaw(b []byte) { r.raw = b }

func (r *OpenAIChatResponse) Content() string {
	if r.Data == nil || len(r.Data.Choices) == 0 {
		return ""
	}
	return r.Data.Choices[0].Message.Content
}

func (r *OpenAIChatResponse) Model() string {
	if r.Data == nil {
		return ""
	}
	return r.Data.Model
}

func (r *OpenAIChatResponse) Usage() *openAIChatUsage {
	if r.Data == nil {
		return nil
	}
	return r.Data.Usage
}

func (r *OpenAIChatResponse) PrintOut() {
	if r.OutputFormat == OutputFormatJSON && r.raw != nil {
		fmt.Println(string(r.raw))
		return
	}
	if r.Code != 0 {
		fmt.Println("ERROR")
		fmt.Printf("%d, %s\n", r.Code, r.Message)
		return
	}
	if r.Data == nil {
		fmt.Println("(no data)")
		return
	}
	if !r.streamed {
		if r.Reasoning != "" {
			fmt.Printf("Thinking: %s\n", r.Reasoning)
		}
		if content := r.Content(); content != "" {
			fmt.Printf("Answer: %s\n", content)
		}
	}

	// Print reference chunks and their document_metadata when available.
	// Reference can be on the data-level or on the message-level.
	refRaw := r.Data.ReferencePayload
	if len(refRaw) == 0 && len(r.Data.Choices) > 0 {
		refRaw = r.Data.Choices[0].Message.Reference
	}
	if len(refRaw) > 0 {
		printReferenceChunks(refRaw)
	}

	fmt.Printf("Time: %f\n", r.Duration)
}

// printReferenceChunks parses a reference JSON blob and prints each chunk
// together with its document_metadata (if any).
func printReferenceChunks(raw json.RawMessage) {
	var chunks []map[string]interface{}

	// direct array: [...]
	if err := json.Unmarshal(raw, &chunks); err != nil {
		// object with "chunks" key: {"chunks": [...], "doc_aggs": [...]}
		var ref struct {
			Chunks []map[string]interface{} `json:"chunks"`
		}
		if err2 := json.Unmarshal(raw, &ref); err2 != nil || len(ref.Chunks) == 0 {
			return
		}
		chunks = ref.Chunks
	}
	if len(chunks) == 0 {
		return
	}

	fmt.Println("Reference:")
	for i, chunk := range chunks {
		id := getChunkID(chunk)
		content := chunkContent(chunk)
		docName := chunkDocName(chunk)
		fmt.Printf("  [ID:%d] id=%s content=%q", i, id, truncateStr(content, 120))
		if docName != "" {
			fmt.Printf(" doc=%s", docName)
		}
		fmt.Println()

		// Print document_metadata if present.
		if meta, ok := chunk["document_metadata"].(map[string]interface{}); ok && len(meta) > 0 {
			for k, v := range meta {
				fmt.Printf("       metadata.%s = %v\n", k, v)
			}
		}
	}
}

func getChunkID(c map[string]interface{}) string {
	for _, key := range []string{"chunk_id", "id"} {
		if v, ok := c[key]; ok {
			return fmt.Sprint(v)
		}
	}
	return "-"
}

func chunkContent(c map[string]interface{}) string {
	for _, key := range []string{"content_with_weight", "content"} {
		if v, ok := c[key]; ok {
			s := fmt.Sprint(v)
			return strings.TrimSpace(s)
		}
	}
	return ""
}

func chunkDocName(c map[string]interface{}) string {
	if v, ok := c["document_name"]; ok {
		return fmt.Sprint(v)
	}
	if v, ok := c["doc_name"]; ok {
		return fmt.Sprint(v)
	}
	return ""
}

func truncateStr(s string, maxLen int) string {
	s = strings.TrimSpace(s)
	runes := []rune(s)
	if len(runes) <= maxLen {
		return s
	}
	return string(runes[:maxLen]) + "..."
}

type UserIndexResponse struct{ CommonDataResponse }
type UserStorageResponse struct{ CommonDataResponse }
type UserQuotaResponse struct{ CommonDataResponse }

func (r *UserIndexResponse) Type() string   { return "user_index" }
func (r *UserStorageResponse) Type() string { return "user_storage" }
func (r *UserQuotaResponse) Type() string   { return "user_quota" }

// Respect the supplied order and keep remaining scalar metrics deterministic.
// Detail arrays must never appear a second time in the summary.
func (r *CommonDataResponse) orderedMetricTable() []map[string]any {
	rows := make([]map[string]any, 0)
	seen := map[string]bool{}
	appendMetric := func(name string) {
		value, exists := r.Data[name]
		if !exists || seen[name] || name == "_order" {
			return
		}
		switch value.(type) {
		case []any, []string, []map[string]any, map[string]any:
			return
		}
		seen[name] = true
		rows = append(rows, map[string]any{"Metric": name, "Value": value})
	}
	if order, ok := r.Data["_order"].([]any); ok {
		for _, raw := range order {
			if name, ok := raw.(string); ok {
				appendMetric(name)
			}
		}
	}
	names := make([]string, 0, len(r.Data))
	for name := range r.Data {
		names = append(names, name)
	}
	sort.Strings(names)
	for _, name := range names {
		appendMetric(name)
	}
	return rows
}

func (r *CommonDataResponse) metricDetails(key string, columns []string) []map[string]any {
	items, _ := r.Data[key].([]any)
	rows := make([]map[string]any, 0, len(items))
	for _, item := range items {
		source, ok := item.(map[string]any)
		if !ok {
			continue
		}
		row := map[string]any{}
		for _, column := range columns {
			if value, exists := source[column]; exists {
				row[column] = value
			} else {
				row[column] = ""
			}
		}
		rows = append(rows, row)
	}
	return rows
}
func (r *CommonDataResponse) printUsage(key, title, empty string, columns []string) {
	if r.Code != 0 {
		r.PrintOut()
		return
	}
	summary := r.orderedMetricTable()
	details := r.metricDetails(key, columns)
	if r.outputFormat == OutputFormatJSON {
		data := map[string]any{}
		if len(summary) > 0 {
			data["summary"] = summary
		}
		if len(details) > 0 {
			data[key] = details
		}
		encoded, err := json.MarshalIndent(data, "", "  ")
		if err != nil {
			fmt.Println("Unable to encode usage")
			return
		}
		fmt.Println(string(encoded))
		return
	}
	if len(summary) > 0 {
		PrintTableSimpleByFormatWithOrder(summary, []string{"Metric", "Value"}, r.outputFormat)
	}
	if len(details) > 0 {
		fmt.Println()
		fmt.Println(title)
		PrintTableSimpleByFormatWithOrder(details, columns, r.outputFormat)
	} else if _, ok := r.Data[key]; ok {
		fmt.Println(empty)
	}
}
func (r *UserIndexResponse) PrintOut() {
	r.printUsage("indices", "Index Details:", "No indices found for this user.", []string{"index", "health", "status", "docs.count", "dataset.size", "store.size"})
}
func (r *UserStorageResponse) PrintOut() {
	r.printUsage("files", "Files (Top 10):", "No files found for this user.", []string{"name", "size"})
}
func (r *UserQuotaResponse) PrintOut() {
	if r.Code != 0 {
		r.CommonDataResponse.PrintOut()
		return
	}
	columns := []string{"Metric", "Used", "Limit"}
	PrintTableSimpleByFormatWithOrder(r.metricDetails("rows", columns), columns, r.outputFormat)
}

type ListAgentsResponse struct {
	Canvas       []map[string]any `json:"canvas"`
	Total        *int64           `json:"total"`
	Duration     float64          `json:"-"`
	OutputFormat OutputFormat     `json:"-"`
}

func (r *ListAgentsResponse) Type() string                        { return "list_agents" }
func (r *ListAgentsResponse) TimeCost() float64                   { return r.Duration }
func (r *ListAgentsResponse) SetOutputFormat(format OutputFormat) { r.OutputFormat = format }
func (r *ListAgentsResponse) PrintOut() {
	if r.OutputFormat == OutputFormatJSON {
		raw, _ := json.MarshalIndent(r, "", "  ")
		fmt.Println(string(raw))
		return
	}
	fmt.Printf("Total: %d\n", *r.Total)
	PrintTableSimpleByFormat(r.Canvas, r.OutputFormat)
}

type ListChatsResponse struct {
	Chats        []map[string]any `json:"chats"`
	Total        *int64           `json:"total"`
	Duration     float64          `json:"-"`
	OutputFormat OutputFormat     `json:"-"`
}

func (r *ListChatsResponse) Type() string                        { return "list_chats" }
func (r *ListChatsResponse) TimeCost() float64                   { return r.Duration }
func (r *ListChatsResponse) SetOutputFormat(format OutputFormat) { r.OutputFormat = format }
func (r *ListChatsResponse) PrintOut() {
	if r.OutputFormat == OutputFormatJSON {
		raw, _ := json.MarshalIndent(r, "", "  ")
		fmt.Println(string(raw))
		return
	}
	fmt.Printf("Total: %d\n", *r.Total)
	PrintTableSimpleByFormat(r.Chats, r.OutputFormat)
}

type ListSearchesResponse struct {
	SearchApps   []map[string]any `json:"search_apps"`
	Total        *int64           `json:"total"`
	Duration     float64          `json:"-"`
	OutputFormat OutputFormat     `json:"-"`
}

func (r *ListSearchesResponse) Type() string                        { return "list_searches" }
func (r *ListSearchesResponse) TimeCost() float64                   { return r.Duration }
func (r *ListSearchesResponse) SetOutputFormat(format OutputFormat) { r.OutputFormat = format }
func (r *ListSearchesResponse) PrintOut() {
	if r.OutputFormat == OutputFormatJSON {
		raw, _ := json.MarshalIndent(r, "", "  ")
		fmt.Println(string(raw))
		return
	}
	fmt.Printf("Total: %d\n", *r.Total)
	PrintTableSimpleByFormat(r.SearchApps, r.OutputFormat)
}

type OrderedCommonResponse struct{ CommonResponse }

func (r *OrderedCommonResponse) PrintOut() {
	if r.Code == 0 {
		if names, rows, ok := ExtractColumnsAndCleanData(r.Data); ok {
			PrintTableSimpleByFormatWithOrder(rows, names, r.outputFormat)
			return
		}
	}
	r.CommonResponse.PrintOut()
}

type OrderedCommonDataResponse struct{ CommonDataResponse }

func (r *OrderedCommonDataResponse) PrintOut() {
	if _, ordered := r.Data["_order"]; r.Code == 0 && ordered {
		PrintTableSimpleByFormatWithOrder(r.orderedMetricTable(), []string{"Metric", "Value"}, r.outputFormat)
		return
	}
	r.CommonDataResponse.PrintOut()
}

type ListMemoriesResponse struct {
	MemoryList   []map[string]any `json:"memory_list"`
	TotalCount   *int64           `json:"total_count"`
	Duration     float64          `json:"-"`
	OutputFormat OutputFormat     `json:"-"`
}

func (r *ListMemoriesResponse) Type() string                   { return "list_memories" }
func (r *ListMemoriesResponse) TimeCost() float64              { return r.Duration }
func (r *ListMemoriesResponse) SetOutputFormat(f OutputFormat) { r.OutputFormat = f }
func (r *ListMemoriesResponse) PrintOut() {
	if r.OutputFormat == OutputFormatJSON {
		raw, _ := json.MarshalIndent(r, "", "  ")
		fmt.Println(string(raw))
		return
	}
	fmt.Printf("Total: %d\n", *r.TotalCount)
	PrintTableSimpleByFormat(r.MemoryList, r.OutputFormat)
}

// HandleSimpleResponse checks both HTTP and business status without echoing sensitive bodies.
func HandleSimpleResponse(response *Response, command string) (ResponseIf, error) {
	if err := checkResponse(command, response, true); err != nil {
		return nil, err
	}
	var result struct {
		Data json.RawMessage `json:"data"`
	}
	if json.Unmarshal(response.Body, &result) != nil || string(result.Data) == "false" {
		return nil, fmt.Errorf("%s failed", command)
	}
	if strings.HasPrefix(command, "api_drop_") {
		if command == "api_drop_dataset" {
			var deleted struct {
				Count  int      `json:"success_count"`
				Errors []string `json:"errors"`
			}
			// Python omits data on full success. Native returns the count,
			// and partial success on either server must never appear successful.
			if len(result.Data) != 0 && (json.Unmarshal(result.Data, &deleted) != nil || deleted.Count != 1 || len(deleted.Errors) != 0) {
				return nil, fmt.Errorf("dataset deletion not confirmed")
			}
		} else if string(result.Data) != "true" {
			return nil, fmt.Errorf("deletion not confirmed")
		}
	}
	return &SimpleResponse{Message: "success", Duration: response.Duration}, nil
}

func adminResultError(command string, data map[string]any, ordered bool) error {
	value, failed := data["error"]
	if !failed {
		return nil
	}
	notice, ok := value.(string)
	if strings.Contains(notice, "enterprise edition") {
		if strings.Contains(command, "key") {
			return &authError{message: "API key management is implemented in enterprise edition"}
		}
		if ordered {
			switch command {
			case "admin_show_tasks_summary":
				return fmt.Errorf("Show ingestion tasks summary requires the enterprise edition")
			case "admin_show_quota_summary":
				return fmt.Errorf("Show quota summary requires the enterprise edition")
			}
			return fmt.Errorf("%s requires the enterprise edition", command)
		}
	}
	if ordered {
		return fmt.Errorf("invalid statistics for %s", command)
	}
	if ok {
		return fmt.Errorf("%s", notice)
	}
	return nil
}

func HandleCommonDataResponse(resp *Response, command string) (ResponseIf, error) {
	if resp != nil && resp.StatusCode == 501 {
		return nil, fmt.Errorf("%s: not implemented in the open-source edition", command)
	}
	ordered := false
	switch command {
	case "admin_show_user_summary_command", "admin_show_users_summary_command", "admin_show_users_plan_command",
		"admin_show_data_summary", "admin_show_data_orphan", "admin_show_data_storage", "admin_show_data_index",
		"admin_show_tasks_summary", "admin_show_quota_summary":
		ordered = true
	}
	if err := checkResponse(command, resp, ordered || !strings.HasPrefix(command, "admin_")); err != nil {
		return nil, err
	}
	var result CommonDataResponse
	decoder := json.NewDecoder(bytes.NewReader(resp.Body))
	if ordered {
		decoder.UseNumber()
	}
	if err := decoder.Decode(&result); err != nil {
		return nil, err
	}
	if result.Data == nil {
		return nil, fmt.Errorf("missing data for %s", command)
	}
	if err := adminResultError(command, result.Data, ordered || !strings.HasPrefix(command, "admin_")); err != nil {
		return nil, err
	}
	result.Duration = resp.Duration
	if command == "admin_show_quota_summary" {
		for _, section := range quotaSections {
			raw, exists := result.Data[section.key]
			if !exists {
				continue
			}
			rows, ok := raw.([]any)
			if !ok {
				return nil, fmt.Errorf("invalid quota section")
			}
			for _, value := range rows {
				row, ok := value.(map[string]any)
				if !ok || len(row) == 0 || row["error"] != nil {
					return nil, fmt.Errorf("invalid quota row")
				}
			}
		}
		return &QuotaSummaryResponse{result}, nil
	}
	if ordered {
		if raw, ok := result.Data["_order"]; ok {
			order, ok := raw.([]any)
			if !ok {
				return nil, fmt.Errorf("invalid metric order")
			}
			for _, entry := range order {
				if name, ok := entry.(string); !ok || strings.TrimSpace(name) == "" {
					return nil, fmt.Errorf("invalid metric name")
				}
			}
		}
		return &OrderedCommonDataResponse{result}, nil
	}
	return &result, nil
}

func HandleCommonResponse(resp *Response, command string) (ResponseIf, error) {
	if resp != nil && resp.StatusCode == 501 {
		return nil, fmt.Errorf("%s: not implemented in the open-source edition", command)
	}
	if !strings.HasPrefix(command, "admin_") {
		result, err := decodeAPIRows(command, resp)
		if err != nil {
			return nil, err
		}
		return result, nil
	}
	ordered := command == "admin_list_users_condition_command" || command == "admin_list_user_ingestion_tasks"
	if err := checkResponse(command, resp, ordered || !strings.HasPrefix(command, "admin_")); err != nil {
		return nil, err
	}
	var result CommonResponse
	decoder := json.NewDecoder(bytes.NewReader(resp.Body))
	if ordered {
		decoder.UseNumber()
	}
	if err := decoder.Decode(&result); err != nil {
		return nil, err
	}
	if result.Data == nil {
		return nil, fmt.Errorf("missing data for %s", command)
	}
	for i, row := range result.Data {
		if err := adminResultError(command, row, ordered); err != nil {
			return nil, err
		}
		if !ordered {
			continue
		}
		if len(row) == 0 {
			return nil, fmt.Errorf("invalid user row")
		}
		if _, ok := row["_columns"]; ok && i == 0 {
			if _, _, valid := ExtractColumnsAndCleanData(result.Data[:1]); !valid {
				return nil, fmt.Errorf("invalid column order")
			}
		} else if ok && result.Data[0]["_columns"] == nil {
			return nil, fmt.Errorf("column order must start on the first row")
		}
	}
	result.Duration = resp.Duration
	if ordered {
		return &OrderedCommonResponse{result}, nil
	}
	return &result, nil
}

type QuotaSummaryResponse struct{ CommonDataResponse }

func (r *QuotaSummaryResponse) Type() string { return "quota_summary" }

var quotaSections = []struct {
	key, title string
	columns    []string
}{
	{"storage", "Storage", []string{"Plan", "Users", "Avg Used", "Limit", "Avg Usage"}},
	{"apps", "Apps", []string{"Plan", "Avg Used", "Limit", "Avg Usage"}},
	{"api", "API Requests", []string{"Plan", "Tokens", "Limit/min"}},
}

func (r *QuotaSummaryResponse) PrintOut() {
	if r.Code != 0 {
		r.CommonDataResponse.PrintOut()
		return
	}
	if r.outputFormat == OutputFormatJSON {
		data := make(map[string][]map[string]any, len(quotaSections))
		for _, section := range quotaSections {
			data[section.key] = r.metricDetails(section.key, section.columns)
		}
		raw, err := json.MarshalIndent(data, "", "  ")
		if err != nil {
			fmt.Println("Invalid quota summary")
			return
		}
		fmt.Println(string(raw))
		return
	}
	for i, section := range quotaSections {
		if i > 0 {
			fmt.Println()
		}
		fmt.Printf("--- %s ---\n", section.title)
		rows := r.metricDetails(section.key, section.columns)
		if len(rows) == 0 {
			fmt.Println("No data")
			continue
		}
		PrintTableSimpleByFormatWithOrder(rows, section.columns, r.outputFormat)
	}
}

// ChatCompletionsResponse represents the MultiRAG-internal response from
// POST /api/v1/chat/completions (non-OpenAI format).
//
// JSON shape:
//
//	{"code":0,"data":{"answer":"...","reference":...},"message":""}
type ChatCompletionsResponse struct {
	Code         int                 `json:"code"`
	Data         *chatCompletionData `json:"data"`
	Message      string              `json:"message"`
	Duration     float64             `json:"-"`
	OutputFormat OutputFormat        `json:"-"`
	// raw HTTP body for "raw" output.
	raw []byte
}

type chatCompletionData struct {
	StartToThink bool `json:"start_to_think,omitempty"`
	EndToThink   bool `json:"end_to_think,omitempty"`
	Final        bool `json:"final,omitempty"`

	Answer    string          `json:"answer"`
	Reference json.RawMessage `json:"reference,omitempty"`
	ID        string          `json:"id,omitempty"`
	SessionID string          `json:"session_id,omitempty"`
	ChatID    string          `json:"chat_id,omitempty"`
}

func (r *ChatCompletionsResponse) Type() string                   { return "chat_completions" }
func (r *ChatCompletionsResponse) TimeCost() float64              { return r.Duration }
func (r *ChatCompletionsResponse) SetOutputFormat(f OutputFormat) { r.OutputFormat = f }

func (r *ChatCompletionsResponse) PrintOut() {
	if (r.OutputFormat == OutputFormatJSON || r.OutputFormat == "raw") && r.raw != nil {
		fmt.Println(string(r.raw))
		return
	}
	if r.Code != 0 {
		fmt.Println("ERROR")
		fmt.Printf("%d, %s\n", r.Code, r.Message)
		return
	}
	if r.Data == nil {
		fmt.Println("(no data)")
		return
	}
	if r.Data.Answer != "" {
		fmt.Printf("Answer: %s\n", r.Data.Answer)
	}
	if r.Data.SessionID != "" {
		fmt.Printf("Session: %s\n", r.Data.SessionID)
	}
	if len(r.Data.Reference) > 0 {
		printReferenceChunks(r.Data.Reference)
	}
	fmt.Printf("Time: %f\n", r.Duration)
}
