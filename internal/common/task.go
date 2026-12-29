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

package common

import "errors"

var (
	ErrTaskNotFound      = errors.New("ingestion task not found")
	ErrTaskStateConflict = errors.New("ingestion task state conflict")
)

const (
	TaskTypeMemory         = "memory"
	TaskTypeIngestionTask  = "ingestion_task"
	IngestionTaskSubject   = "tasks.MULTIRAG"
	IngestionTaskCreated   = "CREATED"
	IngestionTaskRunning   = "RUNNING"
	IngestionTaskCompleted = "COMPLETED"
	IngestionTaskFailed    = "FAILED"
	IngestionTaskStopped   = "STOPPED"
	IngestionTaskStopping  = "STOPPING"
)

type TaskMessage struct {
	AttemptID       string `json:"attempt_id,omitempty"`
	DatasetCommitID string `json:"dataset_commit_id,omitempty"`
	TaskID          string `json:"task_id" binding:"required"`
	TaskType        string `json:"task_type" binding:"required"`
}

type TaskHandle interface {
	GetMessage() TaskMessage
	Ack() error
	Nack() error

	// InProgress resets the AckWait timer without acknowledging the message,
	// signalling the broker that the worker is still processing. Call
	// periodically during long tasks to avoid in-flight redelivery.
	InProgress() error
}

// CompilationMessage carries a dataset wake-up rather than an ingestion task.
// Its body is validated against the committed SQL revision by the consumer.
type CompilationMessage interface {
	Subject() string
	Data() []byte
	Ack() error
	Nack() error
	InProgress() error
	Term() error
}
