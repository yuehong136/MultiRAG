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

// Universe A delegation wrappers. Canvas-facing components that
// delegate to their corresponding Universe B eino tool
// implementations. The delegation pattern keeps the canvas
// scheduler's Component contract thin and the eino tool's
// InvokableRun interface as the actual implementation seam.
//
// Primary registration: TavilySearch, Retrieval (incl. the
// Python-typo SearchMyDataset alias), and ExeSQL all delegate to
// the real Universe B tools. fixture_stubs.go's init() wires the
// registry to these wrappers; the legacy stub-only path is
// preserved as NewRetrievalStub / NewExeSQLStub for unit tests
// that want to assert the "no service wired" state directly.
package component

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"multirag/internal/agent/runtime"
	"multirag/internal/dao"
	"os"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"

	einotool "github.com/cloudwego/eino/components/tool"

	agenttool "multirag/internal/agent/tool"

	"go.uber.org/zap"
	"gorm.io/gorm"
	"multirag/internal/common"
)

// tavilySearchComponent delegates to internal/agent/tool/TavilyTool.
// The underlying tool makes a real HTTP call; the wrapper is the
// canvas-facing surface.
type tavilySearchComponent struct {
	inner  *agenttool.TavilyTool
	apiKey string
}

func newTavilySearchComponent(params map[string]any) (Component, error) {
	return &tavilySearchComponent{
		inner:  agenttool.NewTavilyTool(),
		apiKey: stringParam(params["api_key"]),
	}, nil
}

func (c *tavilySearchComponent) Name() string { return "TavilySearch" }

func (c *tavilySearchComponent) Inputs() map[string]string {
	return map[string]string{
		"query":        "Search query.",
		"api_key":      "Optional override for this request.",
		"max_results":  "Maximum results to return (default 6).",
		"search_depth": "\"basic\" (default) or \"advanced\".",
	}
}

func (c *tavilySearchComponent) Outputs() map[string]string {
	return map[string]string{
		"formalized_content": "Rendered search results for downstream LLM prompts.",
		"json":               "Raw result list (url, title, content, score).",
		"results":            "Raw search results for existing callers.",
	}
}

func (c *tavilySearchComponent) GetInputForm() map[string]any {
	return map[string]any{
		"query": map[string]any{
			"name": "Query",
			"type": "line",
		},
	}
}

func (c *tavilySearchComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	inputs = toolInputs(inputs)
	if c.apiKey != "" && strings.TrimSpace(stringParam(inputs["api_key"])) == "" {
		inputs["api_key"] = c.apiKey
	}
	if strings.TrimSpace(stringParam(inputs["query"])) == "" {
		return map[string]any{"formalized_content": "", "json": []any{}}, nil
	}
	argsJSON, err := json.Marshal(inputs)
	if err != nil {
		return nil, err
	}
	out, err := c.inner.InvokableRun(ctx, string(argsJSON))
	if err != nil {
		return nil, fmt.Errorf("canvas: TavilySearch: %w", err)
	}
	env, err := parseToolEnvelope(out)
	if err != nil {
		return nil, err
	}
	results, ok := env["results"].([]any)
	if !ok {
		return nil, fmt.Errorf("canvas: TavilySearch: missing results list")
	}
	return map[string]any{"formalized_content": renderTavilySearchResults(results), "results": results, "json": results}, nil
}

func (c *tavilySearchComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	out, err := c.Invoke(ctx, inputs)
	if err != nil {
		return nil, err
	}
	ch := make(chan map[string]any, 1)
	ch <- out
	close(ch)
	return ch, nil
}

// tavilyExtractComponent delegates to internal/agent/tool/TavilyExtractTool.
type tavilyExtractComponent struct {
	inner  *agenttool.TavilyExtractTool
	apiKey string
}

func newTavilyExtractComponent(params map[string]any) (Component, error) {
	return &tavilyExtractComponent{
		inner:  agenttool.NewTavilyExtractTool(),
		apiKey: stringParam(params["api_key"]),
	}, nil
}

func (c *tavilyExtractComponent) Name() string { return "TavilyExtract" }

func (c *tavilyExtractComponent) Inputs() map[string]string {
	return map[string]string{
		"urls":          "URLs to extract content from. Accepts a comma-separated string or array.",
		"api_key":       "Optional override for this request.",
		"extract_depth": "\"basic\" (default) or \"advanced\".",
		"format":        "\"markdown\" (default) or \"text\".",
	}
}

func (c *tavilyExtractComponent) GetInputForm() map[string]any {
	return map[string]any{
		"urls": map[string]any{
			"name": "URLs",
			"type": "line",
		},
	}
}

func (c *tavilyExtractComponent) Outputs() map[string]string {
	return map[string]string{
		"json": "Raw Tavily Extract results.",
	}
}

func (c *tavilyExtractComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	inputs = toolInputs(inputs)
	if c.apiKey != "" && strings.TrimSpace(stringParam(inputs["api_key"])) == "" {
		inputs["api_key"] = c.apiKey
	}

	argsJSON, err := json.Marshal(inputs)
	if err != nil {
		return nil, err
	}
	out, err := c.inner.InvokableRun(ctx, string(argsJSON))
	if err != nil {
		return nil, fmt.Errorf("canvas: TavilyExtract: %w", err)
	}
	env, err := parseToolEnvelope(out)
	if err != nil {
		return nil, err
	}
	results, ok := env["results"].([]any)
	if !ok {
		return nil, fmt.Errorf("canvas: TavilyExtract: missing results list")
	}
	return map[string]any{"json": results}, nil
}

func (c *tavilyExtractComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	out, err := c.Invoke(ctx, inputs)
	if err != nil {
		return nil, err
	}
	ch := make(chan map[string]any, 1)
	ch <- out
	close(ch)
	return ch, nil
}

func renderTavilySearchResults(results []any) string {
	if len(results) == 0 {
		return ""
	}
	blocks := make([]string, 0, len(results))
	for _, item := range results {
		m, ok := item.(map[string]any)
		if !ok {
			continue
		}
		title := strings.TrimSpace(fmt.Sprint(m["title"]))
		url := strings.TrimSpace(fmt.Sprint(m["url"]))
		content := strings.TrimSpace(fmt.Sprint(m["raw_content"]))
		if content == "" || content == "<nil>" {
			content = strings.TrimSpace(fmt.Sprint(m["content"]))
		}
		if content == "" || content == "<nil>" {
			continue
		}
		lines := []string{}
		if title != "" && title != "<nil>" {
			lines = append(lines, fmt.Sprintf("Title: %s", title))
		}
		if url != "" && url != "<nil>" {
			lines = append(lines, fmt.Sprintf("URL: %s", url))
		}
		lines = append(lines, content)
		blocks = append(blocks, strings.Join(lines, "\n"))
	}
	return strings.Join(blocks, "\n\n")
}

// retrievalParams mirrors the Python RetrievalParam shape: the
// values the canvas node declares at build time, applied as
// defaults to the per-invocation RetrievalRequest. The fields are
// the same the Python agent/component/retrieval.py exposes.
type retrievalParams struct {
	KbIDs                    []string
	TopN                     int
	TopK                     int
	SimilarityThreshold      float64
	KeywordsSimilarityWeight float64
	RerankID                 string
	EmptyResponse            string
}

// parseRetrievalParams reads the v1 DSL node params for Retrieval.
// Unknown keys are ignored; nil/empty/missing-key inputs yield a
// zero-value retrievalParams which the tool layer treats as
// "default everything". This matches Python's
// component.retrieval.RetrievalParam.__init__ tolerance.
func parseRetrievalParams(params map[string]any) retrievalParams {
	out := retrievalParams{
		EmptyResponse: "Sorry, no relevant content was found in the knowledge base.",
	}
	if params == nil {
		return out
	}
	if v, ok := params["kb_ids"].([]any); ok {
		for _, x := range v {
			if s, ok := x.(string); ok {
				out.KbIDs = append(out.KbIDs, s)
			}
		}
	}
	if v, ok := params["kb_ids"].([]string); ok {
		out.KbIDs = append(out.KbIDs, v...)
	}
	if v, ok := params["top_n"]; ok {
		out.TopN = toIntParam(v)
	}
	if v, ok := params["top_k"]; ok {
		out.TopK = toIntParam(v)
	}
	if v, ok := params["similarity_threshold"]; ok {
		out.SimilarityThreshold = toFloatParam(v)
	}
	if v, ok := params["keywords_similarity_weight"]; ok {
		out.KeywordsSimilarityWeight = toFloatParam(v)
	}
	if v, ok := params["rerank_id"].(string); ok {
		out.RerankID = v
	}
	if v, ok := params["empty_response"].(string); ok {
		out.EmptyResponse = v
	}
	return out
}

