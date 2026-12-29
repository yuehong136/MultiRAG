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

package handler

import (
	datasetsvc "multirag/internal/service/dataset"

	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"net/http"
	"sort"
	"strings"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/service"
)

// DatasetsHandler handles the RESTful dataset endpoints.
type DatasetsHandler struct {
	datasetsService       *datasetsvc.DatasetService
	documentEngine        func() engine.DocEngine
	searchDatasetsService searchDatasetsService
	searchDatasetService  searchDatasetService
}

type searchDatasetsService interface {
	SearchDatasets(ctx context.Context, req *service.SearchDatasetsRequest, userID string) (*service.SearchDatasetsResponse, error)
}

type searchDatasetService interface {
	SearchDataset(ctx context.Context, datasetID, userID string, req *service.SearchDatasetRequest) (*service.SearchDatasetsResponse, error)
}

type datasetListOptions struct {
	page, size int
	order      string
	desc       bool
	owners     []string
	ids        []string
}

func datasetListParams(c *gin.Context) (datasetListOptions, error) {
	opt := datasetListOptions{order: c.DefaultQuery("orderby", "create_time")}
	q := c.Request.URL.Query()
	for key, values := range q {
		switch key {
		case "ids":
			if q.Has("id") || q.Get("type") == "filter" {
				return opt, errors.New("ids cannot be combined with id or type=filter")
			}
			seen := make(map[string]bool)
			for _, group := range values {
				for _, token := range strings.Split(group, ",") {
					raw := strings.TrimSpace(token)
					if len(raw) != 32 && len(raw) != 36 {
						return opt, errors.New("Invalid UUID format")
					}
					normalized, err := service.NormalizeDatasetID(raw)
					if err != nil {
						return opt, err
					}
					if seen[normalized] {
						return opt, errors.New("Duplicate dataset ids")
					}
					seen[normalized] = true
					opt.ids = append(opt.ids, normalized)
				}
			}
			if len(opt.ids) == 0 {
				return opt, errors.New("Dataset ids cannot be empty")
			}
			continue
		case "owner_ids":
			for _, list := range values {
				for _, id := range strings.Split(list, ",") {
					if id = strings.TrimSpace(id); id != "" {
						opt.owners = append(opt.owners, id)
					}
				}
			}
			continue
		case "keywords", "parser_id", "id", "name", "page", "page_size", "orderby", "desc", "type", "include_parsing_status":
		default:
			return opt, fmt.Errorf("Extra inputs are not permitted: %s", key)
		}
		if len(values) != 1 {
			return opt, fmt.Errorf("%s must be supplied only once", key)
		}
	}
	var err error
	opt.page, opt.size, err = common.ParsePagination(q)
	if err != nil {
		return opt, err
	}
	if opt.order != "create_time" && opt.order != "update_time" {
		return opt, errors.New("Input should be 'create_time' or 'update_time'")
	}
	switch strings.ToLower(c.DefaultQuery("desc", "true")) {
	case "true", "1", "yes", "y", "on", "t":
		opt.desc = true
	case "false", "0", "no", "n", "off", "f":
	default:
		return opt, errors.New("Input should be a valid boolean, unable to interpret input")
	}
	if q.Has("id") {
		if _, err := service.NormalizeDatasetID(strings.TrimSpace(q.Get("id"))); err != nil {
			return opt, err
		}
	}
	return opt, nil
}

// NewDatasetsHandler creates a new datasets handler.
func NewDatasetsHandler(datasetsService *datasetsvc.DatasetService, documentEngines ...engine.DocEngine) *DatasetsHandler {
	getter := engine.Get
	if len(documentEngines) > 0 {
		getter = func() engine.DocEngine { return documentEngines[0] }
	}
	h := &DatasetsHandler{datasetsService: datasetsService, documentEngine: getter}
	if datasetsService != nil {
		if len(documentEngines) > 0 {
			scoped := *datasetsService
			scoped.Retrieval = service.NewChunkService(documentEngines[0])
			datasetsService = &scoped
		}
		h.searchDatasetsService = datasetsService
		h.searchDatasetService = datasetsService
	}
	return h
}

