package service

import (
	"errors"
	"testing"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"

	"github.com/glebarez/sqlite"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
)

func setupIngestionServiceDB(t *testing.T) *gorm.DB {
	t.Helper()
	db, err := gorm.Open(sqlite.Open(":memory:"), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal(err)
	}
	raw, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	raw.SetMaxOpenConns(1)
	previous := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = previous; raw.Close() })
	if err := db.AutoMigrate(&entity.IngestionTask{}, &entity.IngestionTaskLog{}, &entity.User{}); err != nil {
		t.Fatal(err)
	}
	for _, sql := range []string{
		"CREATE TABLE t_ai_knowledgebases(id text,tenant_id text,status text,created_by text,permission text)",
		"INSERT INTO t_ai_knowledgebases VALUES ('kb-1','tenant','1','user-1','me')",
		"CREATE TABLE t_ai_tenants(id text,status text)",
		"INSERT INTO t_ai_tenants VALUES('tenant','1')",
		"CREATE TABLE t_ai_user_tenants(tenant_id text,user_id text,role text,status text)",
		"INSERT INTO t_ai_user_tenants VALUES('tenant','user-1','owner','1')",
	} {
		if err := db.Exec(sql).Error; err != nil {
			t.Fatal(err)
		}
	}
	return db
}

func insertTestIngestionTask(t *testing.T, id, userID, docID, kbID string) *entity.IngestionTask {
	t.Helper()
	row := &entity.IngestionTask{ID: id, UserID: userID, DocumentID: docID, DatasetID: kbID, Status: common.IngestionTaskCreated}
	if err := dao.DB.Create(row).Error; err != nil {
		t.Fatal(err)
	}
	return row
}

func loadIngestionTask(t *testing.T, id string) *entity.IngestionTask {
	t.Helper()
	task, err := dao.NewIngestionTaskDAO().GetByID(dao.DB, id)
	if err != nil {
		t.Fatal(err)
	}
	return task
}

type recordingTaskPublisher struct {
	subject  string
	messages []common.TaskMessage
	err      error
}

func (p *recordingTaskPublisher) PublishTaskMessage(subject string, msg common.TaskMessage) error {
	p.subject = subject
	p.messages = append(p.messages, msg)
	return p.err
}

func TestIngestionTaskServiceCreateForDocumentsPublishesTaskMessages(t *testing.T) {
	setupIngestionServiceDB(t)

	publisher := &recordingTaskPublisher{}
	svc := NewIngestionTaskService()
	svc.SetTaskPublisher(publisher)

	err := svc.CreateForDocuments(dao.DB, []*entity.IngestionTask{{DocumentID: "doc-1", DatasetID: "kb-1", UserID: "user-1", Status: common.IngestionTaskCreated}})
	if err != nil {
		t.Fatal(err)
	}
	if publisher.subject != common.IngestionTaskSubject {
		t.Fatalf("subject = %q, want %q", publisher.subject, common.IngestionTaskSubject)
	}
	if len(publisher.messages) != 1 {
		t.Fatalf("expected 1 published message, got %d", len(publisher.messages))
	}
	msg := publisher.messages[0]
	if msg.TaskType != common.TaskTypeIngestionTask {
		t.Fatalf("task type = %q, want %q", msg.TaskType, common.TaskTypeIngestionTask)
	}
	task, err := dao.NewIngestionTaskDAO().GetByID(dao.DB, msg.TaskID)
	if err != nil {
		t.Fatalf("load task: %v", err)
	}
	if task.DocumentID != "doc-1" || task.DatasetID != "kb-1" || task.UserID != "user-1" {
		t.Fatalf("unexpected task: %+v", task)
	}
}

func TestIngestionTaskServiceListByUserFiltersDataset(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")
	insertTestIngestionTask(t, "task-2", "user-1", "doc-2", "kb-2")
	insertTestIngestionTask(t, "task-3", "user-2", "doc-3", "kb-1")

	svc := NewIngestionTaskService()
	datasetID := "kb-1"
	tasks, err := svc.ListByUser("user-1", &datasetID, 0, 0)
	if err != nil {
		t.Fatalf("ListByUser failed: %v", err)
	}
	if len(tasks) != 1 {
		t.Fatalf("expected 1 task, got %d", len(tasks))
	}
	if tasks[0].ID != "task-1" {
		t.Fatalf("task ID = %q, want %q", tasks[0].ID, "task-1")
	}
}

