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

func TestDeleteIngestionTasksByDocIDs_Success(t *testing.T) {
	db := setupTaskTestDB(t)

	dao := NewTaskDAO()

	// Insert ingestion tasks for three different documents
	task1 := &entity.IngestionTask{ID: "itask-1", DocumentID: "doc-1", UserID: "user-1", DatasetID: "ds-1", Status: "CREATED"}
	task2 := &entity.IngestionTask{ID: "itask-2", DocumentID: "doc-b", UserID: "user-1", DatasetID: "ds-1", Status: "CREATED"}
	task3 := &entity.IngestionTask{ID: "itask-3", DocumentID: "doc-2", UserID: "user-1", DatasetID: "ds-1", Status: "CREATED"}
	for _, tk := range []*entity.IngestionTask{task1, task2, task3} {
		if err := db.Create(tk).Error; err != nil {
			t.Fatalf("failed to create ingestion task: %v", err)
		}
	}

	// Delete tasks for doc-1 and doc-b
	rowsAffected, err := dao.DeleteIngestionTasksByDocIDs(db, []string{"doc-1", "doc-b"})
	if err != nil {
		t.Fatalf("DeleteIngestionTasksByDocIDs failed: %v", err)
	}
	if rowsAffected != 2 {
		t.Fatalf("expected 2 rows affected, got %d", rowsAffected)
	}

	// Verify doc-1 tasks are gone, doc-2 remains
	var remaining []*entity.IngestionTask
	if err := db.Find(&remaining).Error; err != nil {
		t.Fatalf("failed to find remaining tasks: %v", err)
	}
	if len(remaining) != 1 {
		t.Fatalf("expected 1 task remaining, got %d", len(remaining))
	}
	if remaining[0].ID != "itask-3" {
		t.Fatalf("expected itask-3 to remain, got %s", remaining[0].ID)
	}
}

func TestDeleteIngestionTasksByDocIDs_EmptyIDs(t *testing.T) {
	db := setupTaskTestDB(t)

	dao := NewTaskDAO()

	rowsAffected, err := dao.DeleteIngestionTasksByDocIDs(db, []string{})
	if err != nil {
		t.Fatalf("DeleteIngestionTasksByDocIDs failed: %v", err)
	}
	if rowsAffected != 0 {
		t.Fatalf("expected 0 rows affected, got %d", rowsAffected)
	}
}

func TestDeleteIngestionTasksByDocIDs_Nonexistent(t *testing.T) {
	db := setupTaskTestDB(t)

	dao := NewTaskDAO()

	// Insert one task to make sure table isn't empty
	task := &entity.IngestionTask{ID: "itask-1", DocumentID: "doc-1", UserID: "user-1", DatasetID: "ds-1", Status: "CREATED"}
	if err := db.Create(task).Error; err != nil {
		t.Fatalf("failed to create ingestion task: %v", err)
	}

	rowsAffected, err := dao.DeleteIngestionTasksByDocIDs(db, []string{"nonexistent"})
	if err != nil {
		t.Fatalf("DeleteIngestionTasksByDocIDs failed: %v", err)
	}
	if rowsAffected != 0 {
		t.Fatalf("expected 0 rows affected, got %d", rowsAffected)
	}
}

func TestDeleteIngestionTasksByDocIDs_MultipleIDs(t *testing.T) {
	db := setupTaskTestDB(t)

	dao := NewTaskDAO()

	// Insert tasks for multiple documents
	tasks := []*entity.IngestionTask{
		{ID: "itask-1", DocumentID: "doc-1", UserID: "user-1", DatasetID: "ds-1", Status: "CREATED"},
		{ID: "itask-2", DocumentID: "doc-2", UserID: "user-1", DatasetID: "ds-1", Status: "CREATED"},
		{ID: "itask-3", DocumentID: "doc-3", UserID: "user-1", DatasetID: "ds-1", Status: "CREATED"},
		{ID: "itask-4", DocumentID: "doc-4", UserID: "user-1", DatasetID: "ds-1", Status: "CREATED"},
		{ID: "itask-5", DocumentID: "keep", UserID: "user-1", DatasetID: "ds-1", Status: "CREATED"},
	}
	for _, tk := range tasks {
		if err := db.Create(tk).Error; err != nil {
			t.Fatalf("failed to create ingestion task: %v", err)
		}
	}

	// Delete multiple document IDs
	rowsAffected, err := dao.DeleteIngestionTasksByDocIDs(db, []string{"doc-1", "doc-2", "doc-3", "doc-4"})
	if err != nil {
		t.Fatalf("DeleteIngestionTasksByDocIDs failed: %v", err)
	}
	if rowsAffected != 4 {
		t.Fatalf("expected 4 rows affected, got %d", rowsAffected)
	}

	// Verify only "keep" remains
	var remaining []*entity.IngestionTask
	if err := db.Find(&remaining).Error; err != nil {
		t.Fatalf("failed to find remaining tasks: %v", err)
	}
	if len(remaining) != 1 || remaining[0].ID != "itask-5" {
		t.Fatalf("expected only itask-5 to remain, got %d tasks", len(remaining))
	}
}