// retrievalComponent delegates to internal/agent/tool/RetrievalTool.
// The wrapper captures the v1 DSL node params (kb_ids, top_n,
// top_k, similarity_threshold, keywords_similarity_weight,
// rerank_id, empty_response) at build time and applies them as
// defaults to each invocation. Per-call inputs override the
// defaults.
type retrievalComponent struct {
	inner  *agenttool.RetrievalTool
	params retrievalParams
}

func newRetrievalComponent(params map[string]any) (Component, error) {
	return &retrievalComponent{
		inner:  agenttool.NewRetrievalTool(),
		params: parseRetrievalParams(params),
	}, nil
}

func (c *retrievalComponent) Name() string { return "Retrieval" }

func (c *retrievalComponent) Inputs() map[string]string {
	return map[string]string{
		"query":       "Natural-language search query.",
		"dataset_ids": "Optional list of dataset IDs to restrict the search to (overrides node-level kb_ids).",
		"top_n":       "Maximum chunks to return (default 8, overrides node-level top_n).",
		"use_kg":      "GraphRAG toggle (returns ErrKGRetrievalServiceMissing until a kg adapter is registered).",
	}
}

func (c *retrievalComponent) Outputs() map[string]string {
	return map[string]string{
		"formalized_content": "Rendered chunks for downstream LLM prompts.",
		"chunks":             "Raw chunk payloads (id, document_id, content, score).",
	}
}

func (c *retrievalComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	merged := c.applyDefaults(inputs)
	normalizeLegacyRetrievalInputs(ctx, merged)
	argsJSON, err := json.Marshal(toolInputs(merged))
	if err != nil {
		return nil, err
	}
	out, err := c.inner.InvokableRun(ctx, string(argsJSON))
	if err != nil {
		return nil, fmt.Errorf("canvas: Retrieval: %w", err)
	}
	return parseToolEnvelope(out)
}

func (c *retrievalComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	out, err := c.Invoke(ctx, inputs)
	if err != nil {
		return nil, err
	}
	ch := make(chan map[string]any, 1)
	ch <- out
	close(ch)
	return ch, nil
}

// applyDefaults folds the node-level params into the per-call
// input map. Per-call values always win; node-level values fill
// the gaps. This mirrors Python's RetrievalParam semantics where
// the canvas DSL declares the defaults and the runtime input
// overrides them.
//
// v1 → tool field name: the wrapper writes node-level kb_ids
// (the v1 DSL / Python surface) but the tool's retrievalArgs
// JSON struct only declares `dataset_ids`. Passing kb_ids
// through unchanged would silently drop the filter (the tool's
// json.Unmarshal would never see the key). To avoid that
// regression, we normalise the merged map here: any `kb_ids`
// present (whether from defaults or inputs) is copied into
// `dataset_ids` (unless dataset_ids is already set), and the
// stale `kb_ids` key is removed so the marshalled payload to
// the tool carries exactly one canonical name.
func (c *retrievalComponent) applyDefaults(inputs map[string]any) map[string]any {
	out := make(map[string]any, len(inputs)+8)
	for k, v := range inputs {
		out[k] = v
	}
	if _, ok := out["kb_ids"]; !ok && len(c.params.KbIDs) > 0 {
		ids := make([]any, len(c.params.KbIDs))
		for i, s := range c.params.KbIDs {
			ids[i] = s
		}
		out["kb_ids"] = ids
	}
	if _, ok := out["top_n"]; !ok && c.params.TopN > 0 {
		out["top_n"] = c.params.TopN
	}
	if _, ok := out["top_k"]; !ok && c.params.TopK > 0 {
		out["top_k"] = c.params.TopK
	}
	if _, ok := out["similarity_threshold"]; !ok && c.params.SimilarityThreshold > 0 {
		out["similarity_threshold"] = c.params.SimilarityThreshold
	}
	if _, ok := out["keywords_similarity_weight"]; !ok && c.params.KeywordsSimilarityWeight > 0 {
		out["keywords_similarity_weight"] = c.params.KeywordsSimilarityWeight
	}
	if _, ok := out["rerank_id"]; !ok && c.params.RerankID != "" {
		out["rerank_id"] = c.params.RerankID
	}
	if _, ok := out["empty_response"]; !ok && c.params.EmptyResponse != "" {
		out["empty_response"] = c.params.EmptyResponse
	}
	// Translate v1 DSL name `kb_ids` to the tool's expected
	// name `dataset_ids`. dataset_ids already-set wins; kb_ids
	// is consumed and removed so the marshalled JSON carries a
	// single canonical key. Without this step, the tool's
	// retrievalArgs.DatasetIDs would be empty even when the
	// caller supplied kb_ids at build or call time.
	if kbIDs, ok := out["kb_ids"]; ok {
		if _, hasDatasetIDs := out["dataset_ids"]; !hasDatasetIDs {
			out["dataset_ids"] = kbIDs
		}
		delete(out, "kb_ids")
	}
	return out
}

// The same decoder validates tool registrations and saved Canvas nodes.
// Only a runtime SQL argument can replace the saved statement.
func newExeSQLComponent(params map[string]any) (Component, error) {
	toolParams := translateExeSQLParamsToToolShape(params)
	conn, err := agenttool.NewExeSQLConnParams(toolParams)
	if err != nil {
		return nil, fmt.Errorf("canvas: ExeSQL: %w", err)
	}
	return &exesqlComponent{inner: agenttool.NewExeSQLTool(conn), sql: conn.SQL}, nil
}

// Preserve the saved connection settings, dropping editor-only input/output
// declarations. Unknown tool options are still rejected by the decoder.
func translateExeSQLParamsToToolShape(v1Params map[string]any) map[string]any {
	out := make(map[string]any, len(v1Params)+2)
	for k, v := range v1Params {
		if k != "inputs" && k != "outputs" {
			out[k] = v
		}
	}
	if _, ok := out["db_type"]; !ok {
		out["db_type"] = "mysql"
	}
	// top_n: v1's row-limit param. Map to max_records (the tool's
	// equivalent). If both keys are present, max_records wins — the
	// tool's name is the canonical one.
	if v, ok := out["top_n"]; ok {
		if _, hasMaxRecords := out["max_records"]; !hasMaxRecords {
			out["max_records"] = v
		}
		delete(out, "top_n")
	}
	return out
}

type exeSQLInvoker interface {
	InvokableRun(ctx context.Context, argsJSON string, opts ...einotool.Option) (string, error)
}

type exesqlComponent struct {
	inner exeSQLInvoker
	sql   string
}

func (c *exesqlComponent) Name() string { return "ExeSQL" }

func (c *exesqlComponent) Inputs() map[string]string {
	return map[string]string{
		"sql": "SQL statement to execute (SELECT-only; DML/DDL rejected).",
	}
}

func (c *exesqlComponent) GetInputForm() map[string]any {
	return map[string]any{
		"sql": map[string]any{
			"name": "SQL",
			"type": "line",
		},
	}
}

func (c *exesqlComponent) Outputs() map[string]string {
	return map[string]string{
		"formalized_content": "SQL result rendered as Markdown.",
		"json":               "Raw SQL statement results.",
	}
}

func (c *exesqlComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	sqlText := c.sql
	if value, ok := inputs["sql"].(string); ok && strings.TrimSpace(value) != "" {
		sqlText = value
	}
	if runtime.VarRefPattern.MatchString(sqlText) {
		state, _, stateErr := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
		if stateErr != nil || state == nil {
			return exeSQLFailure("ExeSQL template requires canvas state"), nil
		}
		resolved, resolveErr := runtime.ResolveTemplate(sqlText, state)
		if resolveErr != nil {
			return exeSQLFailure(resolveErr.Error()), nil
		}
		sqlText = resolved
	}

	argsJSON, err := json.Marshal(map[string]any{"sql": sqlText})
	if err != nil {
		return nil, fmt.Errorf("canvas: ExeSQL: encode SQL: %w", err)
	}
	out, invokeErr := c.inner.InvokableRun(ctx, string(argsJSON))
	decoded, err := parseToolEnvelope(out)
	if err != nil {
		if invokeErr != nil {
			return nil, fmt.Errorf("canvas: ExeSQL: %w", invokeErr)
		}
		return nil, err
	}
	if msg, ok := decoded["_ERROR"].(string); ok && msg != "" {
		return exeSQLFailure(msg), nil
	}
	if invokeErr != nil {
		return exeSQLFailure(invokeErr.Error()), nil
	}
	return formatExeSQLCanvasOutput(decoded)
}