func TestIngestionTaskServiceRequestStopManyStopsOwnedTasks(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")

	userID := "user-1"
	svc := NewIngestionTaskService()
	tasks, err := svc.RequestStopMany(t.Context(), []string{"task-1"}, &userID)
	if err != nil {
		t.Fatalf("RequestStopMany failed: %v", err)
	}
	if len(tasks) != 1 {
		t.Fatalf("expected 1 task response, got %d", len(tasks))
	}
	if tasks[0].Status != common.IngestionTaskStopped {
		t.Fatalf("status = %q, want %q", tasks[0].Status, common.IngestionTaskStopped)
	}
}

func TestIngestionTaskServiceRequestStopManyRejectsOtherUsersTask(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")

	userID := "user-2"
	svc := NewIngestionTaskService()
	if _, err := svc.RequestStopMany(t.Context(), []string{"task-1"}, &userID); err == nil {
		t.Fatal("expected RequestStopMany to reject non-owner")
	}
	task, err := dao.NewIngestionTaskDAO().GetByID(dao.DB, "task-1")
	if err != nil {
		t.Fatalf("load task: %v", err)
	}
	if task.Status != common.IngestionTaskCreated {
		t.Fatalf("status = %q, want %q", task.Status, common.IngestionTaskCreated)
	}
}

func TestIngestionTaskServiceRequestStopManyAllowsAdmin(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")

	svc := NewIngestionTaskService()
	tasks, err := svc.RequestStopMany(t.Context(), []string{"task-1"}, nil)
	if err != nil {
		t.Fatalf("RequestStopMany admin failed: %v", err)
	}
	if len(tasks) != 1 {
		t.Fatalf("expected 1 task response, got %d", len(tasks))
	}
	if tasks[0].Status != common.IngestionTaskStopped {
		t.Fatalf("status = %q, want %q", tasks[0].Status, common.IngestionTaskStopped)
	}
}

func TestIngestionTaskServiceRemoveManyRemovesOwnedTasks(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")

	userID := "user-1"
	svc := NewIngestionTaskService()
	result, err := svc.RemoveMany(t.Context(), []string{"task-1"}, &userID)
	if err != nil {
		t.Fatalf("RemoveMany failed: %v", err)
	}
	if len(result) != 1 || result[0]["remove"] != "success" {
		t.Fatalf("unexpected remove result: %+v", result)
	}
	if _, err := dao.NewIngestionTaskDAO().GetByID(dao.DB, "task-1"); err == nil {
		t.Fatal("task should be removed")
	}
}

func TestIngestionTaskServiceListAllForAdminIncludesStepAndUserEmail(t *testing.T) {
	setupIngestionServiceDB(t)
	status := "1"
	if err := dao.DB.Create(&entity.User{
		ID:              "user-1",
		Email:           "user-1@test.com",
		Nickname:        "user-1",
		IsAuthenticated: true,
		IsActive:        true,
		IsAnonymous:     false,
		Status:          &status,
	}).Error; err != nil {
		t.Fatalf("insert user: %v", err)
	}
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")
	if err := dao.DB.Create(&entity.IngestionTaskLog{
		TaskID:     "task-1",
		Checkpoint: entity.JSONMap{"current_step": 3},
	}).Error; err != nil {
		t.Fatalf("insert task log: %v", err)
	}

	svc := NewIngestionTaskService()
	tasks, err := svc.ListAllForAdmin()
	if err != nil {
		t.Fatalf("ListAllForAdmin failed: %v", err)
	}
	if len(tasks) != 1 {
		t.Fatalf("expected 1 task, got %d", len(tasks))
	}
	if tasks[0]["user"] != "user-1@test.com" {
		t.Fatalf("user = %v, want user-1@test.com", tasks[0]["user"])
	}
	if tasks[0]["step"] != 3 {
		t.Fatalf("step = %v, want 3", tasks[0]["step"])
	}
}

