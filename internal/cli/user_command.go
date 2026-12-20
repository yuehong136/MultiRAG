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
	"multirag/internal/common"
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

// APIShowVersionCommand shows the API server version (user mode).
// Aligned with Python /api/v1/system/version (RESTful), so the /api/v1 base.
func (c *MultiRAGClient) APIShowVersionCommand(cmd *Command) (ResponseIf, error) {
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

	if err := checkResponse("show version", resp, true); err != nil {
		return nil, err
	}
	var result KeyValueResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil || strings.TrimSpace(result.Value) == "" {
		return nil, fmt.Errorf("invalid version response")
	}
	result.Key = "version"
	result.Duration = resp.Duration
	return &result, nil
}

// ListConfigs lists the server configuration as key/value rows (user mode).
func (c *MultiRAGClient) ListConfigs(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}

	// Get iterations from command params (for benchmark)
	iterations := 1
	if val, ok := cmd.Params["iterations"].(int); ok && val > 1 {
		iterations = val
	}

	if iterations > 1 {
		// Benchmark mode: multiple iterations
		return c.HTTPClient.RequestWithIterations("GET", "/system/configs", "api", nil, nil, iterations)
	}

	// Single mode
	resp, err := c.HTTPClient.Request("GET", "/system/configs", "api", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list configs: %w", err)
	}

	if err = checkResponse("list configs", resp, true); err != nil {
		return nil, err
	}

	var response CommonDataResponse
	if err = json.Unmarshal(resp.Body, &response); err != nil || response.Data == nil {
		return nil, fmt.Errorf("invalid configs payload")
	}

	var result CommonResponse
	result.Code = 0
	result.Data, err = GetConfigs(&response.Data)
	if err != nil {
		return nil, fmt.Errorf("failed to list configs: %w", err)
	}
	result.Duration = resp.Duration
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

func (c *CLI) APISetLogLevelCommand(cmd *Command) (ResponseIf, error) {
	return c.systemCommand(cmd, "PUT", "/config/log")
}

func (c *CLI) APIShowLogLevelCommand(cmd *Command) (ResponseIf, error) {
	return c.systemCommand(cmd, "GET", "/config/log")
}

func (c *CLI) APISetVariableCommand(cmd *Command) (ResponseIf, error) {
	return c.systemCommand(cmd, "PUT", "/variables")
}

func (c *CLI) APIShowVariableCommand(cmd *Command) (ResponseIf, error) {
	name, _ := cmd.Params["var_name"].(string)
	if strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("variable name required")
	}
	return c.systemCommand(cmd, "GET", "/variables/"+url.PathEscape(common.EncodeToBase64(name)))
}

func (c *CLI) APIListVariablesCommand(cmd *Command) (ResponseIf, error) {
	return c.systemCommand(cmd, "GET", "/variables")
}

func (c *CLI) APIListEnvironmentsCommand(cmd *Command) (ResponseIf, error) {
	return c.systemCommand(cmd, "GET", "/environments")
}

// APIListDatasetsCommand lists datasets for the selected API connection.
func (c *MultiRAGClient) APIListDatasetsCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	if cmd != nil {
		if iterations, _ := cmd.Params["iterations"].(int); iterations > 1 {
			return c.HTTPClient.RequestWithIterations("GET", "/datasets", "api", nil, nil, iterations)
		}
	}
	resp, err := c.HTTPClient.Request("GET", "/datasets", "api", nil, nil)
	if err != nil {
		return nil, err
	}
	if err := checkResponse("list datasets", resp, true); err != nil {
		return nil, err
	}
	var result CommonResponse
	if err := json.Unmarshal(resp.Body, &result); err != nil || result.Data == nil {
		return nil, fmt.Errorf("invalid dataset list")
	}
	for _, row := range result.Data {
		if row == nil {
			return nil, fmt.Errorf("invalid dataset")
		}
		delete(row, "avatar")
	}
	result.Duration = resp.Duration
	return &result, nil
}

