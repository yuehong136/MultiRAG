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

// Package component implements the Browser Canvas extraction node.
package component

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"multirag/internal/agent/runtime"
	"net/http"
	"strings"
	"time"

	"gorm.io/gorm"
)

const componentNameBrowser = "Browser"

// browserParam accepts the stored Canvas browser options. Only a transient extraction session is opened.
type browserParam struct {
	LLMID string `json:"llm_id"`

	Prompts string `json:"prompts"`

	MaxSteps         int   `json:"max_steps"`
	Headless         *bool `json:"headless"`
	EnableDefaultExt *bool `json:"enable_default_extensions"`
	ChromiumSandbox  *bool `json:"chromium_sandbox"`
	PersistSession   *bool `json:"persist_session"`

	URL     string `json:"url"`
	Timeout int    `json:"timeout"`
}

// Update copies a fresh param map into the receiver. The
// `llm_id`/`model_id` and `prompts`/`prompt` alias pairs collapse
// onto the same field; the first non-empty value wins.
func (p *browserParam) Update(conf map[string]any) error {
	if conf == nil {
		conf = map[string]any{}
	}
	if v, ok := stringFrom(conf, "llm_id"); ok && v != "" {
		p.LLMID = v
	}
	if v, ok := stringFrom(conf, "model_id"); ok && v != "" && p.LLMID == "" {
		p.LLMID = v
	}
	if v, ok := stringFrom(conf, "prompts"); ok && v != "" {
		p.Prompts = v
	}
	if v, ok := stringFrom(conf, "prompt"); ok && v != "" && p.Prompts == "" {
		p.Prompts = v
	}
	if v, ok := intFrom(conf, "max_steps"); ok {
		p.MaxSteps = v
	} else {
		p.MaxSteps = 0
	}
	if v, ok := boolFrom(conf, "headless"); ok {
		p.Headless = &v
	}
	if v, ok := boolFrom(conf, "enable_default_extensions"); ok {
		p.EnableDefaultExt = &v
	}
	if v, ok := boolFrom(conf, "chromium_sandbox"); ok {
		p.ChromiumSandbox = &v
	}
	if v, ok := boolFrom(conf, "persist_session"); ok {
		p.PersistSession = &v
	}
	if v, ok := stringFrom(conf, "url"); ok {
		p.URL = v
	}
	if v, ok := intFrom(conf, "timeout"); ok {
		p.Timeout = v
	} else {
		p.Timeout = 0
	}
	return nil
}

func (p *browserParam) Check() error {
	if p.Prompts == "" {
		return &ParamError{Field: "prompts", Reason: "required (or prompt alias)"}
	}
	if p.MaxSteps < 0 {
		return &ParamError{Field: "max_steps", Reason: "must be non-negative"}
	}
	if p.Timeout < 0 || p.Timeout > 30 {
		return &ParamError{Field: "timeout", Reason: "must be between 0 and 30 seconds"}
	}
	return nil
}

// AsDict returns the param as a plain map (for serialization / debug).
func (p *browserParam) AsDict() map[string]any {
	out := map[string]any{
		"llm_id":    p.LLMID,
		"model_id":  p.LLMID, // alias echoed
		"prompts":   p.Prompts,
		"prompt":    p.Prompts, // alias echoed
		"max_steps": p.MaxSteps,
		"url":       p.URL,
		"timeout":   p.Timeout,
	}
	if p.Headless != nil {
		out["headless"] = *p.Headless
	}
	if p.EnableDefaultExt != nil {
		out["enable_default_extensions"] = *p.EnableDefaultExt
	}
	if p.ChromiumSandbox != nil {
		out["chromium_sandbox"] = *p.ChromiumSandbox
	}
	if p.PersistSession != nil {
		out["persist_session"] = *p.PersistSession
	}
	return out
}

// BrowserComponent is the canvas Browser node. Owns its static
// param and delegates each extraction to StagehandInvoker.
type BrowserComponent struct {
	name  string
	param browserParam
}

// NewBrowserComponent constructs a Browser from the DSL param map.
func NewBrowserComponent(params map[string]any) (Component, error) {
	if err := rejectBrowserCredentials(params); err != nil {
		return nil, err
	}
	p := &browserParam{}
	if err := p.Update(params); err != nil {
		return nil, fmt.Errorf("Browser: param update: %w", err)
	}
	if err := p.Check(); err != nil {
		return nil, fmt.Errorf("Browser: param check: %w", err)
	}
	return &BrowserComponent{
		name:  componentNameBrowser,
		param: *p,
	}, nil
}

// Name returns the registered component name.
func (b *BrowserComponent) Name() string { return b.name }

// BrowserModel is resolved by the service against the authenticated tenant's chat binding.
type BrowserModel struct{ TenantID, ModelName, BaseURL, APIKey string }

type browserResolverKey struct{}
type browserModelResolver func(context.Context, *gorm.DB, string) (BrowserModel, error)

func WithBrowserModelResolver(ctx context.Context, resolve func(context.Context, *gorm.DB, string) (BrowserModel, error)) context.Context {
	return context.WithValue(ctx, browserResolverKey{}, browserModelResolver(resolve))
}

func rejectBrowserCredentials(values map[string]any) error {
	for _, k := range []string{"api_key", "base_url", "driver", "tenant_id", "api_base", "user_data_dir", "downloads_path"} {
		if _, ok := values[k]; ok {
			return &ParamError{Field: k, Reason: "cannot be supplied by the workflow"}
		}
	}
	return nil
}