func exeSQLFailure(message string) map[string]any {
	return map[string]any{"formalized_content": "", "json": []any{}, "_ERROR": message}
}

func formatExeSQLCanvasOutput(decoded map[string]any) (map[string]any, error) {
	rows, ok := decoded["rows"].([]any)
	if !ok {
		return nil, fmt.Errorf("canvas: ExeSQL: missing rows")
	}
	for _, value := range rows {
		if _, ok := value.(map[string]any); !ok {
			return nil, fmt.Errorf("canvas: ExeSQL: invalid row")
		}
	}
	// Rows named "content" are ordinary database values. Only the explicit
	// zero-row envelope signals an empty statement.
	if decoded["empty"] == true {
		rows = nil
	}
	jsonResult := []any{}
	rendered := []string{}
	addResult := func(columns, group []any) {
		if len(group) == 0 {
			const empty = "No record in the database!"
			jsonResult = append(jsonResult, map[string]any{"content": empty})
			rendered = append(rendered, empty)
			return
		}
		jsonResult = append(jsonResult, group)
		rendered = append(rendered, renderExeSQLMarkdown(columns, group))
	}
	if raw, ok := decoded["result_sets"]; ok {
		sets, valid := raw.([]any)
		if !valid || len(sets) == 0 {
			return nil, fmt.Errorf("canvas: ExeSQL: invalid result sets")
		}
		for _, item := range sets {
			set, _ := item.(map[string]any)
			columns, ok := set["columns"].([]any)
			count, _ := set["count"].(json.Number)
			n, err := count.Int64()
			if !ok || err != nil || n < 0 || n > int64(len(rows)) {
				return nil, fmt.Errorf("canvas: ExeSQL: invalid result boundary")
			}
			addResult(columns, rows[:n])
			rows = rows[n:]
		}
		if len(rows) != 0 {
			return nil, fmt.Errorf("canvas: ExeSQL: result count mismatch")
		}
	} else {
		columns, _ := decoded["columns"].([]any)
		addResult(columns, rows)
	}
	return map[string]any{
		"formalized_content": strings.Join(rendered, "\n\n"),
		"json":               jsonResult,
	}, nil
}

func renderExeSQLMarkdown(columns, rows []any) string {
	columnNames := make([]string, 0, len(columns))
	for _, column := range columns {
		columnNames = append(columnNames, fmt.Sprint(column))
	}
	if len(columnNames) == 0 {
		if first, ok := rows[0].(map[string]any); ok {
			for column := range first {
				columnNames = append(columnNames, column)
			}
			sort.Strings(columnNames)
		}
	}
	if len(columnNames) == 0 {
		return ""
	}
	var builder strings.Builder
	escape := strings.NewReplacer("|", "\\|", "\r\n", "<br>", "\n", "<br>", "\r", "<br>")
	headings := make([]string, len(columnNames))
	for i, col := range columnNames {
		headings[i] = escape.Replace(col)
	}
	fmt.Fprintf(&builder, "| %s |\n", strings.Join(headings, " | "))
	separators := make([]string, len(columnNames))
	for i := range separators {
		separators[i] = "---"
	}
	fmt.Fprintf(&builder, "| %s |\n", strings.Join(separators, " | "))
	for _, value := range rows {
		row := value.(map[string]any)
		cells := make([]string, len(columnNames))
		for i, column := range columnNames {
			if row[column] != nil {
				cells[i] = escape.Replace(fmt.Sprint(row[column]))
			}
		}
		fmt.Fprintf(&builder, "| %s |\n", strings.Join(cells, " | "))
	}
	return strings.TrimSuffix(builder.String(), "\n")
}

func (c *exesqlComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	out, err := c.Invoke(ctx, inputs)
	if err != nil {
		return nil, err
	}
	ch := make(chan map[string]any, 1)
	ch <- out
	close(ch)
	return ch, nil
}

// parseToolEnvelope decodes the JSON envelope returned by eino tool
// InvokableRun into a map[string]any. The result has whatever keys
// the tool's result type carries (rows/columns/chunks/etc.).
func parseToolEnvelope(raw string) (map[string]any, error) {
	var out map[string]any
	decoder := json.NewDecoder(strings.NewReader(raw))
	decoder.UseNumber()
	if err := decoder.Decode(&out); err != nil || out == nil || decoder.Decode(new(any)) != io.EOF {
		return nil, fmt.Errorf("Canvas tool returned an invalid response")
	}
	return out, nil
}

func toolInputs(inputs map[string]any) map[string]any {
	out := make(map[string]any, len(inputs))
	for key, value := range inputs {
		if key != "state" && !strings.HasPrefix(key, "__") {
			out[key] = value
		}
	}
	return out
}

// toIntParam coerces a node-param int value to int. JSON-decoded
// values come in as float64 when numeric, so we tolerate that
// case explicitly. Strings that parse as int also work.
// (Renamed from toInt to avoid colliding with
// list_operations.go's same-name helper.)
func toIntParam(v any) int {
	switch x := v.(type) {
	case json.Number:
		n, _ := x.Int64()
		return int(n)
	case int:
		return x
	case int64:
		return int(x)
	case float64:
		return int(x)
	case string:
		n, _ := strconv.Atoi(x)
		return n
	}
	return 0
}

// toFloatParam coerces a node-param float value to float64. Same
// JSON-float64 / numeric-string tolerance as toIntParam.
func toFloatParam(v any) float64 {
	switch x := v.(type) {
	case json.Number:
		n, _ := x.Float64()
		return n
	case float64:
		return x
	case int:
		return float64(x)
	case int64:
		return float64(x)
	case string:
		f, _ := strconv.ParseFloat(x, 64)
		return f
	}
	return 0
}

// yahooFinanceComponent exposes the quote tool as a workflow node.
type yahooFinanceComponent struct {
	inner     *agenttool.YahooFinanceTool
	stockCode string
}

func newYahooFinanceComponent(params map[string]any) (Component, error) {
	code, _ := params["stock_code"].(string)
	return &yahooFinanceComponent{inner: agenttool.NewYahooFinanceTool(), stockCode: code}, nil
}

func (c *yahooFinanceComponent) Name() string { return "YahooFinance" }

func (c *yahooFinanceComponent) Inputs() map[string]string {
	return map[string]string{"stock_code": "Stock symbol to look up."}
}

func (c *yahooFinanceComponent) Outputs() map[string]string {
	return map[string]string{"report": "Stock quote data (JSON)."}
}

func (c *yahooFinanceComponent) GetInputForm() map[string]any {
	return map[string]any{"stock_code": map[string]any{"type": "line", "name": "Stock code/Company name"}}
}

func (c *yahooFinanceComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	value, provided := inputs["stock_code"]
	if !provided {
		// The stock-market template binds stock_code to the bare sys.query.
		code := strings.TrimSpace(c.stockCode)
		ref := strings.Trim(code, "{}")
		if strings.HasPrefix(ref, "sys.") || strings.HasPrefix(ref, "env.") || strings.Contains(ref, "@") {
			state, _, err := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
			if err != nil || state == nil {
				return nil, fmt.Errorf("YahooFinance: stock_code reference unavailable")
			}
			value, err = state.GetVar(ref)
			if err != nil {
				return nil, fmt.Errorf("YahooFinance: stock_code: %w", err)
			}
		} else {
			value = code
		}
	}
	code, _ := value.(string)
	code = strings.TrimSpace(code)
	if code == "" {
		return map[string]any{"_ERROR": "stock_code is required"}, nil
	}
	args, err := json.Marshal(map[string][]string{"symbols": {code}})
	if err != nil {
		return nil, err
	}
	out, err := c.inner.InvokableRun(ctx, string(args))
	if err != nil {
		if out != "" {
			return parseToolEnvelope(out)
		}
		return nil, fmt.Errorf("YahooFinance: %w", err)
	}
	result, err := parseToolEnvelope(out)
	if err != nil {
		return nil, err
	}
	return map[string]any{"report": result["results"]}, nil
}

