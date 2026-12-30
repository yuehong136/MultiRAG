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
	"io"
	"math"
	"mime/multipart"
	"strings"
	"time"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/utility"
)

// DeploymentUploadMaxBytes reads the shared deployment limit for managed files.
func DeploymentUploadMaxBytes() int64 {
	return common.GetMaxMultipartRequestBodyBytes()
}

func readDeploymentUploadData(r io.Reader, maxBytes int64) ([]byte, error) {
	if maxBytes <= 0 {
		return nil, fmt.Errorf("invalid deployment upload limit")
	}
	n := maxBytes
	if n < math.MaxInt64 {
		n++
	}
	data, err := io.ReadAll(io.LimitReader(r, n))
	if err != nil {
		return nil, fmt.Errorf("read uploaded file: %w", err)
	}
	if int64(len(data)) > maxBytes {
		return nil, fmt.Errorf("file size exceeds deployment upload limit of %d bytes", maxBytes)
	}
	return data, nil
}

// Reject the whole selection before creating directories or publishing the
// first file. Multipart files are seekable, including those spooled to disk.
func validateUploadSizes(files []*multipart.FileHeader, maxBytes int64) error {
	if len(files) == 0 || maxBytes <= 0 {
		return fmt.Errorf("no files or invalid deployment upload limit")
	}
	remaining := maxBytes
	for _, header := range files {
		if header == nil || header.Size < 0 || header.Size > remaining {
			return fmt.Errorf("files exceed deployment upload limit of %d bytes", maxBytes)
		}
		src, err := header.Open()
		if err != nil {
			return fmt.Errorf("open uploaded file: %w", err)
		}
		size, err := src.Seek(0, io.SeekEnd)
		closeErr := src.Close()
		if err != nil || closeErr != nil || size != header.Size {
			return fmt.Errorf("cannot verify uploaded file size")
		}
		remaining -= size
	}
	return nil
}