func TestIngestionTaskServiceStartRunningTransitionsCreatedTask(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")

	svc := NewIngestionTaskService()
	task, err := svc.StartRunning(t.Context(), common.TaskMessage{TaskID: "task-1"})
	if err != nil {
		t.Fatalf("StartRunning failed: %v", err)
	}
	if task.Status != common.IngestionTaskRunning {
		t.Fatalf("status = %q, want %q", task.Status, common.IngestionTaskRunning)
	}
}

func TestIngestionTaskServiceRequestStopTransitionsCreatedTaskToStopped(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")

	svc := NewIngestionTaskService()
	task := loadIngestionTask(t, "task-1")
	err := svc.RequestStop(dao.DB, task)
	if err != nil {
		t.Fatalf("RequestStop failed: %v", err)
	}
	if task.Status != common.IngestionTaskStopped {
		t.Fatalf("status = %q, want %q", task.Status, common.IngestionTaskStopped)
	}
}

func TestIngestionTaskServiceMarkCompletedRejectsNonRunningTask(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")

	svc := NewIngestionTaskService()
	if err := svc.MarkCompleted(dao.DB, loadIngestionTask(t, "task-1")); err == nil {
		t.Fatal("expected MarkCompleted to reject non-running task")
	}
	task, err := dao.NewIngestionTaskDAO().GetByID(dao.DB, "task-1")
	if err != nil {
		t.Fatalf("load task: %v", err)
	}
	if task.Status != common.IngestionTaskCreated {
		t.Fatalf("status = %q, want %q", task.Status, common.IngestionTaskCreated)
	}
}

func TestIngestionTaskServiceMarkCompletedUpdatesTaskStatus(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")
	if err := dao.DB.Model(&entity.IngestionTask{}).Where("id = ?", "task-1").Update("status", common.IngestionTaskRunning).Error; err != nil {
		t.Fatalf("set running status: %v", err)
	}

	svc := NewIngestionTaskService()
	if err := svc.MarkCompleted(dao.DB, loadIngestionTask(t, "task-1")); err != nil {
		t.Fatalf("MarkCompleted failed: %v", err)
	}
	task, err := dao.NewIngestionTaskDAO().GetByID(dao.DB, "task-1")
	if err != nil {
		t.Fatalf("load task: %v", err)
	}
	if task.Status != common.IngestionTaskCompleted {
		t.Fatalf("status = %q, want %q", task.Status, common.IngestionTaskCompleted)
	}
}

func TestIngestionTaskServiceMarkFailedUpdatesTaskStatus(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")
	if err := dao.DB.Model(&entity.IngestionTask{}).Where("id = ?", "task-1").Update("status", common.IngestionTaskRunning).Error; err != nil {
		t.Fatalf("set running status: %v", err)
	}

	svc := NewIngestionTaskService()
	if err := svc.MarkFailed(dao.DB, loadIngestionTask(t, "task-1")); err != nil {
		t.Fatalf("MarkFailed failed: %v", err)
	}
	task, err := dao.NewIngestionTaskDAO().GetByID(dao.DB, "task-1")
	if err != nil {
		t.Fatalf("load task: %v", err)
	}
	if task.Status != common.IngestionTaskFailed {
		t.Fatalf("status = %q, want %q", task.Status, common.IngestionTaskFailed)
	}
}

func TestIngestionTaskServiceNewTaskStatusConflictErrorLoadsActualStatus(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")
	if err := dao.DB.Model(&entity.IngestionTask{}).Where("id = ?", "task-1").Update("status", common.IngestionTaskStopping).Error; err != nil {
		t.Fatalf("set stopping status: %v", err)
	}

	svc := NewIngestionTaskService()
	err := svc.newTaskStatusConflictError(dao.DB, "task-1", common.IngestionTaskCreated, common.IngestionTaskRunning)
	var conflictErr *TaskStatusConflictError
	if !errors.As(err, &conflictErr) {
		t.Fatalf("expected TaskStatusConflictError, got %T", err)
	}
	if conflictErr.TaskID != "task-1" || conflictErr.ExpectedFrom != common.IngestionTaskCreated || conflictErr.AttemptedTo != common.IngestionTaskRunning || conflictErr.ActualCurrent != common.IngestionTaskStopping {
		t.Fatalf("unexpected conflict error: %+v", conflictErr)
	}
}

