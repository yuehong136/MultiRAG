package handler

import (
	"errors"
	"fmt"
	"testing"

	"multirag/internal/common"
	"multirag/internal/service"
)

func TestIngestionTaskErrorCode(t *testing.T) {
	testCases := []struct {
		name string
		err  error
		want common.ErrorCode
	}{
		{
			name: "invalid transition",
			err:  &service.InvalidTaskTransitionError{TaskID: "task-1", From: common.IngestionTaskCreated, To: common.IngestionTaskCompleted},
			want: common.CodeConflict,
		},
		{
			name: "status conflict",
			err:  &service.TaskStatusConflictError{TaskID: "task-1", ExpectedFrom: common.IngestionTaskCreated, AttemptedTo: common.IngestionTaskRunning, ActualCurrent: common.IngestionTaskStopping},
			want: common.CodeConflict,
		},
		{
			name: "task not found",
			err:  common.ErrTaskNotFound,
			want: common.CodeNotFound,
		},
		{
			name: "state conflict", err: common.ErrTaskStateConflict, want: common.CodeConflict,
		}, {
			name: "fallback",
			err:  errors.New("unavailable"),
			want: common.CodeExceptionError,
		},
	}

	for _, tc := range testCases {
		if got := IngestionTaskErrorCode(fmt.Errorf("task operation: %w", tc.err)); got != tc.want {
			t.Fatalf("%s (wrapped): got %d, want %d", tc.name, got, tc.want)
		}
		if got := IngestionTaskErrorCode(tc.err); got != tc.want {
			t.Fatalf("%s: got %d, want %d", tc.name, got, tc.want)
		}
	}
}
