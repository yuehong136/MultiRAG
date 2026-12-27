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

package dao

import (
	"slices"
	"testing"

	"github.com/glebarez/sqlite"
	"gorm.io/gorm"

	"multirag/internal/entity"
)

// setupTaskTestDB initializes an in-memory SQLite database for Task DAO tests.
func setupTaskTestDB(t *testing.T) *gorm.DB {
	t.Helper()

	db, err := gorm.Open(sqlite.Open(":memory:"), &gorm.Config{
		TranslateError: true,
	})
	if err != nil {
		t.Fatalf("failed to open sqlite: %v", err)
	}

	// Migrate task table (Task depends on Document for the doc_id FK,
	// but SQLite doesn't enforce FKs by default)
	if err := db.AutoMigrate(&entity.Task{}); err != nil {
		t.Fatalf("failed to migrate Task: %v", err)
	}
	if err := db.AutoMigrate(&entity.IngestionTask{}); err != nil {
		t.Fatalf("failed to migrate IngestionTask: %v", err)
	}

	return db
}

func TestIngestionTaskDAORetireSelected(t *testing.T) {
	for _, tc := range []struct {
		name   string
		ids    []string
		retire bool
		want   []string
	}{
		{"selected", []string{"doc-1", "doc-2"}, true, []string{"doc-3"}},
		{"empty", nil, true, []string{"doc-1", "doc-2", "doc-3"}},
		{"absent", []string{"absent"}, true, []string{"doc-1", "doc-2", "doc-3"}},
		{"multiple", []string{"doc-1", "doc-2", "doc-3"}, true, []string{}},
		{"lock only", []string{"doc-1", "doc-2"}, false, []string{"doc-1", "doc-2", "doc-3"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			db := setupTaskTestDB(t)
			raw, err := db.DB()
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { raw.Close() })
			for _, id := range []string{"doc-1", "doc-2", "doc-3"} {
				task := &entity.IngestionTask{ID: id, DocumentID: id, UserID: "user", DatasetID: "kb", Status: "CREATED"}
				if err := db.Create(task).Error; err != nil {
					t.Fatal(err)
				}
			}
			if err := db.Transaction(func(tx *gorm.DB) error { return LockDocumentIngestions(tx, "kb", tc.ids, tc.retire) }); err != nil {
				t.Fatal(err)
			}
			var got []string
			if err := db.Model(&entity.IngestionTask{}).Order("document_id").Pluck("document_id", &got).Error; err != nil || !slices.Equal(got, tc.want) {
				t.Fatalf("remaining %v, want %v, error %v", got, tc.want, err)
			}
		})
	}
}
