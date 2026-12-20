package httputil

import (
	"errors"

	"multirag/internal/common"
	"multirag/internal/service"
)

func IngestionTaskErrorCode(err error) common.ErrorCode {
	var transitionErr *service.InvalidTaskTransitionError
	if errors.As(err, &transitionErr) {
		return common.CodeConflict
	}
	var conflictErr *service.TaskStatusConflictError
	if errors.As(err, &conflictErr) || errors.Is(err, common.ErrTaskStateConflict) {
		return common.CodeConflict
	}
	if errors.Is(err, common.ErrTaskNotFound) {
		return common.CodeNotFound
	}
	return common.CodeExceptionError
}
