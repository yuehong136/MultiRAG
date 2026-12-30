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

package tool

import (
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"math"
	"os"
	"slices"
	"strconv"
	"strings"

	einotool "github.com/cloudwego/eino/components/tool"
)

// Factory builds a tool instance by DSL / Agent-visible name and
// optional node-level configuration. The config map belongs to the
// Agent node / DSL, not to the model-emitted function-call args.
type Factory func(params map[string]any) (einotool.BaseTool, error)

var ErrToolUnavailable = errors.New("agent tool is unavailable")

var unavailableTools = map[string]string{
	"jin10":  "WebSocket subscription is not implemented",
	"wencai": "Wencai runtime is not implemented",
}

var registry = map[string]Factory{
	"hybrid_search":              buildSourceTool("hybrid_search"),
	"vector_search":              buildSourceTool("vector_search"),
	"bm25_search":                buildSourceTool("bm25_search"),
	"dataset_navigation_by_tree": buildSourceTool("dataset_navigation_by_tree"),
	"ontology_navigate":          buildSourceTool("ontology_navigate"),
	"mindmap_navigate":           buildSourceTool("mindmap_navigate"),
	"akshare":                    buildAkShareTool,
	"arxiv":                      buildArxivTool,
	"bgpt":                       buildBGPTTool,
	"code_exec":                  noConfig("code_exec", func() einotool.BaseTool { return NewCodeExecTool() }),
	"crawler":                    noConfig("crawler", func() einotool.BaseTool { return NewCrawlerTool() }),
	"deepl":                      noConfig("deepl", func() einotool.BaseTool { return NewDeepLTool() }),
	"duckduckgo":                 buildDuckDuckGoTool,
	"email":                      buildEmailTool,
	"execute_sql":                buildExeSQLTool,
	"exesql":                     buildExeSQLTool,
	"github":                     buildGitHubTool,
	"google":                     buildGoogleTool,
	"google_scholar":             buildGoogleScholarTool,
	"google_scholar_search":      buildGoogleScholarTool,
	"jin10":                      noConfig("jin10", func() einotool.BaseTool { return NewJin10Tool() }),
	"keenable":                   buildKeenableTool,
	"pubmed":                     buildPubMedTool,
	"querit":                     buildQueritTool,
	"querit_search":              buildQueritTool,
	"qweather":                   noConfig("qweather", func() einotool.BaseTool { return NewQWeatherTool() }),
	"retrieval":                  buildRetrievalTool,
	"searxng":                    buildSearXNGTool,
	"tavily":                     buildTavilyTool,
	"tavily_extract":             buildTavilyExtractTool,
	"tushare":                    noConfig("tushare", func() einotool.BaseTool { return NewTushareTool() }),
	"wencai":                     noConfig("wencai", func() einotool.BaseTool { return NewWencaiTool() }),
	"web_crawler":                noConfig("web_crawler", func() einotool.BaseTool { return NewCrawlerTool() }),
	"wikipedia":                  buildWikipediaTool,
	"wikipedia_search":           buildWikipediaTool,
	"yahoo_finance":              buildYahooFinanceTool,
}

func noConfig(name string, fn func() einotool.BaseTool) Factory {
	return func(params map[string]any) (einotool.BaseTool, error) {
		if len(params) != 0 {
			return nil, fmt.Errorf("agent tool: tool %q does not accept node-level params", name)
		}
		return fn(), nil
	}
}

// RegisteredNames returns the names and aliases visible to registry consumers.
func RegisteredNames() []string { return slices.Sorted(maps.Keys(registry)) }

var canvasToolNames = map[string]string{
	"codeexec":          "code_exec",
	"googlescholar":     "google_scholar",
	"keenablesearch":    "keenable",
	"queritsearch":      "querit_search",
	"tavilyextract":     "tavily_extract",
	"tavilysearch":      "tavily",
	"yahoofinance":      "yahoo_finance",
	"searchmydataset":   "retrieval",
	"search_my_dataset": "retrieval",
	"search_my_dateset": "retrieval",
}

