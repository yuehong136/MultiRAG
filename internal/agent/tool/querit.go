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
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"strings"
	"time"

	"github.com/cloudwego/eino/components/tool"
	"github.com/cloudwego/eino/schema"

	"multirag/internal/common"
)

const (
	queritToolName        = "querit_search"
	queritToolDescription = "Search the web via the Querit API and return the complete search response."
	queritEndpoint        = "https://api.querit.ai/v1/search"
	queritMaxAttempts     = 3
)

var (
	queritRelativeTimeRangePattern = regexp.MustCompile(`^[dwmy][1-9][0-9]*$`)
	queritDateRangePattern         = regexp.MustCompile(`^\d{4}-\d{2}-\d{2}to\d{4}-\d{2}-\d{2}$`)
)

type queritParams struct {
	APIKey          string   `json:"-"`
	Query           string   `json:"query"`
	Count           int      `json:"count"`
	ChunksPerDoc    *int     `json:"chunks_per_doc"`
	SiteInclude     []string `json:"site_include"`
	SiteExclude     []string `json:"site_exclude"`
	TimeRange       string   `json:"time_range"`
	CountryInclude  []string `json:"country_include"`
	LanguageInclude []string `json:"language_include"`
}

type queritRequest struct {
	Query        string         `json:"query"`
	Count        int            `json:"count"`
	ChunksPerDoc *int           `json:"chunksPerDoc,omitempty"`
	Filters      *queritFilters `json:"filters,omitempty"`
}

type queritFilters struct {
	Sites     *queritIncludeExcludeFilter `json:"sites,omitempty"`
	TimeRange *queritDateFilter           `json:"timeRange,omitempty"`
	Geo       *queritGeoFilter            `json:"geo,omitempty"`
	Languages *queritIncludeFilter        `json:"languages,omitempty"`
}

type queritIncludeExcludeFilter struct {
	Include []string `json:"include,omitempty"`
	Exclude []string `json:"exclude,omitempty"`
}

type queritIncludeFilter struct {
	Include []string `json:"include,omitempty"`
}

type queritDateFilter struct {
	Date string `json:"date"`
}

type queritGeoFilter struct {
	Countries *queritIncludeFilter `json:"countries,omitempty"`
}

// QueritTool searches the web through Querit. Node-level parameters are
// retained as defaults and model-emitted parameters override them per call.
type QueritTool struct {
	helper    *HTTPHelper
	envKey    func() string
	defaults  queritParams
	retryWait func(context.Context, int) bool
}

var _ ToolComponent = (*QueritTool)(nil)
var _ ReferenceBuilder = (*QueritTool)(nil)

// NewQueritTool returns a QueritTool using the shared HTTP helper and the
// QUERIT_API_KEY environment variable.
func NewQueritTool() *QueritTool {
	return newQueritTool(nil, nil, queritParams{}, nil)
}

// NewQueritToolWith returns a QueritTool using the supplied HTTP helper.
func NewQueritToolWith(helper *HTTPHelper) *QueritTool {
	return newQueritTool(helper, nil, queritParams{}, nil)
}

// NewQueritToolWithEnvKey returns a QueritTool with an injectable API-key
// resolver. It is intended for tests that must not depend on process state.
func NewQueritToolWithEnvKey(helper *HTTPHelper, envKey func() string) *QueritTool {
	return newQueritTool(helper, envKey, queritParams{}, nil)
}

func newQueritTool(
	helper *HTTPHelper,
	envKey func() string,
	defaults queritParams,
	retryWait func(context.Context, int) bool,
) *QueritTool {
	if helper == nil {
		helper = NewHTTPHelper()
	}
	if envKey == nil {
		envKey = defaultQueritEnvKey
	}
	if defaults.Count == 0 {
		defaults.Count = 10
	}
	if defaults.ChunksPerDoc == nil {
		defaults.ChunksPerDoc = queritInt(3)
	}
	if retryWait == nil {
		retryWait = waitForQueritRetry
	}
	return &QueritTool{helper: helper, envKey: envKey, defaults: defaults, retryWait: retryWait}
}

func defaultQueritEnvKey() string { return common.GetEnv(common.EnvQueritAPIKey) }

