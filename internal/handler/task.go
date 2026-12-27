package handler

import (
	"encoding/json"
	"errors"
	"io"
	"regexp"

	"multirag/internal/common"
	"multirag/internal/service"

	"github.com/gin-gonic/gin"
)

type TaskHandler struct {
	service *service.TaskService
}

func NewTaskHandler(taskService *service.TaskService) *TaskHandler {
	return &TaskHandler{service: taskService}
}

var taskIDPattern = regexp.MustCompile(`^[A-Za-z0-9_-]{1,32}$`)

func (h *TaskHandler) Cancel(c *gin.Context) {
	h.cancel(c)
}

func (h *TaskHandler) Update(c *gin.Context) {
	var body struct {
		Action string `json:"action"`
	}
	decoder := json.NewDecoder(c.Request.Body)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&body); err != nil || body.Action != "stop" {
		common.ResponseWithCodeData(c, common.CodeParamError, nil, "action must be stop")
		return
	}
	if err := decoder.Decode(new(interface{})); !errors.Is(err, io.EOF) {
		common.ResponseWithCodeData(c, common.CodeParamError, nil, "invalid request body")
		return
	}
	h.cancel(c)
}

func (h *TaskHandler) cancel(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	taskID := c.Param("task_id")
	var err error
	switch {
	case taskIDPattern.MatchString(taskID):
		err = h.service.Cancel(c.Request.Context(), taskID, user.ID)
	case c.Request.Method == "POST" && len(taskID) <= 256:
		err = h.service.CancelAgentSession(c.Request.Context(), taskID, user.ID)
	default:
		err = service.ErrInvalidTaskID
	}
	if err != nil {
		if errors.Is(err, service.ErrInvalidTaskID) {
			common.ResponseWithCodeData(c, common.CodeParamError, nil, "invalid task id")
		} else if errors.Is(err, service.ErrTaskForbidden) {
			common.ResponseWithCodeData(c, common.CodeAuthenticationError, false, err.Error())
		} else {
			common.ResponseWithCodeData(c, common.CodeExceptionError, false, "Failed to submit task cancellation.")
		}
		return
	}
	common.SuccessWithData(c, true, "success")
}
