package router

import (
	"github.com/gin-gonic/gin"
	"multirag/internal/handler"
)

// RegisterAgentExecutionRoutes adds the supported Go canvas operations to v1.
// Existing discovery, version/session reads and uploads retain their handlers.
func RegisterAgentExecutionRoutes(v1 *gin.RouterGroup, h *handler.AgentHandler) {
	v1.POST("/agents/chat/completions", h.AgentChatCompletions)
	v1.POST("/agents", h.CreateAgent)
	v1.GET("/agents/attachments/:attachment_id/download", h.DownloadAttachment)
	v1.GET("/agents/attachments/:attachment_id/preview", h.PreviewAttachment)
	v1.GET("/agents/:agent_id/components/:component_id/input-form", h.GetComponentInputForm)
	v1.POST("/agents/:agent_id/components/:component_id/debug", h.DebugComponent)
	for _, suffix := range []string{"/webhook", "/webhook/test"} {
		v1.Match([]string{"POST", "GET", "PUT", "PATCH", "DELETE", "HEAD"}, "/agents/:agent_id"+suffix, h.Webhook)
	}
	v1.GET("/agents/:agent_id", h.GetAgent)
	v1.GET("/agents/:agent_id/logs/:message_id", h.GetAgentLogs)
	v1.PUT("/agents/:agent_id", h.UpdateAgent)
	v1.DELETE("/agents/:agent_id", h.DeleteAgent)
	v1.POST("/agents/:agent_id/publish", h.PublishAgent)
	v1.DELETE("/agents/:agent_id/versions/:version_id", h.DeleteAgentVersion)
	v1.POST("/agents/:agent_id/reset", h.ResetAgent)
	v1.POST("/agents/:agent_id/run", h.RunAgent)
}