// Info returns the arguments that a chat model may provide. Credentials stay
// in node configuration or the environment and are never exposed to the model.
func (q *QueritTool) Info(_ context.Context) (*schema.ToolInfo, error) {
	return &schema.ToolInfo{
		Name: queritToolName,
		Desc: queritToolDescription,
		ParamsOneOf: schema.NewParamsOneOfByParams(map[string]*schema.ParameterInfo{
			"query": {
				Type:     schema.String,
				Desc:     "Search query.",
				Required: true,
			},
			"count": {
				Type:     schema.Integer,
				Desc:     "Maximum number of documents to return. Defaults to 10 and must be at least 1.",
				Required: false,
			},
			"chunks_per_doc": {
				Type:     schema.Integer,
				Desc:     "Number of snippets per document. Defaults to 3 and must be between 1 and 3.",
				Required: false,
			},
			"site_include": {
				Type:     schema.Array,
				ElemInfo: &schema.ParameterInfo{Type: schema.String},
				Desc:     "Sites that search results must include.",
				Required: false,
			},
			"site_exclude": {
				Type:     schema.Array,
				ElemInfo: &schema.ParameterInfo{Type: schema.String},
				Desc:     "Sites that search results must exclude.",
				Required: false,
			},
			"time_range": {
				Type:     schema.String,
				Desc:     "Relative time range such as d7, w1, m3, or y1, or YYYY-MM-DDtoYYYY-MM-DD.",
				Required: false,
			},
			"country_include": {
				Type:     schema.Array,
				ElemInfo: &schema.ParameterInfo{Type: schema.String},
				Desc:     "Countries that search results must include.",
				Required: false,
			},
			"language_include": {
				Type:     schema.Array,
				ElemInfo: &schema.ParameterInfo{Type: schema.String},
				Desc:     "Languages that search results must include.",
				Required: false,
			},
		}),
	}, nil
}

type queritHelperKey struct{}

// WithQueritHTTPHelper selects an execution-scoped transport. The search URL
// and authorization remain under the adapter's control, never the DSL's.
func WithQueritHTTPHelper(ctx context.Context, helper *HTTPHelper) context.Context {
	return context.WithValue(ctx, queritHelperKey{}, helper)
}

// InvokableRun performs a Querit search. All expected operational failures are
// returned as soft-error JSON with a nil Go error so an Agent run can continue.
func (q *QueritTool) InvokableRun(ctx context.Context, argsJSON string, _ ...tool.Option) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	provided := make(map[string]json.RawMessage)
	if err := json.Unmarshal([]byte(argsJSON), &provided); err != nil {
		return queritErrorJSON(fmt.Errorf("invalid search arguments")), nil
	}
	queryJSON, hasQuery := provided["query"]
	if hasQuery {
		if strings.TrimSpace(string(queryJSON)) == "null" {
			return queritErrorJSON(fmt.Errorf("query must be provided as a string")), nil
		}
		var query string
		if err := json.Unmarshal(queryJSON, &query); err != nil {
			return queritErrorJSON(fmt.Errorf("query must be provided as a string")), nil
		}
	}
	for _, key := range []string{"time_range", "site_include", "site_exclude", "country_include", "language_include"} {
		if value, ok := provided[key]; ok {
			if string(value) == "null" {
				return queritErrorJSON(fmt.Errorf("%s cannot be null", key)), nil
			}
			if key != "time_range" {
				// encoding/json maps a null string element to ""; reject it instead.
				var items []*string
				if json.Unmarshal(value, &items) != nil {
					return queritErrorJSON(fmt.Errorf("%s must be a string array", key)), nil
				}
				for _, v := range items {
					if v == nil {
						return queritErrorJSON(fmt.Errorf("%s must be a string array", key)), nil
					}
				}
			}
		}
	}
	var runtimeParams queritParams
	if err := json.Unmarshal([]byte(argsJSON), &runtimeParams); err != nil {
		return queritErrorJSON(fmt.Errorf("invalid search arguments")), nil
	}
	params := mergeQueritParams(q.defaults, runtimeParams, provided)
	if !hasQuery && params.Query == "" {
		return queritErrorJSON(fmt.Errorf("query must be provided as a string")), nil
	}
	if strings.TrimSpace(params.Query) == "" {
		return `{}`, nil
	}
	if err := validateQueritParams(params); err != nil {
		return queritErrorJSON(err), nil
	}

	apiKey := strings.TrimSpace(params.APIKey)
	if apiKey == "" {
		apiKey = strings.TrimSpace(q.envKey())
	}
	if apiKey == "" || strings.IndexFunc(apiKey, func(r rune) bool { return r < 32 || r > 126 }) >= 0 {
		return queritErrorJSON(fmt.Errorf("api_key is required (or set QUERIT_API_KEY)")), nil
	}

	body, err := json.Marshal(buildQueritRequest(params))
	if err != nil {
		return queritErrorJSON(fmt.Errorf("cannot encode request")), nil
	}
	headers := map[string]string{"Authorization": "Bearer " + apiKey, "Accept": "application/json"}
	helper, _ := ctx.Value(queritHelperKey{}).(*HTTPHelper)
	if helper == nil {
		helper = q.helper
	}
	for attempt := 1; ; attempt++ {
		resp, requestErr := helper.Do(ctx, http.MethodPost, queritEndpoint, string(body), "application/json", headers)
		if err := ctx.Err(); err != nil {
			return "", err
		}
		var status int
		var upstream *toolHTTPStatusError
		switch {
		case requestErr == nil:
			status = resp.StatusCode
		case errors.Is(requestErr, errToolResponseTooLarge):
			return queritErrorJSON(fmt.Errorf("response exceeds the size limit")), nil
		case errors.As(requestErr, &upstream):
			status = upstream.status
		}
		if requestErr == nil && status >= 200 && status < 300 {
			raw, err := io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			if err != nil {
				return queritErrorJSON(fmt.Errorf("cannot read response")), nil
			}
			if _, err = decodeQueritResponse(raw); err != nil {
				return queritErrorJSON(err), nil
			}
			if err = ctx.Err(); err != nil {
				return "", err
			}
			return string(raw), nil
		}
		if resp != nil {
			_ = resp.Body.Close()
		}
		retryable := status == 0 || status == 429 || status == 500 || status == 502 || status == 503 || status == 504
		if retryable && attempt < queritMaxAttempts && q.retryWait(ctx, attempt) {
			continue
		}
		if err := ctx.Err(); err != nil {
			return "", err
		}
		if status == 0 {
			return queritErrorJSON(fmt.Errorf("request failed [REDACTED]")), nil
		}
		return queritErrorJSON(fmt.Errorf("upstream returned %d after %d attempts", status, attempt)), nil
	}
}

