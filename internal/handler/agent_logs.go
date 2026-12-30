package handler

import (
	"github.com/gin-gonic/gin"
	"multirag/internal/common"
)

func (h *AgentHandler) GetAgentLogs(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	data, code, err := h.agentService.GetAgentLogs(c.Request.Context(), user.ID, c.Param("agent_id"), c.Param("message_id"))
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, data, "success")
}