// RegistryKey resolves Canvas component names before capability checks and construction.
func RegistryKey(name string) string {
	key := strings.ToLower(strings.TrimSpace(name))
	if canonical, ok := canvasToolNames[key]; ok {
		return canonical
	}
	return key
}

// BuildByName resolves a tool name into an Eino BaseTool.
func BuildByName(name string, params map[string]any) (einotool.BaseTool, error) {
	key := RegistryKey(name)
	if key == "" {
		return nil, fmt.Errorf("agent tool: empty tool name")
	}
	if reason := unavailableTools[key]; reason != "" {
		return nil, fmt.Errorf("%w: %s: %s", ErrToolUnavailable, key, reason)
	}
	factory, ok := registry[key]
	if !ok {
		return nil, fmt.Errorf("agent tool: unsupported tool %q", name)
	}
	if factory == nil {
		return nil, fmt.Errorf("agent tool: nil factory for %q", name)
	}
	// The editor stores output declarations and node layout alongside tool configuration.
	// Never mutate the caller's saved graph when separating them.
	if len(params) > 0 {
		config := make(map[string]any, len(params))
		for field, value := range params {
			if field == "query" {
				switch key {
				case "arxiv", "bgpt", "github", "pubmed", "searxng", "wikipedia", "wikipedia_search":
					continue
				}
			}
			switch field {
			case "inputs", "outputs", "setups", "function_name", "description", "max_retries", "delay_after_error", "exception_method", "exception_default_value", "exception_goto":
			default:
				config[field] = value
			}
		}
		params = config
	}
	return factory(params)
}

// InstanceKeys gives repeated Retrieval components independent function and
// configuration names. Single tools keep their model-facing names.
func InstanceKeys(names []string) []string {
	keys := make([]string, len(names))
	retrievals := 0
	for _, name := range names {
		if RegistryKey(name) == "retrieval" {
			retrievals++
		}
	}
	if retrievals > 1 {
		for i, name := range names {
			if RegistryKey(name) == "retrieval" {
				keys[i] = fmt.Sprintf("%s_%d", retrievalToolName, i)
			}
		}
	}
	return keys
}

// BuildAll prefers the canonical configuration unless a registry key is
// shared. Each explicitly configured instance then owns even an empty map.
func BuildAll(names []string, perToolParams map[string]map[string]any) ([]einotool.BaseTool, error) {
	if len(names) == 0 {
		return nil, nil
	}
	counts := make(map[string]int, len(names))
	for _, name := range names {
		counts[RegistryKey(name)]++
	}
	instances := InstanceKeys(names)
	tools := make([]einotool.BaseTool, 0, len(names))
	for i, name := range names {
		canonical := RegistryKey(name)
		lower := strings.ToLower(strings.TrimSpace(name))
		lookup := []string{canonical, lower, name}
		if counts[canonical] > 1 {
			lookup = []string{name, lower, canonical}
		}
		if instances[i] != "" {
			lookup = append([]string{instances[i]}, lookup...)
		}
		var params map[string]any
		for _, key := range lookup {
			if p, ok := perToolParams[key]; ok {
				params = p
				break
			}
		}
		t, err := BuildByName(name, params)
		if err != nil {
			return nil, err
		}
		if retrieval, ok := t.(*RetrievalTool); ok && instances[i] != "" {
			retrieval.name = instances[i]
		}
		tools = append(tools, t)
	}
	return tools, nil
}

func buildAkShareTool(params map[string]any) (einotool.BaseTool, error) {
	topN := defaultAkShareTopN
	if len(params) != 0 {
		for key := range params {
			if key != "top_n" {
				return nil, fmt.Errorf("agent tool: tool %q only accepts node-level param top_n", "akshare")
			}
		}
		var ok bool
		topN, ok = intParam(params, "top_n")
		if !ok || topN <= 0 {
			return nil, fmt.Errorf("agent tool: tool %q requires positive integer node-level param top_n", "akshare")
		}
	}
	return NewAkShareToolWithTopN(nil, topN), nil
}