func mergeQueritParams(defaults, runtimeParams queritParams, provided map[string]json.RawMessage) queritParams {
	merged := defaults
	if _, ok := provided["query"]; ok {
		merged.Query = runtimeParams.Query
	}
	if _, ok := provided["count"]; ok {
		merged.Count = runtimeParams.Count
	}
	if _, ok := provided["chunks_per_doc"]; ok {
		merged.ChunksPerDoc = runtimeParams.ChunksPerDoc
	}
	if _, ok := provided["site_include"]; ok {
		merged.SiteInclude = runtimeParams.SiteInclude
	}
	if _, ok := provided["site_exclude"]; ok {
		merged.SiteExclude = runtimeParams.SiteExclude
	}
	if _, ok := provided["time_range"]; ok {
		merged.TimeRange = runtimeParams.TimeRange
	}
	if _, ok := provided["country_include"]; ok {
		merged.CountryInclude = runtimeParams.CountryInclude
	}
	if _, ok := provided["language_include"]; ok {
		merged.LanguageInclude = runtimeParams.LanguageInclude
	}
	return merged
}

func validateQueritParams(params queritParams) error {
	if params.Count < 1 {
		return fmt.Errorf("count must be at least 1")
	}
	if params.ChunksPerDoc != nil && (*params.ChunksPerDoc < 1 || *params.ChunksPerDoc > 3) {
		return fmt.Errorf("chunks_per_doc must be between 1 and 3")
	}
	if !isValidQueritTimeRange(params.TimeRange) {
		return fmt.Errorf("time_range must use dN, wN, mN, yN, or YYYY-MM-DDtoYYYY-MM-DD")
	}
	return nil
}

func isValidQueritTimeRange(value string) bool {
	return value == "" || queritRelativeTimeRangePattern.MatchString(value) || queritDateRangePattern.MatchString(value)
}

func buildQueritRequest(params queritParams) queritRequest {
	request := queritRequest{
		Query:        params.Query,
		Count:        params.Count,
		ChunksPerDoc: params.ChunksPerDoc,
	}
	filters := &queritFilters{}
	if len(params.SiteInclude) > 0 || len(params.SiteExclude) > 0 {
		filters.Sites = &queritIncludeExcludeFilter{Include: params.SiteInclude, Exclude: params.SiteExclude}
	}
	if strings.TrimSpace(params.TimeRange) != "" {
		filters.TimeRange = &queritDateFilter{Date: params.TimeRange}
	}
	if len(params.CountryInclude) > 0 {
		filters.Geo = &queritGeoFilter{Countries: &queritIncludeFilter{Include: params.CountryInclude}}
	}
	if len(params.LanguageInclude) > 0 {
		filters.Languages = &queritIncludeFilter{Include: params.LanguageInclude}
	}
	if filters.Sites != nil || filters.TimeRange != nil || filters.Geo != nil || filters.Languages != nil {
		request.Filters = filters
	}
	return request
}

