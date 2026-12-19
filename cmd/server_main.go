package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"multirag/internal/common"
	"multirag/internal/server"
	"multirag/internal/server/local"
	"multirag/internal/service/chunk"
	"multirag/internal/skills"
	"multirag/internal/storage"
	"multirag/internal/utility"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/gin-gonic/gin"
	"go.uber.org/zap"

	"multirag/internal/agent/audio"
	"multirag/internal/agent/component"
	"multirag/internal/agent/tool"
	"multirag/internal/dao"
	"multirag/internal/engine"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/handler"
	"multirag/internal/router"
	"multirag/internal/service"
	"multirag/internal/service/kg"
	"multirag/internal/service/nlp"
	"multirag/internal/tokenizer"
)

func printHelp() {
	fmt.Fprintf(os.Stderr, "Usage: %s [OPTIONS]\n\n", os.Args[0])
	fmt.Fprintf(os.Stderr, "MultiRAG Server - Enterprise-grade RAG engine based on deep document understanding\n\n")
	fmt.Fprintf(os.Stderr, "Options:\n")
	fmt.Fprintf(os.Stderr, "  -p, --port int\tServer port (overrides config file)\n")
	fmt.Fprintln(os.Stderr, "  --config string  Path to configuration file")
	fmt.Fprintln(os.Stderr, "  -v, --version    Print version information and exit")
	fmt.Fprintln(os.Stderr, "  --debug          Enable debug-level logging")
	fmt.Fprintf(os.Stderr, "  -h, --help   \tShow this help message and exit\n")
	fmt.Fprintf(os.Stderr, "\nExamples:\n")
	fmt.Fprintf(os.Stderr, "  %s           # Start server with config file port\n", os.Args[0])
	fmt.Fprintf(os.Stderr, "  %s -p 8080   # Start server on port 8080\n", os.Args[0])
	fmt.Fprintf(os.Stderr, "  %s --port 8080 # Start server on port 8080\n", os.Args[0])
}

func main() {
	// Parse command line flags
	var portFlag int
	flag.IntVar(&portFlag, "port", 0, "Server port (overrides config file)")
	flag.IntVar(&portFlag, "p", 0, "Server port (shorthand, overrides config file)")
	var debugFlag bool
	flag.BoolVar(&debugFlag, "debug", false, "Enable debug-level logging")
	var versionFlag bool
	flag.BoolVar(&versionFlag, "version", false, "Print version information and exit")
	flag.BoolVar(&versionFlag, "v", false, "Print version information and exit")

	configPath := flag.String("config", "", "Path to configuration file")

	// Custom help message
	flag.Usage = printHelp

	flag.Parse()
	if versionFlag {
		fmt.Printf("MultiRAG version: %s\n", utility.GetMultiRAGVersion())
		return
	}

	// Initialize logger with default level
	if err := common.Init("info", common.FileOutput{}); err != nil {
		panic(fmt.Sprintf("Failed to initialize logger: %v", err))
	}

	defer common.Sync()
	server.SetLogger(common.Logger)

	// Initialize configuration
	if err := server.Init(*configPath); err != nil {
		common.Fatal("Failed to initialize config", zap.Error(err))
	}

	// Override port with command line argument if provided
	config := server.GetConfig()
	if portFlag > 0 {
		config.Server.Port = portFlag
		common.Info("Port overridden by command line argument", zap.Int("port", portFlag))
	}

	if config.Server.Port == 0 {
		common.Fatal("Server port is not configured. Please specify via --port flag or config file.")
	}

	if debugFlag {
		config.Log.Level = "debug"
	}

	if config.Log.Level == "" {
		config.Log.Level = "info"
	}
	fileOut := common.FileOutput{
		Path:       "server_main.log",
		MaxSize:    config.Log.MaxSize,
		MaxBackups: config.Log.MaxBackups,
		MaxAge:     config.Log.MaxAge,
		Compress:   common.ResolveCompress(config.Log.Compress),
	}
	if config.Log.Path != "" {
		fileOut.Path = config.Log.Path
	}
	if err := common.Init(config.Log.Level, fileOut); err != nil {
		common.Fatal("Failed to configure logging", zap.Error(err))
	}

	common.Info("Server mode", zap.String("mode", config.Server.Mode))

	server.PrintAll()

	// Initialize database
	if err := dao.InitDB(); err != nil {
		common.Fatal("Failed to initialize database", zap.Error(err))
	}

	if err := dao.GetModelProviderManager().LoadAllModels(filepath.Join(utility.GetProjectBaseDirectory(), "configs", "all_models.json")); err != nil {
		common.Fatal("Failed to load global model catalog", zap.Error(err))
	}

	// Initialize doc engine
	if err := engine.Init(&config.DocEngine); err != nil {
		common.Fatal("Failed to initialize doc engine", zap.Error(err))
	}
	defer engine.Close()

	// Initialize Redis cache
	if err := redisengine.Init(&config.Redis); err != nil {
		common.Fatal("Failed to initialize Redis", zap.Error(err))
	}
	defer redisengine.Close()

	if err := storage.InitStorageFactory(); err != nil {
		common.Fatal("Failed to initialize storage factory", zap.Error(err))
	}

	// Initialize server variables (runtime variables that can change during operation)
	// This must be done after Cache is initialized
	if err := server.InitVariables(redisengine.Get()); err != nil {
		common.Warn("Failed to initialize server variables from Redis, using defaults", zap.String("error", err.Error()))
	}

	// Initialize admin status (default: unavailable=1)
	local.InitAdminStatus(1, "admin server not connected")

	// Initialize tokenizer (rag_analyzer)
	// DictPath is auto-detected: RAG_DICT_PATH env > ./resource > /usr/share/infinity/resource
	tokenizerCfg := &tokenizer.PoolConfig{}
	if err := tokenizer.Init(tokenizerCfg); err != nil {
		common.Fatal("Failed to initialize tokenizer", zap.Error(err))
	}
	defer tokenizer.Close()

	// Initialize global QueryBuilder using tokenizer's DictPath
	if err := nlp.InitQueryBuilderFromTokenizer(tokenizerCfg.DictPath); err != nil {
		common.Fatal("Failed to initialize query builder", zap.Error(err))
	}

	startServer(config)

	common.Info("Server exited")
}