func (c *MultiRAGClient) APIListDatasetDocumentsCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	reference, _ := cmd.Params["dataset_id"].(string)
	if strings.TrimSpace(reference) == "" {
		return nil, fmt.Errorf("dataset ID or name required")
	}
	id, err := c.documentDatasetID(reference)
	if err != nil {
		return nil, err
	}
	return c.listDatasetDocuments(id, "?page=1&page_size=10&return_empty_metadata=true")
}

func (c *MultiRAGClient) APIListDatasetFilesCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	name, _ := cmd.Params["dataset_name"].(string)
	if strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("dataset name required")
	}
	id, err := c.getDatasetIDByName(name)
	if err != nil {
		return nil, err
	}
	return c.listDatasetDocuments(id, "")
}

func (c *MultiRAGClient) listDatasetDocuments(id, query string) (ResponseIf, error) {
	response, err := c.HTTPClient.RequestBounded(http.MethodGet, "/datasets/"+url.PathEscape(id)+"/documents"+query, "api", nil, nil, 20*1024*1024)
	if err != nil {
		return nil, err
	}
	result, err := decodeDatasetDocuments(response)
	if err != nil {
		return nil, err
	}
	return result, nil
}

func (c *MultiRAGClient) APIListIngestionTasks(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	// Keep the absent filter distinct from an invalid filter. Never broaden a failed lookup.
	var datasetID *string
	if raw, ok := cmd.Params["dataset_name"]; ok {
		name, ok := raw.(string)
		if !ok || strings.TrimSpace(name) == "" {
			return nil, fmt.Errorf("dataset name required")
		}
		id, err := c.documentDatasetID(name)
		if err != nil {
			return nil, err
		}
		datasetID = &id
	} else if raw, ok := cmd.Params["dataset_id"]; ok {
		id, ok := raw.(string)
		if !ok || strings.TrimSpace(id) == "" {
			return nil, fmt.Errorf("dataset ID required")
		}
		datasetID = &id
	}
	response, err := c.HTTPClient.Request(http.MethodGet, "/datasets/ingestion/tasks", "api", nil, map[string]any{"dataset_id": datasetID})
	if err != nil {
		return nil, err
	}
	return HandleCommonResponse(response, "list ingestion tasks")
}

func (c *MultiRAGClient) APIRemoveTaskCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	ids, _ := cmd.Params["tasks"].([]string)
	if !common.ValidIngestionTaskIDs(ids) {
		return nil, fmt.Errorf("invalid ingestion task IDs")
	}
	resp, err := c.HTTPClient.RequestBounded(http.MethodDelete, "/datasets/ingestion/tasks", "api", nil, map[string]any{"tasks": ids}, 4<<20)
	if err != nil {
		return nil, fmt.Errorf("ingestion task removal request failed")
	}
	if err := checkResponse("remove ingestion tasks", resp, true); err != nil {
		return nil, err
	}
	var result CommonResponse
	if json.Unmarshal(resp.Body, &result) != nil || len(result.Data) != len(ids) {
		return nil, fmt.Errorf("invalid ingestion removal result")
	}
	for i, row := range result.Data {
		if row["task_id"] != ids[i] || row["remove"] != "success" {
			return nil, fmt.Errorf("ingestion task removal not confirmed")
		}
		result.Data[i] = map[string]any{"task_id": ids[i], "remove": "success"}
	}
	result.Duration, result.Message = resp.Duration, ""
	return &result, nil
}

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

