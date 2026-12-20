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

// Aliyun Code Interpreter control-plane integration. The pinned SDK does not
// implement the authenticated data plane used by the Python provider.
package sandbox

import (
	"multirag/internal/common"

	"context"
	"errors"
	"fmt"
	"net"
	"net/url"
	"strings"
	"time"

	"github.com/alibabacloud-go/agentrun-20250910/v5/client"
	agentrun "github.com/alibabacloud-go/agentrun-20250910/v5/client"
	openapiutil "github.com/alibabacloud-go/darabonba-openapi/v2/utils"
)

// aliyunDefaultRegion is the canonical region baked into the Python
// side. Operators override via AGENTRUN_REGION.
const aliyunDefaultRegion = "cn-hangzhou"

// ErrAliyunExecuteUnavailable indicates that this SDK version exposes the
// control plane without the authenticated code-interpreter data-plane API.
var ErrAliyunExecuteUnavailable = errors.New("aliyun: authenticated sandbox execution is unavailable in the pinned Go SDK")

// AliyunCodeInterpreterProvider is the Go port of
// `agent/sandbox/providers/aliyun_codeinterpreter.py::AliyunCodeInterpreterProvider`.
type AliyunCodeInterpreterProvider struct {
	accessKeyID     string
	accessKeySecret string
	accountID       string
	region          string
	templateName    string
	timeout         int // seconds, hard cap 30
	executeHost     string

	sdk *client.Client

	initialized bool
}

// newAliyunProviderFromEnv reads AGENTRUN_* env vars and returns a
// provider ready for Initialize. We do NOT call Initialize here —
// the manager does it on first use so env changes are picked up.
func newAliyunProviderFromEnv() *AliyunCodeInterpreterProvider {
	return newAliyunProviderFromConfig(aliyunConfigFromEnv())
}

// aliyunConfigFromEnv builds a config map from the AGENTRUN_*
// env vars, mirroring the admin-panel settings JSON shape.
func aliyunConfigFromEnv() map[string]any {
	return map[string]any{
		"ACCESS_KEY_ID":     common.GetEnv(common.EnvAgentRunAccessKeyID),
		"ACCESS_KEY_SECRET": common.GetEnv(common.EnvAgentRunAccessKeySecret),
		"ACCOUNT_ID":        common.GetEnv(common.EnvAgentRunAccountID),
		"REGION":            common.GetEnv(common.EnvAgentRunRegion),
		"TEMPLATE_NAME":     common.GetEnv(common.EnvAgentRunTemplateName),
		"EXECUTE_HOST":      common.GetEnv(common.EnvAgentRunExecuteHost),
		"TIMEOUT":           common.GetEnv(common.EnvAgentRunTimeout),
	}
}

// newAliyunProviderFromConfig builds the provider from a JSON
// config map (as stored in the system_settings table for the
// aliyun_codeinterpreter provider). The config keys mirror the
// env-var names without the AGENTRUN_ prefix.
func newAliyunProviderFromConfig(cfg map[string]any) *AliyunCodeInterpreterProvider {
	p := &AliyunCodeInterpreterProvider{
		accessKeyID:     configString(cfg, "ACCESS_KEY_ID"),
		accessKeySecret: configString(cfg, "ACCESS_KEY_SECRET"),
		accountID:       configString(cfg, "ACCOUNT_ID"),
		region:          configString(cfg, "REGION"),
		templateName:    configString(cfg, "TEMPLATE_NAME"),
		executeHost:     configString(cfg, "EXECUTE_HOST"),
	}
	if p.region == "" {
		p.region = aliyunDefaultRegion
	}
	p.timeout = configInt(cfg, "TIMEOUT", 30)
	// Hard cap matches the Python side.
	if p.timeout <= 0 || p.timeout > 30 {
		p.timeout = 30
	}
	return p
}

// ProviderType returns ProviderAliyun.
func (p *AliyunCodeInterpreterProvider) ProviderType() ProviderType {
	return ProviderAliyun
}

// Initialize constructs the agentrun SDK client and probes the
// service via ListCodeInterpreters. The Go SDK does all the auth
// and credential work for us.
func (p *AliyunCodeInterpreterProvider) Initialize(ctx context.Context) error {
	if p.accessKeyID == "" || p.accessKeySecret == "" {
		return errors.New("aliyun: AGENTRUN_ACCESS_KEY_ID and AGENTRUN_ACCESS_KEY_SECRET are required")
	}
	if p.accountID == "" {
		return errors.New("aliyun: AGENTRUN_ACCOUNT_ID is required")
	}

	if err := ctx.Err(); err != nil {
		return err
	}
	milliseconds := p.timeout * 1000
	cfg := &openapiutil.Config{
		AccessKeyId:     &p.accessKeyID,
		AccessKeySecret: &p.accessKeySecret,
		Type:            stringPtr("access_key"),
		RegionId:        &p.region,
		ReadTimeout:     &milliseconds,
		ConnectTimeout:  &milliseconds,
	}
	if p.executeHost != "" {
		endpoint := p.executeHost
		if strings.Contains(endpoint, "://") {
			u, err := url.Parse(endpoint)
			if err != nil || u.Host == "" || u.User != nil || (u.Path != "" && u.Path != "/") || u.RawQuery != "" || u.Fragment != "" {
				return errors.New("aliyun: invalid control-plane endpoint")
			}
			if u.Scheme != "https" && !(u.Scheme == "http" && net.ParseIP(u.Hostname()).IsLoopback()) {
				return errors.New("aliyun: control-plane endpoint requires HTTPS")
			}
			endpoint, cfg.Protocol = u.Host, &u.Scheme
		}
		cfg.Endpoint = &endpoint
	}
	// The SDK wants the user agent to identify us; harmless if
	// omitted but useful in agentrun access logs.
	ua := "multirag-go-agent"
	cfg.UserAgent = &ua

	sdk, err := agentrun.NewClient(cfg)
	if err != nil {
		return fmt.Errorf("aliyun: build agentrun client: %w", err)
	}
	p.sdk = sdk
	// Probe via ListCodeInterpreters — same call Python uses for
	// health_check. We accept any non-error response (empty list
	// is valid for new accounts).
	listReq := &client.ListCodeInterpretersRequest{}
	if _, err := sdk.ListCodeInterpreters(listReq); err != nil {
		return fmt.Errorf("aliyun: health probe (ListCodeInterpreters): %w", err)
	}

	p.initialized = true
	return nil
}

