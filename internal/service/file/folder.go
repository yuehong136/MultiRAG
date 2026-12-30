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
	"fmt"
	"path/filepath"
	"strings"

	"multirag/internal/dao"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

// ListFiles lists files by parent folder ID (matching Python /files endpoint).
// When pfID is empty it resolves the root folder and lazily initializes the
// dataset docs, matching Python FileService.list_files.
func (s *FileService) ListFiles(ctx context.Context, tenantID, pfID string, page, pageSize int, orderby string, desc bool, keywords string) (*ListFilesResponse, error) {
	if err := dao.GuardSkillFile(pfID); err != nil {
		return nil, err
	}
	// If pfID is empty, get root folder and initialize dataset docs
	if pfID == "" {
		rootFolder, err := s.fileDAO.GetRootFolder(ctx, dao.DB, tenantID)
		if err != nil {
			return nil, fmt.Errorf("failed to get root folder: %w", err)
		}
		pfID = rootFolder.ID

		// Mirror Python init_knowledgebase_docs: lazily materialize the
		// .knowledgebase folder and dataset documents when listing the root.
		if err := s.initDatasetDocs(ctx, pfID, tenantID); err != nil {
			return nil, fmt.Errorf("failed to initialize dataset docs: %w", err)
		}
		if _, err := s.fileDAO.InitSkillsFolder(ctx, dao.DB, pfID, tenantID); err != nil {
			return nil, fmt.Errorf("failed to initialize skills folder: %w", err)
		}
	}

	// Check if parent folder exists
	folder, err := s.fileDAO.GetByID(ctx, dao.DB, pfID)
	if err != nil || folder.TenantID != tenantID {
		return nil, fmt.Errorf("Folder not found!")
	}

	// Get files by parent folder ID
	files, total, err := s.fileDAO.GetByPfID(ctx, dao.DB, tenantID, pfID, page, pageSize, orderby, desc, keywords)
	if err != nil {
		return nil, err
	}

	// Get parent folder
	parentFolder, err := s.fileDAO.GetParentFolder(ctx, dao.DB, pfID)
	if err != nil || parentFolder.TenantID != tenantID {
		return nil, fmt.Errorf("File not found!")
	}

	// Process files to add additional info
	fileResponses := make([]map[string]interface{}, 0, len(files))
	seen := make(map[string]bool, len(files))
	for _, file := range files {
		if seen[file.ID] {
			continue
		}
		seen[file.ID] = true
		fileInfo := s.toFileInfo(file)

		// If folder, calculate size and check for child folders
		if file.Type == coresvc.FileTypeFolder {
			folderSize, err := s.fileDAO.GetFolderSize(ctx, dao.DB, file.ID, tenantID)
			if err == nil {
				fileInfo.Size = folderSize
			}
			hasChild, err := s.fileDAO.HasChildFolder(ctx, dao.DB, file.ID, tenantID)
			if err == nil {
				fileInfo.HasChildFolder = hasChild
			}
			fileInfo.KbsInfo = []map[string]interface{}{}
		} else {
			// Get KB info for non-folder files
			kbsInfo, err := s.file2DocumentDAO.GetKBInfoByFileID(ctx, dao.DB, file.ID, tenantID)
			if err != nil {
				return nil, fmt.Errorf("read file dataset links: %w", err)
			}
			fileInfo.KbsInfo = kbsInfo
		}

		fileResponses = append(fileResponses, s.fileInfoToResponse(fileInfo))
	}

	return &ListFilesResponse{
		Total:        total,
		Files:        fileResponses,
		ParentFolder: s.toFileResponse(parentFolder),
	}, nil
}

// initDatasetDocs lazily mirrors dataset documents into the file tree.
// Mirrors Python FileService.init_knowledgebase_docs.
func (s *FileService) initDatasetDocs(ctx context.Context, rootID, tenantID string) error {
	return s.fileDAO.InitDatasetDocs(ctx, dao.DB, rootID, tenantID)
}

// toFileResponse converts file model to response format
func (s *FileService) toFileResponse(file *entity.File) map[string]interface{} {
	result := map[string]interface{}{
		"id":          file.ID,
		"parent_id":   file.ParentID,
		"tenant_id":   file.TenantID,
		"created_by":  file.CreatedBy,
		"name":        file.Name,
		"size":        file.Size,
		"type":        file.Type,
		"create_time": file.CreateTime,
		"update_time": file.UpdateTime,
	}

	if file.Location != nil {
		result["location"] = *file.Location
	}
	result["source_type"] = file.SourceType

	return result
}

// toFileInfo converts file model to FileInfo
func (s *FileService) toFileInfo(file *entity.File) *FileInfo {
	return &FileInfo{
		File:           file,
		Size:           file.Size,
		KbsInfo:        []map[string]interface{}{},
		HasChildFolder: false,
	}
}