func (c *yahooFinanceComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	result, err := c.Invoke(ctx, inputs)
	if err != nil {
		return nil, err
	}
	ch := make(chan map[string]any, 1)
	ch <- result
	close(ch)
	return ch, nil
}

// wikipediaComponent delegates to internal/agent/tool/WikipediaTool.
// Python's canvas component is named "Wikipedia" and stores top_n/language
// on the node params while accepting query at runtime.
type wikipediaComponent struct {
	inner *agenttool.WikipediaTool
}

func newWikipediaComponent(params map[string]any) (Component, error) {
	topN := 10
	if _, ok := params["top_n"]; ok {
		topN, _ = intFrom(params, "top_n")
	}
	if topN <= 0 {
		return nil, fmt.Errorf("canvas: Wikipedia: top_n must be a positive integer")
	}
	language := "en"
	if v, ok := params["language"]; ok {
		language, _ = v.(string)
		language = strings.TrimSpace(language)
	}
	if !agenttool.WikipediaLanguageSupported(language) {
		return nil, fmt.Errorf("canvas: Wikipedia: unsupported language %q", language)
	}
	return &wikipediaComponent{inner: agenttool.NewWikipediaToolWithParams(nil, topN, language)}, nil
}

func (c *wikipediaComponent) Name() string { return "Wikipedia" }

func (c *wikipediaComponent) Inputs() map[string]string {
	return map[string]string{
		"query": "The search keyword to execute with wikipedia. The keyword MUST be a specific subject that can match the title.",
	}
}

func (c *wikipediaComponent) GetInputForm() map[string]any {
	return map[string]any{
		"query": map[string]any{
			"name": "Query",
			"type": "line",
		},
	}
}

func (c *wikipediaComponent) Outputs() map[string]string {
	return map[string]string{
		"formalized_content": "Rendered Wikipedia article summaries for downstream LLM prompts.",
		"json":               "Raw Wikipedia result list.",
	}
}

func (c *wikipediaComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	query := strings.TrimSpace(stringParam(inputs["query"]))
	if query == "" {
		return map[string]any{"formalized_content": "", "json": []any{}}, nil
	}
	argsJSON, _ := json.Marshal(map[string]any{"query": query})
	out, err := c.inner.InvokableRun(ctx, string(argsJSON))
	decoded, parseErr := parseToolEnvelope(out)
	if parseErr != nil {
		return nil, parseErr
	}
	if results, ok := decoded["results"]; ok {
		decoded["json"] = results
	}
	if err != nil {
		if len(decoded) > 0 {
			if _, ok := decoded["formalized_content"]; !ok {
				decoded["formalized_content"] = ""
			}
			if _, ok := decoded["json"]; !ok {
				decoded["json"] = []any{}
			}
			return decoded, nil
		}
		return nil, fmt.Errorf("canvas: Wikipedia: %w", err)
	}
	return decoded, nil
}

func (c *wikipediaComponent) Stream(_ context.Context, _ map[string]any) (<-chan map[string]any, error) {
	return nil, nil
}

type pubmedInvoker interface {
	InvokableRun(ctx context.Context, argsJSON string, opts ...einotool.Option) (string, error)
}

// pubMedComponent delegates to the PubMed tool. Its node parameters are
// consumed at construction time, leaving query as the sole runtime input.
type pubMedComponent struct {
	inner pubmedInvoker
}

func newPubMedComponent(params map[string]any) (Component, error) {
	toolParams := make(map[string]any, 2)
	for _, key := range []string{"top_n", "email"} {
		if value, ok := params[key]; ok {
			toolParams[key] = value
		}
	}
	inner, err := agenttool.BuildByName("pubmed", toolParams)
	if err != nil {
		return nil, err
	}
	invoker, ok := inner.(pubmedInvoker)
	if !ok {
		return nil, fmt.Errorf("PubMed: tool does not implement InvokableRun")
	}
	return newPubMedComponentWithInvoker(invoker), nil
}

func newPubMedComponentWithInvoker(inner pubmedInvoker) Component {
	return &pubMedComponent{inner: inner}
}

func (c *pubMedComponent) Name() string { return "PubMed" }

func (c *pubMedComponent) Inputs() map[string]string {
	return map[string]string{
		"query": "PubMed search query.",
	}
}

func (c *pubMedComponent) Outputs() map[string]string {
	return map[string]string{
		"formalized_content": "Rendered PubMed references for downstream LLM prompts.",
		"json":               "Raw PubMed result list.",
	}
}

func (c *pubMedComponent) GetInputForm() map[string]any {
	return map[string]any{
		"query": map[string]any{
			"name": "Query",
			"type": "line",
		},
	}
}

func (c *pubMedComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	query := strings.TrimSpace(stringParam(inputs["query"]))
	if query == "" {
		return map[string]any{"formalized_content": "", "json": []any{}}, nil
	}
	argsJSON, err := json.Marshal(map[string]any{"query": query})
	if err != nil {
		return nil, fmt.Errorf("canvas: PubMed: encode query: %w", err)
	}
	out, err := c.inner.InvokableRun(ctx, string(argsJSON))
	decoded, parseErr := parseToolEnvelope(out)
	if parseErr != nil {
		return nil, parseErr
	}
	results, ok := decoded["results"].([]any)
	if !ok && err == nil && decoded["_ERROR"] == nil {
		return nil, fmt.Errorf("canvas: PubMed: invalid results list")
	}
	if existing, _ := decoded["_ERROR"].(string); strings.TrimSpace(existing) != "" {
		return map[string]any{
			"formalized_content": "",
			"json":               results,
			"_ERROR":             existing,
		}, nil
	}
	if err != nil {
		return nil, fmt.Errorf("canvas: PubMed: %w", err)
	}
	return map[string]any{
		"formalized_content": renderPubMedResults(results),
		"json":               results,
	}, nil
}

func (c *pubMedComponent) Stream(_ context.Context, _ map[string]any) (<-chan map[string]any, error) {
	return nil, nil
}

func renderPubMedResults(results []any) string {
	if len(results) == 0 {
		return ""
	}
	blocks := make([]string, 0, len(results))
	for i, item := range results {
		result, ok := item.(map[string]any)
		if !ok {
			continue
		}
		content := strings.TrimSpace(stringParam(result["content"]))
		if content == "" {
			continue
		}
		lines := []string{fmt.Sprintf("ID: %d", i)}
		if title := strings.TrimSpace(stringParam(result["title"])); title != "" {
			lines = append(lines, "Title: "+title)
		}
		if link := strings.TrimSpace(stringParam(result["url"])); link != "" {
			lines = append(lines, "URL: "+link)
		}
		lines = append(lines, "Content:", content)
		blocks = append(blocks, strings.Join(lines, "\n"))
	}
	return strings.Join(blocks, "\n\n")
}

// arxivComponent delegates to internal/agent/tool/ArxivTool. Query is the
// runtime input; top_n and sort_by are validated node parameters.
type arxivComponent struct {
	inner *agenttool.ArxivTool
}

func newArxivComponent(params map[string]any) (Component, error) {
	topN := 12
	if v, ok := params["top_n"]; ok {
		topN = toIntParam(v)
		if f, ok := v.(float64); ok && float64(topN) != f {
			topN = 0
		}
	}
	if topN <= 0 {
		return nil, fmt.Errorf("canvas: ArXiv: top_n must be a positive integer")
	}
	sortBy := "submittedDate"
	if v, ok := params["sort_by"].(string); ok && strings.TrimSpace(v) != "" {
		sortBy = strings.TrimSpace(v)
	}
	if !agenttool.ArxivSortBySupported(sortBy) {
		return nil, fmt.Errorf("canvas: ArXiv: unsupported sort_by %q", sortBy)
	}
	return &arxivComponent{inner: agenttool.NewArxivToolWithParams(nil, topN, sortBy)}, nil
}

func (c *arxivComponent) Name() string { return "ArXiv" }

func (c *arxivComponent) Inputs() map[string]string {
	return map[string]string{
		"query": "Search query.",
	}
}

func (c *arxivComponent) Outputs() map[string]string {
	return map[string]string{
		"formalized_content": "Rendered arXiv papers for downstream LLM prompts.",
		"json":               "Raw arXiv paper list.",
	}
}

