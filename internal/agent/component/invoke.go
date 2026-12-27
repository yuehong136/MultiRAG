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

package component

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"

	"golang.org/x/net/html"
	"gorm.io/gorm"
	"multirag/internal/agent/runtime"

	agenttool "multirag/internal/agent/tool"
)

const componentNameInvoke = "Invoke"
const defaultInvokeTimeout = 30 * time.Second
const defaultInvokeContentCT = "application/json"
const maxInvokeResponseBody = 8 << 20

type httpExecutor func(context.Context, string, string, string, string, map[string]string) (*http.Response, error)
type httpExecutorKey struct{}

// executeHTTP keeps the controlled HTTP test boundary separate from the
// production transport, which pins DNS and blocks non-public addresses.
func executeHTTP(ctx context.Context, method, target, body, contentType string, headers map[string]string) (*http.Response, error) {
	if execute, ok := ctx.Value(httpExecutorKey{}).(httpExecutor); ok {
		return execute(ctx, method, target, body, contentType, headers)
	}
	helper := agenttool.NewHTTPHelper()
	return helper.DoUntrusted(ctx, method, target, body, contentType, headers)
}

func readHTTPBody(resp *http.Response) ([]byte, error) {
	if resp == nil || resp.Body == nil {
		return nil, errors.New("HTTP response body missing")
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxInvokeResponseBody+1))
	if err != nil {
		return nil, err
	}
	if len(body) > maxInvokeResponseBody {
		return nil, errors.New("HTTP response exceeds 8 MiB")
	}
	return body, nil
}

var invokeClockOrigin = time.Now()

type InvokeComponent struct {
	name     string
	defaults map[string]any
}

var invokeKeys = []string{"method", "url", "body", "headers", "timeout", "proxy", "content_type", "datatype", "clean_html"}

func validateInvokeOptions(values map[string]any) error {
	for _, key := range []string{"method", "url", "body", "proxy", "content_type", "datatype"} {
		if value, present := values[key]; present {
			if _, ok := value.(string); !ok {
				return &ParamError{Field: key, Reason: "must be a string"}
			}
		}
	}
	if raw, ok := values["clean_html"]; ok {
		if _, ok := raw.(bool); !ok {
			return &ParamError{Field: "clean_html", Reason: "must be a boolean"}
		}
	}
	if method, ok := values["method"].(string); ok && !runtime.VarRefPattern.MatchString(method) {
		switch strings.ToUpper(strings.TrimSpace(method)) {
		case http.MethodGet, http.MethodPost, http.MethodPut, http.MethodDelete:
		default:
			return fmt.Errorf("Invoke: invalid method %q", method)
		}
	}
	if target, ok := values["url"].(string); ok && target != "" && !runtime.VarRefPattern.MatchString(target) {
		parsed, err := url.Parse(target)
		if err != nil || parsed.Host == "" || (parsed.Scheme != "http" && parsed.Scheme != "https") {
			return &ParamError{Field: "url", Reason: "must be an HTTP(S) URL"}
		}
	}
	if proxy, _ := values["proxy"].(string); proxy != "" {
		u, err := url.Parse(proxy)
		if err != nil || u.Hostname() == "" || (u.Scheme != "http" && u.Scheme != "https") ||
			u.User != nil || (u.Path != "" && u.Path != "/") || u.RawQuery != "" || u.Fragment != "" {
			return &ParamError{Field: "proxy", Reason: "must be an HTTP(S) origin without credentials"}
		}
		// Reject unsafe literals when saving. DNS names must be resolved at
		// execution time so the validated answer is the one actually dialed.
		if net.ParseIP(u.Hostname()) != nil {
			if _, _, err := agenttool.ResolveAndValidate(proxy); err != nil {
				return &ParamError{Field: "proxy", Reason: "must use a public address"}
			}
		}
	}
	if _, present := values["timeout"]; present {
		value, ok := floatFrom(values, "timeout")
		if !ok || value <= 0 || value > 30 {
			return &ParamError{Field: "timeout", Reason: "must be a finite number greater than 0 and no more than 30"}
		}
	}
	if value, present := values["headers"]; present {
		switch headers := value.(type) {
		case map[string]string:
		case map[string]any:
			for _, value := range headers {
				if _, ok := value.(string); !ok {
					return &ParamError{Field: "headers", Reason: "must contain string values"}
				}
			}
		default:
			return &ParamError{Field: "headers", Reason: "must be a string map"}
		}
	}
	return nil
}