func TestIngestionTaskServiceMarkCompletedReturnsTaskIDInTransitionError(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")

	svc := NewIngestionTaskService()
	err := svc.MarkCompleted(dao.DB, loadIngestionTask(t, "task-1"))
	var transitionErr *InvalidTaskTransitionError
	if !errors.As(err, &transitionErr) {
		t.Fatalf("expected InvalidTaskTransitionError, got %T", err)
	}
	if transitionErr.TaskID != "task-1" || transitionErr.From != common.IngestionTaskCreated || transitionErr.To != common.IngestionTaskCompleted {
		t.Fatalf("unexpected transition error: %+v", transitionErr)
	}
}

func TestIngestionTaskServiceCreateAndEnqueueRetriesTerminalTask(t *testing.T) {
	setupIngestionServiceDB(t)
	publisher := &recordingTaskPublisher{}
	svc := NewIngestionTaskService()
	svc.SetTaskPublisher(publisher)

	testCases := []struct {
		name   string
		status string
	}{
		{name: "failed", status: common.IngestionTaskFailed},
		{name: "stopped", status: common.IngestionTaskStopped},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			publisher.subject = ""
			publisher.messages = nil
			if err := dao.DB.Where("id = ?", "task-1").Delete(&entity.IngestionTask{}).Error; err != nil {
				t.Fatalf("clear task: %v", err)
			}
			insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")
			if err := dao.DB.Model(&entity.IngestionTask{}).Where("id = ?", "task-1").Update("status", tc.status).Error; err != nil {
				t.Fatalf("set terminal status: %v", err)
			}

			task, err := svc.CreateAndEnqueue(dao.DB, &entity.IngestionTask{
				DocumentID: "doc-1",
				UserID:     "user-1",
				DatasetID:  "kb-1",
				Status:     common.IngestionTaskCreated,
			})
			if err != nil {
				t.Fatalf("CreateAndEnqueue failed: %v", err)
			}
			if task.ID != "task-1" {
				t.Fatalf("task ID = %q, want task-1", task.ID)
			}
			if task.Status != common.IngestionTaskCreated {
				t.Fatalf("status = %q, want %q", task.Status, common.IngestionTaskCreated)
			}
			if len(publisher.messages) != 1 || publisher.messages[0].TaskID != "task-1" {
				t.Fatalf("unexpected published messages: %+v", publisher.messages)
			}
			reloaded, err := dao.NewIngestionTaskDAO().GetByID(dao.DB, "task-1")
			if err != nil {
				t.Fatalf("reload task: %v", err)
			}
			if reloaded.Status != common.IngestionTaskCreated {
				t.Fatalf("reloaded status = %q, want %q", reloaded.Status, common.IngestionTaskCreated)
			}
		})
	}
}

func TestIngestionTaskServiceCreateAndEnqueueRejectsActiveExistingTask(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")
	publisher := &recordingTaskPublisher{}
	svc := NewIngestionTaskService()
	svc.SetTaskPublisher(publisher)

	_, err := svc.CreateAndEnqueue(dao.DB, &entity.IngestionTask{DocumentID: "doc-1", UserID: "user-1", DatasetID: "kb-1", Status: common.IngestionTaskCreated})
	if err == nil {
		t.Fatal("expected CreateAndEnqueue to reject existing created task")
	}
	if len(publisher.messages) != 0 {
		t.Fatalf("expected no published messages, got %+v", publisher.messages)
	}
}

