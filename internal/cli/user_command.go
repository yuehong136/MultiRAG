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
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"multirag/internal/entity/models"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strings"
	"time"
)

// PingServer pings the server to check if it's alive.
// Returns a BenchmarkRawResponse when iterations > 1 (benchmark mode).
func (c *MultiRAGClient) PingServer(cmd *Command) (ResponseIf, error) {
	// Get iterations from command params (for benchmark)
	iterations := 1
	if val, ok := cmd.Params["iterations"].(int); ok && val > 1 {
		iterations = val
	}

	if iterations > 1 {
		// Benchmark mode: multiple iterations
		return c.HTTPClient.RequestWithIterations("GET", c.pingPath(), "web", nil, nil, iterations)
	}

	// Single ping mode
	resp, err := c.HTTPClient.Request("GET", c.pingPath(), "web", nil, nil)
	if err != nil {
		fmt.Printf("Error: %v\n", err)
		return nil, err
	}

	if pingResponseOK(resp) {
		return &SimpleResponse{Code: 0, Message: "Server is alive"}, nil
	}
	return nil, fmt.Errorf("server is down: HTTP %d", resp.StatusCode)
}

// ShowServerVersion shows the API server version (user mode).
// Aligned with Python /api/v1/system/version (RESTful), so the /api/v1 base.
func (c *MultiRAGClient) ShowServerVersion(cmd *Command) (ResponseIf, error) {
	// Get iterations from command params (for benchmark)
	iterations := 1
	if val, ok := cmd.Params["iterations"].(int); ok && val > 1 {
		iterations = val
	}

	if iterations > 1 {
		// Benchmark mode: multiple iterations
		return c.HTTPClient.RequestWithIterations("GET", "/system/version", "web", nil, nil, iterations)
	}

	// Single mode
	resp, err := c.HTTPClient.Request("GET", "/system/version", "web", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to show version: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to show version: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result KeyValueResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("show version failed: invalid JSON (%w)", err)
	}
	result.Key = "version"
	result.Duration = 0

	return &result, nil
}

// ListConfigs lists the server configuration as key/value rows (user mode).
func (c *MultiRAGClient) ListConfigs(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	// Get iterations from command params (for benchmark)
	iterations := 1
	if val, ok := cmd.Params["iterations"].(int); ok && val > 1 {
		iterations = val
	}

	if iterations > 1 {
		// Benchmark mode: multiple iterations
		return c.HTTPClient.RequestWithIterations("GET", "/system/configs", "web", nil, nil, iterations)
	}

	// Single mode
	resp, err := c.HTTPClient.Request("GET", "/system/configs", "web", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list configs: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to list configs: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var response CommonDataResponse
	if err = json.Unmarshal(resp.Body, &response); err != nil {
		return nil, fmt.Errorf("list configs failed: invalid JSON (%w)", err)
	}

	var result CommonResponse
	result.Code = 0
	result.Data, err = GetConfigs(&response.Data)
	if err != nil {
		return nil, fmt.Errorf("failed to list configs: %w", err)
	}
	result.Duration = 0
	return &result, nil
}

// GetConfigs flattens the server configuration payload into key/value rows.
// The payload mirrors the Go Config struct, so JSON keys are the exported
// field names (PascalCase) and ports decode as float64.
func GetConfigs(config *map[string]interface{}) ([]map[string]interface{}, error) {
	if config == nil {
		return nil, fmt.Errorf("config is nil")
	}
	result := []map[string]interface{}{}

	result = append(result, map[string]interface{}{
		"key":   "redis_host",
		"value": GetHost(config, "Redis", "Host", "Port"),
	})

	if docEngine, ok := (*config)["DocEngine"].(map[string]interface{}); ok {
		engineType, _ := docEngine["Type"].(string)
		result = append(result, map[string]interface{}{
			"key":   "doc_engine",
			"value": engineType,
		})
		switch engineType {
		case "elasticsearch":
			esCfg, _ := docEngine["ES"].(map[string]interface{})
			esHost, _ := esCfg["Hosts"].(string)
			result = append(result, map[string]interface{}{
				"key":   "elasticsearch_host",
				"value": esHost,
			})
		case "infinity":
			infinityCfg, _ := docEngine["Infinity"].(map[string]interface{})
			infinityHost, _ := infinityCfg["URI"].(string)
			result = append(result, map[string]interface{}{
				"key":   "infinity_host",
				"value": infinityHost,
			})
		case "milvus":
			milvusCfg, _ := docEngine["Milvus"].(map[string]interface{})
			milvusHost, _ := milvusCfg["Hosts"].(string)
			result = append(result, map[string]interface{}{
				"key":   "milvus_host",
				"value": milvusHost,
			})
		default:
			return nil, fmt.Errorf("unknown doc engine: %s", engineType)
		}
	}

	if logConfig, ok := (*config)["Log"].(map[string]interface{}); ok {
		level, _ := logConfig["Level"].(string)
		result = append(result, map[string]interface{}{
			"key":   "log_level",
			"value": level,
		})
	}

	if databaseConfig, ok := (*config)["Database"].(map[string]interface{}); ok {
		driver, _ := databaseConfig["Driver"].(string)
		result = append(result, map[string]interface{}{
			"key":   "database",
			"value": driver,
		})
		result = append(result, map[string]interface{}{
			"key":   "database_host",
			"value": GetHost(config, "Database", "Host", "Port"),
		})
	}

	if language, ok := (*config)["Language"].(string); ok {
		result = append(result, map[string]interface{}{
			"key":   "language",
			"value": language,
		})
	}

	result = append(result, map[string]interface{}{
		"key":   "admin",
		"value": GetHost(config, "Admin", "Host", "Port"),
	})

	if storageEngineConfig, ok := (*config)["StorageEngine"].(map[string]interface{}); ok {
		engineType, _ := storageEngineConfig["Type"].(string)
		result = append(result, map[string]interface{}{
			"key":   "storage_engine",
			"value": engineType,
		})
		switch engineType {
		case "minio":
			minioCfg, _ := storageEngineConfig["Minio"].(map[string]interface{})
			minioHost, _ := minioCfg["Host"].(string)
			result = append(result, map[string]interface{}{
				"key":   "minio_host",
				"value": minioHost,
			})
		case "s3":
			s3Cfg, _ := storageEngineConfig["S3"].(map[string]interface{})
			s3Host, _ := s3Cfg["EndpointURL"].(string)
			result = append(result, map[string]interface{}{
				"key":   "s3_host",
				"value": s3Host,
			})
		case "oss":
			ossCfg, _ := storageEngineConfig["OSS"].(map[string]interface{})
			ossHost, _ := ossCfg["EndpointURL"].(string)
			result = append(result, map[string]interface{}{
				"key":   "oss_host",
				"value": ossHost,
			})
		default:
			return nil, fmt.Errorf("unknown storage engine: %s", engineType)
		}
	}

	return result, nil
}

// GetHost builds a "host:port" string from a nested config section.
// Returns an empty string when the section or its host/port fields are absent.
func GetHost(config *map[string]interface{}, section, hostKey, portKey string) string {
	if config == nil {
		return ""
	}
	if sub, ok := (*config)[section].(map[string]interface{}); ok {
		host, hostOk := sub[hostKey].(string)
		port, portOk := sub[portKey].(float64)
		if hostOk && portOk {
			return fmt.Sprintf("%s:%.0f", host, port)
		}
	}
	return ""
}

// SetLogLevel changes the server log level at runtime (user mode).
func (c *MultiRAGClient) SetLogLevel(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	logLevel, ok := cmd.Params["level"].(string)
	if !ok {
		return nil, fmt.Errorf("no log level")
	}

	payload := map[string]interface{}{
		"level": logLevel,
	}

	resp, err := c.HTTPClient.Request("PUT", "/system/log", "web", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to change log level: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to change log level: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result SimpleResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("change log level failed: invalid JSON (%w)", err)
	}
	result.Code = 0
	result.Duration = 0
	return &result, nil
}

// ListUserDatasets lists datasets for current user (user mode)
func (c *MultiRAGClient) ListUserDatasets(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	// Check for benchmark iterations
	iterations := 1
	if val, ok := cmd.Params["iterations"].(int); ok && val > 1 {
		iterations = val
	}

	// Use API-token (Bearer) auth when a token is configured, otherwise the web
	// session token. Mirrors ragflow's authKind selection (useAPIToken -> "api").
	authKind := "web"
	if c.HTTPClient.APIKey != "" {
		authKind = "api"
	}

	if iterations > 1 {
		// Benchmark mode - return raw result for benchmark stats
		return c.HTTPClient.RequestWithIterations("GET", "/datasets", authKind, nil, nil, iterations)
	}

	// Normal mode
	resp, err := c.HTTPClient.Request("GET", "/datasets", authKind, nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list datasets: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to list datasets: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}

	code, ok := resJSON["code"].(float64)
	if !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return nil, fmt.Errorf("failed to list datasets: %s", msg)
	}

	data, ok := resJSON["data"].([]interface{})
	if !ok {
		return nil, fmt.Errorf("invalid response format")
	}

	// Convert to slice of maps
	tableData := make([]map[string]interface{}, 0, len(data))
	for _, kb := range data {
		if kbMap, ok := kb.(map[string]interface{}); ok {
			// Remove avatar field
			delete(kbMap, "avatar")
			tableData = append(tableData, kbMap)
		}
	}

	return &CommonResponse{Code: 0, Data: tableData}, nil
}