func NewInvokeComponent(params map[string]any) (Component, error) {
	params = cloneInvokeParams(params)
	if raw, ok := params["headers"].(string); ok {
		headers, err := invokeHeaders(raw)
		if err != nil {
			return nil, err
		}
		params["headers"] = headers
	}
	if err := validateInvokeOptions(params); err != nil {
		return nil, err
	}
	defaults := map[string]any{}
	if variables, ok := params["variables"].([]any); ok {
		owned := make([]any, 0, len(variables))
		for _, raw := range variables {
			if variable, ok := raw.(map[string]any); ok {
				owned = append(owned, cloneInvokeParams(variable))
			}
		}
		defaults["variables"] = owned
	}
	for _, key := range invokeKeys {
		if value, present := params[key]; present {
			defaults[key] = value
		}
	}
	// Own the nested header map so construction never borrows mutable caller data.
	if raw, present := defaults["headers"]; present {
		headers := map[string]string{}
		switch value := raw.(type) {
		case map[string]string:
			for k, v := range value {
				headers[k] = v
			}
		case map[string]any:
			for k, v := range value {
				headers[k] = v.(string)
			}
		}
		defaults["headers"] = headers
	}
	return &InvokeComponent{name: componentNameInvoke, defaults: defaults}, nil
}
func (i *InvokeComponent) Name() string { return i.name }
func (i *InvokeComponent) Invoke(ctx context.Context, _ *gorm.DB, inputs map[string]any) (output map[string]any, invokeErr error) {
	startedAt := time.Now()
	defer func() {
		if output == nil {
			return
		}
		output["_created_time"] = startedAt.Sub(invokeClockOrigin).Seconds()
		output["_elapsed_time"] = time.Since(startedAt).Seconds()
	}()

	merged := i.mergeInputs(inputs)
	if _, ok := merged["method"]; !ok {
		merged["method"] = http.MethodGet
	}
	if raw, ok := merged["headers"].(string); ok {
		headers, err := invokeHeaders(raw)
		if err != nil {
			return nil, err
		}
		merged["headers"] = headers
	}
	if err := validateInvokeOptions(merged); err != nil {
		return nil, err
	}
	for _, key := range []string{"method", "url", "body", "content_type"} {
		if text, ok := merged[key].(string); ok {
			resolved, err := resolvePrompt(ctx, text)
			if err != nil {
				return nil, fmt.Errorf("Invoke %s: %w", key, err)
			}
			merged[key] = resolved
		}
	}
	inputs = merged
	method, _ := inputs["method"].(string)
	method = strings.ToUpper(strings.TrimSpace(method))
	switch method {
	case http.MethodGet, http.MethodPost, http.MethodPut, http.MethodDelete:
	default:
		return nil, fmt.Errorf("Invoke: invalid method %q", method)
	}
	target, _ := inputs["url"].(string)
	if target == "" {
		return nil, errors.New("Invoke: url is required")
	}
	timeout := defaultInvokeTimeout
	if seconds, ok := floatFrom(inputs, "timeout"); ok {
		if seconds <= 0 || seconds > 30 {
			return nil, &ParamError{Field: "timeout", Reason: "must be between 0 and 30 seconds"}
		}
		timeout = time.Duration(seconds * float64(time.Second))
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	contentType, _ := inputs["content_type"].(string)
	if contentType == "" && (method == http.MethodPost || method == http.MethodPut) {
		contentType = defaultInvokeContentCT
	}
	body, _ := inputs["body"].(string)
	headers := map[string]string{}
	switch raw := inputs["headers"].(type) {
	case map[string]string:
		for key, value := range raw {
			headers[key] = value
		}
	case map[string]any:
		for key, value := range raw {
			headers[key] = value.(string)
		}
	}
	for key, value := range headers {
		resolved, err := resolvePrompt(ctx, value)
		if err != nil {
			return nil, fmt.Errorf("Invoke header: %w", err)
		}
		headers[key] = resolved
	}
	var resp *http.Response
	var err error
	if proxy, _ := inputs["proxy"].(string); proxy != "" {
		proxyHost, proxyIP, validationErr := agenttool.ResolveAndValidateContext(ctx, proxy)
		if validationErr != nil {
			return nil, fmt.Errorf("Invoke proxy: %w", validationErr)
		}
		helper := agenttool.NewHTTPHelper()
		resp, err = helper.DoPinnedWithProxy(ctx, method, target, body, contentType, headers, proxy, proxyHost, proxyIP)
	} else {
		resp, err = executeHTTP(ctx, method, target, body, contentType, headers)
	}
	if err != nil {
		return nil, fmt.Errorf("Invoke: %w", err)
	}
	payload, err := readHTTPBody(resp)
	if err != nil {
		return nil, fmt.Errorf("Invoke: %w", err)
	}
	bodyStr := string(payload)
	if cleanHTML, _ := inputs["clean_html"].(bool); cleanHTML {
		bodyStr = stripHTMLTags(bodyStr)
	}
	return map[string]any{"result": bodyStr}, nil
}

// GetInputForm returns the variables an Invoke node accepts from the
// surrounding canvas. The HTTP method, URL, headers, and timeout are node
// configuration, while variables are supplied at run time.
func (i *InvokeComponent) GetInputForm() map[string]any {
	form := make(map[string]any)
	variables, _ := i.defaults["variables"].([]any)
	for _, raw := range variables {
		variable, ok := raw.(map[string]any)
		if !ok {
			continue
		}
		ref := strings.TrimSpace(stringParam(variable["ref"]))
		if ref == "" {
			continue
		}
		name := strings.TrimSpace(stringParam(variable["key"]))
		if name == "" {
			name = ref
		}
		form[ref] = map[string]any{"type": "line", "name": name}
	}
	return form
}

func (i *InvokeComponent) mergeInputs(inputs map[string]any) map[string]any {
	merged := cloneInvokeParams(i.defaults)
	for key, value := range inputs {
		if _, configured := merged[key]; !configured {
			merged[key] = value
		}
	}
	return merged
}

func cloneInvokeParams(params map[string]any) map[string]any {
	cloned := make(map[string]any, len(params))
	for key, value := range params {
		cloned[key] = value
	}
	return cloned
}

func invokeHeaders(raw any) (map[string]any, error) {
	if raw == nil {
		return nil, nil
	}
	if headers, ok := raw.(map[string]any); ok {
		return headers, nil
	}
	text, ok := raw.(string)
	if !ok || strings.TrimSpace(text) == "" {
		return nil, nil
	}
	var headers map[string]any
	if err := json.Unmarshal([]byte(text), &headers); err != nil {
		return nil, fmt.Errorf("Invoke: headers must be a JSON object: %w", err)
	}
	if headers == nil {
		return nil, errors.New("Invoke: headers must be a JSON object")
	}
	return headers, nil
}
func (i *InvokeComponent) Stream(ctx context.Context, db *gorm.DB, inputs map[string]any) (<-chan map[string]any, error) {
	out, err := i.Invoke(ctx, db, inputs)
	if err != nil {
		return nil, err
	}
	ch := make(chan map[string]any, 1)
	ch <- out
	close(ch)
	return ch, nil
}
func (i *InvokeComponent) Inputs() map[string]string {
	return map[string]string{"method": "GET, POST, PUT or DELETE", "url": "Public HTTP(S) URL; redirects are disabled", "proxy": "Optional public HTTP(S) proxy; destination must be a public IP literal", "body": "Request body", "headers": "String request headers", "timeout": "Maximum 30 seconds", "content_type": "Request Content-Type", "clean_html": "Strip markup from the response text", "datatype": "Requested response datatype"}
}
func (i *InvokeComponent) Outputs() map[string]string {
	return map[string]string{"result": "Response body, maximum 8 MiB"}
}
func init() { Register(componentNameInvoke, NewInvokeComponent) }

func stripHTMLTags(s string) string {
	var text strings.Builder
	tokens := html.NewTokenizer(strings.NewReader(s))
	hidden := ""
	for {
		switch tokens.Next() {
		case html.ErrorToken:
			return strings.TrimSpace(text.String())
		case html.StartTagToken:
			name, _ := tokens.TagName()
			if tag := string(name); tag == "script" || tag == "style" {
				hidden = tag
			}
		case html.EndTagToken:
			name, _ := tokens.TagName()
			if string(name) == hidden {
				hidden = ""
			}
		case html.TextToken:
			if hidden == "" {
				text.Write(tokens.Text())
			}
		}
	}
}