// SupportedLanguages mirrors the Python provider.
func (p *AliyunCodeInterpreterProvider) SupportedLanguages() []string {
	return []string{"python", "javascript"}
}

// CreateInstance calls CreateCodeInterpreter via the SDK and returns
// the CodeInterpreterId as the instance handle.
func (p *AliyunCodeInterpreterProvider) CreateInstance(ctx context.Context, template string) (*SandboxInstance, error) {
	if !p.initialized {
		return nil, fmt.Errorf("aliyun: provider not initialized")
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	lang := normalizeLanguage(template)
	if lang == "" {
		return nil, fmt.Errorf("aliyun: unsupported language %q", template)
	}

	templateName := p.templateName
	if templateName == "" {
		// Match the Python side: try `ragflow-{language}-default`,
		// create it if it doesn't exist.
		templateName = fmt.Sprintf("ragflow-%s-default", lang)
	}

	// NOTE: Go SDK v5.8.4's CreateCodeInterpreterInput does not
	// expose a TemplateName field. The Python SDK creates the
	// template via the high-level `Template.create()` API and
	// then references it from `Sandbox.create(template_name=...)`.
	// Until the Go SDK exposes a template API or the
	// CreateCodeInterpreterInput grows a TemplateName field, the
	// configured templateName is recorded in metadata only — the
	// create call falls back to aliyun's default template.
	_ = templateName

	timeout := int32(p.timeout)
	input := &client.CreateCodeInterpreterInput{
		CodeInterpreterName:       stringPtr("ragflow-" + lang + "-" + time.Now().UTC().Format("20060102T150405Z")),
		SessionIdleTimeoutSeconds: &timeout,
	}
	req := &client.CreateCodeInterpreterRequest{
		Body: input,
	}

	resp, err := p.sdk.CreateCodeInterpreter(req)
	if err != nil {
		return nil, fmt.Errorf("aliyun: CreateCodeInterpreter: %w", err)
	}
	if resp == nil || resp.Body == nil || resp.Body.Data == nil || resp.Body.Data.CodeInterpreterId == nil {
		return nil, fmt.Errorf("aliyun: CreateCodeInterpreter returned empty response")
	}
	id := *resp.Body.Data.CodeInterpreterId

	return &SandboxInstance{
		InstanceID: id,
		Provider:   ProviderAliyun,
		Status:     derefString(resp.Body.Data.Status),
		Metadata: map[string]any{
			"language":      lang,
			"region":        p.region,
			"account_id":    p.accountID,
			"template_name": templateName,
			"created_at":    time.Now().UTC().Format(time.RFC3339),
		},
	}, nil
}

// ExecuteCode requires the separate authenticated sandbox data plane.
func (p *AliyunCodeInterpreterProvider) ExecuteCode(ctx context.Context, _ *SandboxInstance, _, _ string, _ int, _ map[string]any) (*ExecutionResult, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return nil, ErrAliyunExecuteUnavailable
}

// DestroyInstance releases the interpreter using the signed control plane.
func (p *AliyunCodeInterpreterProvider) DestroyInstance(ctx context.Context, inst *SandboxInstance) error {
	if !p.initialized {
		return fmt.Errorf("aliyun: provider not initialized")
	}
	if inst == nil || inst.InstanceID == "" {
		return fmt.Errorf("aliyun: instance id required")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	id := inst.InstanceID
	if _, err := p.sdk.DeleteCodeInterpreter(&id); err != nil {
		return fmt.Errorf("aliyun: DeleteCodeInterpreter(%s): %w", id, err)
	}
	return nil
}

// HealthCheck calls ListCodeInterpreters. We use the SDK call so
// the response goes through the same auth / retry path the create
// call uses.
func (p *AliyunCodeInterpreterProvider) HealthCheck(ctx context.Context) error {
	if p.sdk == nil {
		return errors.New("aliyun: provider not initialized")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	_, err := p.sdk.ListCodeInterpreters(&client.ListCodeInterpretersRequest{})
	if err != nil {
		return fmt.Errorf("aliyun: ListCodeInterpreters: %w", err)
	}
	return nil
}

func stringPtr(s string) *string { return &s }

func derefString(p *string) string {
	if p == nil {
		return ""
	}
	return *p
}
