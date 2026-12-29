package service

import (
	"multirag/internal/agent/tool"
	"multirag/internal/engine"
)

// NewCanvasRetrieval keeps ordinary retrieval intact and binds each agentic
// search to the dataset owner's actual embedding registration.
func NewCanvasRetrieval(store engine.DocEngine) tool.RetrievalService {
	return tool.NewNLPRetrievalAdapterFromDeps(store).WithEmbeddingResolver(IngestionEmbeddingModel)
}
