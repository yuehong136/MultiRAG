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

package handler

import (
	docsvc "multirag/internal/service/document"
	filesvc "multirag/internal/service/file"

	"errors"
	"io"
	"mime"
	"net/http"
	"net/url"
	"strings"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/utility"
)

// FileHandler file handler
type FileHandler struct {
	fileService          *filesvc.FileService
	userService          *service.UserService
	file2DocumentService *docsvc.File2DocumentService
}

// NewFileHandler create file handler
func NewFileHandler(fileService *filesvc.FileService, userService *service.UserService) *FileHandler {
	return &FileHandler{
		fileService:          fileService,
		userService:          userService,
		file2DocumentService: docsvc.NewFile2DocumentService(),
	}
}

// LinkToDatasets acknowledges only completed conversion, including retirement.
func (h *FileHandler) LinkToDatasets(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	query, err := url.ParseQuery(c.Request.URL.RawQuery)
	if err != nil || len(query) > 1 || (len(query) > 0 && len(query["mode"]) != 1) {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid mode.")
		return
	}
	mode := query.Get("mode")
	if len(query) == 0 {
		mode = "replace"
	}
	// Use exact wire keys. encoding/json struct matching would accept KB_IDS
	// alongside kb_ids and could silently override a nonempty target set.
	var fields map[string][]string
	if err := bindObjectJSON(c, &fields); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid conversion request.")
		return
	}
	for key := range fields {
		if key != "file_ids" && key != "kb_ids" && key != "remove_kb_ids" {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid conversion request.")
			return
		}
	}
	req := service.LinkToDatasetsRequest{FileIDs: fields["file_ids"], KBIDs: fields["kb_ids"], RemoveKBIDs: fields["remove_kb_ids"]}
	if req.FileIDs == nil || req.KBIDs == nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid conversion request.")
		return
	}
	if err := h.file2DocumentService.LinkToDatasets(c.Request.Context(), user.ID, req, mode); err != nil {
		code := common.CodeServerError
		message := "Unable to complete file conversion."
		if errors.Is(err, service.ErrLinkArgument) {
			code = common.CodeArgumentError
			message = err.Error()
		} else if errors.Is(err, service.ErrLinkUnavailable) || errors.Is(err, docsvc.ErrDocumentDeleteForbidden) {
			code = common.CodeDataError
			message = service.ErrLinkUnavailable.Error()
		}
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	common.SuccessWithData(c, true, "success")
}

// ListFiles list files (endpoint at /api/v1/files matching Python /files)
// @Summary List Files
// @Description Get list of files under a folder with filtering, pagination and sorting (matches Python /files endpoint)
// @Tags file
// @Accept json
// @Produce json
// @Param parent_id query string false "parent folder ID (empty means root folder)"
// @Param keywords query string false "search keywords (case-insensitive)"
// @Param page query int false "page number (default: 1, min: 1)"
// @Param page_size query int false "items per page (default: 30, min: 1, max: 100)"
// @Param orderby query string false "order by field (default: create_time)"
// @Param desc query bool false "descending order (default: true)"
// @Success 200 {object} service.ListFilesResponse
// @Router /api/v1/files [get]
func (h *FileHandler) ListFiles(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	parentID := c.Query("parent_id")
	keywords := c.Query("keywords")

	page, pageSize, err := common.ParsePagination(c.Request.URL.Query())
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeParamError, nil, err.Error())
		return
	}
	orderby := c.DefaultQuery("orderby", "create_time")
	desc := true
	if descStr := c.Query("desc"); descStr != "" {
		desc = descStr != "false"
	}

	result, err := h.fileService.ListFiles(c.Request.Context(), userID, parentID, page, pageSize, orderby, desc, keywords)
	if err != nil {
		if errors.Is(err, dao.ErrSkillManagedFile) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "Not found")
			return
		}
		jsonInternalError(c, err)
		return
	}

	common.SuccessWithData(c, result, common.CodeSuccess.Message())
}

// GetRootFolder gets root folder for current user
// @Summary Get Root Folder
// @Description Get or create root folder for the current user
// @Tags file
// @Accept json
// @Produce json
// @Success 200 {object} map[string]interface{}
// @Router /v1/file/root_folder [get]
func (h *FileHandler) GetRootFolder(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	// Get root folder
	rootFolder, err := h.fileService.GetRootFolder(c.Request.Context(), userID)
	if err != nil {
		jsonInternalError(c, err)
		return
	}

	common.SuccessWithData(c, gin.H{"root_folder": rootFolder}, common.CodeSuccess.Message())
}