func buildExeSQLTool(params map[string]any) (einotool.BaseTool, error) {
	conn, err := NewExeSQLConnParams(params)
	if err != nil {
		return nil, err
	}
	return NewExeSQLTool(conn), nil
}

func buildGoogleTool(params map[string]any) (einotool.BaseTool, error) {
	if len(params) == 0 {
		return NewGoogleTool(), nil
	}
	for key := range params {
		switch key {
		case "api_key", "country", "language", "q", "start", "num":
		default:
			return nil, fmt.Errorf("agent tool: tool %q does not accept node-level param %s", "google", key)
		}
	}
	defaults := googleParams{}
	if v, ok := stringParam(params, "api_key"); ok {
		defaults.APIKey = v
	}
	if v, ok := stringParam(params, "country"); ok {
		defaults.Country = v
	}
	if v, ok := stringParam(params, "language"); ok {
		defaults.Language = v
	}
	if v, ok := stringParam(params, "q"); ok {
		defaults.Q = v
	}
	if v, ok := intParam(params, "start"); ok {
		defaults.Start = v
	}
	if v, ok := intParam(params, "num"); ok {
		defaults.Num = v
	}
	return NewGoogleToolWithDefaults(nil, defaults), nil
}

func buildGoogleScholarTool(params map[string]any) (einotool.BaseTool, error) {
	for key := range params {
		switch key {
		case "query", "top_n", "sort_by", "year_low", "year_high", "patents":
		default:
			return nil, fmt.Errorf("agent tool: tool %q does not accept node-level param %s", "google_scholar", key)
		}
	}
	defaults := googleScholarParams{}
	if v, ok := stringParam(params, "query"); ok {
		defaults.Query = v
	}
	if _, ok := params["top_n"]; ok {
		topN, valid := intParam(params, "top_n")
		if !valid || topN <= 0 {
			return nil, fmt.Errorf("agent tool: tool %q requires positive integer node-level param top_n", "google_scholar")
		}
		defaults.TopN = topN
	}
	if value, ok := params["sort_by"]; ok {
		sortBy, valid := value.(string)
		if !valid || (sortBy != "date" && sortBy != "relevance") {
			return nil, fmt.Errorf("agent tool: tool %q has unsupported sort_by %q", "google_scholar", sortBy)
		}
		defaults.SortBy = sortBy
	}
	if _, ok := params["year_low"]; ok && params["year_low"] != nil {
		yearLow, valid := intParam(params, "year_low")
		if !valid || yearLow <= 0 {
			return nil, fmt.Errorf("agent tool: tool %q requires positive integer node-level param year_low", "google_scholar")
		}
		defaults.YearLow = yearLow
	}
	if _, ok := params["year_high"]; ok && params["year_high"] != nil {
		yearHigh, valid := intParam(params, "year_high")
		if !valid || yearHigh <= 0 {
			return nil, fmt.Errorf("agent tool: tool %q requires positive integer node-level param year_high", "google_scholar")
		}
		defaults.YearHigh = yearHigh
	}
	if v, ok := boolParam(params, "patents"); ok {
		defaults.Patents = &v
	}
	if value, ok := params["patents"]; ok {
		if _, valid := value.(bool); !valid {
			return nil, fmt.Errorf("agent tool: tool %q requires boolean node-level param patents", "google_scholar")
		}
	}
	return NewGoogleScholarToolWithDefaults(nil, defaults), nil
}

func buildPubMedTool(params map[string]any) (einotool.BaseTool, error) {
	defaults := pubmedParams{}
	for key := range params {
		switch key {
		case "top_n", "email":
		default:
			return nil, fmt.Errorf("agent tool: tool %q does not accept node-level param %s", "pubmed", key)
		}
	}
	if _, configured := params["top_n"]; configured {
		topN, ok := intParam(params, "top_n")
		if !ok || topN <= 0 {
			return nil, fmt.Errorf("agent tool: tool %q requires positive integer node-level param top_n", "pubmed")
		}
		defaults.TopN = topN
	}
	if _, configured := params["email"]; configured {
		email, _ := stringParam(params, "email")
		if strings.TrimSpace(email) == "" {
			return nil, fmt.Errorf("agent tool: tool %q requires non-empty string node-level param email", "pubmed")
		}
		defaults.Email = email
	}
	return NewPubMedToolWithDefaults(nil, defaults), nil
}

