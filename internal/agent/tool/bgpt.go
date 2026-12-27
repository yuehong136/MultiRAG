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
	"crypto/sha1"
	"encoding/json"
	"fmt"
	"github.com/cloudwego/eino/components/tool"
	"github.com/cloudwego/eino/schema"
	"math/big"
	"multirag/internal/tokenizer"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

const bgptToolName = "bgpt_search"

const bgptToolDescription = "Search scientific papers via BGPT (bgpt.pro) and return structured evidence " +
	"extracted from full-text studies: methods, sample sizes, results, limitations, conflicts of interest, " +
	"data/code availability, study blind spots, quality scores, and falsification prompts."

// bgptEndpoint is the BGPT search URL.
const bgptEndpoint = "https://bgpt.pro/api/mcp-search"

// bgptParams is the JSON shape the model sends into InvokableRun.
type bgptParams struct {
	Query      string `json:"query"`
	MaxResults int    `json:"num_results"`
	APIKey     string `json:"-"`
	DaysBack   int    `json:"days_back,omitempty"`
}

// bgptResult is one paper in the result list.
type bgptResult struct {
	Title              string `json:"title"`
	Authors            string `json:"authors"`
	Journal            string `json:"journal"`
	Year               string `json:"year"`
	DOI                string `json:"doi"`
	URL                string `json:"url"`
	Abstract           string `json:"abstract"`
	Methods            string `json:"methods"`
	SampleSize         string `json:"sample_size"`
	Results            string `json:"results"`
	Limitations        string `json:"limitations"`
	ConflictOfInterest string `json:"conflict_of_interest"`
	DataAvailability   string `json:"data_availability"`
	BlindSpots         string `json:"blind_spots"`
	Falsify            string `json:"falsify"`
}

// bgptEnv is what the model sees.
type bgptEnv struct {
	Results []bgptResult `json:"results"`
	Error   string       `json:"_ERROR,omitempty"`
}

// bgptResponse is the upstream BGPT API envelope.
type bgptResponse struct {
	Results []map[string]interface{} `json:"results"`
}

// BGPTTool searches scientific papers via bgpt.pro.
type BGPTTool struct {
	helper   *HTTPHelper
	defaults bgptParams
}

// NewBGPTTool returns a BGPTTool using the default HTTPHelper.
func NewBGPTTool() *BGPTTool {
	return NewBGPTToolWith(NewHTTPHelper())
}

// NewBGPTToolWith returns a BGPTTool with the given helper.
func NewBGPTToolWith(h *HTTPHelper) *BGPTTool {
	if h == nil {
		h = NewHTTPHelper()
	}
	return &BGPTTool{helper: h, defaults: bgptParams{MaxResults: 10}}
}

// Info returns the tool's metadata for the chat model.
func (b *BGPTTool) Info(_ context.Context) (*schema.ToolInfo, error) {
	return &schema.ToolInfo{
		Name: bgptToolName,
		Desc: bgptToolDescription,
		ParamsOneOf: schema.NewParamsOneOfByParams(map[string]*schema.ParameterInfo{
			"query": {
				Type:     schema.String,
				Desc:     "Natural-language scientific search query.",
				Required: true,
			},
			"num_results": {
				Type:     schema.Integer,
				Desc:     "Maximum number of results. Defaults to 10.",
				Required: false,
			},
			"days_back": {
				Type:     schema.Integer,
				Desc:     "Optional recency filter (e.g. 365 for last year).",
				Required: false,
			},
		}),
	}, nil
}