// Only the authenticated user's own key endpoints are reachable here.
// Discard server messages and never include tokens or beta values in output.
func (c *MultiRAGClient) apiKeyRequest(method, suffix string) (json.RawMessage, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	resp, err := c.HTTPClient.RequestBounded(method, "/system/keys"+suffix, "api", nil, nil, 1<<20)
	if err != nil {
		return nil, fmt.Errorf("API key request failed")
	}
	if err := checkResponse("API key request", resp, true); err != nil {
		return nil, err
	}
	var response struct {
		Data json.RawMessage `json:"data"`
	}
	if json.Unmarshal(resp.Body, &response) != nil {
		return nil, fmt.Errorf("invalid key response")
	}
	return response.Data, nil
}
func (c *MultiRAGClient) APICreateAPIKeyCommand(cmd *Command) (ResponseIf, error) {
	data, err := c.apiKeyRequest(http.MethodPost, "")
	if err != nil {
		return nil, err
	}
	var key struct {
		Token string `json:"token"`
	}
	if json.Unmarshal(data, &key) != nil || key.Token == "" {
		return nil, fmt.Errorf("missing API key")
	}
	c.HTTPClient.APIKey = key.Token
	return &SimpleResponse{Message: "API key created and selected on this server"}, nil
}
func (c *MultiRAGClient) APIListAPIKeysCommand(cmd *Command) (ResponseIf, error) {
	data, err := c.apiKeyRequest(http.MethodGet, "")
	if err != nil {
		return nil, err
	}
	var items []struct {
		Token      string `json:"token"`
		CreateTime int64  `json:"create_time"`
		UpdateTime int64  `json:"update_time"`
	}
	if json.Unmarshal(data, &items) != nil || items == nil {
		return nil, fmt.Errorf("invalid key list")
	}
	rows := make([]map[string]any, 0, len(items))
	for _, key := range items {
		if key.Token == "" {
			return nil, fmt.Errorf("missing key identity")
		}
		rows = append(rows, map[string]any{"current": key.Token == c.HTTPClient.APIKey, "create_time": key.CreateTime, "update_time": key.UpdateTime})
	}
	return &CommonResponse{Data: rows}, nil
}
func (c *MultiRAGClient) APIDeleteAPIKeyCommand(cmd *Command) (ResponseIf, error) {
	key, ok := cmd.Params["api_key"].(string)
	if !ok || key == "" {
		return nil, fmt.Errorf("API key required")
	}
	if _, err := c.apiKeyRequest(http.MethodDelete, "/"+url.PathEscape(key)); err != nil {
		return nil, err
	}
	if key == c.HTTPClient.APIKey {
		c.HTTPClient.APIKey = ""
	}
	return &SimpleResponse{Message: "API key deleted"}, nil
}

func (c *MultiRAGClient) DevCreateChunkStoreCommand(cmd *Command) (ResponseIf, error) {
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
	if err := checkAuthResponse("DevCreateChunkStoreCommand", response); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: "DevCreateChunkStoreCommand succeeded"}, nil
}

func (c *MultiRAGClient) DevDropChunkStoreCommand(cmd *Command) (ResponseIf, error) {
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
	if err := checkAuthResponse("DevDropChunkStoreCommand", response); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: "DevDropChunkStoreCommand succeeded"}, nil
}

func (c *MultiRAGClient) DevCreateMetadataStoreCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("USER mode required")
	}
	payload := map[string]interface{}{}
	response, err := c.HTTPClient.Request("POST", "/tenant/metadata_store", "api", nil, payload)
	if err != nil {
		return nil, err
	}
	if err := checkAuthResponse("DevCreateMetadataStoreCommand", response); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: "DevCreateMetadataStoreCommand succeeded"}, nil
}

func (c *MultiRAGClient) DevDropMetadataStoreCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("USER mode required")
	}
	payload := map[string]interface{}{}
	response, err := c.HTTPClient.Request("DELETE", "/tenant/metadata_store", "api", nil, payload)
	if err != nil {
		return nil, err
	}
	if err := checkAuthResponse("DevDropMetadataStoreCommand", response); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: "DevDropMetadataStoreCommand succeeded"}, nil
}

func (c *MultiRAGClient) APIAddProviderCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.LoginToken == "" && c.HTTPClient.APIKey == "" {
		return nil, fmt.Errorf("user login required")
	}
	provider, ok := cmd.Params["provider_name"].(string)
	if !ok || strings.TrimSpace(provider) == "" {
		return nil, fmt.Errorf("provider name required")
	}
	resp, err := c.HTTPClient.Request("PUT", "/providers", "api", nil, map[string]any{"provider_name": provider})
	if err != nil {
		return nil, err
	}
	return HandleSimpleResponse(resp, "add provider")
}

