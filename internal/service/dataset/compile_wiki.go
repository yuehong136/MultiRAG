package dataset

import (
	"context"
	"errors"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/ingestion/knowledge_compile"
	coresvc "multirag/internal/service"
	docsvc "multirag/internal/service/document"
)

func wikiError(err error) (common.ErrorCode, error) {
	switch {
	case err == nil:
		return common.CodeSuccess, nil
	case errors.Is(err, docsvc.ErrDocumentDeleteForbidden), errors.Is(err, knowledgecompile.ErrWikiAccess), errors.Is(err, gorm.ErrRecordNotFound):
		return common.CodeForbidden, coresvc.ErrDatasetAccessDenied
	case errors.Is(err, knowledgecompile.ErrWikiSelection), errors.Is(err, knowledgecompile.ErrWikiBusy), errors.Is(err, knowledgecompile.ErrPublicationChanged):
		return common.CodeDataError, err
	default:
		return common.CodeServerError, errors.New("Wiki compilation operation failed")
	}
}

func (s *DatasetService) runWiki(ctx context.Context, user, dataset string) (map[string]any, common.ErrorCode, error) {
	var event *knowledgecompile.Event
	var id string
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		kb, err := docsvc.AuthorizeDocumentDelete(tx, dataset, user, true)
		if err != nil {
			return err
		}
		id, event, err = knowledgecompile.QueueWiki(ctx, tx, kb, user)
		return err
	})
	if err != nil {
		code, public := wikiError(err)
		return nil, code, public
	}
	knowledgecompile.Notify(ctx, event)
	return map[string]any{"task_id": id}, common.CodeSuccess, nil
}

func (s *DatasetService) traceWiki(ctx context.Context, user, dataset string) (*entity.Task, common.ErrorCode, error) {
	kb, err := s.kbDAO.GetReadableByID(ctx, dao.DB, dataset, user)
	if err != nil {
		code, public := wikiError(err)
		return nil, code, public
	}
	task, err := knowledgecompile.TraceWiki(dao.DB.WithContext(ctx), kb)
	code, public := wikiError(err)
	return task, code, public
}

func (s *DatasetService) deleteWiki(ctx context.Context, user, dataset string, wipe bool, expected string, store engine.DocEngine) (common.ErrorCode, error) {
	kb, err := s.kbDAO.GetReadableByID(ctx, dao.DB, dataset, user)
	if err != nil {
		return wikiError(err)
	}
	return wikiError(knowledgecompile.CancelWiki(ctx, dao.DB, store, kb, user, expected, wipe))
}