// ListDatasets handles GET /api/v1/datasets.
func (h *DatasetsHandler) ListDatasets(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	opt, err := datasetListParams(c)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}
	if c.Query("type") == "filter" {
		data, err := h.datasetsService.ListDatasetFilters(c.Request.Context(), user.ID)
		if err != nil {
			common.ErrorWithCode(c, common.CodeServerError, "Database operation failed")
			return
		}
		common.SuccessNoMessage(c, data)
		return
	}

	keywords, parserID := c.Query("keywords"), c.Query("parser_id")
	var includeParsingStatus bool
	switch strings.ToLower(c.Query("include_parsing_status")) {
	case "1", "true", "t", "yes", "y", "on":
		includeParsingStatus = true
	case "", "0", "false", "f", "no", "n", "off":
	default:
		common.ErrorWithCode(c, common.CodeDataError, "Invalid include_parsing_status")
		return
	}

	data, total, code, err := h.datasetsService.ListDatasets(
		c.Request.Context(),
		c.Query("id"),
		c.Query("name"),
		opt.ids,
		opt.page,
		opt.size,
		opt.order,
		opt.desc,
		keywords,
		opt.owners,
		parserID,
		user.ID,
		includeParsingStatus,
	)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":           common.CodeSuccess,
		"data":           data,
		"total_datasets": total,
	})
}

func bindDatasetWrite(c *gin.Context, req any) error {
	if c.ContentType() != "application/json" {
		return errors.New("Unsupported content type: Expected application/json")
	}
	nullable := map[string]bool{"parser_config": true, "description": true, "avatar": true, "language": true, "embedding_model": true, "auto_metadata_config": true}
	var fields map[string]json.RawMessage
	if err := bindObjectJSONNullable(c, &fields, nullable); err != nil {
		return err
	}
	_, update := req.(*service.UpdateDatasetRequest)
	for field := range fields {
		switch field {
		case "name", "permission", "embedding_model", "parser_config", "language", "parse_type":
		case "parser_id", "pipeline_id":
			if _, ok := fields["parse_type"]; !ok {
				return errors.New("parse_type is required when selecting a parser")
			}
		case "avatar", "description", "auto_metadata_config", "pagerank", "connectors", "similarity_threshold", "vector_similarity_weight":
			if !update {
				return fmt.Errorf("Extra inputs are not permitted: %s", field)
			}
		default:
			return fmt.Errorf("Extra inputs are not permitted: %s", field)
		}
	}
	raw, err := json.Marshal(fields)
	if err != nil {
		return err
	}
	if err = json.Unmarshal(raw, req); err != nil {
		return errors.New("Invalid dataset field type")
	}
	if u, ok := req.(*service.UpdateDatasetRequest); ok {
		_, u.ParserConfigProvided = fields["parser_config"]
	} else if _, present := fields["name"]; !present {
		return errors.New("name is required")
	}
	return nil
}

// CreateDataset handles POST /api/v1/datasets.
func (h *DatasetsHandler) CreateDataset(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	var req service.CreateDatasetRequest
	if err := bindDatasetWrite(c, &req); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}

	result, code, err := h.datasetsService.CreateDataset(c.Request.Context(), &req, user.ID)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	common.SuccessNoMessage(c, result)
}

// DeleteDatasets handles DELETE /api/v1/datasets.
func (h *DatasetsHandler) DeleteDatasets(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	var req struct {
		IDs       *[]string `json:"ids"`
		DeleteAll bool      `json:"delete_all,omitempty"`
	}
	if c.ContentType() != "application/json" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Unsupported content type: Expected application/json")
		return
	}
	if err := bindExactObjectJSON(c, &req, "ids", "delete_all"); err != nil || (req.IDs != nil && req.DeleteAll) {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid dataset deletion selector")
		return
	}

	var ids []string
	if req.IDs != nil {
		ids = *req.IDs
	}

	result, code, err := h.datasetsService.DeleteDatasets(c.Request.Context(), ids, req.DeleteAll, user.ID)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	common.SuccessNoMessage(c, result)
}