// UploadFile uploads files to a folder
func (s *FileService) UploadFile(ctx context.Context, tenantID, parentID string, files []*multipart.FileHeader, maxBytes int64) ([]map[string]interface{}, error) {
	release, lockErr := coresvc.LockCoreFileMutation(ctx, tenantID, parentID)
	if lockErr != nil {
		return nil, lockErr
	}
	defer release()
	if err := dao.GuardSkillFile(parentID); err != nil {
		return nil, err
	}
	if err := validateUploadSizes(files, maxBytes); err != nil {
		return nil, err
	}
	if parentID == "" {
		rootFolder, err := s.fileDAO.GetRootFolder(ctx, dao.DB, tenantID)
		if err != nil {
			return nil, fmt.Errorf("failed to get root folder: %w", err)
		}
		parentID = rootFolder.ID
	}

	parent, err := s.fileDAO.GetByID(ctx, dao.DB, parentID)
	if err != nil || parent.TenantID != tenantID {
		return nil, fmt.Errorf("folder not found")
	}

	storageImpl := storage.GetStorageFactory().GetStorage()
	if storageImpl == nil {
		return nil, fmt.Errorf("storage not initialized")
	}

	var result []map[string]interface{}

	for _, fileHeader := range files {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		filename := fileHeader.Filename
		if filename == "" {
			return nil, fmt.Errorf("No file selected!")
		}

		maxFileNumPerUser := common.GetEnv(common.EnvMaxFileNumPerUser)
		if maxFileNumPerUser != "" {
			var maxNum int64
			if _, err := fmt.Sscanf(maxFileNumPerUser, "%d", &maxNum); err == nil && maxNum > 0 {
				docCount, err := s.GetDocCount(ctx, tenantID)
				if err != nil {
					return nil, fmt.Errorf("failed to get document count: %w", err)
				}
				if docCount >= maxNum {
					return nil, fmt.Errorf("exceed the maximum file number of a free user")
				}
			}
		}

		src, err := fileHeader.Open()
		if err != nil {
			return nil, fmt.Errorf("failed to open uploaded file: %w", err)
		}
		data, err := readDeploymentUploadData(src, min(maxBytes, max(1, fileHeader.Size)))
		closeErr := src.Close()
		if err != nil {
			return nil, err
		}
		if closeErr != nil || int64(len(data)) != fileHeader.Size {
			return nil, fmt.Errorf("uploaded file changed during read")
		}

		// Mirror the Python file_obj_names: prepend an empty leading segment
		// ("/"+filename then split) so the recursive index arithmetic below
		// stays identical to FileService.get_id_list_by_id / create_folder.
		fileObjNames := s.parseFilePath(filename)
		fileLen := len(fileObjNames)

		idList, err := s.fileDAO.GetIDListByID(ctx, dao.DB, parentID, tenantID, fileObjNames, 1, []string{parentID})
		if err != nil {
			return nil, fmt.Errorf("failed to get file ID list: %w", err)
		}
		lenIDList := len(idList)

		var lastFolder *entity.File
		if fileLen != lenIDList {
			folder, err := s.fileDAO.GetByID(ctx, dao.DB, idList[lenIDList-1])
			if err != nil {
				return nil, fmt.Errorf("Folder not found!")
			}
			lastFolder, err = s.createFolder(ctx, folder, idList[lenIDList-1], fileObjNames, lenIDList, tenantID)
			if err != nil {
				return nil, fmt.Errorf("failed to create folder: %w", err)
			}
		} else {
			folder, err := s.fileDAO.GetByID(ctx, dao.DB, idList[lenIDList-2])
			if err != nil {
				return nil, fmt.Errorf("Folder not found!")
			}
			lastFolder, err = s.createFolder(ctx, folder, idList[lenIDList-2], fileObjNames, lenIDList, tenantID)
			if err != nil {
				return nil, fmt.Errorf("failed to create folder: %w", err)
			}
		}

		uniqueName, err := s.getUniqueFilename(ctx, fileObjNames[fileLen-1], lastFolder.ID, tenantID)
		if err != nil {
			return nil, err
		}
		fileType := utility.FilenameType(fileObjNames[fileLen-1])

		location, err := freeLocation(ctx, storageImpl, lastFolder.ID, fileObjNames[fileLen-1])
		if err != nil {
			return nil, err
		}

		if err := ctx.Err(); err != nil {
			return nil, err
		}
		var putErr error
		coreSpaceID := ""
		if core, lookupErr := dao.FindSkillCoreSpace(parentID); lookupErr != nil {
			return nil, lookupErr
		} else if core != nil {
			_, blobs := coresvc.SkillCoreResources()
			if blobs == nil {
				return nil, fmt.Errorf("storage unavailable")
			}
			coreSpaceID = core.ID
			// Fresh keys are never reused, including after a late provider write.
			location = utility.GenerateUUID()
			if err := coresvc.BeginCoreUpload(core.ID, lastFolder.ID, location); err != nil {
				return nil, err
			}
			putErr = blobs.Put(lastFolder.ID, location, data)
		} else {
			putErr = storageImpl.Put(ctx, lastFolder.ID, location, data)
		}
		if err := putErr; err != nil {
			return nil, fmt.Errorf("failed to store file: %w", err)
		}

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

		// A successful Put owns a blob now. Finish the metadata for this
		// file even if the caller canceled during the storage operation.
		writeCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
		err = s.fileDAO.Insert(writeCtx, dao.DB, fileRecord)
		cancel()
		if err != nil {
			if coreSpaceID != "" {
				return nil, fmt.Errorf("UPLOAD_METADATA_FAILED")
			}
			return nil, fmt.Errorf("failed to insert file record: %w", err)
		}

		if coreSpaceID != "" {
			if err := coresvc.ClaimCoreUpload(coreSpaceID); err != nil {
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
