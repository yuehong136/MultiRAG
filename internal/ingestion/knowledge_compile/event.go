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

// Package knowledgecompile publishes dataset-level products from committed
// document snapshots. A broker message is only a hint to check the SQL queue.
package knowledgecompile

import (
	"context"
	"encoding/json"
	"errors"
	"strings"

	"multirag/internal/common"
	"multirag/internal/engine"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
)

const (
	SubjectCompleted = "knowledge.compile.events.completed"
	SubjectDeleted   = "knowledge.compile.events.deleted"
	EventCompleted   = "doc_completed"
	EventDeleted     = "doc_deleted"
)

type Event struct {
	TenantID  string `json:"tenant_id"`
	DatasetID string `json:"dataset_id"`
	DocID     string `json:"doc_id"`
	EventType string `json:"event_type"`
	Seq       int64  `json:"seq"`
	Timestamp int64  `json:"ts"`
}

func (e Event) Subject() string {
	switch e.EventType {
	case EventDeleted:
		return SubjectDeleted
	case EventCompleted:
		return SubjectCompleted
	}
	return ""
}

func (e Event) valid() bool {
	for _, id := range []string{e.TenantID, e.DatasetID, e.DocID} {
		if len(id) == 0 || len(id) > 32 || strings.TrimSpace(id) != id || strings.ContainsRune(id, 0) {
			return false
		}
	}
	return e.Subject() != "" && e.Seq > 0 && e.Timestamp > 0
}

func ParseEvent(subject string, payload []byte) (Event, error) {
	var e Event
	if len(payload) > 4096 || json.Unmarshal(payload, &e) != nil || !e.valid() || subject != e.Subject() {
		return Event{}, errors.New("invalid compilation event")
	}
	return e, nil
}

func (e Event) Publish(ctx context.Context, q engine.CompilationQueue) error {
	if q == nil || !e.valid() {
		return errors.New("missing compilation queue or event")
	}
	data, err := json.Marshal(e)
	if err != nil {
		return err
	}
	return q.PublishCompilation(ctx, e.Subject(), kc.StableRowID(string(data)), data)
}

// Notify runs only after commit. A lost wake-up is retried from the durable
// queue by the sweeper and must not turn a committed task into a failed one.
func Notify(ctx context.Context, e *Event) {
	if e == nil {
		return
	}
	q, _ := engine.GetMessageQueueEngine().(engine.CompilationQueue)
	if err := e.Publish(ctx, q); err != nil {
		common.Warn("Compilation notification deferred to the durable queue")
	}
}