// getDatasetID gets dataset ID by name
func (c *MultiRAGClient) getDatasetID(datasetName string) (string, error) {
	resp, err := c.HTTPClient.Request("GET", "/datasets", "api", nil, nil)
	if err != nil {
		return "", fmt.Errorf("failed to list datasets: %w", err)
	}

	if resp.StatusCode != 200 {
		return "", fmt.Errorf("failed to list datasets: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return "", fmt.Errorf("invalid JSON response: %w", err)
	}

	code, ok := resJSON["code"].(float64)
	if !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return "", fmt.Errorf("failed to list datasets: %s", msg)
	}

	data, ok := resJSON["data"].([]interface{})
	if !ok {
		return "", fmt.Errorf("invalid response format")
	}

	for _, kb := range data {
		if kbMap, ok := kb.(map[string]interface{}); ok {
			if name, _ := kbMap["name"].(string); name == datasetName {
				if id, _ := kbMap["id"].(string); id != "" {
					return id, nil
				}
			}
		}
	}

	return "", fmt.Errorf("dataset '%s' not found", datasetName)
}

// formatEmptyArray converts empty arrays to "[]" string
func formatEmptyArray(v interface{}) string {
	if v == nil {
		return "[]"
	}
	switch val := v.(type) {
	case []interface{}:
		if len(val) == 0 {
			return "[]"
		}
	case []string:
		if len(val) == 0 {
			return "[]"
		}
	case []int:
		if len(val) == 0 {
			return "[]"
		}
	}
	return fmt.Sprintf("%v", v)
}

// SearchOnDatasets searches for chunks in specified datasets (user mode)
func (c *MultiRAGClient) SearchOnDatasets(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	payload, err := c.searchPayload(cmd)
	if err != nil {
		return nil, err
	}

	// Check for benchmark iterations
	iterations := 1
	if val, ok := cmd.Params["iterations"].(int); ok && val > 1 {
		iterations = val
	}

	if iterations > 1 {
		// Benchmark mode - return raw result for benchmark stats
		return c.HTTPClient.RequestWithIterations("POST", "/datasets/search", "api", nil, payload, iterations)
	}

	// Normal mode
	resp, err := c.HTTPClient.Request("POST", "/datasets/search", "api", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to search on datasets: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to search on datasets: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}

	code, ok := resJSON["code"].(float64)
	if !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return nil, fmt.Errorf("failed to search on datasets: %s", msg)
	}

	data, ok := resJSON["data"].(map[string]interface{})
	if !ok {
		return nil, fmt.Errorf("invalid response format")
	}

	chunks, ok := data["chunks"].([]interface{})
	if !ok {
		return nil, fmt.Errorf("invalid response format: chunks not found")
	}

	// Convert to slice of maps for printing
	tableData := make([]map[string]interface{}, 0, len(chunks))
	for _, chunk := range chunks {
		if chunkMap, ok := chunk.(map[string]interface{}); ok {
			row := map[string]interface{}{
				"id":                chunkMap["chunk_id"],
				"content":           chunkMap["content_with_weight"],
				"document_id":       chunkMap["doc_id"],
				"dataset_id":        chunkMap["kb_id"],
				"docnm_kwd":         chunkMap["docnm_kwd"],
				"image_id":          chunkMap["image_id"],
				"similarity":        chunkMap["similarity"],
				"term_similarity":   chunkMap["term_similarity"],
				"vector_similarity": chunkMap["vector_similarity"],
			}
			// Add optional fields that may be empty arrays
			if v, ok := chunkMap["doc_type_kwd"]; ok {
				row["doc_type_kwd"] = formatEmptyArray(v)
			}
			if v, ok := chunkMap["important_kwd"]; ok {
				row["important_kwd"] = formatEmptyArray(v)
			}
			if v, ok := chunkMap["mom_id"]; ok {
				row["mom_id"] = formatEmptyArray(v)
			}
			if v, ok := chunkMap["positions"]; ok {
				row["positions"] = formatEmptyArray(v)
			}
			if v, ok := chunkMap["content_ltks"]; ok {
				row["content_ltks"] = v
			}
			tableData = append(tableData, row)
		}
	}

	return &CommonResponse{Code: 0, Data: tableData}, nil
}