func TestIngestionTaskServiceCreateAndEnqueueRollsBackNewTaskOnPublishFailure(t *testing.T) {
	setupIngestionServiceDB(t)
	publisher := &recordingTaskPublisher{err: errors.New("publish failed")}
	svc := NewIngestionTaskService()
	svc.SetTaskPublisher(publisher)

	_, err := svc.CreateAndEnqueue(dao.DB, &entity.IngestionTask{
		DocumentID: "doc-1",
		UserID:     "user-1",
		DatasetID:  "kb-1",
		Status:     common.IngestionTaskCreated,
	})
	if err == nil || err.Error() != "publish failed" {
		t.Fatalf("expected publish failure, got %v", err)
	}
	task, getErr := dao.NewIngestionTaskDAO().GetByDocumentID(dao.DB, "doc-1")
	if getErr != nil {
		t.Fatalf("reload task by document id: %v", getErr)
	}
	if task != nil {
		t.Fatalf("expected created task to be deleted after publish failure, got %+v", task)
	}
}

func TestIngestionTaskServiceCreateAndEnqueueRollsBackRetriedTaskOnPublishFailure(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")
	if err := dao.DB.Model(&entity.IngestionTask{}).Where("id = ?", "task-1").Update("status", common.IngestionTaskFailed).Error; err != nil {
		t.Fatalf("set failed status: %v", err)
	}

	publisher := &recordingTaskPublisher{err: errors.New("publish failed")}
	svc := NewIngestionTaskService()
	svc.SetTaskPublisher(publisher)

	_, err := svc.CreateAndEnqueue(dao.DB, &entity.IngestionTask{
		DocumentID: "doc-1",
		UserID:     "user-1",
		DatasetID:  "kb-1",
		Status:     common.IngestionTaskCreated,
	})
	if err == nil || err.Error() != "publish failed" {
		t.Fatalf("expected publish failure, got %v", err)
	}
	reloaded, getErr := dao.NewIngestionTaskDAO().GetByID(dao.DB, "task-1")
	if getErr != nil {
		t.Fatalf("reload task: %v", getErr)
	}
	if reloaded.Status != common.IngestionTaskFailed {
		t.Fatalf("status = %q, want %q", reloaded.Status, common.IngestionTaskFailed)
	}
}

func TestIngestionTaskServiceRemoveDeletesOwnedTask(t *testing.T) {
	setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "task-1", "user-1", "doc-1", "kb-1")

	userID := "user-1"
	svc := NewIngestionTaskService()
	info, err := svc.Remove("task-1", &userID)
	if err != nil {
		t.Fatalf("Remove failed: %v", err)
	}
	if info == nil || info.TaskID != "task-1" {
		t.Fatalf("unexpected task info: %+v", info)
	}
	if _, err := dao.NewIngestionTaskDAO().GetByID(dao.DB, "task-1"); err == nil {
		t.Fatal("task should be removed")
	}
}

func TestIngestionTaskServiceRejectsStaleAttempts(t *testing.T) {
	db := setupIngestionServiceDB(t)
	svc := NewIngestionTaskService()
	publisher := &recordingTaskPublisher{}
	svc.SetTaskPublisher(publisher)
	task := insertTestIngestionTask(t, "t", "user-1", "doc-1", "kb-1")
	stale := *task
	if err := svc.RequestStop(db, task); err != nil {
		t.Fatal(err)
	}
	var conflict *TaskStatusConflictError
	if err := svc.transition(db, &stale, common.IngestionTaskRunning); !errors.As(err, &conflict) || conflict.ActualCurrent != common.IngestionTaskStopped {
		t.Fatal(err)
	}
	for _, bad := range []*entity.IngestionTask{
		{DocumentID: "doc-1", DatasetID: "kb-1", UserID: "stranger", Status: common.IngestionTaskCreated},
		{DocumentID: "doc-1", DatasetID: "other", UserID: "user-1", Status: common.IngestionTaskCreated},
	} {
		if _, err := svc.CreateAndEnqueue(db, bad); !errors.Is(err, common.ErrTaskNotFound) {
			t.Fatal(err)
		}
	}
	var attempts []string
	for range 2 {
		retried, err := svc.CreateAndEnqueue(db, &entity.IngestionTask{DocumentID: "doc-1", DatasetID: "kb-1", UserID: "user-1", Status: common.IngestionTaskCreated})
		if err != nil || retried.ID != "t" {
			t.Fatal(retried, err)
		}
		msg := publisher.messages[len(attempts)]
		if msg.AttemptID == "" || msg.DatasetCommitID != "kb-1" {
			t.Fatal(msg)
		}
		if len(attempts) > 0 {
			if _, err := svc.StartRunning(t.Context(), publisher.messages[0]); !errors.Is(err, common.ErrTaskNotFound) {
				t.Fatal("old delivery accepted", err)
			}
		}
		attempts = append(attempts, msg.AttemptID)
		running, err := svc.StartRunning(t.Context(), msg)
		if err != nil || running.Status != common.IngestionTaskRunning {
			t.Fatal(running, err)
		}
		if err := svc.MarkFailed(db, running); err != nil {
			t.Fatal(err)
		}
	}
}

