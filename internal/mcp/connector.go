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

package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
)

// Entry restricts discovery to public catalog fields.
type Entry struct {
	ID             string `json:"id"`
	Name           string `json:"name"`
	Description    string `json:"description"`
	EmbeddingModel string `json:"embedding_model,omitempty"`
}

type ListFunc func(context.Context, string, int, int) ([]Entry, error)
type RetrievalFunc func(context.Context, string, RetrievalRequest) (string, error)

// ServiceConnector is request-scoped. No catalog data is shared between principals.
type ServiceConnector struct {
	userID          string
	datasets, chats ListFunc
	retrieve        RetrievalFunc
}

func NewServiceConnector(userID string, datasets, chats ListFunc, retrieve RetrievalFunc) *ServiceConnector {
	return &ServiceConnector{userID: userID, datasets: datasets, chats: chats, retrieve: retrieve}
}

func (c *ServiceConnector) List(ctx context.Context, name string, page, size int) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	list := c.datasets
	if name == "list_chats" {
		list = c.chats
	}
	rows, err := list(ctx, c.userID, page, size)
	if err != nil {
		return "", err
	}
	lines := make([]string, 0, len(rows))
	for _, entry := range rows {
		if entry.ID == "" {
			return "", errors.New("missing catalog ID")
		}
		b, err := json.Marshal(entry)
		if err != nil {
			return "", err
		}
		lines = append(lines, string(b))
	}
	return strings.Join(lines, "\n"), nil
}

func (c *ServiceConnector) Retrieval(ctx context.Context, req RetrievalRequest) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	// SearchDatasets reauthorizes each explicit dataset. Never replace a denied
	// selection with the caller's full set of readable datasets.
	if len(req.DatasetIDs) == 0 {
		const size = 100
		seen := make(map[string]bool)
		for page := 1; ; page++ {
			if err := ctx.Err(); err != nil {
				return "", err
			}
			rows, err := c.datasets(ctx, c.userID, page, size)
			if err != nil {
				return "", err
			}
			for _, entry := range rows {
				if entry.ID == "" || seen[entry.ID] {
					return "", errors.New("invalid catalog page")
				}
				seen[entry.ID] = true
				req.DatasetIDs = append(req.DatasetIDs, entry.ID)
			}
			if len(rows) < size {
				break
			}
		}
		if len(req.DatasetIDs) == 0 {
			return "", errors.New("no visible datasets")
		}
	}
	if err := ctx.Err(); err != nil {
		return "", err
	}
	return c.retrieve(ctx, c.userID, req)
}