// CreateToken creates a new API token for the current user (user mode)
func (c *MultiRAGClient) CreateToken(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	resp, err := c.HTTPClient.Request("POST", "/system/tokens", "web", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to create token: %w", err)
	}
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to create token: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}
	if code, ok := resJSON["code"].(float64); !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return nil, fmt.Errorf("failed to create token: %s", msg)
	}

	if data, ok := resJSON["data"].(map[string]interface{}); ok {
		return &CommonDataResponse{Code: 0, Data: data}, nil
	}
	return &SimpleResponse{Code: 0, Message: "Token created successfully"}, nil
}

// ListTokens lists all API tokens for the current user (user mode)
func (c *MultiRAGClient) ListTokens(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	resp, err := c.HTTPClient.Request("GET", "/system/tokens", "web", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list tokens: %w", err)
	}
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to list tokens: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}
	if code, ok := resJSON["code"].(float64); !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return nil, fmt.Errorf("failed to list tokens: %s", msg)
	}

	tableData := make([]map[string]interface{}, 0)
	if data, ok := resJSON["data"].([]interface{}); ok {
		for _, item := range data {
			if m, ok := item.(map[string]interface{}); ok {
				tableData = append(tableData, m)
			}
		}
	}
	return &CommonResponse{Code: 0, Data: tableData}, nil
}

// DropToken deletes an API token for the current user (user mode)
func (c *MultiRAGClient) DropToken(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	token, ok := cmd.Params["token"].(string)
	if !ok {
		return nil, fmt.Errorf("token not provided")
	}

	resp, err := c.HTTPClient.Request("DELETE", fmt.Sprintf("/system/tokens/%s", token), "web", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to drop token: %w", err)
	}
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to drop token: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}
	if code, ok := resJSON["code"].(float64); !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return nil, fmt.Errorf("failed to drop token: %s", msg)
	}

	return &SimpleResponse{Code: 0, Message: "Token dropped successfully"}, nil
}

// CreateChunkStore creates a table for a dataset in doc engine
func (c *MultiRAGClient) CreateChunkStore(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("USER mode required")
	}
	payload := map[string]interface{}{}
	dataset, _ := cmd.Params["dataset_name"].(string)
	if strings.TrimSpace(dataset) == "" {
		return nil, fmt.Errorf("dataset required")
	}
	size, ok := cmd.Params["vector_size"].(int)
	if !ok || size <= 0 {
		return nil, fmt.Errorf("positive vector size required")
	}
	payload["vector_size"] = size
	id, err := c.documentDatasetID(dataset)
	if err != nil {
		return nil, err
	}
	payload["kb_id"] = id
	response, err := c.HTTPClient.Request("POST", "/tenant/chunk_store", "api", nil, payload)
	if err != nil {
		return nil, err
	}
	if err := checkAuthResponse("CreateChunkStore", response); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: "CreateChunkStore succeeded"}, nil
}

func (c *MultiRAGClient) DropChunkStore(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("USER mode required")
	}
	payload := map[string]interface{}{}
	dataset, _ := cmd.Params["dataset_name"].(string)
	if strings.TrimSpace(dataset) == "" {
		return nil, fmt.Errorf("dataset required")
	}
	id, err := c.documentDatasetID(dataset)
	if err != nil {
		return nil, err
	}
	payload["kb_id"] = id
	response, err := c.HTTPClient.Request("DELETE", "/tenant/chunk_store", "api", nil, payload)
	if err != nil {
		return nil, err
	}
	if err := checkAuthResponse("DropChunkStore", response); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: "DropChunkStore succeeded"}, nil
}

func (c *MultiRAGClient) CreateMetadataStore(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("USER mode required")
	}
	payload := map[string]interface{}{}
	response, err := c.HTTPClient.Request("POST", "/tenant/metadata_store", "api", nil, payload)
	if err != nil {
		return nil, err
	}
	if err := checkAuthResponse("CreateMetadataStore", response); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: "CreateMetadataStore succeeded"}, nil
}

func (c *MultiRAGClient) DropMetadataStore(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("USER mode required")
	}
	payload := map[string]interface{}{}
	response, err := c.HTTPClient.Request("DELETE", "/tenant/metadata_store", "api", nil, payload)
	if err != nil {
		return nil, err
	}
	if err := checkAuthResponse("DropMetadataStore", response); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: "DropMetadataStore succeeded"}, nil
}