// APIListProvidersCommand lists providers configured in the current user's tenant.
func (c *MultiRAGClient) APIListProvidersCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.LoginToken == "" && c.HTTPClient.APIKey == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	return providerInventory(cmd.Type, "/providers", func(path string) (*Response, error) {
		return c.HTTPClient.Request(http.MethodGet, path, "api", nil, nil)
	})
}

func (c *MultiRAGClient) APIDeleteProviderCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.LoginToken == "" && c.HTTPClient.APIKey == "" {
		return nil, fmt.Errorf("user login required")
	}
	provider, ok := cmd.Params["provider_name"].(string)
	if !ok || strings.TrimSpace(provider) == "" {
		return nil, fmt.Errorf("provider name required")
	}
	resp, err := c.HTTPClient.Request("DELETE", "/providers/"+url.PathEscape(provider), "api", nil, nil)
	if err != nil {
		return nil, err
	}
	return HandleSimpleResponse(resp, "delete provider")
}
func (c *MultiRAGClient) APICreateProviderInstanceCommand(cmd *Command) (ResponseIf, error) {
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

	url := fmt.Sprintf("/providers/%s/instances", url.PathEscape(providerName))

	payload := map[string]interface{}{
		"instance_name": instanceName,
		"api_key":       apiKey,
	}
	for _, key := range []string{"base_url", "region"} {
		if value, ok := cmd.Params[key].(string); ok {
			payload[key] = value
		}
	}
	if models, ok := cmd.Params["models"].([]customModelDeclaration); ok {
		payload["model_ids"] = []string{}
		payload["custom_models"] = models
	}

	resp, err := c.HTTPClient.Request("POST", url, "api", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to create provider instance")
	}

	return providerOperation(resp, nil)
}

func (c *MultiRAGClient) APIDeleteProviderInstanceCommand(cmd *Command) (ResponseIf, error) {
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

	return HandleSimpleResponse(resp, "drop instance")
}

func (c *MultiRAGClient) APIChatToModelCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	selection, set := cmd.Params["model_name"].(string)
	if !set {
		if c.CurrentModel == nil {
			return nil, fmt.Errorf("no current model set. Use 'use model' first")
		}
		selection = c.CurrentModel.String()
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
	url := "/chat/to_model"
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

// APIUseModelCommand sets the current model for chat.
func (c *MultiRAGClient) APIUseModelCommand(cmd *Command) (ResponseIf, error) {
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

	selection, err := modelSelectionPayload(modelIdentifier)
	if err != nil {
		return nil, err
	}
	if id, ok := selection["model_id"].(int64); ok {
		c.CurrentModel = &CurrentModel{ModelID: id}
	} else {
		c.CurrentModel = &CurrentModel{Provider: selection["provider_name"].(string), Instance: selection["instance_name"].(string), Model: selection["model_name"].(string)}
	}
	result := SimpleResponse{Message: fmt.Sprintf("Current model set to: %s", c.CurrentModel)}
	return &result, nil
}

// ShowCurrentModel displays the current model configuration
func (c *MultiRAGClient) ShowCurrentModel(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}

	if c.CurrentModel == nil {
		return nil, fmt.Errorf("no current model set. Use 'use model' command first")
	}

	if c.CurrentModel.ModelID > 0 {
		return &CommonResponse{Data: []map[string]interface{}{{"model_id": c.CurrentModel.ModelID}}}, nil
	}
	var result CommonResponse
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

func (c *MultiRAGClient) DevInsertChunksFromFileCommand(cmd *Command) (ResponseIf, error) {
	return c.uploadDatasetFile(cmd, false)
}

func (c *MultiRAGClient) DevInsertMetadataFromFileCommand(cmd *Command) (ResponseIf, error) {
	return c.uploadDatasetFile(cmd, true)
}

func (c *MultiRAGClient) uploadDatasetFile(cmd *Command, metadata bool) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	path, _ := cmd.Params["file_path"].(string)
	info, err := os.Lstat(path)
	if err != nil || !info.Mode().IsRegular() || info.Size() > common.MaxDatasetImportBytes {
		return nil, fmt.Errorf("expected a regular JSON file up to 32 MiB")
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, fmt.Errorf("cannot open import file")
	}
	defer file.Close()
	opened, err := file.Stat()
	if err != nil || !os.SameFile(info, opened) {
		return nil, fmt.Errorf("import file changed")
	}
	doc, err := common.DecodeDatasetImport(file, metadata)
	if err != nil {
		return nil, err
	}
	payload := map[string]any{"chunks": doc.Chunks}
	endpoint := "/tenant/dev_insert_metadata_from_file"
	action := "DevInsertMetadataFromFileCommand"
	if !metadata {
		endpoint = "/tenant/dev_insert_chunks_from_file"
		action = "DevInsertChunksFromFileCommand"
		payload["knowledgebase_id"], payload["index_name"], payload["table_name"] = doc.KnowledgebaseID, doc.IndexName, doc.TableNamePrefix
	}
	response, err := c.HTTPClient.RequestBounded("POST", endpoint, "api", nil, payload, 4<<20)
	if err != nil {
		return nil, fmt.Errorf("dataset import request failed")
	}
	if err := checkResponse(action, response, true); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: action + " succeeded"}, nil
}