// GetDataset handles GET /api/v1/datasets/:dataset_id.
func (h *DatasetsHandler) GetDataset(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	data, code, err := h.datasetsService.GetDataset(c.Request.Context(), c.Param("dataset_id"), user.ID)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}
	common.SuccessNoMessage(c, data)
}

// GetKnowledgeGraph handles GET /api/v1/datasets/:dataset_id/graph.
func (h *DatasetsHandler) GetKnowledgeGraph(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	datasetID := strings.TrimSpace(c.Param("dataset_id"))
	if datasetID == "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "dataset_id is required")
		return
	}

	dataset, code, err := h.datasetsService.GetDataset(c.Request.Context(), datasetID, user.ID)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	canonicalID, _ := dataset["id"].(string)
	if canonicalID == "" {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "authorized dataset identity is missing")
		return
	}
	datasetID = canonicalID
	tenantID, _ := dataset["tenant_id"].(string)
	if tenantID == "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "tenant_id is required")
		return
	}

	if strings.TrimSpace(c.Query("doc_id")) != "" {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "document subgraphs are unavailable in this Go engine")
		return
	}
	docEngine := h.documentEngine()
	if docEngine == nil {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "Document engine is not initialized")
		return
	}

	indexName := fmt.Sprintf("multirag_%s", tenantID)
	exists, err := docEngine.ChunkStoreExists(c.Request.Context(), indexName, datasetID)
	if err != nil {
		jsonInternalError(c, err)
		return
	}

	result := gin.H{
		"graph":    map[string]interface{}{},
		"mind_map": map[string]interface{}{},
	}
	if !exists {
		common.SuccessWithData(c, result, "success")
		return
	}

	searchResult, err := docEngine.Search(c.Request.Context(), &types.SearchRequest{
		IndexNames:   []string{indexName},
		KbIDs:        []string{datasetID},
		Offset:       0,
		Limit:        2,
		SelectFields: []string{"content_with_weight", "knowledge_graph_kwd", "kb_id"},
		Filter: map[string]interface{}{
			"kb_id":               []string{datasetID},
			"knowledge_graph_kwd": []string{"graph"},
		},
	})
	if err != nil {
		jsonInternalError(c, err)
		return
	}
	if searchResult == nil {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "invalid graph search response")
		return
	}
	if len(searchResult.Chunks) == 0 {
		common.SuccessWithData(c, result, "success")
		return
	}

	if len(searchResult.Chunks) != 1 {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "duplicate dataset graph records")
		return
	}
	chunk := searchResult.Chunks[0]
	if !graphChunkBelongs(chunk["kb_id"], datasetID) || firstStringValue(chunk["knowledge_graph_kwd"]) != "graph" {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "graph query returned an invalid scope")
		return
	}
	graphType := firstStringValue(chunk["knowledge_graph_kwd"])
	contentWithWeight, _ := chunk["content_with_weight"].(string)
	if strings.TrimSpace(contentWithWeight) == "" {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "stored graph content is empty")
		return
	}
	var graphData map[string]interface{}
	decoder := json.NewDecoder(strings.NewReader(contentWithWeight))
	decoder.UseNumber()
	if err := decoder.Decode(&graphData); err != nil || graphData == nil {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "stored graph must be a JSON object")
		return
	}
	var trailing interface{}
	if err := decoder.Decode(&trailing); err != io.EOF {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "stored graph has trailing data")
		return
	}
	if err := sortKnowledgeGraph(graphData); err != nil {
		jsonInternalError(c, err)
		return
	}
	result[graphType] = graphData

	common.SuccessWithData(c, result, "success")
}

func firstStringValue(value interface{}) string {
	switch v := value.(type) {
	case string:
		return strings.TrimSpace(v)
	case []string:
		if len(v) > 0 {
			return strings.TrimSpace(v[0])
		}
	case []interface{}:
		for _, item := range v {
			if s, ok := item.(string); ok {
				s = strings.TrimSpace(s)
				if s != "" {
					return s
				}
			}
		}
	}
	return ""
}