func (c *MultiRAGClient) AddProvider(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider name not provided")
	}

	// Build payload
	payload := map[string]interface{}{
		"provider_name": providerName,
	}

	resp, err := c.HTTPClient.Request("PUT", "/providers", "web", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to add provider: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to add provider: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result SimpleResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("add provider failed: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}

	result.Duration = 0
	return &result, nil
}

// ListProviders lists all providers
// LIST PROVIDERS

// ListProviders lists all providers
// LIST PROVIDERS
func (c *MultiRAGClient) ListProviders(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	resp, err := c.HTTPClient.Request("GET", "/providers", "web", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list providers: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to list providers: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result CommonResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("list providers failed: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}

	result.Duration = 0
	return &result, nil
}

// DeleteProvider deletes a provider
// DELETE PROVIDER <name>

// DeleteProvider deletes a provider
// DELETE PROVIDER <name>
func (c *MultiRAGClient) DeleteProvider(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider name not provided")
	}

	url := fmt.Sprintf("/providers/%s", providerName)

	// Build payload
	payload := map[string]interface{}{
		"llm_factory": providerName,
	}

	resp, err := c.HTTPClient.Request("DELETE", url, "web", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to delete provider: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to delete provider: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result SimpleResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("delete provider failed: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}

	result.Duration = 0
	return &result, nil
}

// CreateProviderInstance creates a new provider instance
// CREATE PROVIDER <name> INSTANCE <instance_name> [KEY] <api_key> [URL <base_url>] [REGION <region>]

// CreateProviderInstance creates a new provider instance
// CREATE PROVIDER <name> INSTANCE <instance_name> [KEY] <api_key> [URL <base_url>] [REGION <region>]
func (c *MultiRAGClient) CreateProviderInstance(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	if c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("please login first")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider name not provided")
	}

	instanceName, ok := cmd.Params["instance_name"].(string)
	if !ok {
		return nil, fmt.Errorf("instance name not provided")
	}

	apiKey, ok := cmd.Params["api_key"].(string)
	if !ok {
		return nil, fmt.Errorf("API key not provided")
	}

	url := fmt.Sprintf("/providers/%s/instances", providerName)

	payload := map[string]interface{}{
		"instance_name": instanceName,
		"api_key":       apiKey,
		"base_url":      cmd.Params["base_url"],
		"region":        cmd.Params["region"],
	}

	resp, err := c.HTTPClient.Request("POST", url, "api", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to create provider instance: %w", err)
	}

	return modelMutationResponse(resp.StatusCode, resp.Body, "create provider instance")
}

func (c *MultiRAGClient) ListProviderInstances(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider name not provided")
	}

	url := fmt.Sprintf("/providers/%s/instances", providerName)

	resp, err := c.HTTPClient.Request("GET", url, "web", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list instances: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to list instances: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result CommonResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("list instances failed: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}

	result.Duration = 0
	return &result, nil
}

// ShowProviderInstance shows details of a specific instance
// SHOW INSTANCE <name> FROM PROVIDER <name>

// ShowProviderInstance shows details of a specific instance
// SHOW INSTANCE <name> FROM PROVIDER <name>
func (c *MultiRAGClient) ShowProviderInstance(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	instanceName, ok := cmd.Params["instance_name"].(string)
	if !ok {
		return nil, fmt.Errorf("instance name not provided")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider name not provided")
	}

	url := fmt.Sprintf("/providers/%s/instances/%s", providerName, instanceName)

	resp, err := c.HTTPClient.Request("GET", url, "web", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to show instance: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to show instance: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result CommonDataResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("show instance failed: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}

	result.Duration = 0
	return &result, nil
}

// ShowInstanceBalance shows balance of a specific instance
// SHOW BALANCE FROM <provider_name> <instance_name>
func (c *MultiRAGClient) ShowInstanceBalance(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	if c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication is required")
	}

	instanceName, ok := cmd.Params["instance_name"].(string)
	if !ok {
		return nil, fmt.Errorf("instance name not provided")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider name not provided")
	}

	url := fmt.Sprintf("/providers/%s/instances/%s/balance", url.PathEscape(providerName), url.PathEscape(instanceName))

	resp, err := c.HTTPClient.Request("GET", url, "api", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to show balance: %w", err)
	}

	if err := checkAuthResponse("show balance", resp); err != nil {
		return nil, err
	}

	var result CommonDataResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("show balance failed: invalid JSON (%w)", err)
	}

	if result.Data == nil {
		return nil, fmt.Errorf("show balance returned no data")
	}
	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}

	result.Duration = 0
	return &result, nil
}

// AlterProviderInstance renames a provider instance
// ALTER INSTANCE <name> NAME <new_name> FROM PROVIDER <name>

// AlterProviderInstance renames a provider instance
// ALTER INSTANCE <name> NAME <new_name> FROM PROVIDER <name>
func (c *MultiRAGClient) AlterProviderInstance(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	instanceName, ok := cmd.Params["instance_name"].(string)
	if !ok {
		return nil, fmt.Errorf("instance name not provided")
	}

	newName, ok := cmd.Params["new_name"].(string)
	if !ok {
		return nil, fmt.Errorf("new name not provided")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider name not provided")
	}

	url := fmt.Sprintf("/providers/%s/instances/%s", providerName, instanceName)

	payload := map[string]interface{}{
		"llm_name": newName,
	}

	resp, err := c.HTTPClient.Request("PUT", url, "web", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to alter instance: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to alter instance: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result SimpleResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("alter instance failed: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}

	result.Duration = 0
	return &result, nil
}

// DropProviderInstance deletes a provider instance
// DROP INSTANCE <name> FROM PROVIDER <name>

// DropProviderInstance deletes a provider instance
// DROP INSTANCE <name> FROM PROVIDER <name>
func (c *MultiRAGClient) DropProviderInstance(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	if c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("please login first")
	}

	instanceName, ok := cmd.Params["instance_name"].(string)
	if !ok {
		return nil, fmt.Errorf("instance name not provided")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider name not provided")
	}

	payload := map[string]interface{}{
		"instances": []string{instanceName},
	}

	path := fmt.Sprintf("/providers/%s/instances", url.PathEscape(providerName))

	resp, err := c.HTTPClient.Request("DELETE", path, "api", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to drop instance: %w", err)
	}

	return modelMutationResponse(resp.StatusCode, resp.Body, "drop instance")
}

func (c *MultiRAGClient) ListInstanceModels(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}
	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider_name not provided")
	}
	instanceName, ok := cmd.Params["instance_name"].(string)
	if !ok {
		return nil, fmt.Errorf("instance_name not provided")
	}

	var endPoint string
	endPoint = fmt.Sprintf("/providers/%s/instances/%s/models", url.PathEscape(providerName), url.PathEscape(instanceName))

	resp, err := c.HTTPClient.Request("GET", endPoint, "api", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list instance models: %w", err)
	}

	if err := checkAuthResponse("list instance models", resp); err != nil {
		return nil, err
	}

	var result CommonResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("failed to list instance models: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}
	result.Duration = 0
	return &result, nil
}

func (c *MultiRAGClient) EnableOrDisableModel(cmd *Command, status string) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	modelName, ok := cmd.Params["model_name"].(string)
	if !ok {
		return nil, fmt.Errorf("model name not provided")
	}

	instanceName, ok := cmd.Params["instance_name"].(string)
	if !ok {
		return nil, fmt.Errorf("instance name not provided")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider name not provided")
	}

	url := fmt.Sprintf("/providers/%s/instances/%s/models/%s", providerName, instanceName, modelName)

	payload := map[string]interface{}{
		"status": status,
	}

	resp, err := c.HTTPClient.Request("PATCH", url, "web", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to enable/disable model: %w", err)
	}
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to enable/disable model: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}
	var result SimpleResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("enable/disable model failed: invalid JSON (%w)", err)
	}
	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}
	result.Duration = 0
	return &result, nil
}

