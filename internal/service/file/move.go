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

package file

import (
	"context"
	"errors"
	"fmt"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/dao"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
	docsvc "multirag/internal/service/document"
	"multirag/internal/storage"
	"multirag/internal/utility"
)

// MoveFiles moves and/or renames files
// Follows Linux mv semantics:
// - new_name only: rename in place (no storage operation)
// - dest_file_id only: move to new folder (keep names)
// - both: move and rename simultaneously
func (s *FileService) MoveFiles(ctx context.Context, uid string, srcFileIDs []string, destFileID string, newName string) (bool, string) {
	for _, id := range append(append([]string{}, srcFileIDs...), destFileID) {
		space, e := dao.FindSkillCoreSpace(id)
		if e != nil {
			return false, e.Error()
		}
		if space != nil {
			return false, "SKILL_CORE_MOVE_UNAVAILABLE: move and rename require a Skills domain operation"
		}
	}
	if err := dao.GuardSkillFile(destFileID); err != nil {
		return false, err.Error()
	}
	for _, id := range srcFileIDs {
		if err := dao.GuardSkillFileTree(id); err != nil {
			return false, err.Error()
		}
	}
	// 1. Get all source files
	files, err := s.fileDAO.GetByIDs(ctx, dao.DB, srcFileIDs)
	if err != nil || len(files) == 0 {
		return false, "Source files not found!"
	}

	// Create a map for quick lookup
	filesMap := make(map[string]*entity.File)
	for _, f := range files {
		filesMap[f.ID] = f
	}

	// 2. Validate all source files
	for _, fileID := range srcFileIDs {
		file, ok := filesMap[fileID]
		if !ok {
			return false, "File or folder not found!"
		}
		if file.TenantID == "" {
			return false, "Tenant not found!"
		}
		// 3. Permission check
		if !s.CheckFileTeamPermission(ctx, file, uid) {
			return false, "no authorization"
		}
	}

	// 4. Validate destination folder if provided
	var destFolder *entity.File
	if destFileID != "" {
		destFolder, err = s.fileDAO.GetByID(ctx, dao.DB, destFileID)
		if err != nil || destFolder == nil {
			return false, "Parent folder not found!"
		}
		// Check destination folder permission
		if !s.CheckFileTeamPermission(ctx, destFolder, uid) {
			return false, "No authorization to write to destination folder."
		}

		if destFolder.Type != coresvc.FileTypeFolder {
			return false, "Destination is not a folder."
		}

		destAncestors, err := s.fileDAO.GetAllParentFolders(ctx, dao.DB, destFolder.ID)
		if err != nil {
			return false, "Parent folder not found!"
		}

		destAncestorIDs := make(map[string]struct{}, len(destAncestors))
		for _, folder := range destAncestors {
			destAncestorIDs[folder.ID] = struct{}{}
		}

		for _, file := range files {
			if file.TenantID != destFolder.TenantID {
				return false, "Cannot move files across tenants."
			}
			if file.Type != coresvc.FileTypeFolder {
				continue
			}

			if file.ID == destFolder.ID {
				return false, "Cannot move a folder to itself."
			}

			if _, ok := destAncestorIDs[file.ID]; ok {
				return false, "Cannot move a folder into its own subfolder."
			}
		}
	}

	// 5. Validate new_name if provided
	if newName != "" {
		if len(srcFileIDs) > 1 {
			return false, "new_name can only be used with a single file"
		}

		file := filesMap[srcFileIDs[0]]
		// Check extension for non-folder files
		if file.Type != coresvc.FileTypeFolder {
			oldExt := utility.GetFileExtension(file.Name)
			newExt := utility.GetFileExtension(newName)
			if oldExt != newExt {
				return false, "The extension of file can't be changed"
			}
		}

		// Check for duplicate names in target folder
		targetParentID := file.ParentID
		if destFolder != nil {
			targetParentID = destFolder.ID
		}
		existingFiles, listErr := s.fileDAO.Query(ctx, dao.DB, newName, targetParentID, file.TenantID)
		if listErr != nil {
			return false, "Failed to list destination files"
		}
		for _, f := range existingFiles {
			if f.Name == newName {
				return false, "Duplicated file name in the same folder."
			}
		}
	} else if destFolder != nil {
		// Plain move (no rename): check for duplicate names in destination folder
		for _, file := range files {
			existingFiles, listErr := s.fileDAO.Query(ctx, dao.DB, file.Name, destFolder.ID, file.TenantID)
			if listErr != nil {
				return false, "Failed to list destination files"
			}
			for _, f := range existingFiles {
				// Ignore the source file itself
				if f.ID != file.ID {
					return false, "Duplicated file name in the same folder."
				}
			}
		}
	}

	// Folder moves still need to rebuild the destination tree recursively.
	if newName != "" && (destFolder == nil || files[0].Type != coresvc.FileTypeFolder) {
		if err := renameFile(ctx, files[0], destFolder, newName, docsvc.NewDocumentService()); err != nil {
			return false, err.Error()
		}
		return true, ""
	}
	if destFolder == nil {
		return false, "new_name is required for rename"
	}
	for _, file := range files {
		if err := s.moveEntryRecursive(ctx, file, destFolder, newName); err != nil {
			return false, err.Error()
		}
	}
	return true, ""
}