func buildKeenableTool(params map[string]any) (einotool.BaseTool, error) {
	key, _ := stringParam(params, "api_key")
	if use, ok := params["use_server_key"].(bool); ok && use {
		key = strings.TrimSpace(os.Getenv("KEENABLE_API_KEY"))
		if key == "" {
			return nil, fmt.Errorf("Keenable server API key is not configured")
		}
	} else if _, present := params["use_server_key"]; present && !ok {
		return nil, fmt.Errorf("invalid Keenable credential setting")
	}
	if _, present := params["api_key"]; present && strings.TrimSpace(key) == "" {
		return nil, fmt.Errorf("agent tool: keenable requires non-empty string node-level param api_key")
	}
	tool := NewKeenableToolWithAPIKey(nil, key)
	if _, ok := params["top_n"]; ok {
		limit, valid := intParam(params, "top_n")
		if !valid || limit <= 0 {
			return nil, fmt.Errorf("Keenable top_n must be positive")
		}
		tool.defaults.TopN = limit
	}
	tool.defaults.Site, _ = stringParam(params, "site")
	tool.defaults.Mode, _ = stringParam(params, "mode")
	switch tool.defaults.Mode {
	case "realtime":
		if strings.TrimSpace(key) == "" {
			return nil, fmt.Errorf("Keenable realtime mode requires an API key")
		}
	case "", "pro":
	default:
		return nil, fmt.Errorf("Keenable mode must be pro or realtime")
	}
	return tool, nil
}

func buildWikipediaTool(params map[string]any) (einotool.BaseTool, error) {
	topN := defaultWikipediaTopN
	language := defaultWikipediaLanguage
	for key := range params {
		if key != "top_n" && key != "language" {
			return nil, fmt.Errorf("agent tool: tool %q only accepts node-level params top_n/language", "wikipedia")
		}
	}
	if _, configured := params["top_n"]; configured {
		var valid bool
		topN, valid = intParam(params, "top_n")
		if !valid || topN <= 0 {
			return nil, fmt.Errorf("agent tool: tool %q requires positive integer node-level param top_n", "wikipedia")
		}
	}
	if _, configured := params["language"]; configured {
		v, _ := stringParam(params, "language")
		language = strings.TrimSpace(v)
	}
	if language == "" {
		return nil, fmt.Errorf("agent tool: tool %q requires non-empty string node-level param language", "wikipedia")
	}
	if !WikipediaLanguageSupported(language) {
		return nil, fmt.Errorf("agent tool: tool %q unsupported node-level param language %q", "wikipedia", language)
	}
	return NewWikipediaToolWithParams(nil, topN, language), nil
}

func stringParam(params map[string]any, key string) (string, bool) {
	v, ok := params[key]
	if !ok {
		return "", false
	}
	s, ok := v.(string)
	return s, ok
}

func intParam(params map[string]any, key string) (int, bool) {
	v, ok := params[key]
	if !ok {
		return 0, false
	}
	switch x := v.(type) {
	case json.Number:
		n, err := x.Int64()
		return int(n), err == nil && n >= 0 && n <= 2147483647
	case int:
		return x, x >= 0 && x <= 2147483647
	case int32:
		return int(x), x >= 0
	case int64:
		return int(x), x >= 0 && x <= 2147483647
	case float64:
		return int(x), !math.IsNaN(x) && !math.IsInf(x, 0) && x >= 0 && x <= 2147483647 && math.Trunc(x) == x
	default:
		return 0, false
	}
}