func (c *arxivComponent) GetInputForm() map[string]any {
	return map[string]any{
		"query": map[string]any{
			"name": "Query",
			"type": "line",
		},
	}
}

func (c *arxivComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	query := strings.TrimSpace(stringParam(inputs["query"]))
	if query == "" {
		return map[string]any{"formalized_content": "", "json": []any{}}, nil
	}
	argsJSON, _ := json.Marshal(map[string]any{"query": query})
	out, err := c.inner.InvokableRun(ctx, string(argsJSON))
	decoded, parseErr := parseToolEnvelope(out)
	if parseErr != nil {
		return nil, parseErr
	}
	if err != nil {
		if len(decoded) > 0 {
			return map[string]any{
				"formalized_content": "",
				"json":               []any{},
				"_ERROR":             decoded["_ERROR"],
			}, nil
		}
		return nil, fmt.Errorf("canvas: ArXiv: %w", err)
	}
	results, ok := decoded["results"].([]any)
	if !ok {
		return nil, fmt.Errorf("canvas: ArXiv: invalid results list")
	}
	if state, _, stateErr := runtime.GetStateFromContext[*runtime.CanvasState](ctx); stateErr == nil && state != nil {
		chunks, docs := buildWebSearchReferences(results, "summary", "pdf_url")
		state.SetRetrievalReferences(chunks, docs)
	}
	return map[string]any{
		"formalized_content": renderArxivResults(results),
		"json":               results,
	}, nil
}

func (c *arxivComponent) Stream(_ context.Context, _ map[string]any) (<-chan map[string]any, error) {
	return nil, nil
}

func renderArxivResults(results []any) string {
	if len(results) == 0 {
		return ""
	}
	blocks := make([]string, 0, len(results))
	for _, item := range results {
		paper, ok := item.(map[string]any)
		if !ok {
			continue
		}
		summary := strings.TrimSpace(stringParam(paper["summary"]))
		if summary == "" {
			continue
		}
		title := strings.TrimSpace(stringParam(paper["title"]))
		url := strings.TrimSpace(stringParam(paper["pdf_url"]))
		lines := make([]string, 0, 3)
		if title != "" {
			lines = append(lines, fmt.Sprintf("Title: %s", title))
		}
		if url != "" {
			lines = append(lines, fmt.Sprintf("URL: %s", url))
		}
		lines = append(lines, summary)
		blocks = append(blocks, strings.Join(lines, "\n"))
	}
	return strings.Join(blocks, "\n\n")
}

// Compile-time interface checks.
var (
	_ Component = (*wikipediaComponent)(nil)
	_ Component = (*arxivComponent)(nil)
	_ Component = (*pubMedComponent)(nil)
	_ Component = (*retrievalComponent)(nil)
	_ Component = (*googleScholarComponent)(nil)
	_ Component = (*duckDuckGoComponent)(nil)
	_ Component = (*googleComponent)(nil)
	_ Component = (*tavilySearchComponent)(nil)
	_ Component = (*exesqlComponent)(nil)
)

// Compile-time check that the eino InvokableTool methods we call
// are reachable (catches a future refactor that renames them).
var _ einotool.InvokableTool = (*agenttool.WikipediaTool)(nil)
var _ einotool.InvokableTool = (*agenttool.PubMedTool)(nil)
var _ einotool.InvokableTool = (*agenttool.TavilyTool)(nil)

func init() {
	Register("CodeExec", newCodeExecComponent)
	Register("Retrieval", newRetrievalComponent)
	Register("SearchMyDataset", newRetrievalComponent)
	Register("search_my_dataset", newRetrievalComponent)
	Register("search_my_dateset", newRetrievalComponent)
	Register("Google", newGoogleComponent)
	Register("DuckDuckGo", newDuckDuckGoComponent)
	Register("GoogleScholar", newGoogleScholarComponent)
	Register("TavilySearch", newTavilySearchComponent)
	Register("TavilyExtract", newTavilyExtractComponent)
	Register("ExeSQL", newExeSQLComponent)
	Register("YahooFinance", newYahooFinanceComponent)
}

type codeExecComponent struct {
	inner   *agenttool.CodeExecTool
	params  map[string]any
	outputs map[string]any
}

func newCodeExecComponent(params map[string]any) (Component, error) {
	outputs, _ := params["outputs"].(map[string]any)
	return &codeExecComponent{inner: agenttool.NewCodeExecTool(), params: maps.Clone(params), outputs: maps.Clone(outputs)}, nil
}

func (c *codeExecComponent) Name() string { return "CodeExec" }

func (c *codeExecComponent) Inputs() map[string]string {
	return map[string]string{
		"lang":      "Programming language: python/python3/javascript/nodejs.",
		"script":    "Code to execute. Should define main(...).",
		"arguments": "Arguments passed to main(...) as keyword args / object fields.",
		"timeout":   "Optional per-execution timeout in seconds.",
	}
}

func (c *codeExecComponent) GetInputForm() map[string]any {
	args, _ := c.params["arguments"].(map[string]any)
	return lineInputForm(slices.Collect(maps.Keys(args)))
}

func (c *codeExecComponent) Outputs() map[string]string {
	return map[string]string{
		"result":      "The main(...) return value rendered as the legacy CodeExec result field.",
		"content":     "Raw CodeExec tool content field.",
		"_ERROR":      "Execution or sandbox error message.",
		"actual_type": "Runtime type inferred by the sandbox bridge.",
		"stdout":      "Captured stdout.",
		"stderr":      "Captured stderr.",
		"exit_code":   "Process exit code.",
	}
}

func (c *codeExecComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	call := make(map[string]any)
	for _, key := range []string{"lang", "language", "script", "code", "timeout"} {
		if v, ok := c.params[key]; ok {
			call[key] = v
		}
	}
	if args, ok := c.params["arguments"].(map[string]any); ok {
		state, _, _ := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
		// Older direct callers only supply the scheduler snapshot.
		if snapshot, ok := inputs["state"].(map[string]map[string]any); ok && state == nil {
			state = runtime.NewCanvasState("", "")
			state.Outputs = snapshot
		}
		_, forwarded := inputs["__cpn_id__"]
		resolved := make(map[string]any, len(args))
		for key, value := range args {
			if direct, set := inputs[key]; set && !forwarded && key != "state" {
				resolved[key] = direct
			} else {
				resolved[key] = resolveCodeExecArgument(value, state)
			}
		}
		call["arguments"] = resolved
	}
	common.Debug("CodeExec wrapper invoke", zap.Int("params_keys", len(c.params)), zap.Int("inputs_keys", len(inputs)), zap.Int("merged_keys", len(call)), zap.Bool("has_arguments", call["arguments"] != nil))
	raw, err := json.Marshal(call)
	if err != nil {
		return nil, err
	}
	response, err := c.inner.InvokableRun(ctx, string(raw))
	if err != nil {
		return nil, fmt.Errorf("canvas: CodeExec: %w", err)
	}
	decoded, err := parseToolEnvelope(response)
	if err != nil {
		return nil, err
	}
	if c.outputs != nil {
		applyCodeExecBusinessOutputs(decoded, c.outputs)
	} else {
		decoded["result"] = resolveCodeExecBusinessResult(decoded)
	}
	if msg, _ := decoded["_ERROR"].(string); msg != "" {
		return decoded, fmt.Errorf("canvas: CodeExec: %s", msg)
	}
	return decoded, nil
}
func (c *codeExecComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	value, err := c.Invoke(ctx, inputs)
	if err != nil {
		return nil, err
	}
	ch := make(chan map[string]any, 1)
	ch <- value
	close(ch)
	return ch, nil
}
func applyCodeExecBusinessOutputs(decoded map[string]any, outputs map[string]any) {
	if decoded == nil {
		return
	}
	rawResult := resolveCodeExecBusinessResult(decoded)
	common.Debug("CodeExec wrapper", zap.Int("decoded_keys", len(decoded)), zap.Bool("has_raw_result", rawResult != nil), zap.Bool("has_content", decoded["content"] != nil), zap.Int("outputs_keys", len(outputs)))
	if existingErr, _ := decoded["_ERROR"].(string); strings.TrimSpace(existingErr) != "" {
		for name := range outputs {
			if isCodeExecSystemOutput(name) {
				continue
			}
			decoded[name] = nil
		}
		if _, ok := decoded["actual_type"]; !ok {
			decoded["actual_type"] = agenttool.InferCodeExecActualType(rawResult)
		}
		if _, ok := decoded["content"]; !ok {
			decoded["content"] = agenttool.RenderCodeExecCanonicalContent(rawResult)
		}
		return
	}
	contract, err := agenttool.BuildCodeExecContract(outputs, rawResult)
	if err != nil {
		for name := range outputs {
			if isCodeExecSystemOutput(name) {
				continue
			}
			decoded[name] = nil
		}
		decoded["actual_type"] = agenttool.InferCodeExecActualType(rawResult)
		decoded["_ERROR"] = err.Error()
		if _, ok := decoded["content"]; !ok {
			decoded["content"] = agenttool.RenderCodeExecCanonicalContent(rawResult)
		}
		return
	}

	decoded["_ERROR"] = ""
	decoded["actual_type"] = contract.ActualType
	decoded["content"] = contract.Content
	decoded[contract.BusinessOutput] = contract.Value
}

