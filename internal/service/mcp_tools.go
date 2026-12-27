package service

import (
	"context"

	"multirag/internal/mcp"
)

func (s *ChatService) ListMCPChats(ctx context.Context, userID string, page, size int) ([]mcp.Entry, error) {
	rows, err := s.chatDAO.ListMCPChats(ctx, userID, page, size)
	if err != nil {
		return nil, err
	}
	entries := make([]mcp.Entry, len(rows))
	for i, row := range rows {
		entries[i] = mcp.Entry{ID: row.ID, Name: DerefBotString(row.Name), Description: DerefBotString(row.Description)}
	}
	return entries, nil
}
