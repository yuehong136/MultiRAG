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

package document

import (
	"context"
	"net/http"

	"gorm.io/gorm"

	"multirag/internal/dao"
	"multirag/internal/engine"
	serverconfig "multirag/internal/server/config"

	coresvc "multirag/internal/service"
)

// DocumentService document service
type DocumentService struct {
	fetchWebDocument func(context.Context, string, int64) ([]byte, http.Header, string, error)
	deletion         *DocumentDeleteService
	stopping         *DocumentStopService
	db               *gorm.DB
	documentDAO      *dao.DocumentDAO
	kbDAO            *dao.KnowledgebaseDAO
	docEngine        engine.DocEngine
	engineType       serverconfig.EngineType
	metadataSvc      *coresvc.MetadataService
}

// NewDocumentService create document service
func NewDocumentService(documentEngines ...engine.DocEngine) *DocumentService {
	store := engine.Get()
	if len(documentEngines) > 0 {
		store = documentEngines[0]
	}
	engineType := coresvc.DocumentEngineType(store)
	return &DocumentService{
		db:          dao.DB,
		documentDAO: dao.NewDocumentDAO(),
		kbDAO:       dao.NewKnowledgebaseDAO(),
		docEngine:   store,
		engineType:  engineType,
		metadataSvc: coresvc.NewMetadataService(store),
	}
}

// UpdateDocumentRequest update document request
type UpdateDocumentRequest struct {
	Name        *string  `json:"name"`
	Run         *string  `json:"run"`
	TokenNum    *int64   `json:"token_num"`
	ChunkNum    *int64   `json:"chunk_num"`
	Progress    *float64 `json:"progress"`
	ProgressMsg *string  `json:"progress_msg"`
}

// DocumentResponse document response
type DocumentResponse struct {
	ID              string  `json:"id"`
	Name            *string `json:"name,omitempty"`
	KbID            string  `json:"kb_id"`
	ParserID        string  `json:"parser_id"`
	PipelineID      *string `json:"pipeline_id,omitempty"`
	Type            string  `json:"type"`
	SourceType      string  `json:"source_type"`
	CreatedBy       string  `json:"created_by"`
	Location        *string `json:"location,omitempty"`
	Size            int64   `json:"size"`
	TokenNum        int64   `json:"token_num"`
	ChunkNum        int64   `json:"chunk_num"`
	Progress        float64 `json:"progress"`
	ProgressMsg     *string `json:"progress_msg,omitempty"`
	ProcessDuration float64 `json:"process_duration"`
	Suffix          string  `json:"suffix"`
	Run             *string `json:"run,omitempty"`
	Status          *string `json:"status,omitempty"`
	CreatedAt       string  `json:"created_at"`
	UpdatedAt       string  `json:"updated_at"`
}
