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
	"fmt"
	"net/http"
	"strings"
	"time"

	"github.com/cloudwego/eino/components/tool"
	"github.com/cloudwego/eino/schema"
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