func resolveCodeExecBusinessResult(decoded map[string]any) any {
	if decoded == nil {
		return nil
	}
	if rawResult, ok := decoded["raw_result"]; ok {
		return rawResult
	}
	content, _ := decoded["content"].(string)
	content = strings.TrimSpace(content)
	if content == "" {
		return nil
	}
	var parsed any
	if err := json.Unmarshal([]byte(content), &parsed); err == nil {
		return parsed
	}
	return content
}

func isCodeExecSystemOutput(name string) bool {
	switch name {
	case "content", "actual_type", "attachments", "_ERROR", "_ARTIFACTS", "_ATTACHMENT_CONTENT", "raw_result", "_created_time", "_elapsed_time":
		return true
	default:
		return false
	}
}

// Only exact selectors are resolved. Preserve the original types and
// never interpret a value obtained from the canvas as another reference.
func resolveCodeExecArgument(value any, state *runtime.CanvasState) any {
	switch x := value.(type) {
	case map[string]any:
		result := make(map[string]any, len(x))
		for key, item := range x {
			result[key] = resolveCodeExecArgument(item, state)
		}
		return result
	case []any:
		result := make([]any, len(x))
		for i, item := range x {
			result[i] = resolveCodeExecArgument(item, state)
		}
		return result
	case string:
		ref := stripVarBraces(x)
		if wrapped := "{" + ref + "}"; state != nil && runtime.VarRefPattern.FindString(wrapped) == wrapped {
			if v, err := state.GetVar(ref); err == nil && v != nil {
				return v
			}
		}
	}
	return value
}

var legacyRetrievalQueryPattern = regexp.MustCompile(`(?s)^\s*UserFillUp:\s*(.*?)\s+Input\s+(.*?)\s*$`)

func normalizeLegacyRetrievalInputs(ctx context.Context, out map[string]any) {
	if normalizeStructuredRetrievalInputs(ctx, out) {
		return
	}
	rawQuery, _ := out["query"].(string)
	rawQuery = strings.TrimSpace(rawQuery)
	if rawQuery == "" {
		return
	}
	matches := legacyRetrievalQueryPattern.FindStringSubmatch(rawQuery)
	if len(matches) != 3 {
		return
	}
	kbName := strings.TrimSpace(matches[1])
	queryText := strings.TrimSpace(matches[2])
	if queryText != "" {
		out["query"] = queryText
	}
	if _, hasDatasetIDs := out["dataset_ids"]; hasDatasetIDs {
		return
	}
	if kbName == "" {
		return
	}
	if datasetID := resolveRetrievalDatasetID(ctx, kbName); datasetID != "" {
		out["dataset_ids"] = []string{datasetID}
	}
}

func normalizeStructuredRetrievalInputs(ctx context.Context, out map[string]any) bool {
	_, hasDatasetIDs := out["dataset_ids"]
	candidateMaps := []map[string]any{}
	if stateMap, ok := out["state"].(map[string]any); ok {
		if raw, ok := stateMap["UserFillUp:KBInput"].(map[string]any); ok {
			candidateMaps = append(candidateMaps, raw)
		}
	}
	candidateMaps = append(candidateMaps, out)

	consumed := false
	for _, candidate := range candidateMaps {
		kbName, _ := candidate["kb"].(string)
		queryText, _ := candidate["query"].(string)
		if kbName == "" && legacyRetrievalQueryPattern.MatchString(strings.TrimSpace(queryText)) {
			continue
		}
		if kbName == "" && queryText == "" {
			continue
		}
		consumed = true
		if queryText != "" {
			out["query"] = queryText
		}
		if kbName != "" && !hasDatasetIDs {
			if datasetID := resolveRetrievalDatasetID(ctx, strings.TrimSpace(kbName)); datasetID != "" {
				out["dataset_ids"] = []string{datasetID}
			}
		}
		if queryText != "" {
			return true
		}
		if kbName != "" && out["dataset_ids"] != nil {
			return true
		}
	}
	return consumed
}

func resolveRetrievalDatasetID(ctx context.Context, name string) string {
	if name == "" || dao.DB == nil {
		return ""
	}
	state, _, err := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
	if err != nil || state == nil {
		return ""
	}
	actor, _ := state.GetSys("user_id").(string)
	if actor == "" {
		return ""
	}
	kbDAO := dao.NewKnowledgebaseDAO()
	if kb, err := kbDAO.GetReadableByID(ctx, name, actor); err == nil {
		return kb.ID
	} else if !errors.Is(err, gorm.ErrRecordNotFound) {
		return ""
	}
	id, err := kbDAO.ReadableIDByName(ctx, name, actor)
	if err != nil {
		return ""
	}
	return id
}

// googleComponent wraps internal/agent/tool/GoogleTool for canvas execution and
// adapts the tool envelope to the Google component outputs.
type googleComponent struct {
	inner  *agenttool.GoogleTool
	params map[string]any
}

func newGoogleComponent(params map[string]any) (Component, error) {
	cloned := make(map[string]any, len(params))
	for k, v := range params {
		cloned[k] = v
	}
	return &googleComponent{inner: agenttool.NewGoogleTool(), params: cloned}, nil
}

func (c *googleComponent) Name() string { return "Google" }

func (c *googleComponent) Inputs() map[string]string {
	return map[string]string{
		"q":        "Search query.",
		"api_key":  "SerpApi API key.",
		"start":    "Result offset.",
		"num":      "Maximum number of results.",
		"country":  "Google country code.",
		"language": "Google language code.",
	}
}

func (c *googleComponent) GetInputForm() map[string]any {
	return agenttool.NewGoogleTool().InputForm()
}

func (c *googleComponent) Outputs() map[string]string {
	return map[string]string{
		"formalized_content": "Rendered search results for downstream LLM prompts.",
		"json":               "Raw Google organic result list.",
	}
}

func (c *googleComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	merged := make(map[string]any, len(c.params)+len(inputs)+2)
	for k, v := range c.params {
		merged[k] = v
	}
	for k, v := range toolInputs(inputs) {
		merged[k] = v
	}
	if _, ok := merged["q"]; !ok {
		if query, ok := merged["query"]; ok {
			merged["q"] = query
		}
	}
	if _, ok := merged["num"]; !ok {
		if maxResults, ok := merged["max_results"]; ok {
			merged["num"] = maxResults
		}
	}

	argsJSON, err := json.Marshal(merged)
	if err != nil {
		return nil, err
	}
	raw, err := c.inner.InvokableRun(ctx, string(argsJSON))
	if err != nil {
		return nil, fmt.Errorf("canvas: Google: %w", err)
	}
	decoded, err := parseToolEnvelope(raw)
	if err != nil {
		return nil, err
	}
	if msg, ok := decoded["_ERROR"].(string); ok && msg != "" {
		return nil, fmt.Errorf("canvas: Google: %s", msg)
	}
	results, ok := decoded["results"].([]any)
	if decoded["results"] == nil {
		results = []any{}
	} else if !ok {
		return nil, fmt.Errorf("canvas: Google: invalid results list")
	}
	return map[string]any{"formalized_content": renderGoogleResults(results), "json": results}, nil
}
func (c *googleComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	out, err := c.Invoke(ctx, inputs)
	if err != nil {
		return nil, err
	}
	ch := make(chan map[string]any, 1)
	ch <- out
	close(ch)
	return ch, nil
}

