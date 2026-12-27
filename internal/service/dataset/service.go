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

package dataset

import (
	"multirag/internal/dao"
	coresvc "multirag/internal/service"
)

// DatasetService implements the RESTful dataset APIs from dataset_api.py.
type DatasetService struct {
	Retrieval    *coresvc.ChunkService
	kbDAO        *dao.KnowledgebaseDAO
	documentDAO  *dao.DocumentDAO
	connectorDAO *dao.ConnectorDAO
	tenantDAO    *dao.TenantDAO
}

// NewDatasetService creates a new datasets service.
func NewDatasetService() *DatasetService {
	return &DatasetService{
		Retrieval:    coresvc.NewChunkService(),
		kbDAO:        dao.NewKnowledgebaseDAO(),
		documentDAO:  dao.NewDocumentDAO(),
		connectorDAO: dao.NewConnectorDAO(),
		tenantDAO:    dao.NewTenantDAO(),
	}
}