// renameFile locks every link in stable order. No index or object write may
// start before the entire owned set has passed SQL validation and updates.
func renameFile(ctx context.Context, source, destination *entity.File, name string, service *docsvc.DocumentService) error {
	var undo []func() error
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		lock := clause.Locking{Strength: "UPDATE"}
		var file entity.File
		if err := tx.Clauses(lock).Where("id = ? AND tenant_id = ?", source.ID, source.TenantID).Take(&file).Error; err != nil {
			return errors.New("Source file unavailable.")
		}
		var links []entity.File2Document
		if err := tx.Clauses(lock).Where("file_id = ?", file.ID).Order("id").Find(&links).Error; err != nil {
			return errors.New("File links unavailable.")
		}
		var ids []string
		seen := map[string]bool{}
		for _, link := range links {
			if link.DocumentID != nil && *link.DocumentID != "" && !seen[*link.DocumentID] {
				ids = append(ids, *link.DocumentID)
				seen[*link.DocumentID] = true
			}
		}
		var docs []entity.Document
		datasets := map[string]*entity.Knowledgebase{}
		if len(ids) > 0 {
			if err := tx.Clauses(lock).Where("id IN ?", ids).Order("kb_id, id").Find(&docs).Error; err != nil || len(docs) != len(ids) {
				return errors.New("Linked document unavailable.")
			}
			for _, doc := range docs {
				if datasets[doc.KbID] != nil {
					continue
				}
				var kb entity.Knowledgebase
				if err := tx.Clauses(lock).Where("id = ? AND tenant_id = ?", doc.KbID, file.TenantID).Take(&kb).Error; err != nil {
					return errors.New("Linked document unavailable.")
				}
				datasets[kb.ID] = &kb
			}
			result := tx.Model(&entity.Document{}).Where("id IN ?", ids).Update("name", name)
			if result.Error != nil || result.RowsAffected != int64(len(ids)) {
				return errors.New("Database error (Document rename)!")
			}
		}
		changes := map[string]any{"name": name}
		store := storage.GetStorageFactory().GetStorage()
		location := name
		transfer := destination != nil && destination.ID != file.ParentID
		if transfer {
			if store == nil || file.Location == nil || *file.Location == "" {
				return errors.New("File location unavailable.")
			}
			var err error
			location, err = freeLocation(ctx, store, destination.ID, location)
			if err != nil {
				return err
			}
			changes["parent_id"], changes["location"] = destination.ID, location
		}
		result := tx.Model(&entity.File{}).Where("id = ?", file.ID).Updates(changes)
		if result.Error != nil || result.RowsAffected != 1 {
			return errors.New("Database error (File rename)!")
		}
		for i := range docs {
			doc := &docs[i]
			write := func(title *string) error {
				return service.SyncLinkedTitle(ctx, tx, datasets[doc.KbID], doc, title)
			}
			undo = append(undo, func() error { return write(doc.Name) })
			if err := write(&name); err != nil {
				return errors.New("Document chunk rename failed.")
			}
		}
		if transfer {
			if !store.Move(ctx, file.ParentID, *file.Location, destination.ID, location) {
				return errors.New("Move file failed at storage layer.")
			}
			undo = append(undo, func() error {
				cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
				defer cancel()
				if !store.Move(cleanup, destination.ID, location, file.ParentID, *file.Location) {
					return errors.New("Failed to restore source object.")
				}
				return nil
			})
		}
		return nil
	})
	if err != nil {
		for i := len(undo) - 1; i >= 0; i-- {
			if undo[i]() != nil {
				err = errors.Join(err, errors.New("Failed to restore linked file state."))
			}
		}
	}
	return err
}

