package service

import (
	"fmt"
	"multirag/internal/common"
	"multirag/internal/ingestion/pipeline"
	app "multirag/internal/service"
	"sync"
)

// Pipeline branches finish concurrently. Serialize progress writes for this
// attempt so a slow branch cannot overwrite a more recent observation.
type progressSink struct {
	mu        sync.Mutex
	svc       *app.IngestionTaskService
	attemptID string
	total     int
}

func newProgressSink(svc *app.IngestionTaskService, attemptID string) *progressSink {
	return &progressSink{svc: svc, attemptID: attemptID}
}
func (s *progressSink) OnComponentTotal(taskID string, total int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.total = total
	if err := s.svc.UpdateComponentTotal(taskID, s.attemptID, total); err != nil {
		common.Error(fmt.Sprintf("update component count for task %s", taskID), err)
	}
}
func (s *progressSink) OnComponentProgress(ev pipeline.ProgressEvent) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := s.svc.RecordComponentProgress(ev.TaskID, ev.DocumentID, s.attemptID, s.total, ev.ComponentIndex, ev.Component, ev.Phase, ev.Message); err != nil {
		common.Error(fmt.Sprintf("record progress for task %s", ev.TaskID), err)
	}
}
