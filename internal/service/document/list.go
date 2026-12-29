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
	"cmp"
	"context"
	"errors"
	"fmt"
	"math"
	"slices"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/server"
	coresvc "multirag/internal/service"
)

type DatasetDocuments struct {
	Filter   map[string]any   `json:"-"`
	Docs     []map[string]any `json:"docs"`
	Total    int64            `json:"total"`
	Page     int              `json:"page"`
	PageSize int              `json:"page_size"`
}

// ListDocumentsByDatasetIDWithOptions authorizes the actor before looking up
// matches. Metadata is resolved before pagination and reused for the response.
func (s *DocumentService) ListDocumentsByDatasetIDWithOptions(ctx context.Context, user string, opts dao.DocumentListOptions, page, pageSize int) (*DatasetDocuments, common.ErrorCode, error) {
	id, err := coresvc.NormalizeDatasetID(strings.TrimSpace(opts.KbID))
	if err != nil {
		return nil, common.CodeBadRequest, err
	}
	if page < 1 || pageSize < 1 || pageSize > 100 || page > (math.MaxInt/pageSize) || len(opts.Keywords) > 1024 {
		return nil, common.CodeBadRequest, fmt.Errorf("invalid document pagination or keywords")
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, s.db, id, user)
	if err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, common.CodeForbidden, coresvc.ErrDatasetAccessDenied
		}
		return nil, common.CodeServerError, fmt.Errorf("dataset read failed")
	}

	// Singular selectors must exist within this dataset even when another
	// filter excludes the row. A batch selection is a normal intersection.
	for _, selector := range []struct{ id, name string }{{id: opts.ExplicitDocID}, {name: opts.Name}} {
		if selector.id == "" && selector.name == "" {
			continue
		}
		found, err := s.documentDAO.HasListedDocument(ctx, s.db, id, selector.id, selector.name)
		if err != nil {
			return nil, common.CodeServerError, fmt.Errorf("document lookup failed")
		}
		if !found {
			return &DatasetDocuments{Docs: []map[string]any{}}, common.CodeDataError, fmt.Errorf("you don't own the document %s", cmp.Or(selector.id, selector.name))
		}
	}
	if opts.ExplicitDocID != "" {
		opts.DocIDs, opts.DocIDFilterApplied = []string{opts.ExplicitDocID}, true
	}
	opts.KbID, opts.Offset, opts.Limit = id, (page-1)*pageSize, pageSize
	var metadata map[string]map[string]any
	if opts.ForFilter || len(opts.Metadata) > 0 || opts.EmptyMetadata || opts.MetadataCondition != nil {
		candidates, err := s.documentDAO.ListIDsByKBIDWithOptions(ctx, s.db, opts, s.docEngine == nil)
		if err != nil {
			return nil, common.CodeServerError, fmt.Errorf("failed to get documents")
		}
		matches, fields, err := s.applyDocumentMetadataFilter(ctx, kb, opts, candidates)
		if err != nil {
			return nil, common.CodeServerError, err
		}
		if opts.ForFilter {
			return s.GetDocumentFiltersByDatasetID(matches, fields), common.CodeSuccess, nil
		}
		opts.DocIDFilterApplied = true
		opts.DocIDs = make([]string, len(matches))
		for i, doc := range matches {
			opts.DocIDs[i] = doc.ID
		}
		metadata = fields
	}
	rows, total, err := s.documentDAO.ListByKBIDWithOptions(ctx, s.db, kb.TenantID, opts)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("document list failed")
	}
	if metadata == nil {
		documents := make([]entity.Document, len(rows))
		for i := range rows {
			documents[i] = rows[i].Document
		}
		metadata, err = s.datasetDocumentMetadata(ctx, kb, documents)
		if err != nil {
			return nil, common.CodeServerError, err
		}
	}
	result := &DatasetDocuments{Docs: make([]map[string]any, 0, len(rows)), Total: total, Page: page, PageSize: pageSize}
	for _, doc := range rows {
		row := coresvc.MapDocumentListItem(&doc)
		fields := metadata[doc.ID]
		if fields == nil {
			fields = map[string]any{}
		}
		row["meta_fields"] = fields
		result.Docs = append(result.Docs, row)
	}
	return result, common.CodeSuccess, nil
}