// Keep the API key in node configuration and out of model-generated arguments.
func buildBGPTTool(params map[string]any) (einotool.BaseTool, error) {
	b := NewBGPTTool()
	for key := range params {
		switch key {
		case "api_key":
			value, ok := stringParam(params, key)
			if !ok {
				return nil, fmt.Errorf("bgpt: invalid API key")
			}
			b.defaults.APIKey = value
		case "top_n", "days_back":
			if key == "days_back" && (params[key] == nil || params[key] == "") {
				continue
			}
			value, ok := intParam(params, key)
			if !ok || value <= 0 {
				return nil, fmt.Errorf("bgpt: invalid %s", key)
			}
			if key == "top_n" {
				b.defaults.MaxResults = value
			} else {
				b.defaults.DaysBack = value
			}
		default:
			return nil, fmt.Errorf("bgpt: unknown configuration field")
		}
	}
	return b, nil
}

// Keep credentials on each configured tool instance, outside the model schema.
func buildTavilyTool(params map[string]any) (einotool.BaseTool, error) {
	defaults := tavilyParams{}
	if value, ok := params["api_key"]; ok {
		apiKey, valid := value.(string)
		if !valid {
			return nil, fmt.Errorf("agent tool: tool %q requires string node-level param api_key", "tavily")
		}
		defaults.APIKey = apiKey
	}
	if value, ok := params["search_depth"]; ok {
		searchDepth, valid := value.(string)
		if !valid || (searchDepth != "basic" && searchDepth != "advanced") {
			return nil, fmt.Errorf("agent tool: tool %q has unsupported search_depth %q", "tavily", searchDepth)
		}
		defaults.SearchDepth = searchDepth
	}
	if _, ok := params["max_results"]; ok {
		maxResults, valid := intParam(params, "max_results")
		if !valid || maxResults <= 0 || maxResults > 20 {
			return nil, fmt.Errorf("agent tool: tool %q requires integer node-level param max_results within [1, 20]", "tavily")
		}
		defaults.MaxResults = maxResults
	}
	if _, ok := params["days"]; ok {
		days, valid := intParam(params, "days")
		if !valid || days <= 0 {
			return nil, fmt.Errorf("agent tool: tool %q requires positive integer node-level param days", "tavily")
		}
		defaults.Days = days
	}
	for _, key := range []string{"include_answer", "include_raw_content", "include_images", "include_image_descriptions"} {
		value, ok := params[key]
		if !ok {
			continue
		}
		flag, valid := value.(bool)
		if !valid {
			return nil, fmt.Errorf("agent tool: tool %q requires boolean node-level param %s", "tavily", key)
		}
		switch key {
		case "include_answer":
			defaults.IncludeAnswer = flag
		case "include_raw_content":
			defaults.IncludeRawContent = flag
		case "include_images":
			defaults.IncludeImages = flag
		case "include_image_descriptions":
			defaults.IncludeImageDescriptions = flag
		}
	}
	for _, field := range []string{"topic", "include_domains", "exclude_domains"} {
		if value, ok := params[field]; ok {
			raw, err := json.Marshal(map[string]any{field: value})
			if err != nil || json.Unmarshal(raw, &defaults) != nil {
				return nil, fmt.Errorf("tavily: invalid %s", field)
			}
		}
	}
	tool := NewTavilyToolWithEnvKey(nil, func() string { return defaults.APIKey })
	tool.defaults = defaults
	return tool, nil
}
func buildTavilyExtractTool(params map[string]any) (einotool.BaseTool, error) {
	defaults := tavilyExtractParams{}
	if value, ok := params["api_key"]; ok {
		apiKey, valid := value.(string)
		if !valid {
			return nil, fmt.Errorf("agent tool: tool %q requires string node-level param api_key", "tavily_extract")
		}
		defaults.APIKey = apiKey
	}
	if value, ok := params["urls"]; ok {
		defaults.URLs = value
	}
	if value, ok := params["extract_depth"]; ok {
		extractDepth, valid := value.(string)
		if !valid || (extractDepth != "basic" && extractDepth != "advanced") {
			return nil, fmt.Errorf("agent tool: tool %q has unsupported extract_depth %q", "tavily_extract", extractDepth)
		}
		defaults.ExtractDepth = extractDepth
	}
	if value, ok := params["format"]; ok {
		format, valid := value.(string)
		if !valid || (format != "markdown" && format != "text") {
			return nil, fmt.Errorf("agent tool: tool %q has unsupported format %q", "tavily_extract", format)
		}
		defaults.Format = format
	}
	tool := NewTavilyExtractToolWithEnvKey(nil, func() string { return defaults.APIKey })
	tool.defaults = defaults
	return tool, nil
}
func buildYahooFinanceTool(params map[string]any) (einotool.BaseTool, error) {
	defaults := defaultYahooFinanceParams()
	boolFields := map[string]*bool{
		"info":                &defaults.Info,
		"history":             &defaults.History,
		"count":               &defaults.Count,
		"financials":          &defaults.Financials,
		"income_stmt":         &defaults.IncomeStmt,
		"balance_sheet":       &defaults.BalanceSheet,
		"cash_flow_statement": &defaults.CashFlowStatement,
		"news":                &defaults.News,
	}
	for key, target := range boolFields {
		value, exists := params[key]
		if !exists {
			continue
		}
		flag, valid := value.(bool)
		if !valid {
			return nil, fmt.Errorf("agent tool: tool %q requires boolean node-level param %s", "yahoo_finance", key)
		}
		*target = flag
	}
	return NewYahooFinanceToolWithDefaults(nil, defaults), nil
}

