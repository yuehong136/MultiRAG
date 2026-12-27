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
	"multirag/internal/common"
	"multirag/internal/service"

	"github.com/gin-gonic/gin"
)

type ChunkStoreHandler struct {
	store *service.ChunkStoreService
}

func NewChunkStoreHandler(store *service.ChunkStoreService) *ChunkStoreHandler {
	return &ChunkStoreHandler{store: store}
}

// CreateChunkStore handles the create dataset request for a knowledge base
// @Summary Create Dataset in Doc Engine
// @Description Create the document engine table for a knowledge base
// @Tags knowledgebase
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Param request body service.CreateChunkStoreRequest true "create dataset request"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/tenant/chunk_store [post]
func (h *ChunkStoreHandler) CreateChunkStore(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ResponseWithCodeData(c, errorCode, nil, errorMessage)
		return
	}

	var req service.CreateChunkStoreRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}

	// Check authorization
	if !h.store.Accessible(c.Request.Context(), req.KBID, user.ID) {
		common.ResponseWithCodeData(c, common.CodeAuthenticationError, nil, "No authorization.")
		return
	}

	result, code, err := h.store.CreateChunkStore(c.Request.Context(), &req)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "success")
}

// DeleteChunkStoreRequest represents the request for deleting a dataset table
type DeleteChunkStoreRequest struct {
	KBID string `json:"kb_id" binding:"required"`
}

// DeleteChunkStore handles the delete dataset request for a knowledge base
// @Summary Delete Dataset in Doc Engine
// @Description Delete the document engine table for a knowledge base
// @Tags knowledgebase
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Param request body DeleteChunkStoreRequest true "delete dataset request"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/tenant/chunk_store [delete]
func (h *ChunkStoreHandler) DeleteChunkStore(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ResponseWithCodeData(c, errorCode, nil, errorMessage)
		return
	}

	var req DeleteChunkStoreRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}

	// Check authorization
	if !h.store.Accessible(c.Request.Context(), req.KBID, user.ID) {
		common.ResponseWithCodeData(c, common.CodeAuthenticationError, nil, "No authorization.")
		return
	}

	code, err := h.store.DeleteChunkStore(c.Request.Context(), req.KBID)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}

	common.SuccessNoData(c, "success")
}

// InsertChunksFromFile handles inserting chunks into a dataset from a JSON file
// @Summary Insert chunks into dataset from file
// @Description Internal: Insert into dataset table from a JSON file (table name extracted from file)
// @Tags knowledgebase
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Param request body common.DatasetImport true "insert dataset request"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/tenant/dev_insert_chunks_from_file [post]
func (h *ChunkStoreHandler) InsertChunksFromFile(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ResponseWithCodeData(c, errorCode, nil, errorMessage)
		return
	}

	req, err := common.DecodeDatasetImport(c.Request.Body, false)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}

	result, code, err := h.store.InsertChunksFromFile(c.Request.Context(), user.ID, req)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "success")
}
