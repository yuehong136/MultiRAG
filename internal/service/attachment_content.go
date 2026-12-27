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
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"mime"
	"path/filepath"
	"strings"
	"unicode/utf8"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/parser/parser"
	"multirag/internal/storage"
	"multirag/internal/utility"
)

// GetFileContent gets file metadata and checks permission for download
// Matches Python's file_api_service.get_file_content function
func (s *AttachmentService) GetFileContent(ctx context.Context, uid, fileID string) (*entity.File, error) {
	if err := dao.GuardSkillFile(fileID); err != nil {
		return nil, err
	}
	file, err := s.fileDAO.GetByID(ctx, dao.DB, fileID)
	if err != nil || file == nil {
		return nil, fmt.Errorf("Document not found!")
	}
	if !s.CheckFileTeamPermission(ctx, file, uid) {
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
func (s *AttachmentService) GetStorageAddress(ctx context.Context, fileID string) (*StorageAddress, error) {
	if err := dao.GuardSkillFile(fileID); err != nil {
		return nil, err
	}
	// Get file2document mapping
	f2d, err := s.file2DocumentDAO.GetByFileID(ctx, dao.DB, fileID)
	if err != nil || len(f2d) == 0 {
		return nil, fmt.Errorf("file2document mapping not found")
	}

	// Get the file
	if f2d[0].FileID == nil {
		return nil, fmt.Errorf("file_id is nil in file2document mapping")
	}
	file, err := s.fileDAO.GetByID(ctx, dao.DB, *f2d[0].FileID)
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
	doc, err := documentDAO.GetByID(ctx, dao.DB, *f2d[0].DocumentID)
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
func (s *AttachmentService) GetFileContents(ctx context.Context, actor string, files []map[string]interface{}, raw bool) (texts, images []string, err error) {
	checked := make([]*entity.File, 0, len(files))
	for _, item := range files {
		id, ok := item["id"].(string)
		if !ok || id == "" {
			return nil, nil, fmt.Errorf("invalid attachment ID")
		}
		if _, runtime := item["mime_type"]; runtime {
			// created_at may be absent. Never treat a partial upload as
			// permission to read an ordinary file with a matching ID.
			// An upload descriptor is not an ordinary file-tree ID. Restore it
			// exclusively from the current actor's downloads namespace.
			if item["created_by"] != actor || !runtimeUploadID.MatchString(id) {
				return nil, nil, ErrAgentFileUnavailable
			}
			checked = append(checked, nil)
			continue
		}
		f, err := s.GetFileContent(ctx, actor, id)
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
			linked, err := s.GetStorageAddress(ctx, f.ID)
			if err != nil {
				return nil, nil, err
			}
			if _, err := dao.NewKnowledgebaseDAO().GetReadableByID(ctx, dao.DB, linked.Bucket, actor); err != nil {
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
			content, err := parseFileContent(ctx, f.Name, data)
			if err != nil {
				return nil, nil, err
			}
			texts = append(texts, content)
		}
	}
	return texts, images, nil
}

func parseFileContent(ctx context.Context, filename string, data []byte) (string, error) {
	kind := utility.GetFileType(filename)
	if kind == utility.FileTypeOTHER && utf8.Valid(data) {
		return string(data), nil
	}
	fp, err := parser.GetParser(kind)
	if err != nil {
		return "", err
	}
	return parsedFileContent(fp.ParseWithResult(ctx, filename, data))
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
func (s *AttachmentService) ParseAgentUploads(ctx context.Context, userID string, uploads []map[string]any, layoutRecognize string) ([]any, error) {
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
		text, err := parsedFileContent(pdf.ParseWithResult(ctx, name, data))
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
	return parsedFileContent(fp.ParseWithResult(ctx, name, data))
}