// A key can match any requested value. Different keys must all match the
// same document. Empty metadata is an explicit selection, not a missing filter.
func (s *DocumentService) applyDocumentMetadataFilter(ctx context.Context, kb *entity.Knowledgebase, opts dao.DocumentListOptions, candidates []entity.Document) ([]entity.Document, map[string]map[string]any, error) {
	matches := make([]entity.Document, 0, len(candidates))
	metadata := map[string]map[string]any{}
	for batch := range slices.Chunk(candidates, 256) {
		fields, err := s.datasetDocumentMetadata(ctx, kb, batch)
		if err != nil {
			return nil, nil, err
		}
		var selected map[string]bool
		if opts.MetadataCondition != nil && !opts.EmptyMetadata {
			rows := make([]map[string]any, 0, len(fields))
			for id, meta := range fields {
				rows = append(rows, map[string]any{"id": id, "meta_fields": meta})
			}
			directory, err := coresvc.FlattenMetadataRows(rows)
			if err != nil {
				return nil, nil, fmt.Errorf("invalid document metadata")
			}
			selected = make(map[string]bool)
			for _, id := range common.MetaFilter(directory, opts.MetadataCondition) {
				selected[id] = true
			}
		}
		for _, doc := range batch {
			if selected != nil && !selected[doc.ID] {
				continue
			}
			current := fields[doc.ID]
			if opts.EmptyMetadata {
				if len(current) > 0 {
					continue
				}
			} else {
				matched := true
				for key, wanted := range opts.Metadata {
					values := documentMetadataLabels(current[key])
					if !slices.ContainsFunc(wanted, func(v string) bool { return values[v] }) {
						matched = false
						break
					}
				}
				if !matched {
					continue
				}
			}
			matches = append(matches, doc)
			metadata[doc.ID] = current
		}
	}
	return matches, metadata, nil
}

func documentMetadataLabels(value any) map[string]bool {
	labels := map[string]bool{}
	switch typed := value.(type) {
	case []any:
		for _, item := range typed {
			if item != nil {
				labels[fmt.Sprint(item)] = true
			}
		}
	case []string:
		for _, item := range typed {
			labels[item] = true
		}
	case nil:
	default:
		labels[fmt.Sprint(typed)] = true
	}
	return labels
}

// GetDocumentFiltersByDatasetID counts each metadata value once per document.
func (s *DocumentService) GetDocumentFiltersByDatasetID(documents []entity.Document, metadata map[string]map[string]any) *DatasetDocuments {
	filter := s.documentDAO.GetFilterByKBID(documents)
	counts := map[string]map[string]int64{"empty_metadata": {"true": 0}}
	for _, doc := range documents {
		fields := metadata[doc.ID]
		if len(fields) == 0 {
			counts["empty_metadata"]["true"]++
			continue
		}
		for key, value := range fields {
			if key == "id" || key == "kb_id" || key == "empty_metadata" {
				continue
			}
			for label := range documentMetadataLabels(value) {
				if counts[key] == nil {
					counts[key] = map[string]int64{}
				}
				counts[key][label]++
			}
		}
	}
	filter["metadata"] = counts
	return &DatasetDocuments{Total: int64(len(documents)), Filter: filter}
}

func (s *DocumentService) datasetDocumentMetadata(ctx context.Context, kb *entity.Knowledgebase, documents []entity.Document) (map[string]map[string]any, error) {
	metadata := make(map[string]map[string]any, len(documents))
	if len(documents) == 0 {
		return metadata, nil
	}
	if s.docEngine == nil {
		if s.engineType != server.EngineType("") {
			return nil, fmt.Errorf("configured document metadata engine is unavailable")
		}
		for _, doc := range documents {
			if doc.MetaFields != nil {
				metadata[doc.ID] = *doc.MetaFields
			}
		}
		return metadata, nil
	}
	ids := make([]string, 0, len(documents))
	allowed := map[string]bool{}
	for _, doc := range documents {
		ids = append(ids, doc.ID)
		allowed[doc.ID] = true
	}
	result, err := s.metadataSvc.SearchMetadataContext(ctx, kb.ID, kb.TenantID, ids, len(ids))
	if err != nil || result == nil {
		return nil, fmt.Errorf("document metadata read failed")
	}
	for _, chunk := range result.Chunks {
		id, ok := chunk["id"].(string)
		if !ok || !allowed[id] || chunk["kb_id"] != kb.ID {
			return nil, fmt.Errorf("metadata document scope mismatch")
		}
		if _, duplicate := metadata[id]; duplicate {
			return nil, fmt.Errorf("duplicate document metadata")
		}
		fields, err := coresvc.DecodeDocumentMetadata(chunk["meta_fields"])
		if err != nil {
			return nil, fmt.Errorf("invalid document metadata")
		}
		metadata[id] = fields
	}
	return metadata, ctx.Err()
}

// ApplyDocumentCounts adds only the change since the last committed run.
// The caller must hold the document and dataset locks for this transaction.
func (s *DocumentService) ApplyDocumentCounts(ctx context.Context, tx *gorm.DB, doc *entity.Document, chunks, tokens int64, duration float64) error {
	if chunks < 0 || tokens < 0 || doc.ChunkNum < 0 || doc.TokenNum < 0 {
		return fmt.Errorf("invalid document counts")
	}
	if err := s.documentDAO.SetIngestionCounts(ctx, tx, doc, chunks, tokens, duration); err != nil {
		return err
	}
	result := tx.WithContext(ctx).Model(&entity.Knowledgebase{}).Where("id=? AND status=?", doc.KbID, "1").Updates(map[string]any{
		"chunk_num": gorm.Expr("GREATEST(COALESCE(chunk_num,0)+?,0)", chunks-doc.ChunkNum),
		"token_num": gorm.Expr("GREATEST(COALESCE(token_num,0)+?,0)", tokens-doc.TokenNum),
	})
	if result.Error != nil {
		return result.Error
	}
	if result.RowsAffected != 1 {
		return gorm.ErrRecordNotFound
	}
	return nil
}
