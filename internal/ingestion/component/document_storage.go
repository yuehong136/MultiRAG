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

package component

import (
	"context"
	"fmt"

	"gorm.io/gorm"

	"github.com/cloudwego/eino/components/model"

	"multirag/internal/dao"
	"multirag/internal/deepdoc/parser/pdf/inference"
	"multirag/internal/entity"
	"multirag/internal/storage"
)

// DocumentStorageRef is the resolved backing storage location for a document.
// It is exported so higher-level integration tests can inject doc_id resolution
// without reaching into DAO state.
type DocumentStorageRef struct {
	Name   string
	Bucket string
	Path   string
}

// ResolveDocumentStorageOverride is the narrow test seam for doc_id-driven
// storage resolution. Production leaves this nil and uses DAO-backed lookup.
var ResolveDocumentStorageOverride func(docID string) (*DocumentStorageRef, error)

func FetchBinary(ctx context.Context, db *gorm.DB, bucket, path string) ([]byte, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if scoped, ok := ctx.Value(taskDocumentKey{}).(taskDocument); ok {
		ref, err := ResolveDocumentStorage(ctx, db, scoped.documentID)
		if err != nil || ref == nil || bucket != ref.Bucket || path != ref.Path {
			return nil, fmt.Errorf("task storage location unavailable")
		}
	}
	stg := resolveStorage()
	if stg == nil {
		return nil, fmt.Errorf("no storage backend registered")
	}

	type result struct {
		data []byte
		err  error
	}
	done := make(chan result, 1)
	go func() {
		data, err := stg.Get(bucket, path)
		done <- result{data: data, err: err}
	}()
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case r := <-done:
		if r.err != nil {
			return nil, fmt.Errorf("storage.Get(%q, %q): %w", bucket, path, r.err)
		}
		return r.data, nil
	}
}

func resolveStorage() storage.Storage {
	if SetStorageFactoryOverride != nil {
		if s := SetStorageFactoryOverride(); s != nil {
			return s
		}
	}
	return storage.GetStorageFactory().GetStorage()
}

type taskDocumentKey struct{}
type modelResolver func(context.Context, *gorm.DB, string, string) (model.ToolCallingChatModel, error)
type taskDocument struct {
	userID, datasetID, documentID string
	resolve                       modelResolver
}

// WithTaskDocument binds document lookups to the immutable queue task.
// The storage path is always read from the authorized document or file.
func WithTaskDocument(ctx context.Context, userID, datasetID, documentID string, resolve modelResolver) context.Context {
	ctx = inference.WithCacheScope(ctx, datasetID)
	return context.WithValue(ctx, taskDocumentKey{}, taskDocument{userID, datasetID, documentID, resolve})
}

func lookupDocument(ctx context.Context, db *gorm.DB, id string) (*entity.Document, *entity.Knowledgebase, error) {
	if err := ctx.Err(); err != nil {
		return nil, nil, err
	}
	if db == nil {
		return nil, nil, fmt.Errorf("document database unavailable")
	}
	scope, scoped := ctx.Value(taskDocumentKey{}).(taskDocument)
	if !scoped {
		doc, err := dao.NewDocumentDAO().GetByID(ctx, db, id)
		return doc, nil, err
	}
	if id == "" || id != scope.documentID || scope.userID == "" || scope.datasetID == "" {
		return nil, nil, fmt.Errorf("invalid task document scope")
	}
	kb, err := dao.NewKnowledgebaseDAO().GetReadableByID(ctx, db, scope.datasetID, scope.userID)
	if err != nil || kb.TenantID == "" {
		return nil, nil, fmt.Errorf("task dataset unavailable")
	}
	var doc entity.Document
	if err := db.WithContext(ctx).Where("id = ? AND kb_id = ? AND status = ?", id, scope.datasetID, string(entity.StatusValid)).First(&doc).Error; err != nil {
		return nil, nil, fmt.Errorf("task document unavailable")
	}
	return &doc, kb, nil
}

func ResolveDocumentStorage(ctx context.Context, db *gorm.DB, docID string) (*DocumentStorageRef, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if ResolveDocumentStorageOverride != nil {
		return ResolveDocumentStorageOverride(docID)
	}

	doc, kb, err := lookupDocument(ctx, db, docID)
	if err != nil {
		return nil, err
	}
	ref := &DocumentStorageRef{Name: documentNameOrID(doc)}

	var mappings []entity.File2Document
	err = db.WithContext(ctx).Where("document_id = ?", doc.ID).Order("id ASC").Find(&mappings).Error
	if err != nil {
		return nil, err
	}
	if len(mappings) > 0 && mappings[0].FileID != nil && *mappings[0].FileID != "" {
		file, err := dao.NewFileDAO().GetByID(ctx, db, *mappings[0].FileID)
		if err != nil {
			return nil, err
		}
		if file.SourceType == "" || entity.FileSource(file.SourceType) == entity.FileSourceLocal {
			if kb != nil && file.TenantID != kb.TenantID {
				return nil, fmt.Errorf("task file unavailable")
			}
			if file.Location == nil || *file.Location == "" {
				return nil, fmt.Errorf("file location is empty")
			}
			ref.Bucket = file.ParentID
			ref.Path = *file.Location
			return ref, nil
		}
	}
	if doc.Location == nil || *doc.Location == "" {
		return nil, fmt.Errorf("document location is empty")
	}
	ref.Bucket = doc.KbID
	ref.Path = *doc.Location
	return ref, nil
}

func resolveDocumentName(ctx context.Context, db *gorm.DB, docID string) (string, error) {
	if ResolveDocumentStorageOverride != nil {
		ref, err := ResolveDocumentStorageOverride(docID)
		if err != nil {
			return "", err
		}
		if ref != nil && ref.Name != "" {
			return ref.Name, nil
		}
	}
	doc, _, err := lookupDocument(ctx, db, docID)
	if err != nil {
		return "", err
	}
	return documentNameOrID(doc), nil
}

func documentNameOrID(doc *entity.Document) string {
	if doc != nil && doc.Name != nil && *doc.Name != "" {
		return *doc.Name
	}
	if doc != nil {
		return doc.ID
	}
	return ""
}