// moveEntryRecursive recursively moves a file or folder entry
func (s *FileService) moveEntryRecursive(ctx context.Context, sourceFile *entity.File, destFolder *entity.File, overrideName string) error {
	if err := dao.GuardSkillFileTree(sourceFile.ID); err != nil {
		return err
	}
	if err := dao.GuardSkillFile(destFolder.ID); err != nil {
		return err
	}
	effectiveName := overrideName
	if effectiveName == "" {
		effectiveName = sourceFile.Name
	}

	if sourceFile.Type == coresvc.FileTypeFolder {
		// Handle folder move
		existingFolders, err := s.fileDAO.Query(ctx, dao.DB, effectiveName, destFolder.ID, sourceFile.TenantID)
		if err != nil {
			return err
		}
		var newFolder *entity.File
		if len(existingFolders) > 0 {
			// Prevent moving a folder into itself (self-target merge)
			if existingFolders[0].ID == sourceFile.ID {
				return fmt.Errorf("cannot move folder into itself")
			}
			newFolder = existingFolders[0]
		} else {
			// Create new folder
			var err error
			newFolder, err = s.fileDAO.CreateFolder(ctx, dao.DB, destFolder.ID, sourceFile.TenantID, effectiveName, coresvc.FileTypeFolder)
			if err != nil {
				return fmt.Errorf("failed to create destination folder: %w", err)
			}
		}

		// Recursively move sub-files
		subFiles, err := s.fileDAO.ListAllFilesByParentID(ctx, dao.DB, sourceFile.ID, sourceFile.TenantID)
		if err != nil {
			return err
		}
		for _, subFile := range subFiles {
			if err := s.moveEntryRecursive(ctx, subFile, newFolder, ""); err != nil {
				return err
			}
		}

		// Delete the source folder
		return s.fileDAO.Delete(ctx, dao.DB, sourceFile.ID)
	}

	// Handle non-folder file move
	needStorageMove := destFolder.ID != sourceFile.ParentID
	updates := map[string]interface{}{}

	if needStorageMove {
		// Get storage
		storageImpl := storage.GetStorageFactory().GetStorage()
		if storageImpl == nil {
			return fmt.Errorf("storage not initialized")
		}

		// Calculate new location
		newLocation, err := freeLocation(ctx, storageImpl, destFolder.ID, effectiveName)
		if err != nil {
			return err
		}

		// Perform storage move (copy + delete)
		if sourceFile.Location == nil || *sourceFile.Location == "" {
			return fmt.Errorf("file location is empty")
		}

		if err := ctx.Err(); err != nil {
			return err
		}
		if !storageImpl.Move(ctx, sourceFile.ParentID, *sourceFile.Location, destFolder.ID, newLocation) {
			return fmt.Errorf("move file failed at storage layer")
		}

		updates["parent_id"] = destFolder.ID
		updates["location"] = newLocation
	}

	if len(updates) > 0 {
		// Move already removed the source. Finish just this row if the
		// caller disconnects before the new location is recorded.
		writeCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
		defer cancel()
		if err := s.fileDAO.UpdateByID(writeCtx, dao.DB, sourceFile.ID, updates); err != nil {
			return fmt.Errorf("database error (File update): %w", err)
		}
	}

	return nil
}

// freeLocation never treats an unavailable store as permission to overwrite.
func freeLocation(ctx context.Context, store storage.Storage, bucket, key string) (string, error) {
	for {
		if err := ctx.Err(); err != nil {
			return "", err
		}
		exists, err := store.ObjectExists(ctx, bucket, key)
		if err != nil {
			return "", fmt.Errorf("probe file location: %w", err)
		}
		if !exists {
			return key, nil
		}
		key += "_"
	}
}
