package service

import (
	"errors"
	"testing"

	"multirag/internal/common"
)

func TestValidateTransitionAllowsExpectedEdges(t *testing.T) {
	testCases := []struct {
		from string
		to   string
	}{
		{from: common.IngestionTaskCreated, to: common.IngestionTaskRunning},
		{from: common.IngestionTaskCreated, to: common.IngestionTaskStopped},
		{from: common.IngestionTaskRunning, to: common.IngestionTaskStopping},
		{from: common.IngestionTaskRunning, to: common.IngestionTaskCompleted},
		{from: common.IngestionTaskRunning, to: common.IngestionTaskFailed},
		{from: common.IngestionTaskStopping, to: common.IngestionTaskStopped},
		{from: common.IngestionTaskFailed, to: common.IngestionTaskCreated},
		{from: common.IngestionTaskStopped, to: common.IngestionTaskCreated},
	}

	for _, tc := range testCases {
		if err := validateTransition(tc.from, tc.to); err != nil {
			t.Fatalf("validateTransition(%q, %q) failed: %v", tc.from, tc.to, err)
		}
	}
}

func TestValidateTransitionRejectsInvalidEdge(t *testing.T) {
	err := validateTransition(common.IngestionTaskCreated, common.IngestionTaskCompleted)
	if err == nil {
		t.Fatal("expected invalid transition to be rejected")
	}
	var transitionErr *InvalidTaskTransitionError
	if !errors.As(err, &transitionErr) {
		t.Fatalf("expected InvalidTaskTransitionError, got %T", err)
	}
	if transitionErr.TaskID != "" || transitionErr.From != common.IngestionTaskCreated || transitionErr.To != common.IngestionTaskCompleted {
		t.Fatalf("unexpected transition error: %+v", transitionErr)
	}
}

func TestTaskStatusConflictErrorSupportsErrorsAs(t *testing.T) {
	err := &TaskStatusConflictError{TaskID: "task-1", ExpectedFrom: common.IngestionTaskCreated, AttemptedTo: common.IngestionTaskRunning, ActualCurrent: common.IngestionTaskStopping}
	var conflictErr *TaskStatusConflictError
	if !errors.As(err, &conflictErr) {
		t.Fatalf("expected TaskStatusConflictError, got %T", err)
	}
	if conflictErr.TaskID != "task-1" || conflictErr.ExpectedFrom != common.IngestionTaskCreated || conflictErr.AttemptedTo != common.IngestionTaskRunning || conflictErr.ActualCurrent != common.IngestionTaskStopping {
		t.Fatalf("unexpected conflict error: %+v", conflictErr)
	}
}