// The shared v1 reference pattern includes spaces outside the braces. Preserve
// those literal parts of a browser instruction when expanding its variables.
func resolveBrowserTemplate(text string, state *runtime.CanvasState) (string, error) {
	var resolveErr error
	out := runtime.VarRefPattern.ReplaceAllStringFunc(text, func(match string) string {
		if resolveErr != nil {
			return match
		}
		left, right := strings.IndexByte(match, '{'), strings.LastIndexByte(match, '}')
		var value string
		value, resolveErr = runtime.ResolveTemplate(match[left:right+1], state)
		return match[:left] + value + match[right+1:]
	})
	return out, resolveErr
}

func (b *BrowserComponent) Invoke(ctx context.Context, db *gorm.DB, inputs map[string]any) (map[string]any, error) {
	if err := rejectBrowserCredentials(inputs); err != nil {
		return nil, err
	}
	state, _, err := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
	if err != nil || state == nil {
		return nil, errors.New("Browser: missing canvas state")
	}
	template := b.param.Prompts
	if override, ok := inputs["prompts"].(string); ok && strings.TrimSpace(override) != "" {
		template = override
	}
	prompt, err := resolveBrowserTemplate(template, state)
	if err != nil {
		return nil, fmt.Errorf("Browser: template: %w", err)
	}
	resolve, ok := ctx.Value(browserResolverKey{}).(browserModelResolver)
	if !ok || resolve == nil {
		return nil, errors.New("Browser: tenant model resolver is required")
	}
	timeout := 30 * time.Second
	if b.param.Timeout > 0 {
		timeout = time.Duration(b.param.Timeout) * time.Second
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	model, err := resolve(ctx, db, b.param.LLMID)
	if ctxErr := ctx.Err(); ctxErr != nil {
		return nil, ctxErr
	}
	if err != nil || model.TenantID == "" || model.ModelName == "" || model.APIKey == "" {
		return nil, errors.New("Browser: authorized chat model unavailable")
	}
	req := RunExtractRequest{BrowserModel: model, Instruction: prompt, Headless: b.param.Headless, Schema: map[string]any{"type": "string"}}
	target := b.param.URL
	if urlInput, ok := inputs["url"].(string); ok && urlInput != "" {
		target = urlInput
	}
	// The Go extractor works with one inert page. A direct debug source
	// follows the same destination checks, byte limit and redirect policy.
	if raw, ok := inputs["upload_sources"]; ok && raw != nil {
		source, ok := raw.(string)
		if !ok {
			return nil, errors.New("Browser: upload_sources expects a single HTTP(S) text source")
		}
		if source = strings.TrimSpace(source); source != "" {
			target = source
		}
	}
	status := 0
	if target != "" {
		target, err = resolveBrowserTemplate(target, state)
		if err != nil {
			return nil, err
		}
		// The existing transport pins each destination and validates redirects.
		// Render inert text in Chromium so embedded resources cannot make new requests.
		resp, err := executeHTTP(ctx, http.MethodGet, target, "", "", map[string]string{"Accept": "text/plain,text/html"})
		if err != nil {
			return nil, fmt.Errorf("Browser: fetch: %w", err)
		}
		page, err := readHTTPBody(resp)
		if err != nil {
			return nil, err
		}
		status = resp.StatusCode
		if status < 200 || status >= 300 {
			return nil, fmt.Errorf("Browser: page returned HTTP %d", status)
		}
		req.PageText = string(page)
	}
	contentJSON, err := getDefaultStagehandInvoker().RunExtract(ctx, req)
	if err != nil {
		return nil, fmt.Errorf("Browser: extract: %w", err)
	}
	var content *string
	if err = json.Unmarshal([]byte(contentJSON), &content); err != nil || content == nil {
		return nil, errors.New("Browser: expected a string extraction")
	}
	return map[string]any{"content": *content, "downloaded_files": []map[string]any{}, "url": target, "status": status, "size": len(*content), "model_id": b.param.LLMID, "prompt": template}, nil
}

func (b *BrowserComponent) Stream(ctx context.Context, db *gorm.DB, inputs map[string]any) (<-chan map[string]any, error) {
	out, err := b.Invoke(ctx, db, inputs)
	if err != nil {
		return nil, err
	}
	ch := make(chan map[string]any, 1)
	ch <- out
	close(ch)
	return ch, nil
}
func (b *BrowserComponent) Inputs() map[string]string {
	return map[string]string{"llm_id": "Tenant chat model selector (model_id alias).", "prompts": "Extraction instruction (prompt alias).", "upload_sources": "Single HTTP(S) text source.", "url": "Optional HTTP(S) page.", "headless": "Headless browser (default true).", "timeout": "Time limit in seconds (default 30)."}
}
func (b *BrowserComponent) GetInputForm() map[string]any {
	return map[string]any{
		"prompts":        map[string]any{"type": "paragraph", "name": "Prompts"},
		"upload_sources": map[string]any{"type": "line", "name": "Upload sources"},
	}
}

func (b *BrowserComponent) Outputs() map[string]string {
	return map[string]string{"content": "Extracted text.", "downloaded_files": "Empty list.", "url": "Requested page.", "status": "Page HTTP status.", "size": "Extracted text size in bytes.", "model_id": "Requested binding.", "prompt": "Configured instruction."}
}
func init() { Register(componentNameBrowser, NewBrowserComponent) }