func (c *MultiRAGClient) DevUpdateChunkCommand(cmd *Command) (ResponseIf, error) {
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
	getCommand := NewCommand("dev_get_chunk")
	getCommand.Params["chunk_id"], getCommand.Params["doc_id"], getCommand.Params["dataset_name"] = chunkID, docID, datasetID
	if _, err := c.DevGetChunkCommand(getCommand); err != nil {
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

// DevRmTagsCommand removes tags from chunks in a dataset
func (c *MultiRAGClient) DevRmTagsCommand(cmd *Command) (ResponseIf, error) {
	return c.removeDatasetTags(cmd)
}

// DevSetMetaCommand sets (merges) metadata for a document
func (c *MultiRAGClient) DevSetMetaCommand(cmd *Command) (ResponseIf, error) {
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

// DevRemoveChunksCommand removes chunks from a document
func (c *MultiRAGClient) DevRemoveChunksCommand(cmd *Command) (ResponseIf, error) {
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

// APIOpenaiChatCommand dispatches the parsed OPENAI_CHAT command to either a
// non-streaming oneshot call or a streaming SSE call, depending on the
// `stream` option.
func (c *CLI) APIOpenaiChatCommand(cmd *Command) (ResponseIf, error) {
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

func (c *MultiRAGClient) APIDeleteProviderInstanceModelCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}
	if c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("please login first")
	}
	values := make(map[string]string)
	for _, field := range []string{"provider_name", "instance_name"} {
		value, ok := cmd.Params[field].(string)
		if !ok || strings.TrimSpace(value) == "" {
			return nil, fmt.Errorf("%s is required", field)
		}
		values[field] = value
	}
	names, ok := cmd.Params["model_names"].([]string)
	if !ok || len(names) == 0 || len(names) > 100 {
		return nil, fmt.Errorf("between 1 and 100 models required")
	}
	seen := make(map[string]bool, len(names))
	for _, name := range names {
		if strings.TrimSpace(name) == "" || seen[name] {
			return nil, fmt.Errorf("invalid or duplicate model name")
		}
		seen[name] = true
	}
	path := fmt.Sprintf("/providers/%s/instances/%s/models", url.PathEscape(values["provider_name"]), url.PathEscape(values["instance_name"]))
	resp, err := c.HTTPClient.Request("DELETE", path, "api", nil, map[string]interface{}{"models": names})
	if err != nil {
		return nil, err
	}
	return HandleSimpleResponse(resp, "drop instance model")
}

// Validate against the selected server without modifying live credentials on failure.
func (c *MultiRAGClient) APISetAPIKeyCommand(cmd *Command) (ResponseIf, error) {
	key, ok := cmd.Params["api_key"].(string)
	if c.ServerType != "user" || !ok || strings.TrimSpace(key) == "" {
		return nil, fmt.Errorf("API key required for a user server")
	}
	probe := *c.HTTPClient
	probe.APIKey = key
	probe.LoginToken = ""
	resp, err := probe.RequestBounded(http.MethodGet, "/system/tokens", "api", nil, nil, 1<<20)
	if err != nil {
		return nil, fmt.Errorf("API key verification failed")
	}
	if err := checkResponse("API key verification", resp, true); err != nil {
		return nil, err
	}
	c.HTTPClient.APIKey = key
	return &SimpleResponse{Message: "API key set successfully"}, nil
}

// APIShowAPIKeyCommand reports selected credentials without disclosing them.
func (c *MultiRAGClient) APIShowAPIKeyCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" {
		return nil, fmt.Errorf("no API key set for this server")
	}
	return &CommonDataResponse{Data: map[string]any{"token": "********"}}, nil
}