func TestIngestionTaskServiceBatchRollback(t *testing.T) {
	db := setupIngestionServiceDB(t)
	svc := NewIngestionTaskService()
	publisher := &recordingTaskPublisher{}
	svc.SetTaskPublisher(publisher)
	insertTestIngestionTask(t, "t", "user-1", "doc-1", "kb-1")
	err := db.Transaction(func(tx *gorm.DB) error {
		return svc.CreateForDocuments(tx, []*entity.IngestionTask{
			{DocumentID: "doc-2", DatasetID: "kb-1", UserID: "user-1", Status: common.IngestionTaskCreated},
			{DocumentID: "doc-1", DatasetID: "kb-1", UserID: "user-1", Status: common.IngestionTaskCreated},
		})
	})
	if err == nil || len(publisher.messages) != 1 {
		t.Fatal(err, publisher.messages)
	}
	if _, err := svc.StartRunning(t.Context(), publisher.messages[0]); !errors.Is(err, common.ErrTaskNotFound) {
		t.Fatal("orphan delivery accepted", err)
	}
	if loadIngestionTask(t, "t").Status != common.IngestionTaskCreated {
		t.Fatal("active task modified")
	}
}

func TestIngestionTaskServiceStopDeliveryAndRetry(t *testing.T) {
	db := setupIngestionServiceDB(t)
	if err := db.AutoMigrate(&entity.Document{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	if err := db.Create(&entity.Document{ID: "doc", KbID: "kb-1", Run: &active, Status: &active, ParserConfig: entity.JSONMap{}}).Error; err != nil {
		t.Fatal(err)
	}
	svc := NewIngestionTaskService()
	publisher := &recordingTaskPublisher{}
	svc.SetTaskPublisher(publisher)
	enqueue := func() *entity.IngestionTask {
		task, err := svc.CreateAndEnqueue(db, &entity.IngestionTask{UserID: "user-1", DatasetID: "kb-1", DocumentID: "doc", Status: common.IngestionTaskCreated})
		if err != nil {
			t.Fatal(err)
		}
		return task
	}
	original := enqueue()
	if _, err := svc.StartRunning(t.Context(), publisher.messages[0]); err != nil {
		t.Fatal(err)
	}
	publisher.err = errors.New("no queue")
	ids := []string{original.ID}
	if _, err := svc.RequestStopMany(t.Context(), ids, &original.UserID); !errors.Is(err, publisher.err) {
		t.Fatal(err)
	}
	if loadIngestionTask(t, original.ID).Status != common.IngestionTaskStopping {
		t.Fatal("lost stop request")
	}
	var doc entity.Document
	if err := db.Take(&doc).Error; err != nil || doc.Run == nil || *doc.Run != string(entity.TaskStatusCancel) || doc.Progress != -1 {
		t.Fatal(doc, err)
	}
	publisher.err = nil
	if _, err := svc.RequestStopMany(t.Context(), ids, nil); err != nil {
		t.Fatal(err)
	}
	if len(publisher.messages) != 3 || publisher.messages[2].AttemptID != original.AttemptID {
		t.Fatal(publisher.messages)
	}
	stopped, err := svc.StartRunning(t.Context(), publisher.messages[2])
	if err != nil || stopped.Status != common.IngestionTaskStopped {
		t.Fatal(stopped, err)
	}
	retry := enqueue()
	if retry.ID != original.ID || retry.AttemptID == original.AttemptID {
		t.Fatal(retry)
	}
	for _, stale := range []common.TaskMessage{publisher.messages[2], {TaskID: original.ID}} {
		if _, err := svc.StartRunning(t.Context(), stale); !errors.Is(err, common.ErrTaskNotFound) {
			t.Fatal("stale stop accepted", err)
		}
	}
	if _, err := svc.RequestStopMany(t.Context(), ids, &original.UserID); err != nil {
		t.Fatal(err)
	}
	if loadIngestionTask(t, retry.ID).Status != common.IngestionTaskStopped || len(publisher.messages) != 4 {
		t.Fatal("queued stop should need no delivery")
	}
}

func TestIngestionTaskServiceUnavailableVsConflict(t *testing.T) {
	db := setupIngestionServiceDB(t)
	insertTestIngestionTask(t, "other", "user-2", "d2", "kb-1")
	insertTestIngestionTask(t, "hidden", "user-1", "d3", "kb-2")
	insertTestIngestionTask(t, "own", "user-1", "d1", "kb-1")
	docs := NewDocumentService()
	for _, id := range []string{"missing", "other", "hidden"} {
		if _, err := docs.StopIngestionTasks(t.Context(), "user-1", []string{id}); !errors.Is(err, common.ErrTaskNotFound) {
			t.Fatal(id, err)
		}
		if _, err := docs.RemoveIngestionTasks(t.Context(), "user-1", []string{id}); !errors.Is(err, common.ErrTaskNotFound) {
			t.Fatal(id, err)
		}
	}
	for _, status := range []string{common.IngestionTaskRunning, common.IngestionTaskCompleted} {
		if err := db.Model(&entity.IngestionTask{}).Where("id=?", "own").Update("status", status).Error; err != nil {
			t.Fatal(err)
		}
		var err error
		if status == common.IngestionTaskRunning {
			_, err = docs.RemoveIngestionTasks(t.Context(), "user-1", []string{"own"})
		} else {
			_, err = docs.StopIngestionTasks(t.Context(), "user-1", []string{"own"})
		}
		if !errors.Is(err, common.ErrTaskStateConflict) {
			t.Fatal(status, err)
		}
	}
}

func TestRunCounterSurvivesProgressAndChecksAttempt(t *testing.T) {
	setupIngestionServiceDB(t)
	svc := NewIngestionTaskService()
	insertTestIngestionTask(t, "run", "user-1", "doc-1", "kb-1")
	running, err := svc.StartRunning(t.Context(), common.TaskMessage{TaskID: "run"})
	if err != nil {
		t.Fatal(err)
	}
	if err := svc.IncrementRunCount(t.Context(), running); err != nil {
		t.Fatal(err)
	}
	if err := dao.DB.Create(&entity.IngestionTaskLog{TaskID: "run", Checkpoint: entity.JSONMap{"current_step": 2, "run_count": "invalid"}}).Error; err != nil {
		t.Fatal(err)
	}
	if err := svc.RecordComponentProgress("run", "", "", 1, 0, "File", 1, "File started"); err != nil {
		t.Fatal(err)
	}
	if err := svc.IncrementRunCount(t.Context(), running); err != nil {
		t.Fatal(err)
	}
	count, step, err := taskCounters(dao.DB, running)
	if err != nil || count != 2 || step != 2 {
		t.Fatalf("stored counters %d/%d err=%v", count, step, err)
	}
	stale := *running
	stale.AttemptID = "retired"
	if err := svc.IncrementRunCount(t.Context(), &stale); err == nil {
		t.Fatal("stale delivery advanced counter")
	}
	if stopped, err := svc.CancelRequested(t.Context(), &stale); err != nil || !stopped {
		t.Fatalf("stale attempt still active %v", err)
	}
}

func TestIngestionTaskServiceTerminalWritesAreIdempotent(t *testing.T) {
	db := setupIngestionServiceDB(t)
	svc := NewIngestionTaskService()
	for _, status := range []string{common.IngestionTaskCompleted, common.IngestionTaskStopped, common.IngestionTaskFailed} {
		rec := &entity.IngestionTask{ID: "task-" + status, DocumentID: "doc-" + status, AttemptID: "attempt", Status: status}
		if err := db.Create(rec).Error; err != nil {
			t.Fatal(err)
		}
		for _, mark := range []func(*gorm.DB, *entity.IngestionTask) error{svc.MarkCompleted, svc.MarkStopped, svc.MarkFailed} {
			if err := mark(db, rec); err != nil {
				t.Fatal(err)
			}
			if got := loadIngestionTask(t, rec.ID).Status; got != status {
				t.Fatalf("overwrote %s with %s", status, got)
			}
		}
		if err := db.Model(rec).Updates(map[string]any{"status": common.IngestionTaskRunning, "attempt_id": "replacement"}).Error; err != nil {
			t.Fatal(err)
		}
		prior := &entity.IngestionTask{ID: rec.ID, AttemptID: "attempt"}
		if settled, err := svc.DeliverySettled(t.Context(), prior); err != nil || !settled {
			t.Fatalf("old attempt: %v %v", settled, err)
		}
		prior.AttemptID = "replacement"
		if settled, err := svc.DeliverySettled(t.Context(), prior); err != nil || settled {
			t.Fatalf("running attempt: %v %v", settled, err)
		}
		if err := db.Delete(rec).Error; err != nil {
			t.Fatal(err)
		}
		if settled, err := svc.DeliverySettled(t.Context(), prior); err != nil || !settled {
			t.Fatalf("deleted attempt: %v %v", settled, err)
		}
	}
}

func TestIngestionTaskServiceFirstClaimPreservesHistoryAndTerminalDocuments(t *testing.T) {
	db := setupIngestionServiceDB(t)
	if err := db.AutoMigrate(&entity.Document{}); err != nil {
		t.Fatal(err)
	}
	svc := NewIngestionTaskService()
	for _, run := range []string{"0", "1", "2", "3", "4", "5"} {
		docID := "doc-" + run
		active, queued := "1", "Task is queued..."
		doc := entity.Document{ID: docID, KbID: "kb-1", Status: &active, Run: &run, ProgressMsg: &queued, Type: "txt", CreatedBy: "user-1", ParserID: "naive", ParserConfig: entity.JSONMap{}, TokenNum: 8, ChunkNum: 2}
		if err := db.Create(&doc).Error; err != nil {
			t.Fatal(err)
		}
		task := entity.IngestionTask{ID: "task-" + run, DocumentID: docID, DatasetID: "kb-1", UserID: "user-1", Status: common.IngestionTaskCreated, AttemptID: "attempt", Schema: entity.JSONMap{"pipeline_id": "flow"}}
		if err := db.Create(&task).Error; err != nil {
			t.Fatal(err)
		}
		msg := common.TaskMessage{TaskID: task.ID, AttemptID: task.AttemptID, DatasetCommitID: task.DatasetID}
		claim, err := svc.StartRunning(t.Context(), msg)
		if err != nil || claim.Status != common.IngestionTaskRunning {
			t.Fatal(run, claim, err)
		}
		var actual entity.Document
		if err := db.Take(&actual, "id=?", docID).Error; err != nil {
			t.Fatal(err)
		}
		expected := run
		if run == "0" || run == "1" || run == "5" {
			expected = "1"
		}
		if actual.Run == nil || *actual.Run != expected || (actual.ProcessBeginAt != nil) != (expected == "1") || actual.TokenNum != 8 || actual.ChunkNum != 2 {
			t.Fatalf("claim %s: %+v", run, actual)
		}
		if err := db.Model(&actual).Updates(map[string]any{"progress": 0.45, "progress_msg": "in flight"}).Error; err != nil {
			t.Fatal(err)
		}
		if _, err := svc.StartRunning(t.Context(), msg); err != nil {
			t.Fatal(err)
		}
		if err := db.Take(&actual, "id=?", docID).Error; err != nil || actual.Progress != 0.45 || *actual.ProgressMsg != "in flight" {
			t.Fatal(actual, err)
		}
		if err := svc.MarkCompleted(db, claim); err != nil {
			t.Fatal(err)
		}
		terminal, err := svc.StartRunning(t.Context(), msg)
		if err != nil || terminal.Status != common.IngestionTaskCompleted {
			t.Fatal(terminal, err)
		}
	}
}