// InvokableRun performs the BGPT search.
func (b *BGPTTool) InvokableRun(ctx context.Context, argsJSON string, _ ...tool.Option) (string, error) {
	p := b.defaults
	if err := json.Unmarshal([]byte(argsJSON), &p); err != nil || strings.TrimSpace(p.Query) == "" || p.MaxResults <= 0 || p.DaysBack < 0 {
		err := fmt.Errorf("bgpt: invalid search arguments")
		return bgptErrJSON(err), err
	}
	reqBody := map[string]interface{}{
		"query":       strings.TrimSpace(p.Query),
		"num_results": p.MaxResults,
	}
	if p.APIKey != "" {
		reqBody["api_key"] = p.APIKey
	}
	if p.DaysBack > 0 {
		reqBody["days_back"] = p.DaysBack
	}

	bodyBytes, err := json.Marshal(reqBody)
	if err != nil {
		return bgptErrJSON(err), err
	}

	ctx, cancel := context.WithTimeout(ctx, 25*time.Second)
	defer cancel()
	resp, err := b.helper.Do(ctx, http.MethodPost, bgptEndpoint, string(bodyBytes), "application/json", map[string]string{"Accept": "application/json"})
	if err != nil {
		if ctx.Err() != nil {
			err = ctx.Err()
		} else {
			err = fmt.Errorf("bgpt: request failed")
		}
		return bgptErrJSON(err), err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		err := fmt.Errorf("bgpt: upstream returned %d", resp.StatusCode)
		return bgptErrJSON(err), err
	}
	var raw bgptResponse
	if decodeToolJSON(resp.Body, &raw) != nil || raw.Results == nil {
		err := fmt.Errorf("bgpt: invalid response")
		return bgptErrJSON(err), err
	}
	if ctx.Err() != nil {
		return bgptErrJSON(ctx.Err()), ctx.Err()
	}
	raw.Results = raw.Results[:min(p.MaxResults, len(raw.Results))]
	results := make([]bgptResult, 0, len(raw.Results))
	for _, r := range raw.Results {
		if r == nil {
			err := fmt.Errorf("bgpt: invalid result")
			return bgptErrJSON(err), err
		}
		results = append(results, bgptResult{
			Title:              strVal(r["title"]),
			Authors:            strVal(r["authors"]),
			Journal:            strVal(r["journal"]),
			Year:               strVal(r["year"]),
			DOI:                strVal(r["doi"]),
			URL:                strVal(r["url"]),
			Abstract:           strVal(r["abstract"]),
			Methods:            firstStr(r, "methods_and_experimental_techniques", "methods"),
			SampleSize:         firstStr(r, "sample_size_and_population_characteristics", "sample_size_and_population", "sample_size"),
			Results:            firstStr(r, "results_and_conclusions", "results"),
			Limitations:        firstStr(r, "paper_limitations_and_biases", "limitations"),
			ConflictOfInterest: firstStr(r, "conflict_of_interest_statements", "conflict_of_interest"),
			DataAvailability:   firstStr(r, "data_availability_statements", "data_availability"),
			BlindSpots:         firstStr(r, "study_blindspots", "blind_spots"),
			Falsify:            firstStr(r, "how_to_falsify", "falsify"),
		})
	}

	env := bgptEnv{Results: results}
	out, err := json.Marshal(env)
	return string(out), err
}

func bgptErrJSON(err error) string {
	env := bgptEnv{Error: err.Error()}
	b, _ := json.Marshal(env)
	return string(b)
}

func strVal(v interface{}) string {
	if v == nil {
		return ""
	}
	if s, ok := v.(string); ok {
		return strings.TrimSpace(s)
	}
	data, _ := json.Marshal(v)
	return string(data)
}

func firstStr(m map[string]interface{}, keys ...string) string {
	for _, k := range keys {
		if s := strVal(m[k]); s != "" {
			return s
		}
	}
	return ""
}

// WithAPIKey creates a request-scoped credential override without adding the
// credential to the arguments or the model-visible tool schema.
func (b *BGPTTool) WithAPIKey(key string) *BGPTTool {
	copy := *b
	copy.defaults.APIKey = key
	return &copy
}

var bgptNewlinePattern = regexp.MustCompile(`\n+`)

var bgptDataImagePattern = regexp.MustCompile(`!?\[[a-z]+\]\(data:image/png;base64,[ 0-9A-Za-z/_=+\-]+\)`)

const bgptPromptMaxTokens = 200000

func (b *BGPTTool) ComponentSpec() ComponentSpec {
	return ComponentSpec{
		Inputs: map[string]string{
			"query":     "Scientific search query.",
			"days_back": "Optional recency filter in days.",
			"top_n":     "Maximum number of results.",
		},
		Outputs: map[string]string{
			"formalized_content": "Rendered scientific paper references for downstream prompts.",
			"json":               "Raw BGPT result list.",
		},
		InputForm: map[string]any{
			"query": map[string]any{"name": "Query", "type": "line"},
		},
	}
}

func (b *BGPTTool) BuildReferences(_ context.Context, envelope map[string]any) ([]map[string]any, []map[string]any) {
	return buildBGPTReferences(envelope)
}