func (c *MultiRAGClient) APIUnsetAPIKeyCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" {
		return nil, fmt.Errorf("no API key set for this server")
	}
	c.HTTPClient.APIKey = ""
	return &SimpleResponse{Message: "API key unset successfully"}, nil
}

func (c *MultiRAGClient) APIListAgentsCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	resp, err := c.HTTPClient.Request("GET", "/agents", "api", nil, nil)
	if err != nil {
		return nil, err
	}
	if err := checkResponse("list agents", resp, true); err != nil {
		return nil, err
	}
	var result struct {
		Data ListAgentsResponse `json:"data"`
	}
	if err := json.Unmarshal(resp.Body, &result); err != nil || result.Data.Canvas == nil || result.Data.Total == nil || *result.Data.Total < int64(len(result.Data.Canvas)) {
		return nil, fmt.Errorf("invalid agents list or total")
	}
	for _, row := range result.Data.Canvas {
		if row == nil {
			return nil, fmt.Errorf("invalid agents entry")
		}
	}
	result.Data.Duration = resp.Duration
	return &result.Data, nil
}

func (c *MultiRAGClient) APIListChatsCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	resp, err := c.HTTPClient.Request("GET", "/chats", "api", nil, nil)
	if err != nil {
		return nil, err
	}
	if err := checkResponse("list chats", resp, true); err != nil {
		return nil, err
	}
	var result struct {
		Data ListChatsResponse `json:"data"`
	}
	if err := json.Unmarshal(resp.Body, &result); err != nil || result.Data.Chats == nil || result.Data.Total == nil || *result.Data.Total < int64(len(result.Data.Chats)) {
		return nil, fmt.Errorf("invalid chats list or total")
	}
	for _, row := range result.Data.Chats {
		if row == nil {
			return nil, fmt.Errorf("invalid chats entry")
		}
	}
	result.Data.Duration = resp.Duration
	return &result.Data, nil
}

func (c *MultiRAGClient) APIListSearchesCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	resp, err := c.HTTPClient.Request("GET", "/searches", "api", nil, nil)
	if err != nil {
		return nil, err
	}
	if err := checkResponse("list searches", resp, true); err != nil {
		return nil, err
	}
	var result struct {
		Data ListSearchesResponse `json:"data"`
	}
	if err := json.Unmarshal(resp.Body, &result); err != nil || result.Data.SearchApps == nil || result.Data.Total == nil || *result.Data.Total < int64(len(result.Data.SearchApps)) {
		return nil, fmt.Errorf("invalid searches list or total")
	}
	for _, row := range result.Data.SearchApps {
		if row == nil {
			return nil, fmt.Errorf("invalid searches entry")
		}
	}
	result.Data.Duration = resp.Duration
	return &result.Data, nil
}