func sortKnowledgeGraph(graphData map[string]interface{}) error {
	nodes, err := graphMapSlice(graphData["nodes"])
	if err != nil {
		return err
	}
	ids := map[string]bool{}
	for _, node := range nodes {
		id, ok := node["id"].(string)
		if !ok || id == "" || ids[id] {
			return fmt.Errorf("graph contains an invalid or duplicate node id")
		}
		ids[id] = true
		if _, err := graphNumber(node["pagerank"]); err != nil {
			return err
		}
	}
	sort.SliceStable(nodes, func(i, j int) bool {
		a, _ := graphNumber(nodes[i]["pagerank"])
		b, _ := graphNumber(nodes[j]["pagerank"])
		return a > b
	})
	if len(nodes) > 256 {
		nodes = nodes[:256]
	}
	graphData["nodes"] = nodes
	kept := map[string]bool{}
	for _, node := range nodes {
		kept[node["id"].(string)] = true
	}
	edges, err := graphMapSlice(graphData["edges"])
	if err != nil {
		return err
	}
	filtered := make([]map[string]interface{}, 0, len(edges))
	for _, edge := range edges {
		source, _ := edge["source"].(string)
		target, _ := edge["target"].(string)
		if source == target || !kept[source] || !kept[target] {
			continue
		}
		if _, err := graphNumber(edge["weight"]); err != nil {
			return err
		}
		filtered = append(filtered, edge)
	}
	sort.SliceStable(filtered, func(i, j int) bool {
		a, _ := graphNumber(filtered[i]["weight"])
		b, _ := graphNumber(filtered[j]["weight"])
		return a > b
	})
	if len(filtered) > 128 {
		filtered = filtered[:128]
	}
	graphData["edges"] = filtered
	return nil
}
func graphMapSlice(value interface{}) ([]map[string]interface{}, error) {
	if value == nil {
		return []map[string]interface{}{}, nil
	}
	if typed, ok := value.([]map[string]interface{}); ok {
		return append([]map[string]interface{}(nil), typed...), nil
	}
	raw, ok := value.([]interface{})
	if !ok {
		return nil, fmt.Errorf("graph nodes and edges must be arrays")
	}
	result := make([]map[string]interface{}, 0, len(raw))
	for _, item := range raw {
		m, ok := item.(map[string]interface{})
		if !ok || m == nil {
			return nil, fmt.Errorf("graph entries must be objects")
		}
		result = append(result, m)
	}
	return result, nil
}
func graphNumber(value interface{}) (float64, error) {
	if value == nil {
		return 0, nil
	}
	var number float64
	switch v := value.(type) {
	case float64:
		number = v
	case float32:
		number = float64(v)
	case int:
		number = float64(v)
	case int64:
		number = float64(v)
	case json.Number:
		var err error
		number, err = v.Float64()
		if err != nil {
			return 0, fmt.Errorf("invalid graph weight")
		}
	default:
		return 0, fmt.Errorf("graph weights must be numeric")
	}
	if math.IsNaN(number) || math.IsInf(number, 0) {
		return 0, fmt.Errorf("graph weight is not finite")
	}
	return number, nil
}

func graphChunkBelongs(value interface{}, datasetID string) bool {
	switch v := value.(type) {
	case string:
		return v == datasetID
	case []string:
		return len(v) == 1 && v[0] == datasetID
	case []interface{}:
		return len(v) == 1 && v[0] == datasetID
	default:
		return false
	}
}

// UpdateDataset Update a dataset.
func (h *DatasetsHandler) UpdateDataset(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "user id is required")
		return
	}

	datasetID, err := service.NormalizeDatasetID(strings.TrimSpace(c.Param("dataset_id")))
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}
	var req service.UpdateDatasetRequest
	if err := bindDatasetWrite(c, &req); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}

	result, code, err := h.datasetsService.UpdateDataset(c.Request.Context(), datasetID, userID, req, h.documentEngine())
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, "dataset updated failed")
		return
	}

	common.SuccessNoMessage(c, result)
}