func decodeQueritResponse(raw []byte) (map[string]any, error) {
	var decoded any
	decoder := json.NewDecoder(strings.NewReader(string(raw)))
	decoder.UseNumber()
	if err := decoder.Decode(&decoded); err != nil {
		return nil, fmt.Errorf("decode response: invalid JSON")
	}
	if err := decoder.Decode(&struct{}{}); err != io.EOF {
		if err == nil {
			return nil, fmt.Errorf("decode response: expected exactly one JSON value")
		}
		return nil, fmt.Errorf("decode response: trailing content")
	}
	response, ok := decoded.(map[string]any)
	if !ok || response == nil {
		return nil, fmt.Errorf("decode response: expected a JSON object")
	}
	if response["error"] != nil || response["_ERROR"] != nil {
		return nil, fmt.Errorf("provider reported an error")
	}
	resultsValue, exists := response["results"]
	if !exists {
		return response, nil
	}
	results, ok := resultsValue.(map[string]any)
	if !ok {
		return nil, fmt.Errorf("decode response: results must be a JSON object")
	}
	resultValue, exists := results["result"]
	if !exists {
		return response, nil
	}
	if _, ok := resultValue.([]any); !ok {
		return nil, fmt.Errorf("decode response: results.result must be a JSON array")
	}
	return response, nil
}

func waitForQueritRetry(ctx context.Context, attempt int) bool {
	delay := 200 * time.Millisecond
	for current := 1; current < attempt; current++ {
		delay *= 2
	}
	timer := time.NewTimer(delay)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}

// ComponentSpec returns the QueritSearch Canvas-facing metadata.
func (q *QueritTool) ComponentSpec() ComponentSpec {
	return ComponentSpec{

		Inputs: map[string]string{
			"api_key":          "Querit API key. Uses QUERIT_API_KEY when empty.",
			"query":            "Search query.",
			"count":            "Maximum number of documents.",
			"chunks_per_doc":   "Number of snippets per document.",
			"site_include":     "Sites that search results must include.",
			"site_exclude":     "Sites that search results must exclude.",
			"time_range":       "dN, wN, mN, yN, or YYYY-MM-DDtoYYYY-MM-DD.",
			"country_include":  "Countries that search results must include.",
			"language_include": "Languages that search results must include.",
		},
		Outputs: map[string]string{
			"formalized_content": "Rendered Querit references for downstream prompts.",
			"json":               "Complete raw Querit JSON response.",
		},
		InputForm: map[string]any{
			"api_key":          map[string]any{"name": "API key", "type": "password"},
			"query":            map[string]any{"name": "Query", "type": "line"},
			"count":            map[string]any{"name": "Count", "type": "line"},
			"chunks_per_doc":   map[string]any{"name": "Chunks per document", "type": "line"},
			"site_include":     map[string]any{"name": "Site include", "type": "line"},
			"site_exclude":     map[string]any{"name": "Site exclude", "type": "line"},
			"time_range":       map[string]any{"name": "Time range", "type": "line"},
			"country_include":  map[string]any{"name": "Country include", "type": "line"},
			"language_include": map[string]any{"name": "Language include", "type": "line"},
		},
	}
}

// BuildReferences converts results.result into RAGFlow retrieval references.
func (q *QueritTool) BuildReferences(_ context.Context, response map[string]any) ([]map[string]any, []map[string]any) {
	results, _ := response["results"].(map[string]any)
	return buildSearchReferences(envelopeSlice(results, "result"), func(item map[string]any) (string, any) {
		return webSearchText(item["snippet"]), 1
	})
}

func (q *QueritTool) BuildComponentOutputs(response map[string]any) map[string]any {
	chunks, _ := q.BuildReferences(context.Background(), response)
	return map[string]any{"json": response, "formalized_content": renderWebSearchReferences(chunks, webSearchPromptMaxTokens)}
}

func queritInt(value int) *int { return &value }

// Only local, credential-free messages may enter this envelope.
func queritErrorJSON(err error) string {
	raw, _ := json.Marshal(map[string]string{"_ERROR": queritToolName + ": " + err.Error()})
	return string(raw)
}