func startServer(config *server.Config) {

	// Gin debug redirects print raw URLs. The application level is controlled by zap.
	gin.SetMode(gin.ReleaseMode)

	// Initialize service layer
	userService := service.NewUserService()
	documentService := service.NewDocumentService()
	datasetsService := service.NewDatasetService()
	kbService := service.NewKnowledgebaseService()
	modelProviderService := service.NewModelProviderService()
	chunkService := chunk.NewChunkServiceWithModels(modelProviderService)
	datasetsService.Retrieval = chunkService.ChunkService
	askService := service.NewAskService(chunkService, modelProviderService)
	tenantService := service.NewTenantServiceWithModels(modelProviderService)
	chatService := service.NewChatService()
	chatChannelService := service.NewChatChannelService()
	langfuseService := service.NewLangfuseService()
	chatSessionService := service.NewChatSessionServiceWithModels(modelProviderService, chunkService.ChunkService)
	systemService := service.NewSystemService()
	connectorService := service.NewConnectorService()
	searchService := service.NewSearchService()
	fileService := service.NewFileService()
	memoryService := service.NewMemoryService()
	taskService := service.NewTaskService(dao.DB, redisengine.Get().GetClient())
	documentService.SetDocumentStopService(service.NewDocumentStopService(dao.DB, redisengine.Get().GetClient()))

	// Initialize handler layer
	authHandler := handler.NewAuthHandler()
	userHandler := handler.NewUserHandler(userService)
	tenantHandler := handler.NewTenantHandler(tenantService, userService)
	documentHandler := handler.NewDocumentHandler(documentService)
	datasetsHandler := handler.NewDatasetsHandler(datasetsService)
	systemHandler := handler.NewSystemHandler(systemService)
	kbHandler := handler.NewKnowledgebaseHandler(kbService, userService, documentService)
	chunkHandler := handler.NewChunkHandler(chunkService, userService)
	chatHandler := handler.NewChatHandler(chatService, userService)
	chatChannelHandler := handler.NewChatChannelHandler(chatChannelService)
	langfuseHandler := handler.NewLangfuseHandler(langfuseService)
	chatSessionHandler := handler.NewChatSessionHandler(chatSessionService, userService)
	openaiChatHandler := handler.NewOpenAIChatHandler(service.NewOpenAIChatService(&chatSessionService.ChatPipelineService))
	connectorHandler := handler.NewConnectorHandler(connectorService, userService)
	searchHandler := handler.NewSearchHandler(searchService, userService)
	searchHandler.SetCompletionDependencies(askService)
	fileHandler := handler.NewFileHandler(fileService, userService)
	memoryHandler := handler.NewMemoryHandler(memoryService)
	providerHandler := handler.NewProviderHandler(userService, modelProviderService)
	taskHandler := handler.NewTaskHandler(taskService)
	searchbotService := service.NewSearchbotService(modelProviderService)
	chatHandler.SetMindMapDependencies(searchService, chunkService, searchbotService)
	searchbotHandler := handler.NewSearchbotHandlerWithAsk(searchbotService, chunkService, askService)
	pluginHandler := handler.NewPluginHandler(service.NewPluginService())
	store := engine.Get()
	if store != nil {
		tool.SetRetrievalService(tool.NewNLPRetrievalAdapterFromDeps(store))
	}
	configureTTSSynthesizer(modelProviderService, tenantService)
	difyHandler := handler.NewDifyRetrievalHandler(handler.DifyRetrievalDependencies{
		Datasets: dao.NewKnowledgebaseDAO(), Models: service.NewDifyModelBindings(modelProviderService),
		Metadata: service.NewMetadataService(), Retrieval: nlp.NewRetrievalService(store), Documents: dao.NewDocumentDAO(),
		Children: func(ctx context.Context, chunks []map[string]interface{}, owner string) ([]map[string]interface{}, error) {
			return nlp.RetrievalByChildrenChecked(ctx, chunks, []string{owner}, store)
		},
		KG: kg.NewPipeline(store),
	})

	// Initialize router
	agentService := service.NewAgentService()
	agentHandler := handler.NewAgentHandler(agentService)
	botHandler := handler.NewBotHandler(service.NewBotService(agentService, chatSessionService))
	r := router.NewRouter(authHandler, userHandler, tenantHandler, documentHandler, datasetsHandler, systemHandler, kbHandler, chunkHandler, chatHandler, chatChannelHandler, langfuseHandler, chatSessionHandler, connectorHandler, searchHandler, fileHandler, memoryHandler, providerHandler, taskHandler, openaiChatHandler, agentHandler, botHandler)
	r.SetMCPServerHandler(handler.NewMCPServerHandler(datasetsService.ListMCPDatasets, chatService.ListMCPChats, datasetsService.MCPRetrieval))
	r.SetSearchbotHandler(searchbotHandler)
	r.SetModelHandler(handler.NewModelHandler(modelProviderService))
	r.SetFileCommitHandler(handler.NewFileCommitHandler(service.NewFileCommitService()))
	r.SetPluginHandler(pluginHandler)
	r.SetDifyRetrievalHandler(difyHandler)

	// Create Gin engine
	ginEngine := gin.New()

	// Setup routes
	r.Setup(ginEngine)
	coreBlobs, blobErr := skills.NewObjectStore(config.StorageEngine.Minio)
	if blobErr != nil {
		coreBlobs = nil
	}
	var coreStore service.SkillBlobStore
	if coreBlobs != nil {
		coreStore = coreBlobs
	}
	stopCore, coreErr := handler.AttachSkillCore(ginEngine, config, skills.New(dao.DB, nil, nil, nil).Authenticate, func(ctx context.Context, tenant string) (any, error) {
		return (&skills.LegacyModels{DB: dao.DB, Providers: dao.GetModelProviderManager()}).List(ctx, tenant)
	}, coreStore)
	if coreErr != nil {
		panic(coreErr)
	}
	defer stopCore()
	stopSkills := skills.Attach(ginEngine, config)
	defer stopSkills()

	// Create HTTP server
	addr := net.JoinHostPort(config.Server.Host, strconv.Itoa(config.Server.Port))
	srv := &http.Server{
		Addr:    addr,
		Handler: ginEngine,
	}

	// Start server in a goroutine
	go func() {
		common.Info(
			"\n     __  ___      ____  _ ____  ___   ______\n" +
				"    /  |/  /_  __/ / /_(_) __ \\/   | / ____/\n" +
				"   / /|_/ / / / / / __/ / /_/ / /| |/ / __  \n" +
				"  / /  / / /_/ / / /_/ / _, _/ ___ / /_/ /  \n" +
				" /_/  /_/\\__,_/_/\\__/_/_/ |_/_/  |_\\____/   \n",
		)
		common.Info(fmt.Sprintf("MultiRAG Go Version: %s", utility.GetMultiRAGVersion()))
		common.Info(fmt.Sprintf("Server starting on port: %d", config.Server.Port))
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			common.Fatal("Failed to start server", zap.Error(err))
		}
	}()

	// Get local IP address for heartbeat reporting
	localIP, err := utility.GetLocalIP()
	if err != nil {
		common.Warn("Unable to resolve heartbeat IPv4 address; using loopback", zap.Error(err))
		localIP = "127.0.0.1"
	}

	// Initialize and start heartbeat reporter to admin server
	heartbeatService := service.NewHeartbeatSender(
		common.Logger,
		common.ServerTypeAPI,
		fmt.Sprintf("multirag-server-%d", config.Server.Port),
		localIP,
		config.Server.Port,
	)
	if err := heartbeatService.InitHTTPClient(); err != nil {
		common.Warn("Failed to initialize heartbeat service", zap.Error(err))
	} else {
		heartbeatReporter := utility.NewScheduledTask("Heartbeat reporter", 3*time.Second, func() {
			if err = heartbeatService.SendHeartbeat(); err == nil {
				local.SetAdminStatus(0, "")
			} else {
				local.SetAdminStatus(1, err.Error())
			}
		})
		heartbeatReporter.Start()
		defer heartbeatReporter.Stop()
	}

	// Wait for interrupt signal to gracefully shutdown
	quit := make(chan os.Signal, 1)
	signal.Notify(quit, syscall.SIGINT, syscall.SIGTERM, syscall.SIGQUIT, syscall.SIGUSR2)
	defer signal.Stop(quit)
	sig := <-quit

	common.Info(fmt.Sprintf("Receives %s signal to shutdown server", strings.ToUpper(sig.String())))
	common.Info("Shutting down server...")

	// Create context with timeout for graceful shutdown
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()

	// Shutdown server
	if err := shutdownServer(ctx, srv); err != nil {
		common.Fatal("Server forced to shutdown", zap.Error(err))
	}
}