// RunIndex Run an indexing task (graph/raptor/mindmap) for a dataset.
func (h *DatasetsHandler) RunIndex(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	datasetID := strings.TrimSpace(c.Param("dataset_id"))
	if datasetID == "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "dataset_id is required")
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "user_id is required")
		return
	}

	indexType := strings.ToLower(strings.TrimSpace(c.Query("type")))
	data, code, err := h.datasetsService.RunIndex(c.Request.Context(), userID, datasetID, indexType)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	common.SuccessWithData(c, data, "success")
}

// TraceIndex Trace an indexing task (graph/raptor/mindmap) for a dataset.
func (h *DatasetsHandler) TraceIndex(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	datasetID := strings.TrimSpace(c.Param("dataset_id"))
	if datasetID == "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "dataset_id is required")
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "user_id is required")
		return
	}

	indexType := strings.ToLower(strings.TrimSpace(c.Query("type")))
	result, code, err := h.datasetsService.TraceIndex(c.Request.Context(), datasetID, userID, indexType)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}
	if result == nil {
		common.SuccessWithData(c, map[string]interface{}{}, "success")
		return
	}

	common.SuccessWithData(c, result, "success")
}

// AggregateTags handles GET /api/v1/datasets/tags/aggregation.
func (h *DatasetsHandler) AggregateTags(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	ids := c.Request.URL.Query()["dataset_ids"]
	if len(ids) == 0 || strings.Trim(ids[0], " ,\t\r\n") == "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "Lack of dataset_ids in query parameters")
		return
	}
	if len(ids) != 1 {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "one dataset_ids query parameter is required")
		return
	}
	result, code, err := h.datasetsService.AggregateTags(c.Request.Context(), strings.Split(ids[0], ","), user.ID, h.documentEngine())
	if err != nil {
		if code == common.CodeServerError {
			jsonInternalError(c, err)
			return
		}
		common.ErrorWithCode(c, code, err.Error())
		return
	}
	common.ResponseWithCodeData(c, code, result, "success")
}

// DeleteIndex accepts both /index?type=... and /:index_type.
func (h *DatasetsHandler) DeleteIndex(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	datasetID := strings.TrimSpace(c.Param("dataset_id"))
	indexType := strings.ToLower(strings.TrimSpace(c.Param("index_type")))
	query := c.Request.URL.Query()
	if len(query["type"]) > 1 || len(query["task_id"]) > 1 || len(query["wipe"]) > 1 || query.Has("doc_id") {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Expected a single dataset index selection")
		return
	}
	arg := strings.ToLower(strings.TrimSpace(query.Get("type")))
	if indexType == "" {
		indexType = arg
	} else if query.Has("type") && arg != indexType {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Conflicting index types")
		return
	}
	wipe := true
	switch strings.ToLower(strings.TrimSpace(c.DefaultQuery("wipe", "true"))) {
	case "true", "1", "yes", "on":
	case "false", "0", "no", "off":
		wipe = false
	default:
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid wipe flag")
		return
	}
	expected := strings.TrimSpace(query.Get("task_id"))
	if query.Has("task_id") && expected == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "task_id must not be empty")
		return
	}
	code, err := h.datasetsService.DeleteIndex(c.Request.Context(), user.ID, datasetID, indexType, wipe, expected, h.documentEngine())
	if err != nil {
		if code == common.CodeServerError {
			jsonInternalError(c, err)
			return
		}
		common.ErrorWithCode(c, code, err.Error())
		return
	}
	common.SuccessWithData(c, map[string]interface{}{}, "success")
}

