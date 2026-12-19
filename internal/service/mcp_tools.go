package service

import (
	"context"
	"encoding/json"
	"multirag/internal/mcp"
)

func (s *DatasetService) ListMCPDatasets(ctx context.Context, userID string, page, size int) ([]mcp.Entry, error) {
	rows, err := s.kbDAO.ListMCPDatasets(ctx, userID, page, size)
	if err != nil {
		return nil, err
	}
	entries := make([]mcp.Entry, len(rows))
	for i, row := range rows {
		entries[i] = mcp.Entry{ID: row.ID, Name: row.Name, Description: botDerefStr(row.Description), EmbeddingModel: row.EmbdID}
	}
	return entries, nil
}

func (s *ChatService) ListMCPChats(ctx context.Context, userID string, page, size int) ([]mcp.Entry, error) {
	rows, err := s.chatDAO.ListMCPChats(ctx, userID, page, size)
	if err != nil {
		return nil, err
	}
	entries := make([]mcp.Entry, len(rows))
	for i, row := range rows {
		entries[i] = mcp.Entry{ID: row.ID, Name: botDerefStr(row.Name), Description: botDerefStr(row.Description)}
	}
	return entries, nil
}

// MCPRetrieval uses the authenticated search path. Metadata is read directly,
// so even force_refresh requests never need shared cache invalidation.
func (s *DatasetService) MCPRetrieval(ctx context.Context, userID string, req mcp.RetrievalRequest) (string, error) {
	search := &SearchDatasetsRequest{
		DatasetIDs: req.DatasetIDs, Question: req.Question, DocIDs: req.DocumentIDs, ForceRefresh: req.ForceRefresh,
		Page: &req.Page, Size: &req.PageSize, TopK: &req.TopK, SimilarityThreshold: &req.SimilarityThreshold,
		VectorSimilarityWeight: &req.VectorSimilarityWeight, Keyword: &req.Keyword,
	}
	if req.RerankID != "" {
		search.RerankID = &req.RerankID
	}
	resp, err := s.SearchDatasets(ctx, search, userID)
	if err != nil {
		return "", err
	}
	data, err := json.Marshal(resp)
	return string(data), err
}
