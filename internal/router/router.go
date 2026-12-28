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

package router

import (
	"strings"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/handler"
	"multirag/internal/service"
	datasetsvc "multirag/internal/service/dataset"
	filesvc "multirag/internal/service/file"
)

// Router router
type Router struct {
	componentsHandler    *handler.ComponentsHandler
	authHandler          *handler.AuthHandler
	userHandler          *handler.UserHandler
	tenantHandler        *handler.TenantHandler
	documentHandler      *handler.DocumentHandler
	datasetsHandler      *handler.DatasetsHandler
	systemHandler        *handler.SystemHandler
	statsHandler         *handler.StatsHandler
	chunkStoreHandler    *handler.ChunkStoreHandler
	chunkHandler         *handler.ChunkHandler
	openaiChatHandler    *handler.OpenAIChatHandler
	chatHandler          *handler.ChatHandler
	chatChannelHandler   *handler.ChatChannelHandler
	langfuseHandler      *handler.LangfuseHandler
	chatSessionHandler   *handler.ChatSessionHandler
	connectorHandler     *handler.ConnectorHandler
	mcpHandler           *handler.MCPHandler
	mcpServerHandler     *handler.MCPServerHandler
	searchHandler        *handler.SearchHandler
	fileHandler          *handler.FileHandler
	fileCommitHandler    *handler.FileCommitHandler
	memoryHandler        *handler.MemoryHandler
	modelHandler         *handler.ModelHandler
	providerHandler      *handler.ProviderHandler
	taskHandler          *handler.TaskHandler
	agentHandler         *handler.AgentHandler
	botHandler           *handler.BotHandler
	searchbotHandler     *handler.SearchbotHandler
	pluginHandler        *handler.PluginHandler
	difyRetrievalHandler *handler.DifyRetrievalHandler
}

// NewRouter create router
func NewRouter(
	authHandler *handler.AuthHandler,
	userHandler *handler.UserHandler,
	tenantHandler *handler.TenantHandler,
	documentHandler *handler.DocumentHandler,
	datasetsHandler *handler.DatasetsHandler,
	systemHandler *handler.SystemHandler,
	statsHandler *handler.StatsHandler,
	chunkStoreHandler *handler.ChunkStoreHandler,
	chunkHandler *handler.ChunkHandler,
	chatHandler *handler.ChatHandler,
	chatChannelHandler *handler.ChatChannelHandler,
	langfuseHandler *handler.LangfuseHandler,
	chatSessionHandler *handler.ChatSessionHandler,
	connectorHandler *handler.ConnectorHandler,
	searchHandler *handler.SearchHandler,
	fileHandler *handler.FileHandler,
	memoryHandler *handler.MemoryHandler,
	providerHandler *handler.ProviderHandler,
	taskHandler *handler.TaskHandler,
	openaiChatHandler *handler.OpenAIChatHandler,
	agentHandler *handler.AgentHandler,
	botHandler *handler.BotHandler,
) *Router {
	return &Router{
		agentHandler:       agentHandler,
		botHandler:         botHandler,
		openaiChatHandler:  openaiChatHandler,
		authHandler:        authHandler,
		userHandler:        userHandler,
		tenantHandler:      tenantHandler,
		documentHandler:    documentHandler,
		datasetsHandler:    datasetsHandler,
		systemHandler:      systemHandler,
		statsHandler:       statsHandler,
		chunkStoreHandler:  chunkStoreHandler,
		chunkHandler:       chunkHandler,
		chatHandler:        chatHandler,
		chatChannelHandler: chatChannelHandler,
		langfuseHandler:    langfuseHandler,
		chatSessionHandler: chatSessionHandler,
		connectorHandler:   connectorHandler,
		searchHandler:      searchHandler,
		fileHandler:        fileHandler,
		memoryHandler:      memoryHandler,
		providerHandler:    providerHandler,
		taskHandler:        taskHandler,
	}
}

// SetMCPHandler configures the remote MCP management routes before Setup.
func (r *Router) SetMCPHandler(h *handler.MCPHandler) { r.mcpHandler = h }

// SetMCPServerHandler connects the embedded tools to the configured search service.
func (r *Router) SetMCPServerHandler(h *handler.MCPServerHandler) { r.mcpServerHandler = h }

// SetModelHandler binds the shared static model catalog service.
func (r *Router) SetModelHandler(modelHandler *handler.ModelHandler) {
	r.modelHandler = modelHandler
}

// SetFileCommitHandler binds the snapshot service used by authenticated routes.
func (r *Router) SetFileCommitHandler(fileCommitHandler *handler.FileCommitHandler) {
	r.fileCommitHandler = fileCommitHandler
}