// ListTags handles GET /api/v1/datasets/:dataset_id/tags.
// @Summary List dataset tags
// @Description List tags for a dataset
// @Tags datasets
// @Produce json
// @Security ApiKeyAuth
// @Param dataset_id path string true "Dataset ID"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/datasets/{dataset_id}/tags [get]
func (h *DatasetsHandler) ListTags(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	datasetID := strings.TrimSpace(c.Param("dataset_id"))
	result, code, err := h.datasetsService.ListTags(c.Request.Context(), datasetID, user.ID, h.documentEngine())
	if err != nil {
		if code == common.CodeServerError {
			jsonInternalError(c, err)
			return
		}
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	common.SuccessWithData(c, result, "success")
}

type renameTagRequest struct {
	FromTag string `json:"from_tag"`
	ToTag   string `json:"to_tag"`
}

func (h *DatasetsHandler) RenameTag(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	datasetID := strings.TrimSpace(c.Param("dataset_id"))

	var payload map[string]interface{}
	if err := bindObjectJSON(c, &payload); err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "Lack of from_tag or to_tag in request body")
		return
	}
	fromTagValue, hasFrom := payload["from_tag"]
	toTagValue, hasTo := payload["to_tag"]
	if !hasFrom || !hasTo {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "Lack of from_tag or to_tag in request body")
		return
	}
	fromTag, okFrom := fromTagValue.(string)
	toTag, okTo := toTagValue.(string)
	if !okFrom || !okTo {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "from_tag and to_tag must be strings")
		return
	}
	req := renameTagRequest{FromTag: fromTag, ToTag: toTag}
	if strings.TrimSpace(req.FromTag) == "" || strings.TrimSpace(req.ToTag) == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "from_tag and to_tag must not be empty")
		return
	}

	result, code, err := h.datasetsService.RenameTag(c.Request.Context(), datasetID, user.ID, req.FromTag, req.ToTag, h.documentEngine())
	if err != nil {
		if code == common.CodeServerError {
			jsonInternalError(c, err)
			return
		}
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	common.SuccessWithData(c, result, "success")
}

// CheckEmbedding Check embedding model compatibility by sampling random chunks,
// re-embedding them with the new model, and computing cosine similarity.
func (h *DatasetsHandler) CheckEmbedding(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	datasetID := strings.TrimSpace(c.Param("dataset_id"))
	if datasetID == "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "dataset_id is required")
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "user_id is required")
		return
	}

	var req service.CheckEmbeddingRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}
	if strings.TrimSpace(req.EmbeddingID) == "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "`embd_id` is required.")
		return
	}

	data, code, err := h.datasetsService.CheckEmbedding(c.Request.Context(), userID, datasetID, &req, h.documentEngine())
	if err != nil {
		if code == common.CodeNotEffective {
			common.ResponseWithCodeData(c, code, data, err.Error())
			return
		}
		common.ErrorWithCode(c, code, err.Error())
		return
	}
	common.SuccessWithData(c, data, "success")
}

// SearchDatasets searches chunks across datasets based on a question
// @Summary Search Datasets
// @Description Search for relevant chunks across one or more datasets based on a question
// @Tags datasets
// @Accept json
// @Produce json
// @Param request body service.SearchDatasetsRequest true "search parameters"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/datasets/search [post]
func (h *DatasetsHandler) SearchDatasets(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	var req service.SearchDatasetsRequest
	if err := bindObjectJSONNullable(c, &req, map[string]bool{"doc_ids": true, "cross_languages": true, "search_id": true, "meta_data_filter": true, "tenant_rerank_id": true, "rerank_id": true, "search_mode": true, "reference_metadata": true, "metadata_condition": true}); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}

	if req.Page == nil {
		defaultPage := common.DefaultPage
		req.Page = &defaultPage
	}
	if req.Size == nil {
		defaultSize := common.DefaultPageSize
		req.Size = &defaultSize
	}
	if req.TopK == nil {
		defaultTopK := 1024
		req.TopK = &defaultTopK
	}
	if req.UseKG == nil {
		defaultUseKG := false
		req.UseKG = &defaultUseKG
	}

	req.Question = strings.TrimSpace(req.Question)
	if req.Question == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "question is required")
		return
	}
	if req.DatasetIDs == nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "dataset_ids is required")
		return
	}

	if len(req.DatasetIDs) == 0 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "dataset_ids array cannot be empty")
		return
	}
	if err := validateSearchDatasetsRequest(&req); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}

	searchService := h.searchDatasetsService
	if searchService == nil && h.datasetsService != nil {
		searchService = h.datasetsService
	}
	if searchService == nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "dataset service is not initialized")
		return
	}

	resp, err := searchService.SearchDatasets(c.Request.Context(), &req, user.ID)
	if err != nil {
		switch {
		case errors.Is(err, service.ErrDatasetAccessDenied):
			common.ResponseWithCodeData(c, common.CodeForbidden, nil, err.Error())
		case errors.Is(err, service.ErrRetrievalArgument):
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		default:
			common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		}
		return
	}

	common.SuccessNoMessage(c, resp)
}