func buildDuckDuckGoTool(params map[string]any) (einotool.BaseTool, error) {
	for key := range params {
		switch key {
		case "query", "channel", "top_n":
		default:
			return nil, fmt.Errorf("agent tool: tool %q does not accept node-level param %s", "duckduckgo", key)
		}
	}
	defaults := duckduckgoParams{}
	if _, ok := params["top_n"]; ok {
		topN, valid := intParam(params, "top_n")
		if !valid || topN <= 0 {
			return nil, fmt.Errorf("agent tool: tool %q requires positive integer node-level param top_n", "duckduckgo")
		}
		defaults.TopN = topN
	}
	if value, ok := params["channel"]; ok {
		channel, valid := value.(string)
		if !valid || (channel != "text" && channel != "general" && channel != "news") {
			return nil, fmt.Errorf("agent tool: tool %q has unsupported channel %q", "duckduckgo", channel)
		}
		defaults.Channel = normalizeDuckDuckGoChannel(channel)
	}
	defaults.Query, _ = stringParam(params, "query")
	d := NewDuckDuckGoTool()
	d.defaults = defaults
	return d, nil
}

func boolParam(params map[string]any, key string) (bool, bool) {
	v, ok := params[key]
	if !ok {
		return false, false
	}
	b, ok := v.(bool)
	return b, ok
}

func buildArxivTool(params map[string]any) (einotool.BaseTool, error) {
	topN := defaultArxivTopN
	sortBy := defaultArxivSortBy
	for key := range params {
		switch key {
		case "top_n", "sort_by":
		default:
			return nil, fmt.Errorf("agent tool: tool %q does not accept node-level param %s", "arxiv", key)
		}
	}
	if _, configured := params["top_n"]; configured {
		var valid bool
		topN, valid = intParam(params, "top_n")
		if !valid || topN <= 0 {
			return nil, fmt.Errorf("agent tool: tool %q requires positive integer node-level param top_n", "arxiv")
		}
	}
	if v, ok := stringParam(params, "sort_by"); ok {
		sortBy = v
	}
	if !ArxivSortBySupported(sortBy) {
		return nil, fmt.Errorf("agent tool: tool %q has unsupported sort_by %q", "arxiv", sortBy)
	}
	return NewArxivToolWithParams(nil, topN, sortBy), nil
}

