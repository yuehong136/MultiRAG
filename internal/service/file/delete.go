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
	"reflect"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/dao"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
	docsvc "multirag/internal/service/document"
	"multirag/internal/storage"
)

// DeleteFiles deletes files by IDs
// Returns (success, message) where success is true if all files were deleted
func (s *FileService) DeleteFiles(ctx context.Context, uid string, fileIDs []string) (bool, string) {
	if handled, err := coresvc.DeleteSkillCoreFiles(ctx, uid, fileIDs); handled {
		if err != nil {
			return false, err.Error()
		}
		return true, ""
	} else if err != nil {
		return false, err.Error()
	}
	for _, id := range fileIDs {
		if err := dao.GuardSkillFileTree(id); err != nil {
			return false, err.Error()
		}
	}
	for _, fileID := range fileIDs {
		// 1. Get file
		file, err := s.fileDAO.GetByID(ctx, dao.DB, fileID)
		if err != nil || file == nil {
			return false, "File or Folder not found!"
		}

		// 2. Check tenant_id
		if file.TenantID == "" {
			return false, "Tenant not found!"
		}

		// Block root-folder deletion (root folders have parent_id == id)
		if file.ParentID == file.ID {
			return false, "Root folder cannot be deleted."
		}

		// 3. Permission check
		if !s.CheckFileTeamPermission(ctx, file, uid) {
			return false, "No authorization."
		}

		// 4. Skip dataset source files
		if entity.FileSource(file.SourceType) == entity.FileSourceKnowledgebase {
			continue
		}

		// 5. Delete based on type
		if file.Type == coresvc.FileTypeFolder {
			if err := s.deleteFolderRecursive(ctx, file, uid); err != nil {
				return false, fmt.Sprintf("Failed to delete folder: %v", err)
			}
		} else {
			if err := s.deleteSingleFile(ctx, file, uid); err != nil {
				return false, fmt.Sprintf("Failed to delete file: %v", err)
			}
		}
	}

	return true, ""
}

// deleteSingleFile uses the same authorized, serialized document retirement as
// explicit unlink. Keep the source until all linked documents are retired.
func (s *FileService) deleteSingleFile(ctx context.Context, file *entity.File, uid string) error {
	if err := dao.GuardSkillFile(file.ID); err != nil {
		return err
	}
	if file.SourceType == string(entity.FileSourceKnowledgebase) || file.Type == coresvc.FileTypeFolder {
		return coresvc.ErrFileNoAuthorization
	}
	links, err := s.file2DocumentDAO.GetByFileID(ctx, dao.DB, file.ID)
	if err != nil {
		return err
	}
	if len(links) > 0 {
		unlink := docsvc.NewFile2DocumentService()
		unlink.SetDocumentRetirer(s.documentService)
		req := coresvc.LinkToDatasetsRequest{FileIDs: []string{file.ID}, KBIDs: []string{}}
		if err := unlink.LinkToDatasets(ctx, uid, req, "replace"); err != nil {
			return err
		}
	}
	// Follow the attachment writer's File lock. A concurrent link must
	// survive or lose its race before its document and counter commit.
	return dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var current entity.File
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND tenant_id=?", file.ID, file.TenantID).Take(&current).Error; err != nil {
			return err
		}
		if current.ParentID != file.ParentID || current.Type != file.Type || current.SourceType != file.SourceType || !reflect.DeepEqual(current.Location, file.Location) {
			return coresvc.ErrLinkChanged
		}
		var remaining int64
		if err := tx.Model(&entity.File2Document{}).Where("file_id=?", file.ID).Count(&remaining).Error; err != nil {
			return err
		}
		if remaining != 0 {
			return coresvc.ErrLinkChanged
		}
		if current.Location != nil && *current.Location != "" {
			if !docsvc.SafeStorageAddress(current.ParentID, *current.Location) {
				return coresvc.ErrFileNoAuthorization
			}
			if err := tx.Select("id").Where("id=? AND type='folder' AND tenant_id=?", current.ParentID, current.TenantID).Take(&entity.File{}).Error; err != nil {
				return coresvc.ErrFileNoAuthorization
			}
			var shared int64
			if err := tx.Model(&entity.File{}).Where("id<>? AND parent_id=? AND location=?", current.ID, current.ParentID, *current.Location).Count(&shared).Error; err != nil {
				return err
			}
			if shared == 0 {
				remover, ok := storage.GetStorageFactory().GetStorage().(docsvc.ContextRemover)
				if !ok {
					return errors.New("file storage removal unavailable")
				}
				if err := remover.RemoveContext(ctx, current.ParentID, *current.Location); err != nil {
					return errors.New("file storage removal failed")
				}
			}
		}
		return tx.Where("id=? AND tenant_id=?", file.ID, file.TenantID).Delete(&entity.File{}).Error
	})
}

// deleteFolderRecursive recursively deletes a folder and its contents
// Matches Python's _delete_folder_recursive function
func (s *FileService) deleteFolderRecursive(ctx context.Context, folder *entity.File, uid string) error {
	if err := dao.GuardSkillFileTree(folder.ID); err != nil {
		return err
	}
	// Get all sub-files
	subFiles, err := s.fileDAO.ListByParentID(ctx, dao.DB, folder.ID)
	if err != nil {
		return err
	}

	for _, subFile := range subFiles {
		if subFile.TenantID != folder.TenantID || subFile.SourceType == string(entity.FileSourceKnowledgebase) || !s.CheckFileTeamPermission(ctx, subFile, uid) {
			return coresvc.ErrFileNoAuthorization
		}
		if subFile.Type == coresvc.FileTypeFolder {
			// Recursively delete subfolder
			if err := s.deleteFolderRecursive(ctx, subFile, uid); err != nil {
				return err
			}
		} else {
			// Delete single file
			if err := s.deleteSingleFile(ctx, subFile, uid); err != nil {
				return err
			}
		}
	}

	// Delete the folder itself
	if err := s.fileDAO.Delete(ctx, dao.DB, folder.ID); err != nil {
		return err
	}

	return nil
}