func (c *MultiRAGClient) APIListModelInstanceTasksCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("login in USER mode required")
	}
	provider, _ := cmd.Params["provider_name"].(string)
	instance, _ := cmd.Params["instance_name"].(string)
	for _, name := range []string{provider, instance} {
		if strings.TrimSpace(name) == "" || name == "." || name == ".." || strings.ContainsAny(name, "@/\\") {
			return nil, fmt.Errorf("invalid provider or instance")
		}
	}
	path := "/providers/" + url.PathEscape(provider) + "/instances/" + url.PathEscape(instance) + "/tasks"
	response, err := c.HTTPClient.RequestBounded(http.MethodGet, path, "api", nil, nil, models.MaxMediaBytes+65536)
	if err != nil {
		return nil, err
	}
	return parseTaskResponse(response, "list parse tasks", true)
}

func (c *MultiRAGClient) APIListMemoriesCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	resp, err := c.HTTPClient.RequestBounded("GET", "/memories", "api", nil, nil, 4<<20)
	if err != nil {
		return nil, fmt.Errorf("list memories request failed")
	}
	if err := checkResponse("list memories", resp, true); err != nil {
		return nil, err
	}
	rows, count, err := resourceCollections["memory"].decodePage(resp.Body)
	if err != nil {
		return nil, err
	}
	for i, row := range rows {
		id, _ := row["id"].(string)
		name, _ := row["name"].(string)
		if !opaqueResourceID.MatchString(id) || strings.TrimSpace(name) == "" {
			return nil, fmt.Errorf("invalid memory entry")
		}
		item := map[string]any{"id": id, "name": name}
		for _, k := range []string{"tenant_id", "owner_name", "memory_type", "storage_type", "permissions", "description", "create_date"} {
			if v, ok := row[k]; ok {
				item[k] = v
			}
		}
		rows[i] = item
	}
	total := int64(count)
	return &ListMemoriesResponse{MemoryList: rows, TotalCount: &total, Duration: resp.Duration}, nil
}

// ChatCompletions dispatches the parsed CHAT COMPLETIONS command to
// POST /api/v1/chat/completions.
func (c *CLI) ChatCompletions(cmd *Command) (ResponseIf, error) {
	if c.client.ServerType != "user" {
		return nil, fmt.Errorf("CHAT COMPLETIONS is only allowed in USER mode")
	}
	httpClient := c.client.HTTPClient
	if httpClient.APIKey == "" && httpClient.LoginToken == "" {
		return nil, fmt.Errorf("API token not set. Please login first")
	}

	body, err := buildChatCompletionsRequestBody(cmd)
	if err != nil {
		return nil, err
	}

	url := "/chat/completions"

	stream, _ := cmd.Params["stream"].(bool)
	if stream {
		return c.streamChatCompletions(url, body)
	}
	return c.oneshotChatCompletions(url, body)
}

// buildChatCompletionsRequestBody assembles the JSON payload for
// POST /api/v1/chat/completions.
//
// When system or history is provided, a `messages` array is built;
// otherwise just `question` is sent and the server normalizes it.
func buildChatCompletionsRequestBody(cmd *Command) (map[string]interface{}, error) {
	chatID, _ := cmd.Params["chat_id"].(string)
	question, _ := cmd.Params["question"].(string)
	stream, _ := cmd.Params["stream"].(bool)

	body := map[string]interface{}{
		"chat_id": chatID,
		"stream":  stream,
	}

	// Optional session_id
	if v, ok := cmd.Params["session"].(string); ok && v != "" {
		body["session_id"] = v
	}

	// Optional llm_id
	if v, ok := cmd.Params["llm"].(string); ok && v != "" {
		body["llm_id"] = v
	}

	// Build messages from system + history when provided; otherwise send question.
	system, hasSystem := cmd.Params["system"].(string)
	historyRaw, hasHistory := cmd.Params["history_raw"].(string)

	if hasSystem || hasHistory {
		messages := make([]map[string]interface{}, 0, 4)
		if hasSystem && system != "" {
			messages = append(messages, map[string]interface{}{"role": "system", "content": system})
		}
		if hasHistory && historyRaw != "" {
			delimiter, _ := cmd.Params["history_delimiter"].(string)
			turns, err := parseHistory(historyRaw, delimiter)
			if err != nil {
				return nil, fmt.Errorf("CHAT COMPLETIONS history: %w", err)
			}
			for _, t := range turns {
				messages = append(messages, map[string]interface{}{
					"role":    t["role"],
					"content": t["content"],
				})
			}
		}
		messages = append(messages, map[string]interface{}{"role": "user", "content": question})
		body["messages"] = messages
	} else {
		body["question"] = question
	}

	// Carry explicit values, including zeros and false, without resetting omitted settings.
	for _, key := range []string{"pass_all_history", "legacy", "temperature", "top_p", "max_tokens", "frequency_penalty", "presence_penalty"} {
		if isSet(cmd, key) {
			field := key
			if key == "pass_all_history" {
				field = "pass_all_history_messages"
			}
			body[field] = cmd.Params[key]
		}
	}
	return body, nil
}

