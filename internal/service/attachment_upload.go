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
	"errors"
	"fmt"
	"io"
	"mime/multipart"
	"path/filepath"
	"strings"
	"time"

	"multirag/internal/storage"
	"multirag/internal/utility"
)

var (
	assertURLSafe    = utility.AssertURLSafe
	pinnedHTTPClient = utility.PinnedHTTPClient
)

// UploadInfos validates the whole batch before publishing its runtime descriptors.
func (s *AttachmentService) UploadInfos(ctx context.Context, userID string, files []*multipart.FileHeader) ([]AgentUploadDescriptor, error) {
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
		name, media, data := NormalizeUploadInfoContent(file.Filename, file.Header.Get("Content-Type"), data)
		if err := s.checkUploadInfoHealth(ctx, userID, name); err != nil {
			return nil, err
		}
		prepared = append(prepared, preparedAgentUpload{content: data, descriptor: s.toUploadInfoResponse(userID, name, media, data)})
	}
	return s.storeUploadInfoBlob(ctx, userID, prepared)
}

func (s *AttachmentService) toUploadInfoResponse(userID, name, media string, data []byte) AgentUploadDescriptor {
	return AgentUploadDescriptor{Name: name, Size: int64(len(data)), MIMEType: media, Extension: strings.TrimPrefix(strings.ToLower(filepath.Ext(name)), "."), CreatedBy: userID, CreatedAt: float64(time.Now().UnixMilli()) / 1000}
}

func (s *AttachmentService) storeUploadInfoBlob(ctx context.Context, userID string, prepared []preparedAgentUpload) ([]AgentUploadDescriptor, error) {
	store := storage.ForRuntimeUploads(storage.GetStorageFactory().GetStorage())
	checker, ok := store.(AgentUploadObjectChecker)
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
