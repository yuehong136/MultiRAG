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

package sandbox

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"multirag/internal/agent/tool"
	"multirag/internal/dao"
	"time"
)

// ManagerClient executes a CodeExec call in a provisioned provider instance.
type ManagerClient struct {
	manager *ProviderManager
}

func NewManagerClient() *ManagerClient {
	return &ManagerClient{manager: DefaultManager()}
}

func (c *ManagerClient) ExecuteCode(ctx context.Context, req tool.SandboxRequest) (response *tool.SandboxResponse, err error) {
	if c == nil || c.manager == nil {
		return nil, tool.ErrSandboxNotWired
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if !c.manager.IsConfigured() {
		if dao.DB == nil {
			return nil, tool.ErrSandboxNotWired
		}
		if err := c.manager.LoadFromSettings(ctx); err != nil {
			return nil, err
		}
	}
	provider := c.manager.Provider()
	if provider == nil {
		return nil, tool.ErrSandboxNotWired
	}
	switch provider.ProviderType() {
	case ProviderLocal, ProviderSSH:
		return nil, errors.New("sandbox: direct host execution is unavailable to Canvas")
	case ProviderAliyun:
		return nil, ErrAliyunExecuteUnavailable
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	language := normalizeLanguage(req.Lang)
	if language == "" {
		return nil, errors.New("sandbox: unsupported language")
	}
	timeout := req.Timeout
	if timeout == 0 {
		timeout = 30
	}
	if _, err := validateTimeout(timeout); err != nil {
		return nil, err
	}

	ctx, cancel := context.WithTimeout(ctx, time.Duration(timeout)*time.Second)
	defer cancel()
	instance, err := provider.CreateInstance(ctx, language)
	if err != nil {
		return nil, fmt.Errorf("sandbox: create instance: %w", err)
	}
	if instance == nil || instance.InstanceID == "" {
		return nil, errors.New("sandbox: provider did not return an instance")
	}
	defer func() {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
		defer cancel()
		if destroyErr := provider.DestroyInstance(cleanup, instance); destroyErr != nil {
			response = nil
			err = errors.Join(err, fmt.Errorf("sandbox: destroy instance: %w", destroyErr))
		}
	}()
	result, err := provider.ExecuteCode(ctx, instance, req.Script, language, timeout, req.Arguments)
	if err != nil {
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if result == nil {
		return nil, errors.New("sandbox: provider did not return a result")
	}

	structured, _ := result.Metadata["structured_result"].(map[string]any)
	if structured == nil {
		structured, _ = result.Metadata["result"].(map[string]any)
	}
	returned := result.Stdout
	if value, ok := structured["value"]; ok && structured["present"] == true {
		if text, ok := value.(string); ok {
			returned = text
		} else {
			data, err := json.Marshal(value)
			if err != nil {
				return nil, fmt.Errorf("sandbox: encode structured result: %w", err)
			}
			returned = string(data)
		}
	}
	return &tool.SandboxResponse{Stdout: result.Stdout, Stderr: result.Stderr, ExitCode: result.ExitCode,
		Returned: returned, StructuredResult: structured, Metadata: result.Metadata}, nil
}
