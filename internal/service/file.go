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

package service

import (
	"multirag/internal/common"

	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"html"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"net/url"
	"path/filepath"
	"reflect"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/parser/parser"
	"multirag/internal/storage"
	"multirag/internal/utility"
)

// ErrFileNoAuthorization is returned when the actor cannot read a file ancestry.
var ErrFileNoAuthorization = errors.New("No authorization.")

// FileService file service
type FileService struct {
	fileDAO          *dao.FileDAO
	file2DocumentDAO *dao.File2DocumentDAO
	documentService  fileDocumentRetirer
}

// NewFileService create file service
func NewFileService() *FileService {
	return &FileService{
		fileDAO:          dao.NewFileDAO(),
		file2DocumentDAO: dao.NewFile2DocumentDAO(),
	}
}

// FileInfo file info with additional fields
type FileInfo struct {
	*entity.File
	Size           int64                    `json:"size"`
	KbsInfo        []map[string]interface{} `json:"kbs_info"`
	HasChildFolder bool                     `json:"has_child_folder,omitempty"`
}

// ListFilesResponse list files response
type ListFilesResponse struct {
	Total        int64                    `json:"total"`
	Files        []map[string]interface{} `json:"files"`
	ParentFolder map[string]interface{}   `json:"parent_folder"`
}

// GetRootFolder gets or creates root folder for tenant
func (s *FileService) GetRootFolder(tenantID string) (map[string]interface{}, error) {
	file, err := s.fileDAO.GetRootFolder(tenantID)
	if err != nil {
		return nil, err
	}
	return s.toFileResponse(file), nil
}