func respondFileAncestryError(c *gin.Context, err error) {
	if errors.Is(err, dao.ErrSkillManagedFile) {
		common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "Not found")
		return
	}
	if errors.Is(err, service.ErrFileNoAuthorization) {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, service.ErrFileNoAuthorization.Error())
		return
	}
	jsonInternalError(c, err)
}

// GetParentFolder gets parent folder of a file
// @Summary Get Parent Folder
// @Description Get parent folder of a file by file ID
// @Tags file
// @Accept json
// @Produce json
// @Param file_id query string true "file ID"
// @Success 200 {object} map[string]interface{}
// @Router /v1/file/parent_folder [get]
func (h *FileHandler) GetParentFolder(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	fileID := c.Param("id")
	queryID := c.Query("file_id")
	if fileID != "" && queryID != "" && fileID != queryID {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "file_id conflicts with path id")
		return
	}
	if fileID == "" {
		fileID = queryID
	}
	if fileID == "" {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "file_id is required")
		return
	}

	// Get parent folder with permission check
	parentFolder, err := h.fileService.GetParentFolder(c.Request.Context(), userID, fileID)
	if err != nil {
		respondFileAncestryError(c, err)
		return
	}

	common.SuccessWithData(c, gin.H{"parent_folder": parentFolder}, common.CodeSuccess.Message())
}

// GetAllParentFolders gets all parent folders in path
// @Summary Get All Parent Folders
// @Description Get all parent folders in path from file to root
// @Tags file
// @Accept json
// @Produce json
// @Param file_id query string true "file ID"
// @Success 200 {object} map[string]interface{}
// @Router /v1/file/all_parent_folder [get]
func (h *FileHandler) GetAllParentFolders(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	// Get file_id from query
	fileID := c.Query("file_id")
	if fileID == "" {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "file_id is required")
		return
	}

	// Get all parent folders with permission check
	parentFolders, err := h.fileService.GetAllParentFolders(c.Request.Context(), userID, fileID)
	if err != nil {
		respondFileAncestryError(c, err)
		return
	}

	common.SuccessWithData(c, gin.H{"parent_folders": parentFolders}, common.CodeSuccess.Message())
}

// GetFileAncestors gets all ancestor folders of a file (matches Python /files/<file_id>/ancestors)
// @Summary Get File Ancestors
// @Description Get all ancestor folders in path from file to root
// @Tags file
// @Accept json
// @Produce json
// @Param id path string true "file ID"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/files/{id}/ancestors [get]
func (h *FileHandler) GetFileAncestors(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	fileID := c.Param("id")
	if fileID == "" {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "file id is required")
		return
	}

	// Get all parent folders with permission check
	parentFolders, err := h.fileService.GetAllParentFolders(c.Request.Context(), userID, fileID)
	if err != nil {
		respondFileAncestryError(c, err)
		return
	}

	common.SuccessWithData(c, gin.H{"parent_folders": parentFolders}, common.CodeSuccess.Message())
}

type CreateFolderRequest struct {
	Name     string `json:"name" binding:"required"`
	ParentID string `json:"parent_id"`
	Type     string `json:"type"`
}