func (c *MultiRAGClient) ChatToModel(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	var selection string
	if raw, ok := cmd.Params["model_name"].(string); ok && raw != "" {
		selection = raw
	} else if c.CurrentModel != nil {
		selection = c.CurrentModel.Model + "@" + c.CurrentModel.Instance + "@" + c.CurrentModel.Provider
	}
	payload, err := modelSelectionPayload(selection)
	if err != nil {
		return nil, err
	}

	message, _ := cmd.Params["message"].(string)
	thinking, _ := cmd.Params["thinking"].(bool)
	stream, _ := cmd.Params["stream"].(bool)
	effort, _ := cmd.Params["effort"].(string)
	verbosity, _ := cmd.Params["verbosity"].(string)
	content, err := chatContent(message, cmd.Params["content_inputs"])
	if err != nil {
		return nil, err
	}
	messages := []models.Message{{Role: "user", Content: content}}
	if err := models.ValidateMessages(messages); err != nil {
		return nil, err
	}
	url := "/chat/completions"
	payload["messages"], payload["stream"], payload["thinking"] = messages, stream, thinking

	if thinking {
		payload["effort"] = effort
		payload["verbosity"] = verbosity
	}

	if stream {
		startTime := time.Now()
		reader, err := c.HTTPClient.RequestStream("POST", url, "api", nil, payload)
		if err != nil {
			return nil, chatRequestError(err)
		}
		defer reader.Close()

		scanner := bufio.NewScanner(reader)
		scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
		completed := false
		var fullMessage strings.Builder
		reasoningPrint, messagePrint := true, true
		for scanner.Scan() {
			line := scanner.Text()
			if strings.HasPrefix(line, "data:") {
				data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
				if data == "[DONE]" {
					completed = true
				}
				if strings.HasPrefix(data, "[REASONING]") {
					data = strings.TrimPrefix(data, "[REASONING]")
					if reasoningPrint {
						fmt.Print("Thinking: ")
						reasoningPrint = false
						thinking = true
					}
					fmt.Print(data)
					_ = os.Stdout.Sync()
				}
				if strings.HasPrefix(data, "[MESSAGE]") {
					data = strings.TrimPrefix(data, "[MESSAGE]")
					if messagePrint {
						if thinking {
							fmt.Println()
						}
						fmt.Print("Answer: ")
						messagePrint = false
					}
					fmt.Print(data)
					_ = os.Stdout.Sync()
					fullMessage.WriteString(data)
				}
			} else if strings.HasPrefix(line, "event:") && strings.TrimSpace(strings.TrimPrefix(line, "event:")) == "error" {
				if scanner.Scan() {
					errData := strings.TrimSpace(strings.TrimPrefix(scanner.Text(), "data:"))
					return nil, fmt.Errorf("chat error: %s", errData)
				}
				return nil, fmt.Errorf("chat error: received error event from server")
			}
		}
		duration := time.Since(startTime).Seconds()
		if err := scanner.Err(); err != nil {
			return nil, chatRequestError(err)
		}
		if !completed {
			return nil, chatRequestError(io.ErrUnexpectedEOF)
		}
		fmt.Println()
		return &StreamMessageResponse{Code: 0, Message: fullMessage.String(), Duration: duration}, nil
	}

	resp, err := c.HTTPClient.Request("POST", url, "api", nil, payload)
	if err != nil {
		return nil, chatRequestError(err)
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("failed to chat model: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}
	var result NonStreamResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("failed to chat model: invalid JSON (%w)", err)
	}
	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}
	return &result, nil
}

// CheckProviderWithKey checks credentials without saving a provider instance.
func (c *MultiRAGClient) CheckProviderWithKey(cmd *Command) (ResponseIf, error) {
	if c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("API token not set. Please login first")
	}
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}
	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok || strings.TrimSpace(providerName) == "" {
		return nil, fmt.Errorf("provider name not provided")
	}
	payload := make(map[string]interface{})
	for _, field := range []string{"api_key", "region", "base_url"} {
		value, present := cmd.Params[field]
		if !present && field != "api_key" {
			continue
		}
		text, ok := value.(string)
		if !ok {
			return nil, fmt.Errorf("%s must be a string", field)
		}
		payload[field] = text
	}
	path := fmt.Sprintf("/providers/%s/connection", url.PathEscape(providerName))
	resp, err := c.HTTPClient.RequestBounded(http.MethodPost, path, "api", nil, payload, 64*1024)
	if err != nil {
		// Transport errors may contain a URL, proxy credentials or response text.
		return nil, fmt.Errorf("failed to check provider connection")
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("failed to check provider connection: HTTP %d", resp.StatusCode)
	}
	var result struct {
		Code *int `json:"code"`
	}
	if err := json.Unmarshal(resp.Body, &result); err != nil || result.Code == nil {
		return nil, fmt.Errorf("check provider connection failed: invalid response")
	}
	if *result.Code != 0 {
		return nil, fmt.Errorf("check provider connection failed: code %d", *result.Code)
	}
	// Never print a remote message/data value that might echo credentials.
	return &SimpleResponse{Code: 0, Message: "success"}, nil
}

func (c *MultiRAGClient) CheckProviderConnection(cmd *Command) (ResponseIf, error) {
	if c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("API token not set. Please login first")
	}
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}
	instanceName, ok := cmd.Params["instance_name"].(string)
	if !ok || instanceName == "" {
		return nil, fmt.Errorf("instance name not provided")
	}
	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok || providerName == "" {
		return nil, fmt.Errorf("provider name not provided")
	}

	url := fmt.Sprintf("/providers/%s/instances/%s/connection", providerName, instanceName)
	resp, err := c.HTTPClient.Request(http.MethodGet, url, "api", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to check provider connection: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("failed to check provider connection: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}
	var result SimpleResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("check provider connection failed: invalid JSON (%w)", err)
	}
	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}
	result.Duration = 0
	return &result, nil
}

// UseModel sets the current model for chat

// UseModel sets the current model for chat
func (c *MultiRAGClient) UseModel(cmd *Command) (ResponseIf, error) {
	if c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("API token not set. Please login first")
	}
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	modelIdentifier, ok := cmd.Params["model_identifier"].(string)
	if !ok || modelIdentifier == "" {
		return nil, fmt.Errorf("model identifier not provided")
	}

	names := strings.Split(modelIdentifier, "@")
	if len(names) != 3 {
		return nil, fmt.Errorf("model identifier must be in format 'model@instance@provider'")
	}

	c.CurrentModel = &CurrentModel{
		Provider: names[2],
		Instance: names[1],
		Model:    names[0],
	}

	var result SimpleResponse
	result.Code = 0
	result.Message = fmt.Sprintf("Current model set to: %s@%s@%s", c.CurrentModel.Model, c.CurrentModel.Instance, c.CurrentModel.Provider)
	return &result, nil
}

// ShowCurrentModel displays the current model configuration

// ShowCurrentModel displays the current model configuration
func (c *MultiRAGClient) ShowCurrentModel(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	if c.CurrentModel == nil {
		return nil, fmt.Errorf("no current model set. Use 'use model' command first")
	}

	var result CommonResponse
	result.Code = 0
	result.Data = []map[string]interface{}{
		{
			"provider": c.CurrentModel.Provider,
			"instance": c.CurrentModel.Instance,
			"model":    c.CurrentModel.Model,
		},
	}
	return &result, nil
}

// Context related commands

// CEList handles the ls command - lists nodes using Context Engine

// InsertChunksFromFile inserts dataset chunks from a JSON file (user mode, internal)
func (c *MultiRAGClient) InsertChunksFromFile(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("USER mode required")
	}
	payload := map[string]interface{}{}
	file, _ := cmd.Params["file_path"].(string)
	if strings.TrimSpace(file) == "" {
		return nil, fmt.Errorf("file path required")
	}
	payload["file_path"] = file
	response, err := c.HTTPClient.Request("POST", "/tenant/insert_chunks_from_file", "api", nil, payload)
	if err != nil {
		return nil, err
	}
	if err := checkAuthResponse("InsertChunksFromFile", response); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: "InsertChunksFromFile succeeded"}, nil
}

