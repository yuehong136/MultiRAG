package handler

import (
	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/service"
)

func (h *AgentHandler) CreateAgentSession(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var req service.CreateAgentSessionRequest
	if err := bindAgentRequest(c, &req, nil, "name", "release"); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid agent session request.")
		return
	}
	session, code, err := h.agentService.CreateAgentSession(c.Request.Context(), user.ID, c.Param("agent_id"), req)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, session, "success")
}