func renderGoogleResults(results []any) string {
	if len(results) == 0 {
		return ""
	}
	blocks := make([]string, 0, len(results))
	for _, item := range results {
		m, ok := item.(map[string]any)
		if !ok {
			continue
		}
		title := strings.TrimSpace(stringParam(m["title"]))
		link := strings.TrimSpace(stringParam(m["link"]))
		content := strings.TrimSpace(stringParam(m["snippet"]))
		if content == "" {
			content = strings.TrimSpace(googleAboutDescription(m["about_this_result"]))
		}
		if content == "" {
			continue
		}
		lines := []string{}
		if title != "" {
			lines = append(lines, "Title: "+title)
		}
		if link != "" {
			lines = append(lines, "URL: "+link)
		}
		lines = append(lines, "Content: "+content)
		blocks = append(blocks, strings.Join(lines, "\n"))
	}
	return strings.Join(blocks, "\n\n")
}

func googleAboutDescription(v any) string {
	about, ok := v.(map[string]any)
	if !ok {
		return ""
	}
	source, ok := about["source"].(map[string]any)
	if !ok {
		return ""
	}
	return stringParam(source["description"])
}

type keenableInvoker interface {
	InvokableRun(ctx context.Context, argsJSON string, opts ...einotool.Option) (string, error)
}

type keenableSearchComponent struct {
	inner             keenableInvoker
	query, site, mode string
	topN              int
}

func newKeenableSearchComponent(params map[string]any) (Component, error) {
	key, _ := params["api_key"].(string)
	if use, ok := params["use_server_key"].(bool); ok && use {
		key = strings.TrimSpace(os.Getenv("KEENABLE_API_KEY"))
		if key == "" {
			return nil, errors.New("Keenable server API key is not configured")
		}
	} else if _, present := params["use_server_key"]; present && !ok {
		return nil, errors.New("invalid Keenable credential setting")
	}
	if _, present := params["top_n"]; present && toIntParam(params["top_n"]) <= 0 {
		return nil, errors.New("Keenable top_n must be positive")
	}
	switch strings.TrimSpace(stringParam(params["mode"])) {
	case "realtime":
		if strings.TrimSpace(key) == "" {
			return nil, errors.New("Keenable realtime mode requires an API key")
		}
	case "", "pro":
	default:
		return nil, errors.New("Keenable mode must be pro or realtime")
	}
	return newKeenableSearchComponentWithInvoker(agenttool.NewKeenableToolWithAPIKey(nil, key), params), nil
}

func newKeenableSearchComponentWithInvoker(inner keenableInvoker, params map[string]any) Component {
	if inner == nil {
		inner = agenttool.NewKeenableTool()
	}
	mode := strings.TrimSpace(stringParam(params["mode"]))
	if mode == "" {
		mode = "pro"
	}
	topN := toIntParam(params["top_n"])
	if topN <= 0 {
		topN = 10
	}
	return &keenableSearchComponent{
		inner: inner,
		query: stringParam(params["query"]),
		mode:  mode,
		topN:  topN,
		site:  stringParam(params["site"]),
	}
}

func (c *keenableSearchComponent) Name() string { return "KeenableSearch" }

func (c *keenableSearchComponent) Inputs() map[string]string {
	return map[string]string{"query": "Search query.", "site": "Optional single-domain filter."}
}

func (c *keenableSearchComponent) GetInputForm() map[string]any {
	return agenttool.NewKeenableTool().GetInputForm()
}

func (c *keenableSearchComponent) Outputs() map[string]string {
	return map[string]string{
		"formalized_content": "Rendered search results for downstream LLM prompts.",
		"json":               "Raw Keenable result list.",
	}
}