func (b *BGPTTool) BuildComponentOutputs(envelope map[string]any) map[string]any {
	results := envelopeSlice(envelope, "results")
	chunks, _ := buildBGPTReferences(envelope)
	return map[string]any{
		"formalized_content": renderBGPTReferences(chunks, bgptPromptMaxTokens),
		"json":               results,
	}
}

func buildBGPTReferences(envelope map[string]any) ([]map[string]any, []map[string]any) {
	results := envelopeSlice(envelope, "results")
	chunks := make([]map[string]any, 0, len(results))
	docAggs := make([]map[string]any, 0, len(results))
	for _, result := range results {
		paper, ok := result.(map[string]any)
		if !ok {
			continue
		}
		content := bgptDataImagePattern.ReplaceAllString(formatBGPTPaper(paper), "")
		content = truncateBGPTRunes(content, 10000)
		if content == "" {
			continue
		}
		documentID := strconv.FormatInt(bgptHashInt(content, 100000000), 10)
		displayID := strconv.FormatInt(bgptHashInt(documentID, 500), 10)
		title := bgptFirstField(paper, "title")
		if title == "-" {
			title = "Untitled"
		}
		resultURL := bgptFirstField(paper, "url", "doi")
		if resultURL == "-" {
			resultURL = ""
		}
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
			"url":           resultURL,
		})
		docAggs = append(docAggs, map[string]any{"doc_name": title, "doc_id": documentID, "count": 1, "url": resultURL})
	}
	return chunks, docAggs
}

func formatBGPTPaper(paper map[string]any) string {
	lines := []string{
		"Title: " + bgptFirstField(paper, "title"),
		"Authors: " + bgptFirstField(paper, "authors"),
		"Journal: " + bgptFirstField(paper, "journal"),
		"Year: " + bgptFirstField(paper, "year"),
		"DOI: " + bgptFirstField(paper, "doi"),
		"Abstract: " + bgptFirstField(paper, "abstract"),
		"Methods: " + bgptFirstField(paper, "methods_and_experimental_techniques", "methods"),
		"Sample size / population: " + bgptFirstField(paper, "sample_size_and_population_characteristics", "sample_size_and_population", "sample_size"),
		"Results: " + bgptFirstField(paper, "results_and_conclusions", "results"),
		"Limitations: " + bgptFirstField(paper, "paper_limitations_and_biases", "limitations"),
		"Conflicts of interest: " + bgptFirstField(paper, "conflict_of_interest_statements", "conflict_of_interest"),
		"Data availability: " + bgptFirstField(paper, "data_availability_statements", "data_availability"),
		"Blind spots: " + bgptFirstField(paper, "study_blindspots", "blind_spots"),
		"How to falsify: " + bgptFirstField(paper, "how_to_falsify", "falsify"),
	}
	return strings.Join(lines, "\n")
}

func bgptFirstField(paper map[string]any, keys ...string) string {
	for _, key := range keys {
		value, ok := paper[key]
		if !ok || value == nil {
			continue
		}
		text := strings.TrimSpace(fmt.Sprint(value))
		if text != "" {
			return text
		}
	}
	return "-"
}

func renderBGPTReferences(chunks []map[string]any, maxTokens int) string {
	usedTokens := 0
	blocks := make([]string, 0, len(chunks))
	for _, chunk := range chunks {
		content := fmt.Sprint(chunk["content"])
		block := strings.Join([]string{
			"\nID: " + fmt.Sprint(chunk["id"]),
			"├── Title: " + bgptNewlinePattern.ReplaceAllString(fmt.Sprint(chunk["document_name"]), " "),
			"├── URL: " + bgptNewlinePattern.ReplaceAllString(fmt.Sprint(chunk["url"]), " "),
			"└── Content:\n" + content,
		}, "\n")
		blockTokens := tokenizer.NumTokensFromString(block)
		if maxTokens > 0 && float64(usedTokens+blockTokens) > float64(maxTokens)*0.97 {
			break
		}
		usedTokens += blockTokens
		blocks = append(blocks, block)
	}
	return strings.Join(blocks, "\n")
}

func bgptHashInt(value string, modulus int64) int64 {
	digest := sha1.Sum([]byte(value))
	number := new(big.Int).SetBytes(digest[:])
	return new(big.Int).Mod(number, big.NewInt(modulus)).Int64()
}

func truncateBGPTRunes(value string, limit int) string {
	if utf8.RuneCountInString(value) <= limit {
		return value
	}
	return string([]rune(value)[:limit])
}