// UploadFile handles file upload and folder creation
// @Summary Upload Files or Create Folder
// @Description Upload files or create a folder based on content type
// @Tags file
// @Accept multipart/form-data, application/json
// @Produce json
// @Param parent_id query string false "parent folder ID (for multipart/form-data)"
// @Param file formData file false "file to upload (for multipart/form-data)"
// @Success 200 {object} map[string]interface{}
// @Failure 400 {object} map[string]interface{}
// @Router /v1/files [post]
func (h *FileHandler) UploadFile(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	userID := user.ID

	contentType := c.ContentType()

	if strings.EqualFold(contentType, "multipart/form-data") {
		limit := filesvc.DeploymentUploadMaxBytes()
		tooLarge := func() {
			common.ResponseWithHttpCodeData(c, http.StatusRequestEntityTooLarge, common.CodeBadRequest, nil, "Request exceeds deployment upload limit.")
		}
		if c.Request.ContentLength > limit {
			tooLarge()
			return
		}
		c.Request.Body = http.MaxBytesReader(c.Writer, c.Request.Body, limit)
		err := c.Request.ParseMultipartForm(32 << 20)
		if c.Request.MultipartForm != nil {
			defer c.Request.MultipartForm.RemoveAll()
		}
		if err == nil {
			// Multipart parsing may stop at the final boundary before an epilogue.
			_, err = io.Copy(io.Discard, c.Request.Body)
		}
		if err != nil {
			var overflow *http.MaxBytesError
			if errors.As(err, &overflow) {
				tooLarge()
			} else {
				common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Failed to parse multipart form.")
			}
			return
		}

		form := c.Request.MultipartForm
		if form == nil {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "No file part!")
			return
		}
		parentID := c.PostForm("parent_id")
		if parentID == "" {
			rootFolder, err := h.fileService.GetRootFolder(c.Request.Context(), userID)
			if err != nil {
				jsonInternalError(c, err)
				return
			}
			parentID = rootFolder["id"].(string)
		}

		files := form.File["file"]
		if len(files) == 0 {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "No file selected!")
			return
		}

		for _, fileHeader := range files {
			// net/multipart normalizes Filename with filepath.Base; retain the raw
			// filename parameter so the documented directory upload is not flattened.
			if _, params, parseErr := mime.ParseMediaType(fileHeader.Header.Get("Content-Disposition")); parseErr == nil && params["filename"] != "" {
				fileHeader.Filename = params["filename"]
			}
			if err := service.ValidateSkillUploadPath(fileHeader.Filename); err != nil {
				common.ErrorWithCode(c, common.CodeBadRequest, err.Error())
				return
			}
			if fileHeader.Filename == "" {
				common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "No file selected!")
				return
			}
		}

		result, err := h.fileService.UploadFile(c.Request.Context(), userID, parentID, files, limit)
		if err != nil {
			if errors.Is(err, dao.ErrSkillManagedFile) {
				common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "Not found")
				return
			}
			common.ErrorWithCode(c, common.CodeBadRequest, err.Error())
			return
		}

		common.SuccessWithData(c, result, common.CodeSuccess.Message())
		return
	}

	if strings.Contains(contentType, "application/json") {
		var req CreateFolderRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			common.ErrorWithCode(c, common.CodeBadRequest, err.Error())
			return
		}

		parentID := req.ParentID
		if parentID == "" {
			rootFolder, err := h.fileService.GetRootFolder(c.Request.Context(), userID)
			if err != nil {
				jsonInternalError(c, err)
				return
			}
			parentID = rootFolder["id"].(string)
		}

		result, err := h.fileService.CreateFolder(c.Request.Context(), userID, req.Name, parentID, req.Type)
		if err != nil {
			if errors.Is(err, dao.ErrSkillManagedFile) {
				common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "Not found")
				return
			}
			common.ErrorWithCode(c, common.CodeBadRequest, err.Error())
			return
		}

		common.SuccessWithData(c, result, common.CodeSuccess.Message())
		return
	}

	common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Unsupported content type")
}

type DeleteFileRequest struct {
	IDs     []string `json:"ids"`
	FileIDs []string `json:"file_ids"`
}

// DeleteFiles deletes files
// @Summary Delete Files
// @Description Delete files by IDs
// @Tags file
// @Accept json
// @Produce json
// @Param ids body DeleteFileRequest true "file IDs to delete"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/files [delete]
func (h *FileHandler) DeleteFiles(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	var req DeleteFileRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ErrorWithCode(c, common.CodeBadRequest, err.Error())
		return
	}

	if len(req.IDs) > 0 && len(req.FileIDs) > 0 {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Use only file_ids or ids")
		return
	}
	if len(req.FileIDs) > 0 {
		req.IDs = req.FileIDs
	}
	if len(req.IDs) == 0 {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "file_ids required")
		return
	}
	success, message := h.fileService.DeleteFiles(c.Request.Context(), user.ID, req.IDs)
	if !success {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, message)
		return
	}

	common.SuccessWithData(c, true, common.CodeSuccess.Message())
}

// MoveFileRequest represents the request body for move files operation
type MoveFileRequest struct {
	SrcFileIDs []string `json:"src_file_ids" binding:"required,min=1"`
	DestFileID string   `json:"dest_file_id"`
	NewName    string   `json:"new_name" binding:"max=255"`
}