func (c *keenableSearchComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	// Only saved node parameters may select credentials, mode and result limits.
	query, supplied := inputs["query"].(string)
	if !supplied {
		query = strings.TrimSpace(c.query)
		// The Web variable picker stores bare sys.query and node@field
		// values. A query supplied at runtime is ordinary search text.
		if candidate := "{" + query + "}"; runtime.VarRefPattern.FindString(candidate) == candidate {
			query = candidate
		}
	}
	site := c.site
	if strings.TrimSpace(site) == "" {
		site = stringParam(inputs["site"])
	}
	state, _, stateErr := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
	for _, value := range []*string{&query, &site} {
		if runtime.VarRefPattern.MatchString(*value) {
			if stateErr != nil || state == nil {
				return nil, errors.New("Keenable template requires canvas state")
			}
			resolved, err := runtime.ResolveTemplate(*value, state)
			if err != nil {
				return nil, err
			}
			*value = resolved
		}
		*value = strings.TrimSpace(*value)
	}
	if query == "" {
		return map[string]any{"formalized_content": "", "json": []any{}}, nil
	}
	args := map[string]any{"query": query, "mode": c.mode, "top_n": c.topN}
	if site != "" {
		args["site"] = site
	}
	argsJSON, err := json.Marshal(args)
	if err != nil {
		return nil, err
	}
	out, err := c.inner.InvokableRun(ctx, string(argsJSON))
	if err != nil {
		return nil, fmt.Errorf("canvas: KeenableSearch: %w", err)
	}
	decoded, err := parseToolEnvelope(out)
	if err != nil {
		return nil, err
	}
	if message := strings.TrimSpace(stringParam(decoded["_ERROR"])); message != "" {
		return nil, fmt.Errorf("canvas: KeenableSearch: %s", message)
	}
	results, ok := decoded["results"].([]any)
	if !ok {
		return nil, errors.New("canvas: KeenableSearch: invalid results list")
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	chunks, docAggs := buildKeenableReferences(results)
	if stateErr == nil && state != nil {
		state.SetRetrievalReferences(chunks, docAggs)
	}
	return map[string]any{
		"formalized_content": renderKeenableReferences(chunks),
		"json":               results,
	}, nil
}

func (c *keenableSearchComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	out, err := c.Invoke(ctx, inputs)
	if err != nil {
		return nil, err
	}
	ch := make(chan map[string]any, 1)
	ch <- out
	close(ch)
	return ch, nil
}

func buildKeenableReferences(results []any) ([]map[string]any, []map[string]any) {
	chunks := make([]map[string]any, 0, len(results))
	docAggs := make([]map[string]any, 0, len(results))
	for _, item := range results {
		m, ok := item.(map[string]any)
		if !ok {
			continue
		}
		content := strings.TrimSpace(stringParam(m["snippet"]))
		if content == "" {
			content = stringParam(m["description"])
		}
		content = truncateRunes(strings.Join(strings.Fields(content), " "), 10000)
		if content == "" {
			continue
		}
		documentID := strconv.FormatInt(githubHashInt(content, 100000000), 10)
		title := keenableValueString(m["title"])
		url := keenableValueString(m["url"])
		displayID := strconv.FormatInt(githubHashInt(documentID, 500), 10)
		chunks = append(chunks, map[string]any{
			"id":            displayID,
			"chunk_id":      documentID,
			"content":       content,
			"doc_id":        documentID,
			"document_id":   documentID,
			"docnm_kwd":     title,
			"document_name": title,
			"similarity":    1,
			"score":         1,
			"url":           url,
		})
		docAggs = append(docAggs, map[string]any{
			"doc_name": title,
			"doc_id":   documentID,
			"count":    1,
			"url":      url,
		})
	}
	return chunks, docAggs
}

func renderKeenableReferences(chunks []map[string]any) string {
	if len(chunks) == 0 {
		return ""
	}
	blocks := make([]string, 0, len(chunks))
	for _, chunk := range chunks {
		blocks = append(blocks, strings.Join([]string{
			"\nID: " + keenableValueString(chunk["id"]),
			"├── Title: " + keenableValueString(chunk["docnm_kwd"]),
			"├── URL: " + keenableValueString(chunk["url"]),
			"└── Content:\n" + keenableValueString(chunk["content"]),
		}, "\n"))
	}
	return strings.Join(blocks, "\n")
}

func keenableValueString(value any) string {
	if value == nil {
		return "None"
	}
	return strings.TrimSpace(fmt.Sprint(value))
}

type duckDuckGoInvoker interface {
	InvokableRun(ctx context.Context, argsJSON string, opts ...einotool.Option) (string, error)
}

// duckDuckGoComponent delegates to internal/agent/tool/DuckDuckGoTool.
type duckDuckGoComponent struct {
	inner  duckDuckGoInvoker
	params map[string]any
}

func newDuckDuckGoComponent(params map[string]any) (Component, error) {
	return &duckDuckGoComponent{inner: agenttool.NewDuckDuckGoTool(), params: maps.Clone(params)}, nil
}

func newDuckDuckGoComponentWithInvoker(inner duckDuckGoInvoker) Component {
	return &duckDuckGoComponent{inner: inner}
}

func (c *duckDuckGoComponent) Name() string { return "DuckDuckGo" }

func (c *duckDuckGoComponent) Inputs() map[string]string {
	return map[string]string{
		"query":   "Search query.",
		"channel": "Search channel: general or news.",
		"top_n":   "Maximum number of results.",
	}
}

func (c *duckDuckGoComponent) GetInputForm() map[string]any {
	return agenttool.NewDuckDuckGoTool().InputForm()
}

func (c *duckDuckGoComponent) Outputs() map[string]string {
	return map[string]string{
		"formalized_content": "Rendered search results for downstream LLM prompts.",
		"json":               "Raw result list.",
	}
}

func (c *duckDuckGoComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	merged := make(map[string]any, len(c.params)+len(inputs))
	maps.Copy(merged, c.params)
	maps.Copy(merged, inputs)
	inputs = merged
	query := strings.TrimSpace(stringParam(inputs["query"]))
	if query == "" {
		return map[string]any{"formalized_content": "", "json": []any{}}, nil
	}
	args := map[string]any{
		"query": query,
	}
	if channel := strings.TrimSpace(stringParam(inputs["channel"])); channel != "" {
		args["channel"] = channel
	}
	if topN := toIntParam(inputs["top_n"]); topN > 0 {
		args["top_n"] = topN
	}

	argsJSON, err := json.Marshal(args)
	if err != nil {
		return nil, err
	}
	raw, err := c.inner.InvokableRun(ctx, string(argsJSON))
	if err != nil {
		return nil, fmt.Errorf("canvas: DuckDuckGo: %w", err)
	}
	decoded, err := parseToolEnvelope(raw)
	if err != nil {
		return nil, err
	}
	if msg, ok := decoded["_ERROR"].(string); ok && msg != "" {
		return nil, fmt.Errorf("canvas: DuckDuckGo: %s", msg)
	}
	results, ok := decoded["results"].([]any)
	if decoded["results"] == nil {
		results = []any{}
	} else if !ok {
		return nil, fmt.Errorf("canvas: DuckDuckGo: invalid results list")
	}
	return map[string]any{"formalized_content": renderDuckDuckGoResults(results), "json": results}, nil
}
func (c *duckDuckGoComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	out, err := c.Invoke(ctx, inputs)
	if err != nil {
		return nil, err
	}
	ch := make(chan map[string]any, 1)
	ch <- out
	close(ch)
	return ch, nil
}

func renderDuckDuckGoResults(results []any) string {
	if len(results) == 0 {
		return ""
	}
	blocks := make([]string, 0, len(results))
	for _, item := range results {
		m, ok := item.(map[string]any)
		if !ok {
			continue
		}
		field := func(key string) string {
			v, ok := m[key]
			if !ok || v == nil {
				return "-"
			}
			text := strings.TrimSpace(fmt.Sprintf("%v", v))
			if text == "" {
				return "-"
			}
			return text
		}
		blocks = append(blocks, strings.Join([]string{
			fmt.Sprintf("Title: %s", field("title")),
			fmt.Sprintf("URL: %s", field("url")),
			fmt.Sprintf("Body: %s", field("body")),
		}, "\n"))
	}
	return strings.Join(blocks, "\n\n")
}

// googleScholarComponent delegates to internal/agent/tool/GoogleScholarTool.
type googleScholarComponent struct {
	inner  googleScholarInvoker
	params map[string]any
}

type googleScholarInvoker interface {
	InvokableRun(ctx context.Context, argsJSON string, opts ...einotool.Option) (string, error)
}

func newGoogleScholarComponent(params map[string]any) (Component, error) {
	cloned := make(map[string]any, len(params))
	for k, v := range params {
		cloned[k] = v
	}
	return &googleScholarComponent{
		inner:  agenttool.NewGoogleScholarTool(),
		params: cloned,
	}, nil
}

func newGoogleScholarComponentWithInvoker(inner googleScholarInvoker, params map[string]any) Component {
	cloned := make(map[string]any, len(params))
	for k, v := range params {
		cloned[k] = v
	}
	return &googleScholarComponent{inner: inner, params: cloned}
}

func (c *googleScholarComponent) Name() string { return "GoogleScholar" }

func (c *googleScholarComponent) Inputs() map[string]string {
	return map[string]string{
		"query":     "Search query.",
		"top_n":     "Maximum number of results (default 12).",
		"sort_by":   "Sort order: relevance or date.",
		"year_low":  "Earliest publication year to include.",
		"year_high": "Latest publication year to include.",
		"patents":   "Whether to include patents, defaults to true.",
	}
}

func (c *googleScholarComponent) Outputs() map[string]string {
	return map[string]string{
		"formalized_content": "Rendered search results for downstream LLM prompts.",
		"json":               "Raw result list.",
	}
}

func (c *googleScholarComponent) GetInputForm() map[string]any {
	return agenttool.NewGoogleScholarTool().InputForm()
}

func (c *googleScholarComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	merged := make(map[string]any, len(c.params)+len(inputs))
	for k, v := range c.params {
		merged[k] = v
	}
	for k, v := range toolInputs(inputs) {
		merged[k] = v
	}

	query := strings.TrimSpace(stringParam(merged["query"]))
	if query == "" {
		return map[string]any{"formalized_content": "", "json": []any{}}, nil
	}
	args := map[string]any{
		"query": query,
	}
	if topN := toIntParam(merged["top_n"]); topN > 0 {
		args["top_n"] = topN
	}
	if sortBy := strings.TrimSpace(stringParam(merged["sort_by"])); sortBy != "" {
		args["sort_by"] = sortBy
	}
	if yearLow := toIntParam(merged["year_low"]); yearLow > 0 {
		args["year_low"] = yearLow
	}
	if yearHigh := toIntParam(merged["year_high"]); yearHigh > 0 {
		args["year_high"] = yearHigh
	}
	if patents, ok := merged["patents"].(bool); ok {
		args["patents"] = patents
	} else {
		args["patents"] = true
	}

	argsJSON, err := json.Marshal(args)
	if err != nil {
		return nil, err
	}
	raw, err := c.inner.InvokableRun(ctx, string(argsJSON))
	if err != nil {
		return nil, fmt.Errorf("canvas: GoogleScholar: %w", err)
	}
	decoded, err := parseToolEnvelope(raw)
	if err != nil {
		return nil, err
	}
	if msg, ok := decoded["_ERROR"].(string); ok && msg != "" {
		return nil, fmt.Errorf("canvas: GoogleScholar: %s", msg)
	}
	results, ok := decoded["results"].([]any)
	if decoded["results"] == nil {
		results = []any{}
	} else if !ok {
		return nil, fmt.Errorf("canvas: GoogleScholar: invalid results list")
	}
	return map[string]any{"formalized_content": renderGoogleScholarResults(results), "json": results}, nil
}
func (c *googleScholarComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	out, err := c.Invoke(ctx, inputs)
	if err != nil {
		return nil, err
	}
	ch := make(chan map[string]any, 1)
	ch <- out
	close(ch)
	return ch, nil
}

func renderGoogleScholarResults(results []any) string {
	if len(results) == 0 {
		return ""
	}
	blocks := make([]string, 0, len(results))
	for _, item := range results {
		m, ok := item.(map[string]any)
		if !ok {
			continue
		}
		field := func(key string) string {
			v, ok := m[key]
			if !ok || v == nil {
				return "-"
			}
			text := strings.TrimSpace(fmt.Sprintf("%v", v))
			if text == "" {
				return "-"
			}
			return text
		}
		blocks = append(blocks, strings.Join([]string{
			fmt.Sprintf("Title: %s", field("title")),
			fmt.Sprintf("URL: %s", field("link")),
			fmt.Sprintf("Authors: %s", field("authors")),
			fmt.Sprintf("Year: %s", field("year")),
			fmt.Sprintf("Snippet: %s", field("snippet")),
		}, "\n"))
	}
	return strings.Join(blocks, "\n\n")
}