// shutdownServer stops accepting HTTP requests and cancels browser sessions
// during the drain so active handlers can return before the shutdown deadline.
func shutdownServer(ctx context.Context, srv *http.Server) error {
	closer, ok := component.DefaultRuntime.(io.Closer)
	if !ok {
		return srv.Shutdown(ctx)
	}
	stopped := make(chan error, 1)
	srv.RegisterOnShutdown(func() { stopped <- closer.Close() })
	httpErr := srv.Shutdown(ctx)
	select {
	case closeErr := <-stopped:
		return errors.Join(httpErr, closeErr)
	case <-ctx.Done():
		return errors.Join(httpErr, ctx.Err())
	}
}

// configureTTSSynthesizer uses the authenticated actor's enabled TTS binding.
func configureTTSSynthesizer(provider *service.ModelProviderService, tenants *service.TenantService) {
	audio.SetModelProviderSynthesizer(audio.NewTTSDispatchFunc(provider, func(ctx context.Context, actorID string) (string, error) {
		items, err := tenants.ListTenantDefaultModelsWithContext(ctx, actorID)
		if err != nil {
			return "", err
		}
		for _, item := range items {
			if item.ModelType != "tts" || !item.Enable {
				continue
			}
			if item.ModelID != nil && *item.ModelID > 0 {
				return strconv.FormatInt(*item.ModelID, 10), nil
			}
			if item.ModelName != nil && item.ModelInstance != nil && item.ModelProvider != nil {
				return strings.Join([]string{*item.ModelName, *item.ModelInstance, *item.ModelProvider}, "@"), nil
			}
		}
		return "", audio.ErrTTSEngineNotConfigured
	}))
}
