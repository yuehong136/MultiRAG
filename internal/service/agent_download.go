package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"time"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/storage"
)

// ErrAgentFileUnavailable does not disclose whether an upload belongs to another user.
var ErrAgentFileUnavailable = errors.New("attachment is missing or unavailable to this user")

var runtimeUploadID = regexp.MustCompile(`^[0-9a-f]{32}$`)

// DownloadAgentFile restores server-written authority from the caller's namespace.
// A request can name an upload ID, never an object location or another owner.
func (s *AttachmentService) DownloadAgentFile(ctx context.Context, userID, fileID string) ([]byte, error) {
	return downloadAgentFile(ctx, userID, fileID, storage.ForRuntimeUploads(storage.GetStorageFactory().GetStorage()))
}

func downloadAgentFile(ctx context.Context, userID, fileID string, store storage.Storage) ([]byte, error) {
	_, data, err := readAgentUpload(ctx, userID, fileID, store)
	return data, err
}

func readAgentUpload(ctx context.Context, userID, fileID string, store storage.Storage) (AgentUploadDescriptor, []byte, error) {
	var metadata AgentUploadDescriptor
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	if err := ctx.Err(); err != nil {
		return metadata, nil, err
	}
	if userID == "" || !runtimeUploadID.MatchString(fileID) {
		return metadata, nil, ErrAgentFileUnavailable
	}
	checker, ok := store.(AgentUploadObjectChecker)
	if !ok || store == nil {
		return metadata, nil, fmt.Errorf("runtime upload storage is unavailable")
	}
	reader, ok := store.(storage.ContextReader)
	if !ok {
		return metadata, nil, fmt.Errorf("runtime upload storage cannot read with cancellation")
	}
	bucket := userID + "-downloads"
	for _, key := range []string{fileID + ".upload.json", fileID} {
		exists, err := checker.ObjectExistsContext(ctx, bucket, key)
		if err != nil {
			return metadata, nil, fmt.Errorf("check runtime upload: %w", err)
		}
		if !exists {
			return metadata, nil, ErrAgentFileUnavailable
		}
	}
	raw, err := reader.GetContext(ctx, bucket, fileID+".upload.json")
	if errors.Is(err, storage.ErrNotFound) {
		return metadata, nil, ErrAgentFileUnavailable
	}
	if err != nil {
		return metadata, nil, fmt.Errorf("read runtime upload descriptor: %w", err)
	}
	// Pointer fields distinguish missing metadata from legitimate zero values.
	var descriptor struct {
		ID        string   `json:"id"`
		CreatedBy string   `json:"created_by"`
		Name      *string  `json:"name"`
		MIMEType  *string  `json:"mime_type"`
		Extension *string  `json:"extension"`
		Size      *int64   `json:"size"`
		CreatedAt *float64 `json:"created_at"`
		Preview   any      `json:"preview_url"`
	}
	if err := json.Unmarshal(raw, &descriptor); err != nil || descriptor.ID != fileID || descriptor.CreatedBy != userID || descriptor.Name == nil || descriptor.MIMEType == nil || descriptor.Extension == nil || descriptor.Size == nil || *descriptor.Size < 0 || descriptor.CreatedAt == nil || descriptor.Preview != nil {
		return metadata, nil, ErrAgentFileUnavailable
	}
	if err := ctx.Err(); err != nil {
		return metadata, nil, err
	}
	blob, err := reader.GetContext(ctx, bucket, fileID)
	if errors.Is(err, storage.ErrNotFound) || errors.Is(err, storage.ErrBucketNotFound) {
		return metadata, nil, ErrAgentFileUnavailable
	}
	if err != nil {
		return metadata, nil, fmt.Errorf("read runtime upload: %w", err)
	}
	if int64(len(blob)) != *descriptor.Size {
		return metadata, nil, fmt.Errorf("runtime upload size does not match its descriptor")
	}
	if err := ctx.Err(); err != nil {
		return metadata, nil, err
	}
	metadata = AgentUploadDescriptor{ID: descriptor.ID, Name: *descriptor.Name, CreatedBy: descriptor.CreatedBy, MIMEType: *descriptor.MIMEType, Size: *descriptor.Size, CreatedAt: *descriptor.CreatedAt, Extension: *descriptor.Extension}
	return metadata, blob, nil
}

// DownloadAttachment reads a generated file in the authenticated caller's
// namespace. These objects have no upload descriptor or "-downloads" suffix.
func (s *AttachmentService) DownloadAttachment(ctx context.Context, userID, id string) ([]byte, error) {
	if userID == "" || !runtimeUploadID.MatchString(id) {
		return nil, ErrAgentFileUnavailable
	}
	store := storage.ForRuntimeUploads(storage.GetStorageFactory().GetStorage())
	reader, ok := store.(storage.ContextReader)
	if !ok {
		return nil, fmt.Errorf("attachment storage unavailable")
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	blob, err := reader.GetContext(ctx, userID, id)
	if errors.Is(err, storage.ErrNotFound) || errors.Is(err, storage.ErrBucketNotFound) || (err == nil && blob == nil) {
		return nil, ErrAgentFileUnavailable
	}
	return blob, err
}

// DownloadSharedAttachment authorizes the session before any object lookup.
// Only the server can mark a document shared after checking its generation.
func (s *AttachmentService) DownloadSharedAttachment(ctx context.Context, owner, agentID, sessionID, id string) ([]byte, error) {
	if owner == "" || agentID == "" || sessionID == "" || !runtimeUploadID.MatchString(id) {
		return nil, ErrAgentFileUnavailable
	}
	pattern, err := json.Marshal([]map[string]any{{"role": "assistant", "downloads": []map[string]any{{"doc_id": id, "shared": true}}}})
	if err != nil {
		return nil, err
	}
	db := dao.DB.WithContext(ctx)
	var count int64
	owned := db.Model(&entity.UserCanvas{}).Select("id").Where("id = ? AND user_id = ?", agentID, owner)
	err = db.Model(&entity.API4Conversation{}).
		Where("id = ? AND dialog_id IN (?) AND source = ?", sessionID, owned, "agent").
		Where("message @> ?::jsonb", string(pattern)).
		Count(&count).Error
	if err != nil {
		return nil, err
	}
	if count != 1 {
		return nil, ErrAgentFileUnavailable
	}
	return s.DownloadAttachment(ctx, owner, id)
}