// fileInfoToResponse converts FileInfo to response map
func (s *FileService) fileInfoToResponse(info *FileInfo) map[string]interface{} {
	result := map[string]interface{}{
		"id":          info.File.ID,
		"parent_id":   info.File.ParentID,
		"tenant_id":   info.File.TenantID,
		"created_by":  info.File.CreatedBy,
		"name":        info.File.Name,
		"size":        info.Size,
		"type":        info.File.Type,
		"create_time": info.File.CreateTime,
		"update_time": info.File.UpdateTime,
		"kbs_info":    info.KbsInfo,
	}

	if info.File.Location != nil {
		result["location"] = *info.File.Location
	}
	result["source_type"] = info.File.SourceType

	if info.File.Type == "folder" {
		result["has_child_folder"] = info.HasChildFolder
	}

	return result
}

// GetParentFolder gets parent folder of a file with permission check
func (s *FileService) GetParentFolder(ctx context.Context, userID, fileID string) (map[string]interface{}, error) {
	if err := dao.GuardSkillFile(fileID); err != nil {
		return nil, err
	}
	// Get file
	file, err := s.fileDAO.GetByID(ctx, dao.DB, fileID)
	if err != nil {
		return nil, err
	}

	// Permission check
	if !s.CheckFileTeamPermission(ctx, file, userID) {
		return nil, coresvc.ErrFileNoAuthorization
	}

	// Get parent folder
	parentFolder, err := s.fileDAO.GetParentFolder(ctx, dao.DB, fileID)
	if err != nil {
		return nil, err
	}

	return s.toFileResponse(parentFolder), nil
}

// GetAllParentFolders gets all parent folders in path with permission check
func (s *FileService) GetAllParentFolders(ctx context.Context, userID, fileID string) ([]map[string]interface{}, error) {
	if err := dao.GuardSkillFile(fileID); err != nil {
		return nil, err
	}
	// Get file
	file, err := s.fileDAO.GetByID(ctx, dao.DB, fileID)
	if err != nil {
		return nil, err
	}

	// Permission check
	if !s.CheckFileTeamPermission(ctx, file, userID) {
		return nil, coresvc.ErrFileNoAuthorization
	}

	// Get all parent folders
	parentFolders, err := s.fileDAO.GetAllParentFolders(ctx, dao.DB, fileID)
	if err != nil {
		return nil, err
	}

	// Convert to response format
	result := make([]map[string]interface{}, len(parentFolders))
	for i, folder := range parentFolders {
		result[i] = s.toFileResponse(folder)
	}

	return result, nil
}

// createFolder recursively creates the folder chain along names, mirroring
// FileService.create_folder: it stops once count exceeds len(names)-2 so the
// trailing element (the file name) is never turned into a folder.
func (s *FileService) createFolder(ctx context.Context, file *entity.File, parentID string, names []string, count int, tenantID string) (*entity.File, error) {
	if count > len(names)-2 {
		return file, nil
	}

	newFolder, err := s.fileDAO.CreateFolder(ctx, dao.DB, parentID, tenantID, names[count], coresvc.FileTypeFolder)
	if err != nil {
		return nil, err
	}

	return s.createFolder(ctx, newFolder, newFolder.ID, names, count+1, tenantID)
}

func (s *FileService) getUniqueFilename(ctx context.Context, name, parentID, tenantID string) (string, error) {
	base := filepath.Base(name)
	ext := filepath.Ext(name)
	stem := strings.TrimSuffix(base, ext)
	candidate := name
	for counter := 1; ; counter++ {
		existing, err := s.fileDAO.Query(ctx, dao.DB, candidate, parentID, tenantID)
		if err != nil {
			return "", err
		}
		if len(existing) == 0 {
			return candidate, nil
		}
		candidate = fmt.Sprintf("%s_%d%s", stem, counter, ext)
	}
}

// CreateFolder creates a new folder or virtual file
func (s *FileService) CreateFolder(ctx context.Context, tenantID, name, parentID, fileType string) (map[string]interface{}, error) {
	release, lockErr := coresvc.LockCoreFileMutation(ctx, tenantID, parentID)
	if lockErr != nil {
		return nil, lockErr
	}
	defer release()
	if err := dao.GuardSkillFile(parentID); err != nil {
		return nil, err
	}
	if parentID == "" {
		rootFolder, err := s.fileDAO.GetRootFolder(ctx, dao.DB, tenantID)
		if err != nil {
			return nil, fmt.Errorf("failed to get root folder: %w", err)
		}
		parentID = rootFolder.ID
	}

	exists, err := s.fileDAO.IsParentFolderExist(ctx, dao.DB, parentID, tenantID)
	if err != nil {
		return nil, err
	}
	if !exists {
		return nil, fmt.Errorf("Parent Folder Doesn't Exist!")
	}

	existingFiles, err := s.fileDAO.Query(ctx, dao.DB, name, parentID, tenantID)
	if err != nil {
		return nil, err
	}
	if len(existingFiles) > 0 {
		return nil, fmt.Errorf("Duplicated folder name in the same folder.")
	}

	if fileType == coresvc.FileTypeFolder {
		fileType = coresvc.FileTypeFolder
	} else {
		fileType = coresvc.FileTypeVirtual
	}

	folder, err := s.fileDAO.CreateFolder(ctx, dao.DB, parentID, tenantID, name, fileType)
	if err != nil {
		return nil, fmt.Errorf("failed to create folder: %w", err)
	}

	return s.toFileResponse(folder), nil
}