func (c *CLI) oneshotChatCompletions(path string, body map[string]interface{}) (ResponseIf, error) {
	resp, err := c.client.HTTPClient.Request("POST", path, "api", nil, body)
	if err != nil {
		return nil, chatRequestError(err)
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("chat completions: HTTP %d", resp.StatusCode)
	}
	var envelope struct {
		Code *int                `json:"code"`
		Data *chatCompletionData `json:"data"`
	}
	if json.Unmarshal(resp.Body, &envelope) != nil || envelope.Code == nil || *envelope.Code != 0 || envelope.Data == nil || strings.TrimSpace(envelope.Data.Answer) == "" {
		return nil, fmt.Errorf("chat completions: missing or unsuccessful response")
	}
	return &ChatCompletionsResponse{Data: envelope.Data, Duration: resp.Duration, raw: resp.Body}, nil
}

func (c *CLI) streamChatCompletions(path string, body map[string]interface{}) (ResponseIf, error) {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt)
	defer cancel()
	start := time.Now()
	reader, err := c.client.HTTPClient.requestStreamContext(ctx, "POST", path, "api", nil, body)
	if err != nil {
		return nil, chatRequestError(err)
	}
	defer reader.Close()
	scanner := bufio.NewScanner(reader)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	legacy, _ := body["legacy"].(bool)
	var full strings.Builder
	var data chatCompletionData
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" || strings.HasPrefix(line, ":") {
			continue
		}
		payload, ok := strings.CutPrefix(line, "data:")
		var chunk struct {
			Code *int            `json:"code"`
			Data json.RawMessage `json:"data"`
		}
		if !ok || json.Unmarshal([]byte(payload), &chunk) != nil || chunk.Code == nil || *chunk.Code != 0 {
			return nil, fmt.Errorf("chat completions: invalid or unsuccessful SSE frame")
		}
		if string(chunk.Data) == "true" {
			if strings.TrimSpace(full.String()) == "" {
				return nil, fmt.Errorf("chat completions: empty stream")
			}
			data.Answer = full.String()
			out := &ChatCompletionsResponse{Duration: time.Since(start).Seconds(), Data: &data}
			out.raw, err = json.Marshal(out)
			return out, err
		}
		var delta chatCompletionData
		if len(chunk.Data) == 0 || chunk.Data[0] != '{' || json.Unmarshal(chunk.Data, &delta) != nil {
			return nil, fmt.Errorf("chat completions: invalid SSE data")
		}
		if delta.ChatID != "" {
			data.ChatID = delta.ChatID
		}
		if delta.SessionID != "" {
			data.SessionID = delta.SessionID
		}
		if delta.ID != "" {
			data.ID = delta.ID
		}
		if len(delta.Reference) > 0 && string(delta.Reference) != "null" {
			data.Reference = delta.Reference
		}
		if delta.StartToThink {
			full.WriteString("<think>")
		} else if delta.EndToThink {
			full.WriteString("</think>")
		} else if delta.Answer != "" {
			if legacy || delta.Final {
				full.Reset()
			}
			full.WriteString(delta.Answer)
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}
	return nil, fmt.Errorf("chat completions: stream ended without success")
}