// SetSearchbotHandler binds the model service shared by the server's handlers.
func (r *Router) SetSearchbotHandler(searchbotHandler *handler.SearchbotHandler) {
	r.searchbotHandler = searchbotHandler
}

// SetPluginHandler binds the server's tool inventory service.
func (r *Router) SetPluginHandler(pluginHandler *handler.PluginHandler) {
	r.pluginHandler = pluginHandler
}

// SetDifyRetrievalHandler binds the shared model, storage and graph pipeline.
func (r *Router) SetDifyRetrievalHandler(difyHandler *handler.DifyRetrievalHandler) {
	r.difyRetrievalHandler = difyHandler
}

func documentBinaryPath(path string) bool {
	if path == "/api/v1/agents/download" {
		return true
	}
	if path == "/api/v1/thumbnails" || strings.HasPrefix(path, "/api/v1/documents/images/") || strings.HasPrefix(path, "/api/v1/documents/artifact/") {
		return true
	}
	if strings.HasPrefix(path, "/api/v1/documents/") && (strings.HasSuffix(path, "/preview") || strings.HasSuffix(path, "/download")) {
		return true
	}
	parts := strings.Split(strings.Trim(path, "/"), "/")
	return len(parts) == 6 && parts[0] == "api" && parts[1] == "v1" && parts[2] == "datasets" && parts[4] == "documents"
}