func (c *MultiRAGClient) InsertMetadataFromFile(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("USER mode required")
	}
	payload := map[string]interface{}{}
	file, _ := cmd.Params["file_path"].(string)
	if strings.TrimSpace(file) == "" {
		return nil, fmt.Errorf("file path required")
	}
	payload["file_path"] = file
	response, err := c.HTTPClient.Request("POST", "/tenant/insert_metadata_from_file", "api", nil, payload)
	if err != nil {
		return nil, err
	}
	if err := checkAuthResponse("InsertMetadataFromFile", response); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: "InsertMetadataFromFile succeeded"}, nil
}

func (c *MultiRAGClient) UpdateChunk(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	chunkID, ok := cmd.Params["chunk_id"].(string)
	if !ok {
		return nil, fmt.Errorf("chunk_id not provided")
	}

	datasetName, ok := cmd.Params["dataset_name"].(string)
	if !ok {
		return nil, fmt.Errorf("dataset_name not provided")
	}

	jsonBody, ok := cmd.Params["json_body"].(string)
	if !ok {
		return nil, fmt.Errorf("json_body not provided")
	}

	// Look up dataset_id from dataset_name
	datasetID, err := c.documentDatasetID(datasetName)
	if err != nil {
		return nil, fmt.Errorf("failed to get dataset ID: %w", err)
	}

	docID, _ := cmd.Params["doc_id"].(string)
	if strings.TrimSpace(docID) == "" {
		return nil, fmt.Errorf("document ID is required")
	}
	getCommand := NewCommand("get_chunk")
	getCommand.Params["chunk_id"], getCommand.Params["doc_id"], getCommand.Params["dataset_name"] = chunkID, docID, datasetID
	if _, err := c.GetChunk(getCommand); err != nil {
		return nil, fmt.Errorf("read chunk before update: %w", err)
	}

	// Parse the JSON body
	var payload map[string]interface{}
	if err := json.Unmarshal([]byte(jsonBody), &payload); err != nil {
		return nil, fmt.Errorf("invalid JSON body: %w", err)
	}
	if payload == nil {
		return nil, fmt.Errorf("chunk update must be a JSON object")
	}

	for _, key := range []string{"dataset_id", "document_id", "chunk_id"} {
		if _, ok := payload[key]; ok {
			return nil, fmt.Errorf("chunk identity belongs in the command, not the update")
		}
	}
	path := "/datasets/" + url.PathEscape(datasetID) + "/documents/" + url.PathEscape(docID) + "/chunks/" + url.PathEscape(chunkID)
	resp, err := c.HTTPClient.Request("PATCH", path, "api", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to update chunk: %w", err)
	}

	if err := checkAuthResponse("update chunk", resp); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: fmt.Sprintf("Chunk %s updated", chunkID)}, nil
}

// RmTags removes tags from chunks in a dataset
func (c *MultiRAGClient) RmTags(cmd *Command) (ResponseIf, error) {
	return c.removeDatasetTags(cmd)
}

// SetMeta sets (merges) metadata for a document
func (c *MultiRAGClient) SetMeta(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("USER mode required")
	}
	doc, _ := cmd.Params["doc_id"].(string)
	metaJSON, _ := cmd.Params["meta"].(string)
	var meta map[string]interface{}
	if strings.TrimSpace(doc) == "" || json.Unmarshal([]byte(metaJSON), &meta) != nil || meta == nil {
		return nil, fmt.Errorf("document and metadata object are required")
	}
	response, err := c.HTTPClient.Request("POST", "/document/set_meta", "api", nil, map[string]interface{}{"doc_id": doc, "meta": metaJSON})
	if err != nil {
		return nil, err
	}
	if err := checkAuthResponse("set metadata", response); err != nil {
		return nil, err
	}
	var result struct {
		Data *bool `json:"data"`
	}
	if err := json.Unmarshal(response.Body, &result); err != nil || result.Data == nil || !*result.Data {
		return nil, fmt.Errorf("metadata update was not acknowledged")
	}
	return &SimpleResponse{Message: "Metadata updated for " + doc}, nil
}

// RemoveChunks removes chunks from a document
func (c *MultiRAGClient) RemoveChunks(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("USER mode required")
	}
	docID, _ := cmd.Params["doc_id"].(string)
	dataset, _ := cmd.Params["dataset_name"].(string)
	if strings.TrimSpace(docID) == "" || strings.TrimSpace(dataset) == "" {
		return nil, fmt.Errorf("document and dataset required")
	}
	payload := map[string]interface{}{}
	all, _ := cmd.Params["delete_all"].(bool)
	ids, _ := cmd.Params["chunk_ids"].([]string)
	if all == (len(ids) > 0) {
		return nil, fmt.Errorf("provide chunk IDs or ALL")
	}
	seen := map[string]bool{}
	for _, id := range ids {
		if strings.TrimSpace(id) == "" || seen[id] {
			return nil, fmt.Errorf("distinct non-empty chunk IDs required")
		}
		seen[id] = true
	}
	if all {
		payload["delete_all"] = true
	} else {
		payload["chunk_ids"] = ids
	}
	datasetID, err := c.documentDatasetID(dataset)
	if err != nil {
		return nil, err
	}
	path := "/datasets/" + url.PathEscape(datasetID) + "/documents/" + url.PathEscape(docID) + "/chunks"
	resp, err := c.HTTPClient.Request("DELETE", path, "api", nil, payload)
	if err != nil {
		return nil, err
	}
	if err := checkAuthResponse("remove chunks", resp); err != nil {
		return nil, err
	}
	var envelope struct {
		Data *int64 `json:"data"`
	}
	if err := json.Unmarshal(resp.Body, &envelope); err != nil || envelope.Data == nil || *envelope.Data < 0 {
		return nil, fmt.Errorf("invalid chunk deletion count")
	}
	return &SimpleResponse{Message: fmt.Sprintf("%d chunks deleted from %s", *envelope.Data, docID)}, nil
}

// OpenaiChat dispatches the parsed OPENAI_CHAT command to either a
// non-streaming oneshot call or a streaming SSE call, depending on the
// `stream` option.
func (c *CLI) OpenaiChat(cmd *Command) (ResponseIf, error) {
	if c.client.ServerType != "user" {
		return nil, fmt.Errorf("OPENAI_CHAT is only allowed in USER mode")
	}
	httpClient := c.client.HTTPClient
	if httpClient.APIKey == "" && httpClient.LoginToken == "" {
		return nil, fmt.Errorf("API token not set. Please login first")
	}

	body, err := buildOpenaiChatRequestBody(cmd)
	if err != nil {
		return nil, err
	}

	chatID, _ := cmd.Params["chat_id"].(string)
	if chatID == "" || strings.ContainsAny(chatID, "/?#") || chatID == "." || chatID == ".." {
		return nil, fmt.Errorf("invalid chat ID")
	}
	url := fmt.Sprintf("/openai/%s/chat/completions", url.PathEscape(chatID))

	stream, _ := cmd.Params["stream"].(bool)
	if stream {
		return c.streamOpenaiChat(url, body)
	}
	return c.oneshotOpenaiChat(url, body)
}