// ListFiles lists files by parent folder ID (matching Python /files endpoint).
// When pfID is empty it resolves the root folder and lazily initializes the
// dataset docs, matching Python FileService.list_files.
func (s *FileService) ListFiles(tenantID, pfID string, page, pageSize int, orderby string, desc bool, keywords string) (*ListFilesResponse, error) {
	if err := dao.GuardSkillFile(pfID); err != nil {
		return nil, err
	}
	// If pfID is empty, get root folder and initialize dataset docs
	if pfID == "" {
		rootFolder, err := s.fileDAO.GetRootFolder(tenantID)
		if err != nil {
			return nil, fmt.Errorf("failed to get root folder: %w", err)
		}
		pfID = rootFolder.ID

		// Mirror Python init_knowledgebase_docs: lazily materialize the
		// .knowledgebase folder and dataset documents when listing the root.
		if err := s.initDatasetDocs(pfID, tenantID); err != nil {
			return nil, fmt.Errorf("failed to initialize dataset docs: %w", err)
		}
		if _, err := s.fileDAO.InitSkillsFolder(pfID, tenantID); err != nil {
			return nil, fmt.Errorf("failed to initialize skills folder: %w", err)
		}
	}

	// Check if parent folder exists
	folder, err := s.fileDAO.GetByID(pfID)
	if err != nil || folder.TenantID != tenantID {
		return nil, fmt.Errorf("Folder not found!")
	}

	// Get files by parent folder ID
	files, total, err := s.fileDAO.GetByPfID(tenantID, pfID, page, pageSize, orderby, desc, keywords)
	if err != nil {
		return nil, err
	}

	// Get parent folder
	parentFolder, err := s.fileDAO.GetParentFolder(pfID)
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
		if file.Type == FileTypeFolder {
			folderSize, err := s.fileDAO.GetFolderSize(file.ID, tenantID)
			if err == nil {
				fileInfo.Size = folderSize
			}
			hasChild, err := s.fileDAO.HasChildFolder(file.ID, tenantID)
			if err == nil {
				fileInfo.HasChildFolder = hasChild
			}
			fileInfo.KbsInfo = []map[string]interface{}{}
		} else {
			// Get KB info for non-folder files
			kbsInfo, err := s.file2DocumentDAO.GetKBInfoByFileID(file.ID)
			if err != nil {
				kbsInfo = []map[string]interface{}{}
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
func (s *FileService) initDatasetDocs(rootID, tenantID string) error {
	return s.fileDAO.InitDatasetDocs(rootID, tenantID)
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
func (s *FileService) GetParentFolder(userID, fileID string) (map[string]interface{}, error) {
	if err := dao.GuardSkillFile(fileID); err != nil {
		return nil, err
	}
	// Get file
	file, err := s.fileDAO.GetByID(fileID)
	if err != nil {
		return nil, err
	}

	// Permission check
	if !s.checkFileTeamPermission(file, userID) {
		return nil, ErrFileNoAuthorization
	}

	// Get parent folder
	parentFolder, err := s.fileDAO.GetParentFolder(fileID)
	if err != nil {
		return nil, err
	}

	return s.toFileResponse(parentFolder), nil
}

// GetAllParentFolders gets all parent folders in path with permission check
func (s *FileService) GetAllParentFolders(userID, fileID string) ([]map[string]interface{}, error) {
	if err := dao.GuardSkillFile(fileID); err != nil {
		return nil, err
	}
	// Get file
	file, err := s.fileDAO.GetByID(fileID)
	if err != nil {
		return nil, err
	}

	// Permission check
	if !s.checkFileTeamPermission(file, userID) {
		return nil, ErrFileNoAuthorization
	}

	// Get all parent folders
	parentFolders, err := s.fileDAO.GetAllParentFolders(fileID)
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

const (
	FileTypeFolder  = "folder"
	FileTypeVirtual = "virtual"
)

// GetDocCount gets document count for a tenant
func (s *FileService) GetDocCount(tenantID string) (int64, error) {
	documentDAO := dao.NewDocumentDAO()
	return documentDAO.CountByTenantID(tenantID)
}

// UploadFile uploads files to a folder
func (s *FileService) UploadFile(tenantID, parentID string, files []*multipart.FileHeader) ([]map[string]interface{}, error) {
	release, lockErr := lockCoreFileMutation(context.Background(), tenantID, parentID)
	if lockErr != nil {
		return nil, lockErr
	}
	defer release()
	if err := dao.GuardSkillFile(parentID); err != nil {
		return nil, err
	}
	if parentID == "" {
		rootFolder, err := s.fileDAO.GetRootFolder(tenantID)
		if err != nil {
			return nil, fmt.Errorf("failed to get root folder: %w", err)
		}
		parentID = rootFolder.ID
	}

	parent, err := s.fileDAO.GetByID(parentID)
	if err != nil || parent.TenantID != tenantID {
		return nil, fmt.Errorf("folder not found")
	}

	storageImpl := storage.GetStorageFactory().GetStorage()
	if storageImpl == nil {
		return nil, fmt.Errorf("storage not initialized")
	}

	var result []map[string]interface{}

	for _, fileHeader := range files {
		filename := fileHeader.Filename
		if filename == "" {
			return nil, fmt.Errorf("No file selected!")
		}

		maxFileNumPerUser := common.GetEnv(common.EnvMaxFileNumPerUser)
		if maxFileNumPerUser != "" {
			var maxNum int64
			if _, err := fmt.Sscanf(maxFileNumPerUser, "%d", &maxNum); err == nil && maxNum > 0 {
				docCount, err := s.GetDocCount(tenantID)
				if err != nil {
					return nil, fmt.Errorf("failed to get document count: %w", err)
				}
				if docCount >= maxNum {
					return nil, fmt.Errorf("Exceed the maximum file number of a free user!")
				}
			}
		}

		// Mirror the Python file_obj_names: prepend an empty leading segment
		// ("/"+filename then split) so the recursive index arithmetic below
		// stays identical to FileService.get_id_list_by_id / create_folder.
		fileObjNames := s.parseFilePath(filename)
		fileLen := len(fileObjNames)

		idList, err := s.fileDAO.GetIDListByID(parentID, tenantID, fileObjNames, 1, []string{parentID})
		if err != nil {
			return nil, fmt.Errorf("failed to get file ID list: %w", err)
		}
		lenIDList := len(idList)

		var lastFolder *entity.File
		if fileLen != lenIDList {
			folder, err := s.fileDAO.GetByID(idList[lenIDList-1])
			if err != nil {
				return nil, fmt.Errorf("Folder not found!")
			}
			lastFolder, err = s.createFolder(folder, idList[lenIDList-1], fileObjNames, lenIDList, tenantID)
			if err != nil {
				return nil, fmt.Errorf("failed to create folder: %w", err)
			}
		} else {
			folder, err := s.fileDAO.GetByID(idList[lenIDList-2])
			if err != nil {
				return nil, fmt.Errorf("Folder not found!")
			}
			lastFolder, err = s.createFolder(folder, idList[lenIDList-2], fileObjNames, lenIDList, tenantID)
			if err != nil {
				return nil, fmt.Errorf("failed to create folder: %w", err)
			}
		}

		fileType := utility.FilenameType(fileObjNames[fileLen-1])

		location := fileObjNames[fileLen-1]
		for storageImpl.ObjExist(lastFolder.ID, location) {
			location += "_"
		}

		src, err := fileHeader.Open()
		if err != nil {
			return nil, fmt.Errorf("failed to open uploaded file: %w", err)
		}
		data := make([]byte, fileHeader.Size)
		if _, err := io.ReadFull(src, data); err != nil {
			src.Close()
			return nil, fmt.Errorf("failed to read file data: %w", err)
		}
		src.Close()

		var putErr error
		coreSpaceID := ""
		if core, lookupErr := dao.FindSkillCoreSpace(parentID); lookupErr != nil {
			return nil, lookupErr
		} else if core != nil {
			_, blobs := skillCoreResources()
			if blobs == nil {
				return nil, fmt.Errorf("storage unavailable")
			}
			coreSpaceID = core.ID
			// Fresh keys are never reused, including after a late provider write.
			location = utility.GenerateUUID()
			if err := beginCoreUpload(core.ID, lastFolder.ID, location); err != nil {
				return nil, err
			}
			putErr = blobs.Put(lastFolder.ID, location, data)
		} else {
			putErr = storageImpl.Put(lastFolder.ID, location, data)
		}
		if err := putErr; err != nil {
			return nil, fmt.Errorf("failed to store file: %w", err)
		}

		uniqueName := s.getUniqueFilename(fileObjNames[fileLen-1], lastFolder.ID, tenantID)

		fileRecord := &entity.File{
			ID:         utility.GenerateToken(),
			ParentID:   lastFolder.ID,
			TenantID:   tenantID,
			CreatedBy:  tenantID,
			Name:       uniqueName,
			Location:   &location,
			Size:       int64(len(data)),
			Type:       fileType,
			SourceType: "",
		}

		if err := s.fileDAO.Insert(fileRecord); err != nil {
			if coreSpaceID != "" {
				return nil, fmt.Errorf("UPLOAD_METADATA_FAILED")
			}
			return nil, fmt.Errorf("failed to insert file record: %w", err)
		}

		if coreSpaceID != "" {
			if err := claimCoreUpload(coreSpaceID); err != nil {
				return nil, err
			}
		}
		result = append(result, s.toFileResponse(fileRecord))
	}

	return result, nil
}

// parseFilePath splits an uploaded filename into path segments, mirroring the
// Python behavior of prepending an empty leading segment ("/"+name then split).
func (s *FileService) parseFilePath(filename string) []string {
	return strings.Split("/"+filename, "/")
}

// createFolder recursively creates the folder chain along names, mirroring
// FileService.create_folder: it stops once count exceeds len(names)-2 so the
// trailing element (the file name) is never turned into a folder.
func (s *FileService) createFolder(file *entity.File, parentID string, names []string, count int, tenantID string) (*entity.File, error) {
	if count > len(names)-2 {
		return file, nil
	}

	newFolder, err := s.fileDAO.CreateFolder(parentID, tenantID, names[count], FileTypeFolder)
	if err != nil {
		return nil, err
	}

	return s.createFolder(newFolder, newFolder.ID, names, count+1, tenantID)
}

func (s *FileService) getUniqueFilename(name, parentID, tenantID string) string {
	existingFiles := s.fileDAO.Query(name, parentID, tenantID)
	if len(existingFiles) == 0 {
		return name
	}

	base := filepath.Base(name)
	ext := filepath.Ext(name)
	nameWithoutExt := strings.TrimSuffix(base, ext)

	counter := 1
	for {
		newName := fmt.Sprintf("%s_%d%s", nameWithoutExt, counter, ext)
		existingFiles = s.fileDAO.Query(newName, parentID, tenantID)
		if len(existingFiles) == 0 {
			return newName
		}
		counter++
	}
}

// CreateFolder creates a new folder or virtual file
func (s *FileService) CreateFolder(tenantID, name, parentID, fileType string) (map[string]interface{}, error) {
	release, lockErr := lockCoreFileMutation(context.Background(), tenantID, parentID)
	if lockErr != nil {
		return nil, lockErr
	}
	defer release()
	if err := dao.GuardSkillFile(parentID); err != nil {
		return nil, err
	}
	if parentID == "" {
		rootFolder, err := s.fileDAO.GetRootFolder(tenantID)
		if err != nil {
			return nil, fmt.Errorf("failed to get root folder: %w", err)
		}
		parentID = rootFolder.ID
	}

	if !s.fileDAO.IsParentFolderExist(parentID, tenantID) {
		return nil, fmt.Errorf("Parent Folder Doesn't Exist!")
	}

	existingFiles := s.fileDAO.Query(name, parentID, tenantID)
	if len(existingFiles) > 0 {
		return nil, fmt.Errorf("Duplicated folder name in the same folder.")
	}

	if fileType == FileTypeFolder {
		fileType = FileTypeFolder
	} else {
		fileType = FileTypeVirtual
	}

	folder, err := s.fileDAO.CreateFolder(parentID, tenantID, name, fileType)
	if err != nil {
		return nil, fmt.Errorf("failed to create folder: %w", err)
	}

	return s.toFileResponse(folder), nil
}

// DeleteFiles deletes files by IDs
// Returns (success, message) where success is true if all files were deleted
func (s *FileService) DeleteFiles(ctx context.Context, uid string, fileIDs []string) (bool, string) {
	if handled, err := deleteSkillCoreFiles(ctx, uid, fileIDs); handled {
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
		file, err := s.fileDAO.GetByID(fileID)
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
		if !s.checkFileTeamPermission(file, uid) {
			return false, "No authorization."
		}

		// 4. Skip dataset source files
		if entity.FileSource(file.SourceType) == entity.FileSourceKnowledgebase {
			continue
		}

		// 5. Delete based on type
		if file.Type == FileTypeFolder {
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

// checkFileTeamPermission checks if user has permission to access the file
// Matches Python's check_file_team_permission function
func (s *FileService) checkFileTeamPermission(file *entity.File, uid string) bool {
	// File's tenant directly authorized
	if file.TenantID == uid {
		return true
	}

	// Check KB permissions
	datasetIDs, err := s.fileDAO.GetDatasetIDByFileID(file.ID)
	if err != nil || len(datasetIDs) == 0 {
		return false
	}

	kbDAO := dao.NewKnowledgebaseDAO()
	for _, datasetID := range datasetIDs {
		ds, err := kbDAO.GetByID(datasetID)
		if err != nil || ds == nil {
			continue
		}

		// Check KB tenant permission
		if s.checkDatasetTeamPermission(ds, uid) {
			return true
		}
	}

	return false
}

// checkDatasetTeamPermission checks if user has permission to access the dataset
// Matches Python's check_kb_team_permission function
func (s *FileService) checkDatasetTeamPermission(ds *entity.Knowledgebase, uid string) bool {
	return hasKBTeamPermission(dao.DB, ds, uid) == nil
}

// deleteSingleFile uses the same authorized, serialized document retirement as
// explicit unlink. Keep the source until all linked documents are retired.
func (s *FileService) deleteSingleFile(ctx context.Context, file *entity.File, uid string) error {
	if err := dao.GuardSkillFile(file.ID); err != nil {
		return err
	}
	if file.SourceType == string(entity.FileSourceKnowledgebase) || file.Type == FileTypeFolder {
		return ErrFileNoAuthorization
	}
	links, err := s.file2DocumentDAO.GetByFileID(file.ID)
	if err != nil {
		return err
	}
	if len(links) > 0 {
		unlink := NewFile2DocumentService()
		unlink.deletion = s.documentService
		req := LinkToDatasetsRequest{FileIDs: []string{file.ID}, KBIDs: []string{}}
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
			return ErrLinkChanged
		}
		var remaining int64
		if err := tx.Model(&entity.File2Document{}).Where("file_id=?", file.ID).Count(&remaining).Error; err != nil {
			return err
		}
		if remaining != 0 {
			return ErrLinkChanged
		}
		if current.Location != nil && *current.Location != "" {
			if !safeStorageAddress(current.ParentID, *current.Location) {
				return ErrFileNoAuthorization
			}
			if err := tx.Select("id").Where("id=? AND type='folder' AND tenant_id=?", current.ParentID, current.TenantID).Take(&entity.File{}).Error; err != nil {
				return ErrFileNoAuthorization
			}
			var shared int64
			if err := tx.Model(&entity.File{}).Where("id<>? AND parent_id=? AND location=?", current.ID, current.ParentID, *current.Location).Count(&shared).Error; err != nil {
				return err
			}
			if shared == 0 {
				remover, ok := storage.GetStorageFactory().GetStorage().(documentContextRemover)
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
	subFiles, err := s.fileDAO.ListByParentID(folder.ID)
	if err != nil {
		return err
	}

	for _, subFile := range subFiles {
		if subFile.TenantID != folder.TenantID || subFile.SourceType == string(entity.FileSourceKnowledgebase) || !s.checkFileTeamPermission(subFile, uid) {
			return ErrFileNoAuthorization
		}
		if subFile.Type == FileTypeFolder {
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
	if err := s.fileDAO.Delete(folder.ID); err != nil {
		return err
	}

	return nil
}

// MoveFiles moves and/or renames files
// Follows Linux mv semantics:
// - new_name only: rename in place (no storage operation)
// - dest_file_id only: move to new folder (keep names)
// - both: move and rename simultaneously
func (s *FileService) MoveFiles(uid string, srcFileIDs []string, destFileID string, newName string) (bool, string) {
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
	files, err := s.fileDAO.GetByIDs(srcFileIDs)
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
		if !s.checkFileTeamPermission(file, uid) {
			return false, "No authorization."
		}
	}

	// 4. Validate destination folder if provided
	var destFolder *entity.File
	if destFileID != "" {
		destFolder, err = s.fileDAO.GetByID(destFileID)
		if err != nil || destFolder == nil {
			return false, "Parent folder not found!"
		}
		// Check destination folder permission
		if !s.checkFileTeamPermission(destFolder, uid) {
			return false, "No authorization to write to destination folder."
		}

		if destFolder.Type != FileTypeFolder {
			return false, "Destination is not a folder."
		}

		destAncestors, err := s.fileDAO.GetAllParentFolders(destFolder.ID)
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
			if file.Type != FileTypeFolder {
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
		if file.Type != FileTypeFolder {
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
		existingFiles := s.fileDAO.Query(newName, targetParentID, file.TenantID)
		for _, f := range existingFiles {
			if f.Name == newName {
				return false, "Duplicated file name in the same folder."
			}
		}
	} else if destFolder != nil {
		// Plain move (no rename): check for duplicate names in destination folder
		for _, file := range files {
			existingFiles := s.fileDAO.Query(file.Name, destFolder.ID, file.TenantID)
			for _, f := range existingFiles {
				// Ignore the source file itself
				if f.ID != file.ID {
					return false, "Duplicated file name in the same folder."
				}
			}
		}
	}

	// Folder moves still need to rebuild the destination tree recursively.
	if newName != "" && (destFolder == nil || files[0].Type != FileTypeFolder) {
		if err := renameFile(files[0], destFolder, newName, NewDocumentService()); err != nil {
			return false, err.Error()
		}
		return true, ""
	}
	if destFolder == nil {
		return false, "new_name is required for rename"
	}
	for _, file := range files {
		if err := s.moveEntryRecursive(file, destFolder, newName); err != nil {
			return false, err.Error()
		}
	}
	return true, ""
}

// renameFile locks every link in stable order. No index or object write may
// start before the entire owned set has passed SQL validation and updates.
func renameFile(source, destination *entity.File, name string, service *DocumentService) error {
	var undo []func() error
	err := dao.DB.Transaction(func(tx *gorm.DB) error {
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
			for store.ObjExist(destination.ID, location) {
				location += "_"
			}
			changes["parent_id"], changes["location"] = destination.ID, location
		}
		result := tx.Model(&entity.File{}).Where("id = ?", file.ID).Updates(changes)
		if result.Error != nil || result.RowsAffected != 1 {
			return errors.New("Database error (File rename)!")
		}
		for i := range docs {
			doc := &docs[i]
			if service.docEngine == nil && doc.ChunkNum == 0 {
				continue
			}
			if service.docEngine == nil || doc.Name == nil {
				return errors.New("Document chunk store unavailable.")
			}
			write := func(title *string) error {
				return service.updateDatasetDocumentChunks(context.Background(), tx, datasets[doc.KbID], doc, &UpdateDatasetDocumentRequest{Name: title}, false, true, false)
			}
			undo = append(undo, func() error { return write(doc.Name) })
			if err := write(&name); err != nil {
				return errors.New("Document chunk rename failed.")
			}
		}
		if transfer {
			if !store.Move(file.ParentID, *file.Location, destination.ID, location) {
				return errors.New("Move file failed at storage layer.")
			}
			undo = append(undo, func() error {
				if !store.Move(destination.ID, location, file.ParentID, *file.Location) {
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
func (s *FileService) moveEntryRecursive(sourceFile *entity.File, destFolder *entity.File, overrideName string) error {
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

	if sourceFile.Type == FileTypeFolder {
		// Handle folder move
		existingFolders := s.fileDAO.Query(effectiveName, destFolder.ID, sourceFile.TenantID)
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
			newFolder, err = s.fileDAO.CreateFolder(destFolder.ID, sourceFile.TenantID, effectiveName, FileTypeFolder)
			if err != nil {
				return fmt.Errorf("failed to create destination folder: %w", err)
			}
		}

		// Recursively move sub-files
		subFiles, err := s.fileDAO.ListAllFilesByParentID(sourceFile.ID, sourceFile.TenantID)
		if err != nil {
			return err
		}
		for _, subFile := range subFiles {
			if err := s.moveEntryRecursive(subFile, newFolder, ""); err != nil {
				return err
			}
		}

		// Delete the source folder
		return s.fileDAO.Delete(sourceFile.ID)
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
		newLocation := effectiveName
		for storageImpl.ObjExist(destFolder.ID, newLocation) {
			newLocation += "_"
		}

		// Perform storage move (copy + delete)
		if sourceFile.Location == nil || *sourceFile.Location == "" {
			return fmt.Errorf("file location is empty")
		}

		if !storageImpl.Move(sourceFile.ParentID, *sourceFile.Location, destFolder.ID, newLocation) {
			return fmt.Errorf("move file failed at storage layer")
		}

		updates["parent_id"] = destFolder.ID
		updates["location"] = newLocation
	}

	if len(updates) > 0 {
		if err := s.fileDAO.UpdateByID(sourceFile.ID, updates); err != nil {
			return fmt.Errorf("database error (File update): %w", err)
		}
	}

	return nil
}

// GetFileContent gets file metadata and checks permission for download
// Matches Python's file_api_service.get_file_content function
func (s *FileService) GetFileContent(uid, fileID string) (*entity.File, error) {
	if err := dao.GuardSkillFile(fileID); err != nil {
		return nil, err
	}
	file, err := s.fileDAO.GetByID(fileID)
	if err != nil || file == nil {
		return nil, fmt.Errorf("Document not found!")
	}
	if !s.checkFileTeamPermission(file, uid) {
		return nil, fmt.Errorf("No authorization.")
	}
	return file, nil
}

// StorageAddress represents bucket and object name for storage
type StorageAddress struct {
	Bucket string
	Name   string
}

// GetStorageAddress gets storage address for a file (fallback for when direct blob is empty)
// Matches Python's File2DocumentService.get_storage_address function
func (s *FileService) GetStorageAddress(fileID string) (*StorageAddress, error) {
	if err := dao.GuardSkillFile(fileID); err != nil {
		return nil, err
	}
	// Get file2document mapping
	f2d, err := s.file2DocumentDAO.GetByFileID(fileID)
	if err != nil || len(f2d) == 0 {
		return nil, fmt.Errorf("file2document mapping not found")
	}

	// Get the file
	if f2d[0].FileID == nil {
		return nil, fmt.Errorf("file_id is nil in file2document mapping")
	}
	file, err := s.fileDAO.GetByID(*f2d[0].FileID)
	if err != nil || file == nil {
		return nil, fmt.Errorf("file not found")
	}

	// If source_type is empty or local, return file's parent_id and location
	if file.SourceType == "" || entity.FileSource(file.SourceType) == entity.FileSourceLocal {
		if file.Location == nil || *file.Location == "" {
			return nil, fmt.Errorf("file location is empty")
		}
		return &StorageAddress{
			Bucket: file.ParentID,
			Name:   *file.Location,
		}, nil
	}

	// Otherwise, use document's kb_id and location
	if f2d[0].DocumentID == nil {
		return nil, fmt.Errorf("document_id is required")
	}

	documentDAO := dao.NewDocumentDAO()
	doc, err := documentDAO.GetByID(*f2d[0].DocumentID)
	if err != nil || doc == nil {
		return nil, fmt.Errorf("document not found")
	}

	if doc.Location == nil || *doc.Location == "" {
		return nil, fmt.Errorf("document location is empty")
	}

	return &StorageAddress{
		Bucket: doc.KbID,
		Name:   *doc.Location,
	}, nil
}

// GetFileContents resolves stored file IDs for the authenticated caller before reading any blobs.
func (s *FileService) GetFileContents(ctx context.Context, actor string, files []map[string]interface{}, raw bool) (texts, images []string, err error) {
	checked := make([]*entity.File, 0, len(files))
	for _, item := range files {
		id, ok := item["id"].(string)
		if !ok || id == "" {
			return nil, nil, fmt.Errorf("invalid attachment ID")
		}
		if _, runtime := item["mime_type"]; runtime && item["created_by"] != nil && item["created_at"] != nil {
			// An upload descriptor is not an ordinary file-tree ID. Restore it
			// exclusively from the current actor's downloads namespace.
			if item["created_by"] != actor || !runtimeUploadID.MatchString(id) {
				return nil, nil, ErrAgentFileUnavailable
			}
			checked = append(checked, nil)
			continue
		}
		f, err := s.GetFileContent(actor, id)
		if err != nil {
			return nil, nil, err
		}
		if (f.SourceType == "" || entity.FileSource(f.SourceType) == entity.FileSourceLocal) && (f.Location == nil || *f.Location == "") {
			return nil, nil, fmt.Errorf("attachment has no storage location")
		}
		checked = append(checked, f)
	}
	reader, ok := storage.GetStorageFactory().GetStorage().(storage.ContextReader)
	if !ok {
		return nil, nil, fmt.Errorf("attachment storage unavailable")
	}
	for i, f := range checked {
		if f == nil {
			item := files[i]
			descriptor, blob, err := readAgentUpload(ctx, actor, item["id"].(string), storage.ForRuntimeUploads(storage.GetStorageFactory().GetStorage()))
			if err != nil {
				return nil, nil, err
			}
			if descriptor.Name != item["name"] || descriptor.MIMEType != item["mime_type"] {
				return nil, nil, ErrAgentFileUnavailable
			}
			if strings.HasPrefix(descriptor.MIMEType, "image/") {
				if raw {
					images = append(images, string(blob))
				} else {
					images = append(images, "data:"+descriptor.MIMEType+";base64,"+base64.StdEncoding.EncodeToString(blob))
				}
			} else {
				content, err := parseAgentUploadContent(ctx, descriptor.Name, blob, "")
				if err != nil {
					return nil, nil, err
				}
				texts = append(texts, content)
			}
			continue
		}
		var address StorageAddress
		if f.SourceType == "" || entity.FileSource(f.SourceType) == entity.FileSourceLocal {
			address = StorageAddress{Bucket: f.ParentID, Name: *f.Location}
		} else {
			linked, err := s.GetStorageAddress(f.ID)
			if err != nil {
				return nil, nil, err
			}
			if _, err := dao.NewKnowledgebaseDAO().GetReadableByID(ctx, linked.Bucket, actor); err != nil {
				return nil, nil, ErrDatasetAccessDenied
			}
			address = *linked
		}
		data, err := reader.GetContext(ctx, address.Bucket, address.Name, f.TenantID)
		if err != nil {
			return nil, nil, err
		}
		if utility.FilenameType(f.Name) == string(utility.FileTypeVISUAL) {
			if raw {
				images = append(images, string(data))
			} else {
				media := mime.TypeByExtension(filepath.Ext(f.Name))
				if !strings.HasPrefix(media, "image/") {
					return nil, nil, fmt.Errorf("unsupported image type")
				}
				images = append(images, "data:"+media+";base64,"+base64.StdEncoding.EncodeToString(data))
			}
		} else {
			content, err := parseFileContent(f.Name, data)
			if err != nil {
				return nil, nil, err
			}
			texts = append(texts, content)
		}
	}
	return texts, images, nil
}
func parseFileContent(filename string, data []byte) (string, error) {
	kind := utility.GetFileType(filename)
	if kind == utility.FileTypeOTHER && utf8.Valid(data) {
		return string(data), nil
	}
	fp, err := parser.GetParser(kind)
	if err != nil {
		return "", err
	}
	return parsedFileContent(fp.ParseWithResult(filename, data))
}

func parsedFileContent(result parser.ParseResult) (string, error) {
	if result.Err != nil {
		return "", result.Err
	}
	if result.Office != nil {
		return result.Office.Text, nil
	}
	switch result.OutputFormat {
	case "text":
		return result.Text, nil
	case "markdown":
		return result.Markdown, nil
	case "html":
		return result.HTML, nil
	case "json":
		var items []string
		for _, item := range result.JSON {
			if txt, ok := item["text"].(string); ok {
				items = append(items, txt)
			}
		}
		return strings.Join(items, "\n"), nil
	default:
		return "", parser.ErrUnsupported
	}
}

// ParseAgentUploads resolves chat attachment references into sys.files in wire order.
// The server-written descriptor controls the object identity, parser and image MIME type.
func (s *FileService) ParseAgentUploads(ctx context.Context, userID string, uploads []map[string]any, layoutRecognize string) ([]any, error) {
	store := storage.ForRuntimeUploads(storage.GetStorageFactory().GetStorage())
	contents := make([]any, 0, len(uploads))
	for _, upload := range uploads {
		id, _ := upload["id"].(string)
		owner, _ := upload["created_by"].(string)
		name, _ := upload["name"].(string)
		media, _ := upload["mime_type"].(string)
		if owner != userID || name == "" || media == "" {
			return nil, ErrAgentFileUnavailable
		}
		descriptor, data, err := readAgentUpload(ctx, userID, id, store)
		if err != nil {
			return nil, err
		}
		if descriptor.Name != name || descriptor.MIMEType != media {
			return nil, ErrAgentFileUnavailable
		}
		if len(data) == 0 {
			return nil, errors.New("agent attachment is empty")
		}
		media = strings.ToLower(strings.TrimSpace(strings.SplitN(media, ";", 2)[0]))
		if strings.HasPrefix(media, "image/") {
			contents = append(contents, "data:"+media+";base64,"+base64.StdEncoding.EncodeToString(data))
			continue
		}
		content, err := parseAgentUploadContent(ctx, name, data, layoutRecognize)
		if err != nil {
			return nil, err
		}
		contents = append(contents, fmt.Sprintf("\n -----------------\nFile: %s\nContent as following: \n%s", name, content))
	}
	return contents, nil
}

func parseAgentUploadContent(ctx context.Context, name string, data []byte, layoutRecognize string) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	kind := utility.GetFileType(name)
	switch kind {
	case utility.FileTypeOTHER, utility.FileTypeMarkdown, utility.FileTypeHTML:
		if !utf8.Valid(data) {
			return "", parser.ErrUnsupported
		}
		return string(data), nil
	case utility.FileTypePDF:
		// Only local parsers are available to an editable canvas. A provider
		// name must not trigger a remote upload without tenant authorization.
		pdf := parser.NewPDFParser()
		switch strings.ToLower(strings.TrimSpace(layoutRecognize)) {
		case "", "plain text", "plain_text", "plaintext":
			pdf.ParseMethod = "plain_text"
		case "deepdoc":
			pdf.ParseMethod = "deepdoc"
		default:
			return "", parser.ErrUnsupported
		}
		text, err := parsedFileContent(pdf.ParseWithResultContext(ctx, name, data))
		if errors.Is(err, parser.ErrPDFEngineUnavailable) {
			return "", parser.ErrUnsupported
		}
		if err != nil {
			return "", err
		}
		if err := ctx.Err(); err != nil {
			return "", err
		}
		if strings.TrimSpace(text) == "" {
			return "", errors.New("agent PDF contains no readable text")
		}
		return text, nil
	}
	fp, err := parser.GetParser(kind)
	if err != nil {
		return "", err
	}
	return parsedFileContent(fp.ParseWithResult(name, data))
}

var (
	assertURLSafe    = utility.AssertURLSafe
	pinnedHTTPClient = utility.PinnedHTTPClient
)

// UploadInfos validates the whole batch before publishing its runtime descriptors.
func (s *FileService) UploadInfos(ctx context.Context, userID string, files []*multipart.FileHeader) ([]AgentUploadDescriptor, error) {
	if len(files) == 0 {
		return nil, errors.New("No file selected!")
	}
	prepared := make([]preparedAgentUpload, 0, len(files))
	for _, file := range files {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if file == nil || file.Size < 0 || file.Size > maxRemoteFileSize {
			return nil, errors.New("Invalid upload size.")
		}
		src, err := file.Open()
		if err != nil {
			return nil, errors.New("Failed to open uploaded file.")
		}
		data, readErr := readUploadInfoData(src)
		if err := errors.Join(readErr, src.Close()); err != nil || int64(len(data)) != file.Size {
			return nil, errors.New("Failed to read uploaded file.")
		}
		name, media, data := normalizeUploadInfoContent(file.Filename, file.Header.Get("Content-Type"), data)
		if err := s.checkUploadInfoHealth(userID, name); err != nil {
			return nil, err
		}
		prepared = append(prepared, preparedAgentUpload{content: data, descriptor: s.toUploadInfoResponse(userID, name, media, data)})
	}
	return s.storeUploadInfoBlob(ctx, userID, prepared)
}

func (s *FileService) toUploadInfoResponse(userID, name, media string, data []byte) AgentUploadDescriptor {
	return AgentUploadDescriptor{Name: name, Size: int64(len(data)), MIMEType: media, Extension: strings.TrimPrefix(strings.ToLower(filepath.Ext(name)), "."), CreatedBy: userID, CreatedAt: float64(time.Now().UnixMilli()) / 1000}
}

func (s *FileService) storeUploadInfoBlob(ctx context.Context, userID string, prepared []preparedAgentUpload) ([]AgentUploadDescriptor, error) {
	store := storage.ForRuntimeUploads(storage.GetStorageFactory().GetStorage())
	checker, ok := store.(agentUploadObjectChecker)
	if !ok || store == nil {
		return nil, errors.New("runtime upload storage is unavailable")
	}
	return storePreparedUploads(ctx, userID, store, checker, prepared)
}

func readUploadInfoData(r io.Reader) ([]byte, error) {
	limited := &io.LimitedReader{R: r, N: maxRemoteFileSize + 1}
	data, err := io.ReadAll(limited)
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > maxRemoteFileSize {
		return nil, fmt.Errorf("file size exceeds %d bytes", maxRemoteFileSize)
	}
	return data, nil
}

const maxRemoteFileSize = 100 << 20

func (s *FileService) UploadFromURL(ctx context.Context, userID, rawURL string) (*AgentUploadDescriptor, error) {
	data, headers, finalURL, err := fetchRemoteFileSafely(ctx, rawURL, maxRemoteFileSize)
	if err != nil {
		return nil, err
	}
	media := headers.Get("Content-Type")
	name := normalizeRemoteUploadFilename(finalURL, media, data)
	name, media, data = normalizeUploadInfoContent(name, media, data)
	if err := s.checkUploadInfoHealth(userID, name); err != nil {
		return nil, err
	}
	result, err := s.storeUploadInfoBlob(ctx, userID, []preparedAgentUpload{{content: data, descriptor: s.toUploadInfoResponse(userID, name, media, data)}})
	if err != nil {
		return nil, err
	}
	return &result[0], nil
}

// fetchRemoteFileSafely downloads rawURL with SSRF protection, connect/overall
// timeouts, and a hard size cap that rejects (rather than truncates) oversized
// bodies.
func fetchRemoteFileSafely(ctx context.Context, rawURL string, maxSize int64) ([]byte, http.Header, string, error) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	currentURL := rawURL
	for redirects := 0; redirects < 10; redirects++ {
		hostname, resolvedIP, err := assertURLSafe(ctx, currentURL)
		if err != nil {
			return nil, nil, "", errors.New("Invalid or unsafe URL.")
		}
		client := pinnedHTTPClient(hostname, resolvedIP, 10*time.Second)
		defer client.CloseIdleConnections()
		client.CheckRedirect = func(req *http.Request, via []*http.Request) error {
			return http.ErrUseLastResponse
		}

		req, err := http.NewRequestWithContext(ctx, http.MethodGet, currentURL, nil)
		if err != nil {
			return nil, nil, "", errors.New("Invalid URL.")
		}
		resp, err := client.Do(req)
		if err != nil {
			return nil, nil, "", errors.New("Failed to fetch URL.")
		}

		if resp.StatusCode == http.StatusMovedPermanently ||
			resp.StatusCode == http.StatusFound ||
			resp.StatusCode == http.StatusSeeOther ||
			resp.StatusCode == http.StatusTemporaryRedirect ||
			resp.StatusCode == http.StatusPermanentRedirect {
			location := resp.Header.Get("Location")
			resp.Body.Close()
			if location == "" {
				return nil, nil, "", fmt.Errorf("redirect response missing Location header")
			}
			baseURL, parseErr := url.Parse(currentURL)
			if parseErr != nil {
				return nil, nil, "", errors.New("Invalid URL.")
			}
			nextURL, resolveErr := baseURL.Parse(location)
			if resolveErr != nil {
				return nil, nil, "", errors.New("Invalid redirect URL.")
			}
			currentURL = nextURL.String()
			continue
		}

		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			resp.Body.Close()
			return nil, nil, "", fmt.Errorf("remote URL returned HTTP %d", resp.StatusCode)
		}

		data, readErr := io.ReadAll(io.LimitReader(resp.Body, maxSize+1))
		resp.Body.Close()
		if readErr != nil {
			return nil, nil, "", fmt.Errorf("failed to read remote content: %w", readErr)
		}
		if int64(len(data)) > maxSize {
			return nil, nil, "", fmt.Errorf("remote file exceeds the maximum allowed size of %d bytes", maxSize)
		}
		return data, resp.Header.Clone(), currentURL, nil
	}
	return nil, nil, "", fmt.Errorf("stopped after too many redirects")
}

func (s *FileService) checkUploadInfoHealth(userID, filename string) error {
	if strings.TrimSpace(userID) == "" || strings.TrimSpace(filename) == "" || len(filename) > agentUploadFilenameLimit || !utf8.ValidString(filename) {
		return errors.New("Invalid upload filename or owner.")
	}
	if raw := common.GetEnv(common.EnvMaxFileNumPerUser); raw != "" {
		limit, err := strconv.ParseInt(raw, 10, 64)
		if err != nil {
			return errors.New("Invalid upload quota configuration.")
		}
		if limit > 0 {
			count, err := s.GetDocCount(userID)
			if err != nil {
				return errors.New("Unable to check upload quota.")
			}
			if count >= limit {
				return errors.New("Exceed the maximum file number of a free user!")
			}
		}
	}
	return nil
}

func normalizeRemoteUploadFilename(rawURL, contentType string, data []byte) string {
	parsed, err := url.Parse(rawURL)
	filename := "download"
	if err == nil {
		filename = sanitizeFilename(filepath.Base(parsed.Path))
	}
	ct := strings.ToLower(strings.TrimSpace(strings.Split(contentType, ";")[0]))
	if ct == "application/pdf" || bytesLooksLikePDF(data) {
		if !strings.HasSuffix(strings.ToLower(filename), ".pdf") {
			filename += ".pdf"
		}
	}
	return filename
}

func normalizeUploadInfoContent(filename, contentType string, data []byte) (string, string, []byte) {
	lowerCT := strings.ToLower(strings.TrimSpace(strings.Split(contentType, ";")[0]))
	if lowerCT == "" || lowerCT == "application/octet-stream" || strings.HasPrefix(lowerCT, "image/") {
		lowerCT = strings.SplitN(http.DetectContentType(data), ";", 2)[0]
	}

	if lowerCT == "application/pdf" || bytesLooksLikePDF(data) {
		if !strings.HasSuffix(strings.ToLower(filename), ".pdf") {
			filename += ".pdf"
		}
		return filename, "application/pdf", data
	}
	if lowerCT == "text/html" || lowerCT == "application/xhtml+xml" || looksLikeHTML(data) {
		data = htmlToReadableMarkdown(data)
		lowerCT = "text/html"
	}
	return filename, lowerCT, data
}

func bytesLooksLikePDF(data []byte) bool {
	return len(data) >= 4 && string(data[:4]) == "%PDF"
}

func looksLikeHTML(data []byte) bool {
	snippet := strings.ToLower(string(data[:min(len(data), 512)]))
	return strings.Contains(snippet, "<html") || strings.Contains(snippet, "<body") || strings.Contains(snippet, "<div")
}

var (
	htmlScriptStyleRE = regexp.MustCompile(`(?is)<(script|style)[^>]*>.*?</(script|style)>`)
	htmlTagRE         = regexp.MustCompile(`(?s)<[^>]+>`)
	multiSpaceRE      = regexp.MustCompile(`[ \t]+`)
	multiNewlineRE    = regexp.MustCompile(`\n{3,}`)
)

func htmlToReadableMarkdown(data []byte) []byte {
	text := string(data)
	text = htmlScriptStyleRE.ReplaceAllString(text, " ")
	text = strings.ReplaceAll(text, "<br>", "\n")
	text = strings.ReplaceAll(text, "<br/>", "\n")
	text = strings.ReplaceAll(text, "<br />", "\n")
	text = strings.ReplaceAll(text, "</p>", "\n\n")
	text = strings.ReplaceAll(text, "</div>", "\n")
	text = strings.ReplaceAll(text, "</li>", "\n")
	text = htmlTagRE.ReplaceAllString(text, " ")
	text = html.UnescapeString(text)
	text = strings.ReplaceAll(text, "\r", "\n")
	text = multiSpaceRE.ReplaceAllString(text, " ")
	text = multiNewlineRE.ReplaceAllString(text, "\n\n")
	text = strings.TrimSpace(text)
	return []byte(text)
}

// reservedDeviceNames are Windows reserved filenames that must never be used.
var reservedDeviceNames = map[string]bool{
	"CON": true, "PRN": true, "AUX": true, "NUL": true,
	"COM1": true, "COM2": true, "COM3": true, "COM4": true, "COM5": true,
	"COM6": true, "COM7": true, "COM8": true, "COM9": true,
	"LPT1": true, "LPT2": true, "LPT3": true, "LPT4": true, "LPT5": true,
	"LPT6": true, "LPT7": true, "LPT8": true, "LPT9": true,
}

// sanitizeFilename produces a safe, filesystem-friendly filename from an
// arbitrary URL path segment: it strips directory components, replaces unsafe /
// control characters, rejects reserved names, bounds the length, and falls back
// to "download".
func sanitizeFilename(name string) string {
	name = filepath.Base(name)
	name = strings.TrimSpace(name)

	name = strings.Map(func(r rune) rune {
		switch r {
		case '/', '\\', ':', '*', '?', '"', '<', '>', '|', 0:
			return '_'
		}
		if r < 0x20 { // control characters
			return '_'
		}
		return r
	}, name)

	// Strip leading/trailing dots and spaces to avoid hidden or reserved forms.
	name = strings.Trim(name, ". ")

	if name == "" || name == "." || name == ".." {
		return "download"
	}
	if stem := strings.SplitN(strings.ToUpper(name), ".", 2)[0]; reservedDeviceNames[stem] {
		return "download"
	}
	if len(name) > 255 {
		name = strings.ToValidUTF8(name[:255], "")
	}
	return name
}
