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

package engine

import (
	"context"

	"multirag/internal/common"
	"multirag/internal/engine/types"
)

// EngineType document engine type
type EngineType string

const (
	EngineElasticsearch EngineType = "elasticsearch"
	EngineInfinity      EngineType = "infinity"
	EngineSereneDB      EngineType = "serenedb"
	EngineMilvus        EngineType = "milvus"
)

// DocEngine document storage engine interface
type DocEngine interface {
	// Search
	Search(ctx context.Context, req *types.SearchRequest) (*types.SearchResult, error)

	// Chunk stores use a base name and an explicit dataset scope. ES shares the
	// tenant index; Infinity resolves its per-dataset physical table internally.
	CreateChunkStore(ctx context.Context, baseName, datasetID string, vectorSize int, parserID string) error
	InsertChunks(ctx context.Context, chunks []map[string]interface{}, baseName, datasetID string) ([]string, error)
	UpdateChunks(ctx context.Context, condition, newValue map[string]interface{}, baseName, datasetID string) error
	DeleteChunks(ctx context.Context, condition map[string]interface{}, baseName, datasetID string) (int64, error)
	GetChunk(ctx context.Context, baseName, chunkID string, datasetIDs []string) (interface{}, error)
	DropChunkStore(ctx context.Context, baseName, datasetID string) error
	ChunkStoreExists(ctx context.Context, baseName, datasetID string) (bool, error)

	// Metadata stores are named by tenant, never inferred from a chunk base name.
	CreateMetadataStore(ctx context.Context, tenantID string) error
	InsertMetadata(ctx context.Context, metadata []map[string]interface{}, tenantID string) ([]string, error)
	// UpdateMetadata replaces the complete object after the service ensures the store.
	UpdateMetadata(ctx context.Context, docID, datasetID string, metaFields map[string]interface{}, tenantID string) error
	// PatchMetadata edits selected keys without replacing unrelated concurrent changes.
	PatchMetadata(ctx context.Context, docID, datasetID string, fields map[string]any, removed []string, tenantID string) error
	DeleteMetadata(ctx context.Context, condition map[string]interface{}, tenantID string) (int64, error)
	// DeleteMetadataKeys removes literal keys; deleting the last key removes the row.
	DeleteMetadataKeys(ctx context.Context, docID, datasetID string, keys []string, tenantID string) error
	DropMetadataStore(ctx context.Context, tenantID string) error
	MetadataStoreExists(ctx context.Context, tenantID string) (bool, error)

	// Utility functions for search result processing
	GetFields(chunks []map[string]interface{}, fields []string) map[string]map[string]interface{}
	GetAggregation(chunks []map[string]interface{}, fieldName string) []map[string]interface{}
	GetHighlight(chunks []map[string]interface{}, keywords []string, fieldName string) map[string]string
	GetDocIDs(chunks []map[string]interface{}) []string

	// RunSQL executes a read-only query within the authorized chunk store.
	RunSQL(ctx context.Context, tableName, sqlText string, kbIDs []string, format string) ([]map[string]interface{}, error)

	// Health check
	Ping(ctx context.Context) error
	Close() error
}

// ManagementChunkReader explicitly opts into reading disabled chunks after SQL
// authorization. Ordinary GetChunk callers retain the engine's retrieval policy.
type ManagementChunkReader interface {
	GetChunkForManagement(ctx context.Context, baseName, chunkID string, datasetIDs []string) (interface{}, error)
}

// Type reports the injected backend, even when no server configuration
// has been loaded (for example a standalone ingestion worker).
func Type(store DocEngine) EngineType {
	if e, ok := store.(interface{ Type() string }); ok {
		return EngineType(e.Type())
	}
	return EngineType("unknown")
}

// SupportsPageRank requires explicit support from the selected store.
func SupportsPageRank(store DocEngine) bool {
	e, ok := store.(interface{ SupportsPageRank() bool })
	return ok && e.SupportsPageRank()
}

// MetadataScanner optionally streams a complete, scoped metadata snapshot.
// Implementations must close cursors on visitor errors and cancellation.
type MetadataScanner interface {
	ScanMetadata(ctx context.Context, req *types.SearchRequest, visit func([]map[string]interface{}) error) error
}

type MessageQueue interface {
	Type() string
	CheckStatus() string
	Init() error
	Close() error
	InitConsumer(subject string) error
	PublishTask(subject string, payload []byte) error
	GetMessages(messageCount int) ([]common.TaskHandle, error)
	ListMessages(messageType string, pending bool) ([]map[string]string, error)
	ShowMessageQueue() (map[string]string, error)
}

// CompilationQueue is separate from MessageQueue. The work-queue filters and
// acknowledgements for the two workloads must never share a durable consumer.
type CompilationQueue interface {
	InitCompilation(context.Context) error
	PublishCompilation(ctx context.Context, subject, key string, payload []byte) error
	NextCompilation(context.Context) (common.CompilationMessage, error)
}