// allowedExtraBodyKeys enumerates the fields exposed by the CLI for this server.
// Unknown fields are rejected before the request goes over the wire.
var allowedExtraBodyKeys = map[string]struct{}{
	"reference":          {},
	"reference_metadata": {},
	"metadata_condition": {},
}

// validateExtraBody checks the shape of an extra_body payload
// supplied by the user. It rejects:
//
//   - Unknown top-level keys (typos and unsupported fields).
//   - reference_metadata that's not an object, or whose
//     sub-fields have the wrong type.
//   - metadata_condition that's not an object, or whose
//     conditions are missing required fields.
//
// The error message names the offending path so the user can
// fix the JSON literal in their command without having to read
// the server source.
func validateExtraBody(eb map[string]interface{}) error {
	for k := range eb {
		if _, ok := allowedExtraBodyKeys[k]; !ok {
			return fmt.Errorf("OPENAI_CHAT extra_body: unknown field %q (valid: reference, reference_metadata, metadata_condition)", k)
		}
	}

	if ref, ok := eb["reference"]; ok {
		if _, ok := ref.(bool); !ok {
			return fmt.Errorf("OPENAI_CHAT extra_body.reference must be a boolean")
		}
	}
	// reference_metadata: { include?: bool, fields?: string[] }
	if v, present := eb["reference_metadata"]; present {
		rm, ok := v.(map[string]interface{})
		if !ok {
			return fmt.Errorf("OPENAI_CHAT extra_body.reference_metadata must be an object, got %T", v)
		}
		if inc, ok := rm["include"]; ok {
			if _, ok := inc.(bool); !ok {
				return fmt.Errorf("OPENAI_CHAT extra_body.reference_metadata.include must be a boolean, got %T", inc)
			}
		}
		if fields, ok := rm["fields"]; ok {
			arr, ok := fields.([]interface{})
			if !ok {
				return fmt.Errorf("OPENAI_CHAT extra_body.reference_metadata.fields must be an array, got %T", fields)
			}
			for i, item := range arr {
				if _, ok := item.(string); !ok {
					return fmt.Errorf("OPENAI_CHAT extra_body.reference_metadata.fields[%d] must be a string, got %T", i, item)
				}
			}
		}
	}

	// metadata_condition: { logic?: "and"|"or", conditions?: [{key, operator, value}, ...] }
	if v, present := eb["metadata_condition"]; present {
		mc, ok := v.(map[string]interface{})
		if !ok {
			return fmt.Errorf("OPENAI_CHAT extra_body.metadata_condition must be an object, got %T", v)
		}
		if logic, ok := mc["logic"]; ok {
			s, ok := logic.(string)
			if !ok {
				return fmt.Errorf("OPENAI_CHAT extra_body.metadata_condition.logic must be a string, got %T", logic)
			}
			if s != "and" && s != "or" {
				return fmt.Errorf("OPENAI_CHAT extra_body.metadata_condition.logic must be \"and\" or \"or\", got %q", s)
			}
		}
		if conds, ok := mc["conditions"]; ok {
			arr, ok := conds.([]interface{})
			if !ok {
				return fmt.Errorf("OPENAI_CHAT extra_body.metadata_condition.conditions must be an array, got %T", conds)
			}
			for i, item := range arr {
				cond, ok := item.(map[string]interface{})
				if !ok {
					return fmt.Errorf("OPENAI_CHAT extra_body.metadata_condition.conditions[%d] must be an object, got %T", i, item)
				}
				if _, ok := cond["key"]; !ok {
					return fmt.Errorf("OPENAI_CHAT extra_body.metadata_condition.conditions[%d] missing required field 'key'", i)
				}
			}
		}
	}

	return nil
}

// buildOpenaiChatRequestBody assembles the JSON payload that
// /api/v1/openai/<chat_id>/chat/completions expects
//
// RAGFlow-specific knobs (e.g. `reference`, `reference_metadata`,
// `metadata_condition`) flow in via the user-supplied `extra_body`
// JSON literal, which is validated against the `allowedExtraBodyKeys`
// allowlist above before the request goes out. `stop` and `user` are
// not first-class CLI options — the Python server does not inspect
// them, and the Go server has dropped them from its request struct;
// the parser rejects them as "unknown option" so there is exactly
// one place to set them.
//
// The `messages` array is built from three optional sources, in
// this order:
//  1. `system`         — single system message (if supplied)
//  2. `history`        — prior turns encoded as
//     "user:...,assistant:..." (if supplied)
//  3. positional <msg> — always the trailing user turn
func buildOpenaiChatRequestBody(cmd *Command) (map[string]interface{}, error) {
	msg, _ := cmd.Params["message"].(string)
	model, _ := cmd.Params["model"].(string)
	temp, _ := cmd.Params["temperature"].(float64)
	maxTokens, _ := cmd.Params["max_tokens"].(int)
	stream, _ := cmd.Params["stream"].(bool)

	messages := make([]map[string]interface{}, 0, 4)
	if v, ok := cmd.Params["system"].(string); ok && v != "" {
		messages = append(messages, map[string]interface{}{"role": "system", "content": v})
	}
	if v, ok := cmd.Params["history_raw"].(string); ok && v != "" {
		delimiter, _ := cmd.Params["history_delimiter"].(string)
		turns, err := parseHistory(v, delimiter)
		if err != nil {
			return nil, fmt.Errorf("OPENAI_CHAT history: %w", err)
		}
		for _, t := range turns {
			messages = append(messages, map[string]interface{}{
				"role":    t["role"],
				"content": t["content"],
			})
		}
	}
	messages = append(messages, map[string]interface{}{"role": "user", "content": msg})

	body := map[string]interface{}{
		"model":    model,
		"messages": messages,
		"stream":   stream,
	}
	// Only emit generation params when the user actually set them
	// (zero is the parser-default for "unset" and matches Python's
	// behavior of dropping the field).
	if temp != 0.0 {
		body["temperature"] = temp
	}
	if maxTokens != 0 {
		body["max_tokens"] = maxTokens
	}
	if v, ok := cmd.Params["top_p"].(float64); ok && v != 0.0 {
		body["top_p"] = v
	}
	if v, ok := cmd.Params["frequency_penalty"].(float64); ok && v != 0.0 {
		body["frequency_penalty"] = v
	}
	if v, ok := cmd.Params["presence_penalty"].(float64); ok && v != 0.0 {
		body["presence_penalty"] = v
	}

	var extraBody map[string]interface{}
	if v, ok := cmd.Params["extra_body"].(string); ok && v != "" {
		if err := json.Unmarshal([]byte(v), &extraBody); err != nil {
			return nil, fmt.Errorf("OPENAI_CHAT extra_body: invalid JSON: %w", err)
		}
	}
	// Validate the user's extra_body against the server's accepted
	// schema before the request goes over the wire.
	if err := validateExtraBody(extraBody); err != nil {
		return nil, err
	}
	if len(extraBody) > 0 {
		body["extra_body"] = extraBody
	}

	return body, nil
}