func buildGitHubTool(params map[string]any) (einotool.BaseTool, error) {
	topN := defaultGitHubTopN
	for key := range params {
		if key != "top_n" {
			return nil, fmt.Errorf("agent tool: tool %q only accepts node-level param top_n", "github")
		}
	}
	if raw, exists := params["top_n"]; exists {
		value, ok := intParam(params, "top_n")
		if !ok {
			return nil, fmt.Errorf("agent tool: tool %q requires positive integer node-level param top_n", "github")
		}
		if decimal, ok := raw.(float64); ok && math.Trunc(decimal) != decimal {
			return nil, fmt.Errorf("agent tool: tool %q requires positive integer node-level param top_n", "github")
		}
		topN = value
	}
	if topN <= 0 {
		return nil, fmt.Errorf("agent tool: tool %q requires positive integer node-level param top_n", "github")
	}
	if topN > maxGitHubTopN {
		return nil, fmt.Errorf("agent tool: tool %q requires node-level param top_n to be at most %d", "github", maxGitHubTopN)
	}
	return NewGitHubToolWithDefaults(nil, githubParams{TopN: topN}), nil
}

func buildSearXNGTool(params map[string]any) (einotool.BaseTool, error) {
	defaults := defaultSearXNGParams()
	for key := range params {
		switch key {
		case "top_n", "searxng_url":
		default:
			return nil, fmt.Errorf("agent tool: tool %q does not accept node-level param %s", "searxng", key)
		}
	}
	if value, ok := params["top_n"]; ok {
		topN, valid := parseSearXNGTopN(value)
		if !valid || topN <= 0 {
			return nil, fmt.Errorf("agent tool: tool %q requires positive integer node-level param top_n", "searxng")
		}
		defaults.TopN = topN
	}
	if value, ok := params["searxng_url"]; ok {
		searxngURL, valid := value.(string)
		if !valid {
			return nil, fmt.Errorf("agent tool: tool %q requires string node-level param searxng_url", "searxng")
		}
		defaults.SearXNGURL = searxngURL
	}
	return newSearXNGToolWithDefaults(nil, defaults), nil
}

func buildEmailTool(params map[string]any) (einotool.BaseTool, error) {
	if len(params) == 0 {
		return NewEmailTool(), nil
	}
	port := 465
	if value := params["smtp_port"]; value != nil && value != "" {
		parsed, valid := intParam(params, "smtp_port")
		if !valid {
			raw, ok := value.(string)
			number, err := strconv.Atoi(raw)
			if !ok || err != nil {
				return nil, fmt.Errorf("email: invalid SMTP port")
			}
			parsed = number
		}
		if parsed < 1 || parsed > 65535 {
			return nil, fmt.Errorf("email: invalid SMTP port")
		}
		port = parsed
	}
	from, _ := stringParam(params, "email")
	host, _ := stringParam(params, "smtp_server")
	username, _ := stringParam(params, "smtp_username")
	password, _ := stringParam(params, "password")
	sender, _ := stringParam(params, "sender_name")
	if username == "" && password != "" {
		username = from
	}
	return &EmailTool{sender: &EmailRequest{SMTPHost: host, SMTPPort: port, Username: username, Password: password, FromAddr: from, SenderName: sender}}, nil
}

