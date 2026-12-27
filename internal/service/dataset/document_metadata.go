package dataset

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"time"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

type DocumentMetadataConfigRequest struct {
	Metadata json.RawMessage `json:"metadata"`
}

// UpdateDocumentMetadataConfig replaces the full template while preserving the
// latest other parser fields under the same document lock as parser updates.
func (s *DatasetService) UpdateDocumentMetadataConfig(ctx context.Context, userID, datasetID, documentID string, req DocumentMetadataConfigRequest) (map[string]any, common.ErrorCode, error) {
	if userID == "" {
		return nil, common.CodeAuthenticationError, errors.New("No authorization.")
	}
	id, err := coresvc.NormalizeDatasetID(strings.TrimSpace(datasetID))
	if err != nil || strings.TrimSpace(documentID) == "" {
		return nil, common.CodeArgumentError, errors.New("Invalid dataset or document ID.")
	}
	metadata, err := coresvc.ValidateMetadataFields(req.Metadata, true)
	if err != nil {
		return nil, common.CodeArgumentError, err
	}
	var result map[string]any
	code := common.CodeServerError
	err = dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		access, err := datasetForSettings(tx, id, userID, true)
		if err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				code = common.CodeForbidden
			}
			return err
		}
		var user entity.User
		if err := tx.Select("id").Where("id = ? AND status = ? AND is_active = ?", userID, "1", true).Take(&user).Error; err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				code = common.CodeForbidden
			}
			return err
		}
		kb := &access.kb
		doc, err := s.documentDAO.GetByDocumentIDAndDatasetID(ctx, tx.Where("status = ?", "1"), documentID, kb.ID)
		if err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				code = common.CodeNotFound
			}
			return err
		}
		doc.ParserConfig["metadata"] = metadata
		now := time.Now()
		stamp := now.UnixMilli()
		if doc.UpdateTime != nil && stamp <= *doc.UpdateTime {
			stamp = *doc.UpdateTime + 1
		}
		write := tx.Model(&entity.Document{}).Where("id = ? AND kb_id = ? AND status = ?", doc.ID, kb.ID, "1").Updates(map[string]any{"parser_config": doc.ParserConfig, "update_time": stamp, "update_date": now})
		if write.Error != nil {
			return write.Error
		}
		if write.RowsAffected != 1 {
			return errors.New("document update unavailable")
		}
		// Read back inside the transaction: a failed projection cannot commit an
		// unreported write. The DAO preserves numbers on this read too.
		doc, err = s.documentDAO.GetByDocumentIDAndDatasetID(ctx, tx.Where("status = ?", "1"), documentID, kb.ID)
		if err != nil {
			return err
		}
		result = coresvc.MapDocumentListItem(&entity.DocumentListItem{Document: *doc})
		return nil
	})
	if err != nil {
		switch code {
		case common.CodeForbidden:
			return nil, code, coresvc.ErrDatasetAccessDenied
		case common.CodeNotFound:
			return nil, code, errors.New("Document not found in dataset.")
		default:
			return nil, common.CodeServerError, errors.New("Unable to update document metadata configuration.")
		}
	}
	return result, common.CodeSuccess, nil
}