// Setup setup routes
func (r *Router) Setup(engine *gin.Engine) {
	// Recover inside the access logger without dumping request headers or URLs.
	engine.Use(common.GinLogger(), gin.RecoveryWithWriter(nil))
	engine.Use(handler.PasswordRecoveryOriginMiddleware())
	// Mark even authentication denials before the protected middleware runs.
	engine.Use(func(c *gin.Context) {
		if documentBinaryPath(c.Request.URL.Path) || strings.HasPrefix(c.Request.URL.Path, "/api/v1/llm/aimlapi/authorize/") {
			c.Header("Cache-Control", "no-store")
			c.Header("X-Content-Type-Options", "nosniff")
		}
		c.Next()
	})
	if r.mcpHandler == nil {
		r.mcpHandler = handler.NewMCPHandler(service.NewMCPService())
	}
	if r.mcpServerHandler == nil {
		datasets := datasetsvc.NewDatasetService()
		r.mcpServerHandler = handler.NewMCPServerHandler(datasets.ListMCPDatasets, service.NewChatService().ListMCPChats, datasets.MCPRetrieval)
	}
	if r.componentsHandler == nil {
		r.componentsHandler = handler.NewComponentsHandler(service.NewComponentsService())
	}
	if r.agentHandler == nil || r.botHandler == nil {
		agents := service.NewAgentService()
		if r.agentHandler == nil {
			r.agentHandler = handler.NewAgentHandler(agents)
		}
		if r.botHandler == nil {
			r.botHandler = handler.NewBotHandler(service.NewBotService(agents, service.NewChatSessionService()))
		}
	}
	if r.fileCommitHandler == nil {
		r.fileCommitHandler = handler.NewFileCommitHandler(filesvc.NewFileCommitService())
	}
	if r.searchbotHandler == nil {
		models := service.NewModelProviderService()
		chunks := service.NewChunkServiceWithModels(models)
		ask := service.NewAskService(chunks, models)
		r.searchbotHandler = handler.NewSearchbotHandlerWithAsk(service.NewSearchbotService(models), chunks, ask)
	}
	if r.pluginHandler == nil {
		r.pluginHandler = handler.NewPluginHandler(service.NewPluginService())
	}
	if r.difyRetrievalHandler == nil {
		r.difyRetrievalHandler = handler.NewDifyRetrievalHandler(handler.DifyRetrievalDependencies{})
	}
	// Health check
	engine.GET("/health", r.systemHandler.Health)

	engine.POST("/api/v1/datasets/:dataset_id/documents/batch-update-status", r.authHandler.DocumentStatusAuthMiddleware(), r.documentHandler.BatchUpdateDocumentStatus)
	engine.GET("/api/v1/documents/:id/preview", r.authHandler.SharedReadAuthMiddleware(r.authHandler.DocumentStatusAuthMiddleware()), r.documentHandler.GetDocumentPreview)
	engine.GET("/api/v1/documents/:id/download", r.authHandler.DocumentStatusAuthMiddleware(), r.documentHandler.DownloadDocumentFile)
	engine.GET("/api/v1/documents/artifact/:filename", r.authHandler.DocumentStatusAuthMiddleware(), r.documentHandler.GetDocumentArtifact)
	engine.GET("/api/v1/datasets/:dataset_id/documents/:document_id", r.authHandler.DatasetDocumentAuthMiddleware(), r.documentHandler.DownloadDocument)
	engine.POST("/api/v1/dify/retrieval", r.authHandler.DifyAuthMiddleware(), r.difyRetrievalHandler.Retrieval)
	engine.GET("/api/v1/dify/retrieval/health", r.difyRetrievalHandler.HealthCheck)

	public := engine.Group("/api/v1")
	{
		public.GET("/system/ping", r.systemHandler.Ping)
		public.GET("/language", r.systemHandler.Language)
		public.GET("/pipelines", handler.ListPipelines)
		public.GET("/pipelines/:id", handler.GetPipeline)
		public.GET("/system/healthz", r.systemHandler.Healthz)
		public.GET("/system/config", r.systemHandler.GetConfig)
		public.GET("/system/version", r.systemHandler.GetVersion)
		public.GET("/searchbots/detail", r.searchbotHandler.SearchbotDetail)
		shared := public.Group("", r.authHandler.SharedReadAuthMiddleware(r.authHandler.AuthMiddleware()))
		shared.GET("/thumbnails", r.documentHandler.GetThumbnails)
		shared.GET("/documents/images/*image_id", r.documentHandler.GetDocumentImage)
		shared.POST("/searchbots/related_questions", r.searchbotHandler.Handle)
		shared.POST("/searchbots/retrieval_test", r.searchbotHandler.RetrievalTest)
		shared.POST("/searchbots/ask", r.searchbotHandler.Ask)
		shared.POST("/searchbots/mindmap", r.searchbotHandler.MindMap)
		beta := public.Group("", r.authHandler.BetaAuthMiddleware())
		chatbots := beta.Group("/chatbots")
		chatbots.POST("/:dialog_id/completions", r.botHandler.ChatbotCompletion)
		chatbots.GET("/:dialog_id/info", r.botHandler.ChatbotInfo)
		agentbots := beta.Group("/agentbots")
		agentbots.POST("/:agent_id/completions", r.botHandler.AgentbotCompletion)
		agentbots.GET("/:agent_id/inputs", r.botHandler.AgentbotInputs)
		agentbots.GET("/:agent_id/logs/:message_id", r.botHandler.GetAgentbotLogs)
		public.POST("/auth/login", r.userHandler.Login)
		public.POST("/auth/password/forgot/captcha", r.userHandler.ForgotCaptcha)
		public.POST("/auth/password/forgot/otp", r.userHandler.ForgotSendOTP)
		public.POST("/auth/password/forgot/otp/verify", r.userHandler.ForgotVerifyOTP)
		public.POST("/auth/password/reset", r.userHandler.ForgotResetPassword)
		public.POST("/users", r.userHandler.Register)
		r.registerLoginRoutes(public)
		RegisterEENoAuthRouter(public, r)
		public.GET("/connectors/google-drive/oauth/web/callback", r.connectorHandler.GoogleDriveWebOAuthCallback)
		public.GET("/connectors/gmail/oauth/web/callback", r.connectorHandler.GmailWebOAuthCallback)
		public.GET("/connectors/box/oauth/web/callback", r.connectorHandler.BoxWebOAuthCallback)
		engine.GET("/connectors/box/oauth/web/callback", r.connectorHandler.BoxWebOAuthCallback)
	}
	// Process-wide settings require a superuser session, which the user group rejects.
	adminSystem := engine.Group("/api/v1/system", r.authHandler.SystemAdminMiddleware())
	{
		adminSystem.GET("/config/log", r.systemHandler.GetLogLevel)
		adminSystem.PUT("/config/log", r.systemHandler.SetLogLevel)
		adminSystem.GET("/variables", r.systemHandler.ListVariables)
		adminSystem.PUT("/variables", r.systemHandler.SetVariable)
		adminSystem.GET("/variables/*var_name", r.systemHandler.ShowVariable)
		adminSystem.GET("/environments", r.systemHandler.ListEnvironments)
	}

	// Protected routes
	authorized := engine.Group("")
	authorized.Use(r.authHandler.AuthMiddleware())
	{
		authorized.GET("/api/v1/plugin/tools", r.pluginHandler.ListLLMTools)
		// Embedded tools require an account or API key, never a bot share token.
		authorized.POST("/api/v1/mcp", r.mcpServerHandler.HandleMCP)
		authorized.GET("/api/v1/mcp/servers", r.mcpHandler.ListMCPServers)
		authorized.POST("/api/v1/mcp/servers", r.mcpHandler.CreateMCPServer)
		authorized.POST("/api/v1/mcp/servers/import", r.mcpHandler.ImportMCPServers)
		authorized.POST("/api/v1/mcp/servers/:mcp_id/test", r.mcpHandler.TestMCPServer)
		authorized.GET("/api/v1/mcp/servers/:mcp_id", r.mcpHandler.GetMCPServer)
		authorized.GET("/api/v1/mcp/servers/:mcp_id/tools", r.mcpHandler.GetMCPServerTools)
		authorized.PUT("/api/v1/mcp/servers/:mcp_id", r.mcpHandler.UpdateMCPServer)
		authorized.DELETE("/api/v1/mcp/servers/:mcp_id", r.mcpHandler.DeleteMCPServer)
		authorized.POST("/api/v1/auth/logout", r.userHandler.Logout)
		authorized.GET("/api/v1/users/me", r.userHandler.Info)
		authorized.PATCH("/api/v1/users/me", r.userHandler.Setting)
		authorized.GET("/api/v1/users/me/models", r.tenantHandler.TenantInfo)
		authorized.GET("/api/v1/users/me/admin", unavailableAuthFeature)
		authorized.GET("/api/v1/users/me/meta", unavailableAuthFeature)
		authorized.GET("/api/v1/settings/enable-admin", unavailableAuthFeature)
		authorized.PATCH("/api/v1/users/me/models", r.userHandler.SetTenantInfo)
		authorized.GET("/api/v1/tenants", r.tenantHandler.TenantList)
		authorized.PATCH("/api/v1/tenants/:tenant_id", r.tenantHandler.AcceptTenantInvite)
		authorized.GET("/api/v1/tenants/:tenant_id/users", r.tenantHandler.ListTenantMembers)
		authorized.POST("/api/v1/tenants/:tenant_id/users", r.tenantHandler.AddTenantMember)
		authorized.DELETE("/api/v1/tenants/:tenant_id/users", r.tenantHandler.RemoveTenantMember)
		authorized.GET("/api/v1/tenant/list", r.tenantHandler.TenantList)
		authorized.POST("/api/v1/connectors/google/oauth/web/start", r.connectorHandler.StartGoogleWebOAuth)
		authorized.POST("/api/v1/connectors/google/oauth/web/result", r.connectorHandler.PollGoogleWebOAuthResult)
		authorized.POST("/api/v1/connectors/box/oauth/web/start", r.connectorHandler.StartBoxWebOAuth)
		authorized.POST("/api/v1/connectors/box/oauth/web/result", r.connectorHandler.PollBoxWebOAuthResult)
		authorized.GET("/api/v1/connectors", r.connectorHandler.ListConnectors)
		authorized.POST("/api/v1/connectors", r.connectorHandler.CreateConnector)
		authorized.PATCH("/api/v1/connectors/:connector_id", r.connectorHandler.UpdateConnector)
		authorized.GET("/api/v1/connectors/:connector_id", r.connectorHandler.GetConnector)
		authorized.GET("/api/v1/connectors/:connector_id/logs", r.connectorHandler.ListLogs)
		authorized.DELETE("/api/v1/connectors/:connector_id", r.connectorHandler.DeleteConnector)
		authorized.POST("/api/v1/connectors/:connector_id/rebuild", r.connectorHandler.RebuildConnector)
		authorized.GET("/api/v1/chats/:chat_id/sessions", r.chatSessionHandler.ListChatSessions)
		authorized.GET("/api/v1/chats/:chat_id/sessions/:session_id", r.chatSessionHandler.GetSession)
		authorized.PATCH("/api/v1/chats/:chat_id/sessions/:session_id", r.chatSessionHandler.UpdateSession)
		authorized.DELETE("/api/v1/chats/:chat_id/sessions/:session_id/messages/:msg_id", r.chatSessionHandler.DeleteSessionMessage)
		authorized.PUT("/api/v1/chats/:chat_id/sessions/:session_id/messages/:msg_id/feedback", r.chatSessionHandler.UpdateMessageFeedback)
		// User info endpoint
		authorized.GET("/v1/user/info", r.userHandler.Info)
		// User tenant info endpoint
		authorized.GET("/v1/user/tenant_info", r.tenantHandler.TenantInfo)
		// Tenant list endpoint
		authorized.GET("/v1/tenant/list", r.tenantHandler.TenantList)
		// Tenant doc engine metadata table endpoints (per-tenant resources)
		authorized.POST("/api/v1/tenant/metadata_store", r.tenantHandler.CreateMetadataStore)   // Internal API only for GO
		authorized.DELETE("/api/v1/tenant/metadata_store", r.tenantHandler.DeleteMetadataStore) // Internal API only for GO
		// Tenant metadata insert from file (internal)
		authorized.POST("/api/v1/tenant/dev_insert_metadata_from_file", r.tenantHandler.InsertMetadataFromFile) // Internal API only for GO
		// User settings endpoint
		authorized.POST("/v1/user/setting", r.userHandler.Setting)
		// User change password endpoint
		authorized.POST("/v1/user/setting/password", r.userHandler.ChangePassword)
		// User set tenant info endpoint
		authorized.POST("/v1/user/set_tenant_info", r.userHandler.SetTenantInfo)

		// API v1 route group
		v1 := authorized.Group("/api/v1")
		{
			v1.GET("/components", r.componentsHandler.Get)
			v1.POST("/chat/completions", r.chatSessionHandler.ChatCompletions)
			v1.POST("/chat/recommendation", r.chatHandler.Recommendation)
			v1.POST("/chat/mindmap", r.chatHandler.MindMap)
			v1.POST("/chat/audio/speech", r.chatHandler.ChatAudioSpeech)
			v1.POST("/chat/audio/transcription", r.chatHandler.ChatAudioTranscription)
			v1.POST("/openai/:chat_id/chat/completions", r.openaiChatHandler.OpenAIChatCompletions)
			v1.POST("/tasks/:task_id/cancel", r.taskHandler.Cancel)
			v1.PATCH("/tasks/:task_id", r.taskHandler.Update)
			// User routes
			//users := v1.Group("/users")
			//{
			//	users.POST("/register", r.userHandler.Register)
			//	users.POST("/login", r.userHandler.Login)
			//	users.GET("", r.userHandler.ListUsers)
			//	users.GET("/:id", r.userHandler.GetUserByID)
			//}

			// Document routes
			documents := v1.Group("/documents")
			{
				documents.POST("/upload", r.documentHandler.UploadInfo)
				documents.POST("/ingest", r.documentHandler.Ingest)
				documents.GET("", r.documentHandler.ListDocuments)
				documents.GET("/:id", r.documentHandler.GetDocumentByID)
				documents.PUT("/:id", r.documentHandler.UpdateDocument)
			}

			// RESTful dataset routes
			datasets := v1.Group("/datasets")
			{
				datasets.GET("/ingestion/tasks", r.documentHandler.ListIngestionTasks)
				datasets.PUT("/ingestion/tasks", r.documentHandler.StopIngestionTasks)
				datasets.DELETE("/ingestion/tasks", r.documentHandler.RemoveIngestionTasks)
				datasets.POST("/:dataset_id/metadata/update", r.documentHandler.MetadataBatchUpdate)
				datasets.PATCH("/:dataset_id/documents/metadatas", r.documentHandler.UpdateDocumentMetadatas)
				datasets.PATCH("/:dataset_id/documents/:document_id", r.documentHandler.UpdateDatasetDocument)
				datasets.DELETE("/:dataset_id/documents", r.documentHandler.DeleteDocuments)
				datasets.POST("/:dataset_id/documents/parse", r.chunkHandler.ParseDocuments)
				datasets.POST("/:dataset_id/documents/stop", r.documentHandler.StopParseDocuments)
				datasets.GET("", r.datasetsHandler.ListDatasets)
				datasets.GET("/:dataset_id", r.datasetsHandler.GetDataset)
				datasets.PUT("/:dataset_id", r.datasetsHandler.UpdateDataset)
				datasets.GET("/:dataset_id/index", r.datasetsHandler.TraceIndex)
				datasets.POST("/:dataset_id/index", r.datasetsHandler.RunIndex)
				datasets.POST("/:dataset_id/chunks", r.chunkHandler.Parse)
				datasets.DELETE("/:dataset_id/chunks", r.chunkHandler.StopParsing)
				datasets.GET("/:dataset_id/ingestions/summary", r.datasetsHandler.GetIngestionSummary)
				datasets.GET("/:dataset_id/metadata/config", r.datasetsHandler.GetMetadataConfig)
				datasets.PUT("/:dataset_id/metadata/config", r.datasetsHandler.UpdateMetadataConfig)
				datasets.PUT("/:dataset_id/documents/:document_id/metadata/config", r.datasetsHandler.UpdateDocumentMetadataConfig)
				datasets.GET("/:dataset_id/ingestions", r.datasetsHandler.ListIngestionLogs)
				datasets.GET("/:dataset_id/ingestions/:log_id", r.datasetsHandler.GetIngestionLog)
				datasets.GET("/:dataset_id/graph", r.datasetsHandler.GetKnowledgeGraph)
				datasets.DELETE("/:dataset_id/index", r.datasetsHandler.DeleteIndex)
				datasets.DELETE("/:dataset_id/:index_type", r.datasetsHandler.DeleteIndex)
				datasets.POST("/:dataset_id/embedding/check", r.datasetsHandler.CheckEmbedding)
				datasets.POST("", r.datasetsHandler.CreateDataset)
				datasets.DELETE("", r.datasetsHandler.DeleteDatasets)
				datasets.POST("/search", r.datasetsHandler.SearchDatasets)
				datasets.POST("/:dataset_id/search", r.datasetsHandler.SearchDataset)
				datasets.GET("/:dataset_id/documents", r.documentHandler.ListDatasetDocuments)
				datasets.POST("/:dataset_id/documents", r.documentHandler.UploadDocuments)
				datasets.GET("/tags/aggregation", r.datasetsHandler.AggregateTags)
				datasets.GET("/:dataset_id/documents/:document_id/chunks", r.chunkHandler.ListChunks)
				datasets.POST("/:dataset_id/documents/:document_id/chunks", r.chunkHandler.AddChunk)
				datasets.PATCH("/:dataset_id/documents/:document_id/chunks", r.chunkHandler.SwitchChunks)
				datasets.DELETE("/:dataset_id/documents/:document_id/chunks", r.chunkHandler.RemoveChunks)
				datasets.PATCH("/:dataset_id/documents/:document_id/chunks/:chunk_id", r.chunkHandler.UpdateChunk)
				datasets.GET("/:dataset_id/documents/:document_id/chunks/:chunk_id", r.chunkHandler.Get)
				datasets.GET("/metadata/flattened", r.datasetsHandler.ListMetadataFlattened)
				datasets.GET("/:dataset_id/metadata/summary", r.documentHandler.MetadataSummaryByDataset)
				datasets.GET("/:dataset_id/tags", r.datasetsHandler.ListTags)
				datasets.PUT("/:dataset_id/tags", r.datasetsHandler.RenameTag)
				datasets.DELETE("/:dataset_id/tags", r.datasetsHandler.RemoveTags)
			}

			// Memory routes
			memory := v1.Group("/memories")
			{
				memory.POST("", r.memoryHandler.CreateMemory)
				memory.PUT("/:memory_id", r.memoryHandler.UpdateMemory)
				memory.DELETE("/:memory_id", r.memoryHandler.DeleteMemory)
				memory.GET("", r.memoryHandler.ListMemories)
				memory.GET("/:memory_id/config", r.memoryHandler.GetMemoryConfig)
				memory.GET("/:memory_id", r.memoryHandler.GetMemoryMessages)
			}

			v1.POST("/llm/aimlapi/authorize/start", r.providerHandler.StartAIMLAPIAuthorization)
			v1.POST("/llm/aimlapi/authorize/poll", r.providerHandler.PollAIMLAPIAuthorization)

			// provider pool route group
			provider := v1.Group("/providers")
			{
				provider.GET("", r.providerHandler.ListProviders)
				provider.PUT("", r.providerHandler.AddProvider)
				provider.GET("/:provider_name", r.providerHandler.ShowProvider)
				provider.DELETE("/:provider_name", r.providerHandler.DeleteProvider)
				provider.GET("/:provider_name/models", r.providerHandler.ListModels)
				provider.POST("/:provider_name/models/discovery", r.providerHandler.DiscoverProviderModels)
				// Gin matches the decoded URL.Path here, including escaped slashes in model IDs.
				provider.GET("/:provider_name/models/*model_name", r.providerHandler.ShowModel)
				provider.POST("/:provider_name/instances", r.providerHandler.CreateProviderInstance)
				provider.GET("/:provider_name/instances", r.providerHandler.ListProviderInstances)
				provider.GET("/:provider_name/instances/:instance_name", r.providerHandler.ShowProviderInstance)
				provider.GET("/:provider_name/instances/:instance_name/balance", r.providerHandler.ShowInstanceBalance)
				provider.POST("/:provider_name/connection", r.providerHandler.CheckConnection)
				provider.GET("/:provider_name/instances/:instance_name/connection", r.providerHandler.CheckInstanceConnection)
				provider.GET("/:provider_name/instances/:instance_name/tasks", r.providerHandler.ListTasks)
				provider.GET("/:provider_name/instances/:instance_name/tasks/:task_id", r.providerHandler.ShowTask)
				provider.PUT("/:provider_name/instances/:instance_name", r.providerHandler.AlterProviderInstance)
				provider.DELETE("/:provider_name/instances", r.providerHandler.DropProviderInstance)
				provider.GET("/:provider_name/instances/:instance_name/models", r.providerHandler.ListInstanceModels)
				provider.PATCH("/:provider_name/instances/:instance_name/models/*model_name", r.providerHandler.AlterModel)
				provider.POST("/:provider_name/instances/:instance_name/models", r.providerHandler.AddModel)
				provider.DELETE("/:provider_name/instances/:instance_name/models", r.providerHandler.DropInstanceModels)
				v1.POST("/chat/to_model", r.providerHandler.ChatToModel)
				v1.POST("/embeddings", r.providerHandler.EmbedText)
				v1.POST("/rerank", r.providerHandler.RerankDocument)
				v1.POST("/audio/transcriptions", r.providerHandler.TranscribeAudio)
				v1.POST("/audio/speech", r.providerHandler.AudioSpeech)
				v1.POST("/file/ocr", r.providerHandler.OCRFile)
				v1.POST("/file/parse", r.providerHandler.ParseFile)
			}

			v1.GET("/agents", r.agentHandler.ListAgents)
			v1.GET("/agents/tags", r.agentHandler.ListAgentTags)
			v1.POST("/agents/test_db_connection", r.agentHandler.TestDBConnection)
			v1.GET("/agents/prompts", r.agentHandler.GetPrompts)
			v1.GET("/agents/templates", r.agentHandler.ListTemplates)
			v1.GET("/agents/download", r.agentHandler.DownloadAgentFile)
			v1.PUT("/agents/:agent_id/tags", r.agentHandler.UpdateAgentTags)
			v1.GET("/agents/:agent_id/versions", r.agentHandler.ListAgentVersions)
			v1.GET("/agents/:agent_id/versions/:version_id", r.agentHandler.GetAgentVersion)
			v1.GET("/agents/:agent_id/sessions", r.agentHandler.ListAgentSessions)
			v1.POST("/agents/:agent_id/sessions", r.agentHandler.CreateAgentSession)
			v1.DELETE("/agents/:agent_id/sessions", r.agentHandler.DeleteAgentSessions)
			v1.GET("/agents/:agent_id/sessions/:session_id", r.agentHandler.GetAgentSession)
			v1.DELETE("/agents/:agent_id/sessions/:session_id", r.agentHandler.DeleteAgentSessionItem)
			v1.POST("/agents/:agent_id/upload", r.agentHandler.UploadAgentFile)
			RegisterAgentExecutionRoutes(v1, r.agentHandler)

			if r.modelHandler != nil {
				v1.GET("/all-models", r.modelHandler.ListAllModels)
				v1.GET("/all-models/*model_name", r.modelHandler.ShowModel)
			}

			models := v1.Group("/models")
			{
				models.GET("", r.providerHandler.ListTenantModels)
				models.GET("/default", r.tenantHandler.GetModels)
				models.PATCH("/default", r.tenantHandler.SetModels)
			}

			// File routes (RESTful, aligned with Python /api/v1/files)
			files := v1.Group("/files")
			{
				files.POST("", r.fileHandler.UploadFile)
				files.GET("", r.fileHandler.ListFiles)
				files.DELETE("", r.fileHandler.DeleteFiles)
				files.POST("/move", r.fileHandler.MoveFiles)
				files.POST("/link-to-datasets", r.fileHandler.LinkToDatasets)
				files.GET("/:id/ancestors", r.fileHandler.GetFileAncestors)
				files.GET("/:id/parent", r.fileHandler.GetParentFolder)
				files.GET("/:id", r.fileHandler.Download)
			}
			handler.RegisterFileCommitRoutes(v1, r.fileCommitHandler)

			// Chat routes (RESTful, aligned with Python /api/v1/chats)
			chats := v1.Group("/chats")
			{
				chats.GET("", r.chatHandler.ListChats)
				chats.POST("", r.chatHandler.Create)
				chats.PUT("/:chat_id", r.chatHandler.UpdateChat)
				chats.PATCH("/:chat_id", r.chatHandler.PatchChat)
				chats.POST("/:chat_id/sessions", r.chatSessionHandler.CreateSession)
				chats.DELETE("/:chat_id/sessions", r.chatSessionHandler.DeleteSessions)
				chats.DELETE("", r.chatHandler.BulkDeleteChats)
				chats.DELETE("/:chat_id", r.chatHandler.DeleteChat)
				chats.GET("/:chat_id", r.chatHandler.GetChat)
			}

			// Search routes (RESTful, aligned with Python /api/v1/searches)
			searches := v1.Group("/searches")
			{
				searches.GET("", r.searchHandler.ListSearches)
				searches.POST("", r.searchHandler.CreateSearch)
				searches.POST("/:search_id/completion", r.searchHandler.Completion)
				searches.POST("/:search_id/completions", r.searchHandler.Completion)
				searches.GET("/:search_id", r.searchHandler.GetSearch)
				searches.PUT("/:search_id", r.searchHandler.UpdateSearch)
				searches.DELETE("/:search_id", r.searchHandler.DeleteSearch)
			}

			// System routes (RESTful, aligned with Python /api/v1/system)
			system := v1.Group("/system")
			{
				system.GET("/configs", r.systemHandler.GetConfigs)
				system.GET("/status", r.systemHandler.GetStatus)
				system.GET("/stats", r.statsHandler.GetStats)
				for _, path := range []string{"/keys", "/tokens"} {
					system.GET(path, r.systemHandler.ListAPIKeys)
					system.POST(path, r.systemHandler.CreateKey)
					system.DELETE(path+"/:key", r.systemHandler.DeleteKey)
				}
			}

			if r.langfuseHandler != nil {
				langfuse := v1.Group("/langfuse")
				langfuse.POST("/api-key", r.langfuseHandler.SetAPIKey)
				langfuse.PUT("/api-key", r.langfuseHandler.SetAPIKey)
				langfuse.GET("/api-key", r.langfuseHandler.GetAPIKey)
				langfuse.DELETE("/api-key", r.langfuseHandler.DeleteAPIKey)
			}

			v1.POST("/messages", r.memoryHandler.AddMessage)
			v1.GET("/messages", r.memoryHandler.GetMessages)
			v1.GET("/messages/search", r.memoryHandler.SearchMessage)
			v1.GET("/messages/:memory_message/content", r.memoryHandler.GetMessageContent)
			v1.DELETE("/messages/:memory_message", r.memoryHandler.ForgetMessage)
			v1.PUT("/messages/:memory_message", r.memoryHandler.UpdateMessage)
		}

		// The metadata writer shares the Python API's team authorization contract.
		authorized.POST("/v1/kb/update_metadata_setting", r.datasetsHandler.UpdateMetadataSetting)
		authorized.POST("/api/v1/tenant/chunk_store", r.chunkStoreHandler.CreateChunkStore)
		authorized.DELETE("/api/v1/tenant/chunk_store", r.chunkStoreHandler.DeleteChunkStore)
		authorized.POST("/api/v1/tenant/dev_insert_chunks_from_file", r.chunkStoreHandler.InsertChunksFromFile)

		// Document routes (metadata-oriented, web-style)
		doc := authorized.Group("/v1/document")
		{
			doc.POST("/list", r.documentHandler.ListDocumentsByKB)
			doc.POST("/metadata/summary", r.documentHandler.MetadataSummary)
			authorized.POST("/api/v1/document/set_meta", r.documentHandler.SetMeta)
			authorized.POST("/api/v1/document/delete_meta", r.documentHandler.DeleteMeta)
		}

		// Chat channel management
		channels := v1.Group("/chat-channels")
		{
			channels.POST("", r.chatChannelHandler.CreateChatChannel)
			channels.GET("", r.chatChannelHandler.ListChatChannel)
			channels.GET("/:channel_id", r.chatChannelHandler.GetChatChannel)
			channels.GET("/:channel_id/runtime", r.chatChannelHandler.GetChatChannelRuntime)
			channels.GET("/:channel_id/pairing", r.chatChannelHandler.GetPairing)
			channels.PATCH("/:channel_id", r.chatChannelHandler.UpdateChatChannel)
			channels.DELETE("/:channel_id", r.chatChannelHandler.DeleteChatChannel)
		}

		// Connector routes
		connector := authorized.Group("/v1/connector")
		{
			connector.GET("/list", r.connectorHandler.ListConnectors)
		}

		// Search routes (legacy; list migrated to /api/v1/searches)
		search := authorized.Group("/v1/search")
		{
			search.POST("/list", r.searchHandler.ListSearches)
		}

		// File routes (legacy helpers; list/upload migrated to /api/v1/files)
		file := authorized.Group("/v1/file")
		{
			file.GET("/root_folder", r.fileHandler.GetRootFolder)
			file.GET("/parent_folder", r.fileHandler.GetParentFolder)
			file.GET("/all_parent_folder", r.fileHandler.GetAllParentFolders)
		}
	}

	// API routes listing
	engine.GET("/docs", func(c *gin.Context) {
		routes := engine.Routes()
		type routeInfo struct {
			Method string `json:"method"`
			Path   string `json:"path"`
		}
		var list []routeInfo
		for _, r := range routes {
			list = append(list, routeInfo{Method: r.Method, Path: r.Path})
		}
		c.JSON(200, gin.H{
			"title":  "MultiRAG Go API",
			"routes": list,
			"total":  len(list),
		})
	})

	// Handle undefined routes
	engine.NoRoute(handler.HandleNoRoute)
}

func (r *Router) registerLoginRoutes(public *gin.RouterGroup) {
	public.GET("/auth/login/channels", r.userHandler.GetLoginChannels)
	public.GET("/auth/login/:channel", r.userHandler.OAuthLogin)
}