func buildRetrievalTool(params map[string]any) (einotool.BaseTool, error) {
	defaults := retrievalArgs{}
	for key := range params {
		switch key {
		case "dataset_ids", "kb_ids", "top_n", "top_k", "similarity_threshold",
			"keywords_similarity_weight", "use_kg", "rerank_id", "empty_response",
			"toc_enhance", "meta_data_filter", "retrieval_from", "memory_ids",
			"kb_vars", "cross_languages", "function_name", "description", "meta",
			"inputs", "outputs", "query", "user_id":
		default:
			return nil, fmt.Errorf("agent tool: retrieval tool does not accept node-level param %s", key)
		}
	}

	if ids, ok, err := stringSliceParam(params, "dataset_ids"); err != nil {
		return nil, fmt.Errorf("agent tool: retrieval config: %w", err)
	} else if ok {
		defaults.DatasetIDs = ids
	}
	if ids, ok, err := stringSliceParam(params, "kb_ids"); err != nil {
		return nil, fmt.Errorf("agent tool: retrieval config: %w", err)
	} else if ok {
		defaults.KBIDs = ids
		if len(defaults.DatasetIDs) == 0 {
			defaults.DatasetIDs = ids
		}
	}

	for key, target := range map[string]*int{"top_n": &defaults.TopN, "top_k": &defaults.TopK} {
		if _, present := params[key]; !present {
			continue
		}
		value, ok := intParam(params, key)
		if !ok || value <= 0 || key == "top_n" && value > 100 {
			return nil, fmt.Errorf("retrieval: invalid %s", key)
		}
		*target = value
	}
	if _, present := params["use_kg"]; present {
		flag, ok := boolParam(params, "use_kg")
		if !ok {
			return nil, fmt.Errorf("retrieval: use_kg must be boolean")
		}
		defaults.UseKG = flag
	}
	for _, key := range []string{"similarity_threshold", "keywords_similarity_weight"} {
		if _, present := params[key]; !present {
			continue
		}
		value, ok := numberFromMap(params, key)
		if !ok || math.IsNaN(value) || value < 0 || value > 1 {
			return nil, fmt.Errorf("retrieval: %s must be in [0,1]", key)
		}
		if key == "similarity_threshold" {
			defaults.SimilarityThreshold = value
		} else {
			defaults.KeywordsSimilarityWeight = &value
		}
	}
	if value, present := params["empty_response"]; present {
		response, ok := value.(string)
		if !ok {
			return nil, fmt.Errorf("retrieval: empty_response must be a string")
		}
		defaults.EmptyResponse = response
	}
	return NewRetrievalToolWithDefaults(defaults), nil
}

func stringSliceParam(params map[string]any, key string) ([]string, bool, error) {
	v, ok := params[key]
	if !ok {
		return nil, false, nil
	}
	switch x := v.(type) {
	case []string:
		return append([]string(nil), x...), true, nil
	case []any:
		out := make([]string, 0, len(x))
		for _, item := range x {
			s, ok := item.(string)
			if !ok {
				return nil, true, fmt.Errorf("%s must be a string list", key)
			}
			if strings.TrimSpace(s) != "" {
				out = append(out, strings.TrimSpace(s))
			}
		}
		return out, true, nil
	default:
		return nil, true, fmt.Errorf("%s must be a string list", key)
	}
}

func buildQueritTool(params map[string]any) (einotool.BaseTool, error) {
	var defaults queritParams
	for key, dest := range map[string]*string{"api_key": &defaults.APIKey, "query": &defaults.Query, "time_range": &defaults.TimeRange} {
		if _, exists := params[key]; !exists {
			continue
		}
		value, ok := stringParam(params, key)
		if !ok {
			return nil, fmt.Errorf("querit_search: %s must be a string", key)
		}
		*dest = value
	}
	if !isValidQueritTimeRange(defaults.TimeRange) {
		return nil, fmt.Errorf("querit_search: invalid time_range")
	}
	if _, exists := params["count"]; exists {
		value, ok := intParam(params, "count")
		if !ok || value < 1 {
			return nil, fmt.Errorf("querit_search: count must be a positive integer")
		}
		defaults.Count = value
	}
	chunk, hasChunk := params["chunks_per_doc"]
	if hasChunk && chunk != nil {
		value, ok := intParam(params, "chunks_per_doc")
		if !ok || value < 1 || value > 3 {
			return nil, fmt.Errorf("querit_search: chunks_per_doc must be an integer in [1, 3]")
		}
		defaults.ChunksPerDoc = queritInt(value)
	}
	for key, dest := range map[string]*[]string{"site_include": &defaults.SiteInclude, "site_exclude": &defaults.SiteExclude, "country_include": &defaults.CountryInclude, "language_include": &defaults.LanguageInclude} {
		value, exists, err := stringSliceParam(params, key)
		if err != nil {
			return nil, fmt.Errorf("querit_search: %w", err)
		}
		if exists {
			*dest = value
		}
	}
	t := newQueritTool(nil, nil, defaults, nil)
	if hasChunk && chunk == nil {
		t.defaults.ChunksPerDoc = nil
	}
	return t, nil
}