// oneshotOpenaiChat performs a non-streaming POST and returns an
// OpenAIChatResponse parsed from the JSON envelope. It calls the
// same HTTPClient.Request used by every other CLI command.
func (c *CLI) oneshotOpenaiChat(url string, body map[string]interface{}) (ResponseIf, error) {
	httpClient := c.client.HTTPClient
	resp, err := httpClient.Request("POST", url, "api", nil, body)
	if err != nil {
		return nil, fmt.Errorf("openai_chat request: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("openai_chat: HTTP %d: %s", resp.StatusCode, resp.Body)
	}
	out := &OpenAIChatResponse{
		Duration: resp.Duration,
		raw:      resp.Body,
	}
	var wrapped struct {
		Code    int             `json:"code"`
		Message string          `json:"message"`
		Data    *openAIChatData `json:"data"`
	}
	if err := json.Unmarshal(resp.Body, &wrapped); err == nil && wrapped.Code != 0 {
		return nil, fmt.Errorf("openai_chat: %d: %s", wrapped.Code, wrapped.Message)
	}
	if wrapped.Data != nil {
		out.Data = wrapped.Data
	} else if err := json.Unmarshal(resp.Body, &out.Data); err != nil {
		return nil, fmt.Errorf("openai_chat: invalid response JSON: %w", err)
	}
	if out.Data == nil || len(out.Data.Choices) == 0 {
		return nil, fmt.Errorf("openai_chat: response has no choices")
	}
	out.Reasoning = out.Data.Choices[0].Message.ReasoningContent
	return out, nil
}

// streamOpenaiChat consumes each event before reading the next. Closing the
// response and cancelling the request releases the server on interrupt or error.
func (c *CLI) streamOpenaiChat(path string, body map[string]interface{}) (ResponseIf, error) {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt)
	defer cancel()
	start := time.Now()
	reader, err := c.client.HTTPClient.requestStreamContext(ctx, "POST", path, "api", nil, body)
	if err != nil {
		return nil, err
	}
	defer reader.Close()
	scanner := bufio.NewScanner(reader)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	data := &openAIChatData{Choices: []openAIChatChoice{{Message: openAIChatMessage{Role: "assistant"}}}}
	var answer, reasoning strings.Builder
	var answerFilter, reasonFilter chatThinkFilter
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" || strings.HasPrefix(line, ":") {
			continue
		}
		payload, ok := strings.CutPrefix(line, "data:")
		if !ok {
			return nil, fmt.Errorf("openai_chat: unexpected SSE response: %.512s", line)
		}
		payload = strings.TrimSpace(payload)
		if payload == "[DONE]" {
			endAnswer, endReason := answerFilter.consume("", true), reasonFilter.consume("", true)
			answer.WriteString(endAnswer)
			reasoning.WriteString(endReason)
			if c.outputFormat != OutputFormatJSON {
				fmt.Print(endReason, endAnswer)
			}
			data.Choices[0].Message.Content = answer.String()
			data.Choices[0].Message.ReasoningContent = reasoning.String()
			if c.outputFormat != OutputFormatJSON {
				fmt.Println()
			}
			raw, err := json.Marshal(data)
			if err != nil {
				return nil, err
			}
			return &OpenAIChatResponse{Duration: time.Since(start).Seconds(), Data: data, Reasoning: reasoning.String(), streamed: true, raw: raw}, nil
		}
		var chunk struct {
			ID      string `json:"id"`
			Model   string `json:"model"`
			Choices []struct {
				Delta        openAIChatMessage `json:"delta"`
				FinishReason string            `json:"finish_reason"`
			} `json:"choices"`
			Usage *openAIChatUsage `json:"usage"`
			Error json.RawMessage  `json:"error"`
		}
		if err := json.Unmarshal([]byte(payload), &chunk); err != nil {
			return nil, fmt.Errorf("openai_chat: invalid SSE data: %w", err)
		}
		if len(chunk.Error) > 0 || (chunk.Choices == nil && chunk.Usage == nil) {
			return nil, fmt.Errorf("openai_chat: unexpected SSE data: %.512s", payload)
		}
		if chunk.Model != "" {
			data.Model = chunk.Model
		}
		if chunk.ID != "" {
			data.ID = chunk.ID
		}
		if chunk.Usage != nil {
			data.Usage = chunk.Usage
		}
		if len(chunk.Choices) == 0 {
			continue
		}
		choice := chunk.Choices[0]
		if choice.FinishReason != "" {
			data.Choices[0].FinishReason = choice.FinishReason
		}
		shown := answerFilter.consume(choice.Delta.Content, false)
		answer.WriteString(shown)
		if choice.Delta.FinalContent != nil {
			answer.Reset()
			answerFilter = chatThinkFilter{}
			answer.WriteString(answerFilter.consume(*choice.Delta.FinalContent, true))
		}
		thought := reasonFilter.consume(choice.Delta.ReasoningContent, false)
		reasoning.WriteString(thought)
		if len(choice.Delta.Reference) > 0 {
			data.ReferencePayload = choice.Delta.Reference
		}
		if c.outputFormat != OutputFormatJSON {
			fmt.Print(thought, shown)
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}
	return nil, fmt.Errorf("openai_chat: stream ended before [DONE]")
}

// A delimiter can straddle two SSE events. Keep only its possible prefix
// between events so ordinary answer text is still displayed immediately.
type chatThinkFilter struct {
	pending string
	hidden  bool
	started bool
}

func (f *chatThinkFilter) consume(delta string, final bool) string {
	text := f.pending + delta
	f.pending = ""
	var out strings.Builder
	for text != "" {
		marker := "<think>"
		if f.hidden {
			marker = "</think>"
		}
		before, after, found := strings.Cut(text, marker)
		if found {
			if !f.hidden {
				out.WriteString(before)
			}
			f.hidden = !f.hidden
			text = after
			continue
		}
		if !final {
			for n := min(len(text), len(marker)-1); n > 0; n-- {
				if strings.HasSuffix(text, marker[:n]) {
					f.pending = text[len(text)-n:]
					text = text[:len(text)-n]
					break
				}
			}
		}
		if !f.hidden {
			out.WriteString(text)
		}
		break
	}
	visible := out.String()
	if !f.started {
		visible = strings.TrimLeft(visible, "\n\r")
		f.started = visible != ""
	}
	return visible
}