// SearchDataset searches chunks within a single dataset based on a question.
// @Summary Search Dataset
// @Description Search for relevant chunks within one dataset based on a question
// @Tags datasets
// @Accept json
// @Produce json
// @Param dataset_id path string true "dataset id"
// @Param request body service.SearchDatasetRequest true "search parameters"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/datasets/{dataset_id}/search [post]
func (h *DatasetsHandler) SearchDataset(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	datasetID := c.Param("dataset_id")
	if datasetID == "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "dataset_id is required")
		return
	}

	var req service.SearchDatasetRequest
	if err := bindObjectJSONNullable(c, &req, map[string]bool{"doc_ids": true, "cross_languages": true, "search_id": true, "meta_data_filter": true, "tenant_rerank_id": true, "rerank_id": true, "search_mode": true, "reference_metadata": true, "metadata_condition": true}); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}
	req.Question = strings.TrimSpace(req.Question)
	if req.Question == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "question is required")
		return
	}
	if err := validateSearchDatasetRequest(datasetID, &req); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}

	searchService := h.searchDatasetService
	if searchService == nil && h.datasetsService != nil {
		searchService = h.datasetsService
	}
	if searchService == nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "dataset service is not initialized")
		return
	}

	resp, err := searchService.SearchDataset(c.Request.Context(), datasetID, user.ID, &req)
	if err != nil {
		switch {
		case errors.Is(err, service.ErrDatasetAccessDenied):
			common.ResponseWithCodeData(c, common.CodeForbidden, nil, err.Error())
		case errors.Is(err, service.ErrRetrievalArgument):
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		default:
			common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		}
		return
	}

	common.SuccessNoMessage(c, resp)
}

func validateSearchDatasetsRequest(req *service.SearchDatasetsRequest) error {
	for _, id := range req.DatasetIDs {
		if strings.TrimSpace(id) == "" {
			return fmt.Errorf("dataset_ids must contain non-empty strings")
		}
	}
	if err := validateSearchParams(req.Page, req.Size, req.TopK, req.SimilarityThreshold, req.VectorSimilarityWeight); err != nil {
		return err
	}
	return service.ValidateDatasetSearchRequest(req.RetrievalRequest())
}

func validateSearchDatasetRequest(datasetID string, req *service.SearchDatasetRequest) error {
	return validateSearchDatasetsRequest(req.ToSearchDatasetsRequest(datasetID))
}

func validateSearchParams(page, size, topK *int, similarityThreshold, vectorSimilarityWeight *float64) error {
	if err := common.ValidatePagination(page, nil, size); err != nil {
		return err
	}
	if topK != nil && *topK < 1 {
		return fmt.Errorf("top_k must be greater than or equal to 1")
	}
	if similarityThreshold != nil && (*similarityThreshold < 0 || *similarityThreshold > 1) {
		return fmt.Errorf("similarity_threshold must be between 0 and 1")
	}
	if vectorSimilarityWeight != nil && (*vectorSimilarityWeight < 0 || *vectorSimilarityWeight > 1) {
		return fmt.Errorf("vector_similarity_weight must be between 0 and 1")
	}
	return nil
}

// UpdateMetadataSetting handles the update metadata setting request
// @Summary Update Metadata Setting
// @Description Update metadata settings for a knowledge base
// @Tags knowledgebase
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Param request body service.UpdateMetadataSettingRequest true "metadata setting info"
// @Success 200 {object} map[string]interface{}
// @Router /v1/kb/update_metadata_setting [post]
func (h *DatasetsHandler) UpdateMetadataSetting(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ResponseWithCodeData(c, errorCode, nil, errorMessage)
		return
	}

	var req service.UpdateMetadataSettingRequest
	if err := bindObjectJSON(c, &req); err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}

	result, code, err := h.datasetsService.UpdateMetadataSetting(c.Request.Context(), &req, user.ID)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "success")
}