// MoveFiles moves and/or renames files
// @Summary Move Files
// @Description Move and/or rename files. Follows Linux mv semantics:
//   - dest_file_id only: move files to a new folder (names unchanged)
//   - new_name only: rename a single file in place (no storage operation)
//   - both: move and rename simultaneously
//
// @Tags file
// @Accept json
// @Produce json
// @Param body body MoveFileRequest true "Move file request"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/files/move [post]
func (h *FileHandler) MoveFiles(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	var req MoveFileRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ErrorWithCode(c, common.CodeBadRequest, err.Error())
		return
	}

	// Validate: at least one of dest_file_id or new_name must be provided
	if req.DestFileID == "" && req.NewName == "" {
		common.ResponseWithCodeData(c, common.CodeParamError, nil, "At least one of dest_file_id or new_name must be provided")
		return
	}

	// Validate: new_name can only be used with a single file
	if req.NewName != "" && len(req.SrcFileIDs) > 1 {
		common.ResponseWithCodeData(c, common.CodeParamError, nil, "new_name can only be used with a single file")
		return
	}

	success, message := h.fileService.MoveFiles(c.Request.Context(), user.ID, req.SrcFileIDs, req.DestFileID, req.NewName)
	if !success {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, message)
		return
	}

	common.SuccessWithData(c, true, common.CodeSuccess.Message())
}

// Download handles file download
// @Summary Download File
// @Description Download a file by ID
// @Tags file
// @Accept json
// @Produce octet-stream
// @Param file_id path string true "file ID"
// @Success 200 {file} binary "File stream"
// @Router /api/v1/files/{file_id} [get]
func (h *FileHandler) Download(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	fileID := c.Param("id")
	if fileID == "" {
		common.ResponseWithCodeData(c, common.CodeParamError, nil, "id is required")
		return
	}

	// Get file metadata and check permission
	file, err := h.fileService.GetFileContent(c.Request.Context(), userID, fileID)
	if err != nil {
		if errors.Is(err, dao.ErrSkillManagedFile) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "Not found")
			return
		}
		common.ResponseWithCodeData(c, common.CodeUnauthorized, nil, err.Error())
		return
	}

	if handled, data, readErr := service.ReadSkillCoreFile(file); handled {
		if readErr != nil {
			common.ResponseWithCodeData(c, common.CodeOperatingError, nil, "File unavailable")
			return
		}
		c.Header("Content-Disposition", "attachment; filename*=UTF-8''"+url.PathEscape(file.Name))
		c.Data(http.StatusOK, "application/octet-stream", data)
		return
	}
	// Get storage
	storageImpl := storage.GetStorageFactory().GetStorage()
	if storageImpl == nil {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "storage not initialized")
		return
	}

	// Try to get file blob from primary location (parent_id, location)
	var blob []byte
	var getErr error
	if file.Location != nil && *file.Location != "" {
		blob, getErr = storageImpl.Get(c.Request.Context(), file.ParentID, *file.Location)
	}

	// If blob is empty, try fallback via file2document
	if len(blob) == 0 {
		storageAddr, err := h.fileService.GetStorageAddress(c.Request.Context(), fileID)
		if err != nil {
			if errors.Is(err, dao.ErrSkillManagedFile) {
				common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "Not found")
				return
			}
			jsonInternalError(c, err)
			return
		}
		blob, getErr = storageImpl.Get(c.Request.Context(), storageAddr.Bucket, storageAddr.Name)
	}

	// Check if we got valid data
	if len(blob) == 0 {
		if getErr == nil {
			getErr = errors.New("empty file blob")
		}
		jsonInternalError(c, getErr)
		return
	}

	// Extract file extension
	ext := utility.GetFileExtension(file.Name)

	// Determine content type based on extension and file type
	contentType := utility.GetContentType(ext, file.Type)

	// Set response headers
	if contentType != "" {
		c.Header("Content-Type", contentType)
	}
	if utility.ShouldForceAttachment(ext, contentType) {
		c.Header("X-Content-Type-Options", "nosniff")
		encodedName := url.QueryEscape(file.Name)
		c.Header("Content-Disposition", "attachment; filename*=UTF-8''"+encodedName)
	}

	// Send file data
	c.Data(http.StatusOK, contentType, blob)
}
