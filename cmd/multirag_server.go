package main

import (
	datasetsvc "multirag/internal/service/dataset"
	docsvc "multirag/internal/service/document"
	filesvc "multirag/internal/service/file"

	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"multirag/internal/admin"
	"multirag/internal/common"
	ingestion "multirag/internal/ingestion/service"
	"multirag/internal/server"
	"multirag/internal/server/local"
	"multirag/internal/service/chunk"
	"multirag/internal/skills"
	"multirag/internal/storage"
	"multirag/internal/syncer"
	"multirag/internal/utility"
	"net"
	"net/http"
	"os"
	"os/signal"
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
	"multirag/internal/engine/clickhouse"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/handler"
	_ "multirag/internal/ingestion/wire"
	"multirag/internal/router"
	"multirag/internal/service"
	"multirag/internal/service/graph"
	"multirag/internal/service/nlp"
	"multirag/internal/tokenizer"
)

type serverArgs struct {
	mode, configPath, name, adminHost        string
	port, adminPort                          int
	debug, initSuperuser, version, migrateDB bool
}

func parseArgs(argv []string, output io.Writer) (serverArgs, error) {
	var args serverArgs
	fs := flag.NewFlagSet("multirag", flag.ContinueOnError)
	fs.SetOutput(output)
	fs.Usage = func() {
		fmt.Fprintln(output, "Usage: multirag --api | --admin | --ingestor | --syncer [options]")
		fs.PrintDefaults()
	}
	modes := []string{"api", "admin", "ingestor", "syncer"}
	flags := make(map[string]*bool)
	for _, mode := range modes {
		flags[mode] = fs.Bool(mode, false, "Start the "+mode+" service")
	}
	fs.StringVar(&args.configPath, "config", "", "Service configuration")
	fs.StringVar(&args.configPath, "f", "", "Service configuration")
	fs.IntVar(&args.port, "port", 0, "HTTP listener port")
	fs.IntVar(&args.port, "p", 0, "HTTP listener port")
	fs.StringVar(&args.name, "name", "", "Heartbeat identity")
	fs.StringVar(&args.adminHost, "admin-host", "", "Heartbeat destination (host:port)")
	fs.IntVar(&args.adminPort, "admin-port", 0, "Heartbeat port when --admin-host is a hostname")
	fs.BoolVar(&args.debug, "debug", false, "Enable debug logging")
	fs.BoolVar(&args.migrateDB, "migrate", false, "Migrate the independent Go database before startup (api, admin or ingestor)")
	fs.BoolVar(&args.initSuperuser, "init-superuser", false, "Initialize administrator account in admin mode")
	fs.BoolVar(&args.version, "version", false, "Print version")
	fs.BoolVar(&args.version, "v", false, "Print version")
	if err := fs.Parse(argv); err != nil {
		return args, err
	}
	if fs.NArg() != 0 {
		return args, fmt.Errorf("unexpected positional arguments")
	}
	for _, mode := range modes {
		if *flags[mode] {
			if args.mode != "" {
				return args, errors.New("choose exactly one service")
			}
			args.mode = mode
		}
	}
	if args.version {
		return args, nil
	}
	if args.mode == "" {
		fs.Usage()
		if len(argv) == 0 {
			return args, flag.ErrHelp
		}
		return args, errors.New("missing service mode")
	}
	if args.migrateDB && args.mode == "syncer" {
		return args, errors.New("--migrate is unavailable for the read-only syncer")
	}
	if args.initSuperuser && args.mode != "admin" {
		return args, errors.New("--init-superuser requires --admin")
	}
	supplied := map[string]bool{}
	fs.Visit(func(f *flag.Flag) { supplied[f.Name] = true })
	if supplied["port"] || supplied["p"] {
		if args.mode != "api" && args.mode != "admin" || args.port < 1 || args.port > 65535 {
			return args, errors.New("invalid HTTP listener port or mode")
		}
	}
	if supplied["admin-host"] || supplied["admin-port"] {
		if args.mode == "admin" {
			return args, errors.New("unexpected heartbeat destination in admin mode")
		}
		if strings.Contains(args.adminHost, ":") {
			host, p, err := net.SplitHostPort(args.adminHost)
			if err != nil || host == "" || supplied["admin-port"] {
				return args, errors.New("invalid or ambiguous --admin-host")
			}
			args.adminHost = host
			args.adminPort, err = strconv.Atoi(p)
			if err != nil {
				return args, err
			}
		} else if supplied["admin-host"] && (args.adminHost == "" || !supplied["admin-port"]) {
			return args, errors.New("expected --admin-host host:port")
		}
		if args.adminPort < 1 || args.adminPort > 65535 {
			return args, errors.New("invalid admin port")
		}
	}
	if args.name == "" && args.mode == "ingestor" {
		args.name = "ingestor_server_" + utility.GenerateUUID()
	}
	if args.name == "" && args.mode == "syncer" {
		args.name = "syncer_server_" + utility.GenerateUUID()
	}
	return args, nil
}

func main() {
	args, err := parseArgs(os.Args[1:], os.Stderr)
	if errors.Is(err, flag.ErrHelp) {
		return
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	if args.version {
		fmt.Printf("MultiRAG version: %s\n", common.GetMultiRAGVersion())
		return
	}
	if err = run(args); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func run(args serverArgs) (err error) {
	serviceName := args.name
	if serviceName == "" {
		serviceName = "multirag-" + args.mode
	}
	if err := common.Init("info", common.FileOutput{}, serviceName); err != nil {
		return err
	}
	defer common.Sync()
	server.SetLogger(common.Logger)
	if err := server.Init(args.configPath); err != nil {
		return fmt.Errorf("load config: %w", err)
	}
	cfg := server.GetConfig()
	if args.adminHost != "" {
		cfg.Admin.Host = args.adminHost
	}
	if args.adminPort > 0 {
		cfg.Admin.Port = args.adminPort
	}
	if args.port > 0 {
		if args.mode == "admin" {
			cfg.Admin.Port = args.port
		} else {
			cfg.Server.Port = args.port
		}
	}
	if args.debug {
		cfg.Log.Level = "debug"
	}
	if cfg.Log.Level == "" {
		cfg.Log.Level = "info"
	}
	logPath := cfg.Log.Path
	if logPath == "" {
		logPath = args.mode + "_server.log"
	}
	if err := common.Init(cfg.Log.Level, common.FileOutput{Path: logPath, MaxSize: cfg.Log.MaxSize, MaxBackups: cfg.Log.MaxBackups, MaxAge: cfg.Log.MaxAge, Compress: common.ResolveCompress(cfg.Log.Compress)}, serviceName); err != nil {
		return fmt.Errorf("configure logging: %w", err)
	}
	server.SetLogger(common.Logger)
	if args.mode == "api" || args.mode == "admin" {
		ctx, cancel := context.WithTimeout(context.Background(), server.DefaultConnectTimeout)
		err = server.StartServer(ctx, serviceName)
		cancel()
		if err != nil {
			return fmt.Errorf("start server tracing: %w", err)
		}
		defer func() {
			ctx, cancel := context.WithTimeout(context.Background(), 2*server.DefaultConnectTimeout)
			defer cancel()
			err = errors.Join(err, server.ShutdownServer(ctx))
		}()
	}
	switch args.mode {
	case "api":
		if cfg.Server.Port < 1 || cfg.Server.Port > 65535 {
			return errors.New("invalid configured API port")
		}
		return runAPI(cfg, args.name, args.migrateDB)
	case "admin":
		if cfg.Admin.Port < 1 || cfg.Admin.Port > 65535 {
			return errors.New("invalid configured admin port")
		}
		return runAdmin(cfg, args.initSuperuser, args.migrateDB)
	case "ingestor":
		return runIngestor(cfg, args.name, args.migrateDB)
	case "syncer":
		return runSyncer(cfg, args.name)
	default:
		return errors.New("unsupported service")
	}
}

func runSyncer(cfg *server.Config, name string) error {
	if err := dao.ConnectDB(); err != nil {
		return err
	}
	db, err := dao.DB.DB()
	if err != nil {
		return err
	}
	defer db.Close()
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM, syscall.SIGQUIT, syscall.SIGUSR2)
	defer stop()
	worker := syncer.NewSyncer(cfg.FileSyncer.MaxConcurrentSyncs, time.Duration(cfg.FileSyncer.SyncInterval)*time.Second)
	reporter := startHeartbeat(common.ServerTypeFileSyncer, name)
	if reporter != nil {
		defer reporter.Stop()
	}
	common.Info("Syncer observes pending work. Python handles connector execution.")
	return worker.Run(ctx, dao.DB)
}

func runAPI(config *server.Config, name string, migrateDB bool) error {
	common.Info("Server mode", zap.String("mode", config.Server.Mode))

	server.PrintAll()

	// Initialize database
	if err := dao.InitDB(migrateDB); err != nil {
		return fmt.Errorf("initialize database: %w", err)
	}

	if err := loadModelCatalog(); err != nil {
		return fmt.Errorf("load global model catalog: %w", err)
	}

	// Initialize doc engine
	if err := engine.Init(&config.DocEngine); err != nil {
		return fmt.Errorf("initialize doc engine: %w", err)
	}
	defer engine.Close()

	// Initialize Redis cache
	if err := redisengine.Init(&config.Redis); err != nil {
		return fmt.Errorf("initialize Redis: %w", err)
	}
	defer redisengine.Close()

	if err := storage.InitStorageFactory(); err != nil {
		return fmt.Errorf("initialize storage factory: %w", err)
	}
	defer storage.CloseStorage()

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
		return fmt.Errorf("initialize tokenizer: %w", err)
	}
	defer tokenizer.Close()

	// Initialize global QueryBuilder using tokenizer's DictPath
	if err := nlp.InitQueryBuilderFromTokenizer(tokenizerCfg.DictPath); err != nil {
		return fmt.Errorf("initialize query builder: %w", err)
	}

	if config.Ingestor.MQType != "" {
		if err := engine.InitMessageQueueEngine(config.Ingestor.MQType); err != nil {
			return fmt.Errorf("initialize document queue: %w", err)
		}
		defer engine.GetMessageQueueEngine().Close()
	}
	defer common.Info("Server exited")
	return startServer(config, name)
}

func startServer(config *server.Config, name string) error {

	// Gin debug redirects print raw URLs. The application level is controlled by zap.
	gin.SetMode(gin.ReleaseMode)

	// Initialize service layer
	userService := service.NewUserService()
	documentService := docsvc.NewDocumentService()
	datasetsService := datasetsvc.NewDatasetService()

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
	statsService := service.NewStatsService()
	connectorService := service.NewConnectorService()
	searchService := service.NewSearchService()
	fileService := filesvc.NewFileService()
	memoryService := service.NewMemoryService()
	taskService := service.NewTaskService(dao.DB, redisengine.Get().GetClient())
	documentService.SetDocumentStopService(docsvc.NewDocumentStopService(dao.DB, redisengine.Get().GetClient()))

	// Initialize handler layer
	authHandler := handler.NewAuthHandler()
	userHandler := handler.NewUserHandler(userService)
	tenantHandler := handler.NewTenantHandler(tenantService, userService)
	documentHandler := handler.NewDocumentHandler(documentService)
	datasetsHandler := handler.NewDatasetsHandler(datasetsService)
	systemHandler := handler.NewSystemHandler(systemService)
	statsHandler := handler.NewStatsHandler(statsService)
	chunkStoreHandler := handler.NewChunkStoreHandler(service.NewChunkStoreService())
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
	chatHandler.SetAudioModels(modelProviderService)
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
		KG: graph.NewPipeline(store),
	})

	// Initialize router
	agentService := service.NewAgentServiceWithMemory(memoryService)
	agentHandler := handler.NewAgentHandler(agentService)
	botHandler := handler.NewBotHandler(service.NewBotService(agentService, chatSessionService))
	r := router.NewRouter(authHandler, userHandler, tenantHandler, documentHandler, datasetsHandler, systemHandler, statsHandler, chunkStoreHandler, chunkHandler, chatHandler, chatChannelHandler, langfuseHandler, chatSessionHandler, connectorHandler, searchHandler, fileHandler, memoryHandler, providerHandler, taskHandler, openaiChatHandler, agentHandler, botHandler)
	r.SetMCPServerHandler(handler.NewMCPServerHandler(datasetsService.ListMCPDatasets, chatService.ListMCPChats, datasetsService.MCPRetrieval))
	r.SetSearchbotHandler(searchbotHandler)
	r.SetModelHandler(handler.NewModelHandler(modelProviderService))
	r.SetFileCommitHandler(handler.NewFileCommitHandler(filesvc.NewFileCommitService()))
	r.SetPluginHandler(pluginHandler)
	r.SetDifyRetrievalHandler(difyHandler)

	// Create Gin engine
	ginEngine := gin.New()
	server.TraceRequests(ginEngine)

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
	return server.WithExtensions(
		func() error { return serveAPI(config, name, ginEngine) },
		func() (func(), error) {
			return handler.AttachSkillCore(ginEngine, config, skills.New(dao.DB, nil, nil, nil).Authenticate, func(ctx context.Context, tenant string) (any, error) {
				return (&skills.LegacyModels{DB: dao.DB, Providers: dao.GetModelProviderManager()}).List(ctx, tenant)
			}, coreStore)
		},
		func() (func(), error) { return skills.Attach(ginEngine, config), nil },
	)
}

func serveAPI(config *server.Config, name string, ginEngine *gin.Engine) error {

	// Create HTTP server
	addr := net.JoinHostPort(config.Server.Host, strconv.Itoa(config.Server.Port))
	srv := &http.Server{
		Addr:    addr,
		Handler: ginEngine,
	}

	// Notify the caller of bind failures so that extension defers still run.
	listenErr := make(chan error, 1)
	go func() {
		common.Info(
			"\n     __  ___      ____  _ ____  ___   ______\n" +
				"    /  |/  /_  __/ / /_(_) __ \\/   | / ____/\n" +
				"   / /|_/ / / / / / __/ / /_/ / /| |/ / __  \n" +
				"  / /  / / /_/ / / /_/ / _, _/ ___ / /_/ /  \n" +
				" /_/  /_/\\__,_/_/\\__/_/_/ |_/_/  |_\\____/   \n",
		)
		common.Info(fmt.Sprintf("MultiRAG Go Version: %s", common.GetMultiRAGVersion()))
		common.Info(fmt.Sprintf("Server starting on port: %d", config.Server.Port))
		listenErr <- srv.ListenAndServe()
	}()

	// Get local IP address for heartbeat reporting
	localIP, err := utility.GetLocalIP()
	if err != nil {
		common.Warn("Unable to resolve heartbeat IPv4 address; using loopback", zap.Error(err))
		localIP = "127.0.0.1"
	}

	// Initialize and start heartbeat reporter to admin server
	if name == "" {
		name = fmt.Sprintf("multirag-server-%d", config.Server.Port)
	}
	heartbeatService := service.NewHeartbeatSender(
		common.Logger,
		common.ServerTypeAPI,
		name,
		localIP,
		config.Server.Port,
	)
	if err := heartbeatService.InitHTTPClient(); err != nil {
		common.Warn("Failed to initialize heartbeat service", zap.Error(err))
	} else {
		heartbeatReporter := utility.NewScheduledTask("Heartbeat reporter", 3*time.Second, func() {
			if err := heartbeatService.SendHeartbeat(); err == nil {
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
	var sig os.Signal
	select {
	case err := <-listenErr:
		return fmt.Errorf("serve API: %w", err)
	case sig = <-quit:
	}

	common.Info(fmt.Sprintf("Receives %s signal to shutdown server", strings.ToUpper(sig.String())))
	common.Info("Shutting down server...")

	// Create context with timeout for graceful shutdown
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()

	// Shutdown server
	return shutdownServer(ctx, srv)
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
			if item.ModelID != nil && *item.ModelID != "" {
				return string(*item.ModelID), nil
			}
			if item.ModelName != nil && item.ModelInstance != nil && item.ModelProvider != nil {
				return strings.Join([]string{*item.ModelName, *item.ModelInstance, *item.ModelProvider}, "@"), nil
			}
		}
		return "", audio.ErrTTSEngineNotConfigured
	}))
}

func setAdminGinMode(mode string) {
	if mode != gin.DebugMode {
		gin.SetMode(gin.ReleaseMode)
		return
	}
	// Gin redirect diagnostics interpolate the full request URI, including
	// credentials. Keep route diagnostics but never forward request values.
	gin.DebugPrintFunc = func(format string, values ...any) {
		if strings.HasPrefix(format, "redirecting request") {
			return
		}
		fmt.Fprintf(gin.DefaultWriter, format, values...)
	}
	gin.SetMode(gin.DebugMode)
}

func runAdmin(cfg *server.Config, initSuperuser, migrateDB bool) (err error) {
	setAdminGinMode(cfg.Server.Mode)
	common.Info("Server mode", zap.String("mode", gin.Mode()))

	// Initialize database
	if err := dao.InitDB(migrateDB); err != nil {
		return fmt.Errorf("initialize admin database: %w", err)
	}

	if err := loadModelCatalog(); err != nil {
		return fmt.Errorf("load global model catalog: %w", err)
	}

	// Initialize doc engine
	if err := engine.Init(&cfg.DocEngine); err != nil {
		return fmt.Errorf("initialize doc engine: %w", err)
	}
	defer engine.Close()

	// Initialize Redis cache
	if err := redisengine.Init(&cfg.Redis); err != nil {
		return fmt.Errorf("initialize Redis: %w", err)
	}
	defer redisengine.Close()

	if err := storage.InitStorageFactory(); err != nil {
		common.Warn("Admin storage unavailable", zap.Error(err))
	} else {
		defer storage.CloseStorage()
	}
	// The admin server can still serve reads when the ingestion queue is unavailable.
	if err := engine.InitMessageQueueEngine(cfg.Ingestor.MQType); err != nil {
		common.Warn("Ingestion message queue unavailable", zap.Error(err))
	} else {
		defer engine.GetMessageQueueEngine().Close()
	}

	// Initialize server variables (runtime variables that can change during operation)
	// This must be done after Cache is initialized
	if err := server.InitVariables(redisengine.Get()); err != nil {
		common.Warn("Failed to initialize server variables from Redis, using defaults", zap.String("error", err.Error()))
	}

	adminService := admin.NewService()
	adminHandler := admin.NewHandler(adminService)

	if initSuperuser {
		if err := adminService.InitDefaultAdmin(); err != nil {
			return fmt.Errorf("initialize default admin user: %w", err)
		}
	}

	// The admin inventory is the only consumer. A probe can retry a failed
	// startup connection without making ClickHouse an API dependency.
	if cfg.ClickHouse.Enabled {
		if err := clickhouse.Init(&cfg.ClickHouse, context.Background()); err != nil {
			common.Warn("ClickHouse unavailable at startup")
		}
		defer func() { err = errors.Join(err, clickhouse.Close()) }()
	}

	// Initialize router
	r := admin.NewRouter(adminHandler)

	// Create Gin engine
	ginEngine := gin.New()
	server.TraceRequests(ginEngine)

	ginEngine.Use(common.GinLogger(), gin.RecoveryWithWriter(nil))

	// Setup routes
	r.Setup(ginEngine)

	// Create HTTP server
	addr := fmt.Sprintf(":%d", cfg.Admin.Port)
	srv := &http.Server{
		Addr:    addr,
		Handler: ginEngine,
	}

	// Print version
	common.Info("MultiRAG version", zap.String("version", common.GetMultiRAGVersion()))

	// Report loaded sections without printing their values.
	server.PrintAll()

	// Print MultiRAG Admin logo
	common.Info("" +
		"\n     __  ___      ____  _ ____  ___   ______   ___       __          _     \n" +
		"    /  |/  /_  __/ / /_(_) __ \\/   | / ____/  /   | ____/ /___ ___  (_)___ \n" +
		"   / /|_/ / / / / / __/ / /_/ / /| |/ / __   / /| |/ __  / __ `__ \\/ / __ \\\n" +
		"  / /  / / /_/ / / /_/ / _, _/ ___ / /_/ /  / ___ / /_/ / / / / / / / / / /\n" +
		" /_/  /_/\\__,_/_/\\__/_/_/ |_/_/  |_\\____/  /_/  |_\\__,_/_/ /_/ /_/_/_/ /_/ \n")

	listenErr := make(chan error, 1)
	go func() {
		common.Info(fmt.Sprintf("Admin Go Version: %s", common.GetMultiRAGVersion()))
		common.Info(fmt.Sprintf("Starting MultiRAG admin server on port: %d", cfg.Admin.Port))
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			listenErr <- fmt.Errorf("start admin server: %w", err)
		}
	}()

	// Wait for interrupt signal to gracefully shutdown
	quit := make(chan os.Signal, 1)
	signal.Notify(quit, syscall.SIGINT, syscall.SIGTERM, syscall.SIGQUIT, syscall.SIGUSR2)
	defer signal.Stop(quit)
	var sig os.Signal
	select {
	case err := <-listenErr:
		return err
	case sig = <-quit:
	}

	common.Info("Received signal", zap.String("signal", sig.String()))
	common.Info("Shutting down server...")

	// Create context with timeout for graceful shutdown
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()

	// Shutdown server
	if err := srv.Shutdown(ctx); err != nil {
		return fmt.Errorf("shut down admin server: %w", err)
	}

	common.Info("Server exited")
	return nil
}

func loadModelCatalog() error {
	path, err := utility.FindConfFileInProject("all_models.json")
	if err != nil {
		return err
	}
	return dao.GetModelProviderManager().LoadAllModels(path)
}

func runIngestor(cfg *server.Config, name string, migrateDB bool) (err error) {
	if err := engine.InitMessageQueueEngine(cfg.Ingestor.MQType); err != nil {
		return fmt.Errorf("initialize message queue: %w", err)
	}
	queue := engine.GetMessageQueueEngine()
	if err := dao.InitDB(migrateDB); err != nil {
		return errors.Join(err, queue.Close())
	}
	db, err := dao.DB.DB()
	if err != nil {
		return errors.Join(err, queue.Close())
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM, syscall.SIGQUIT, syscall.SIGUSR2)
	defer stop()
	if err := tokenizer.Init(&tokenizer.PoolConfig{}); err != nil {
		return errors.Join(err, queue.Close(), db.Close())
	}
	defer tokenizer.Close()
	if err := storage.InitStorageFactory(); err != nil {
		return errors.Join(err, queue.Close(), db.Close())
	}
	defer func() { err = errors.Join(err, storage.CloseStorage()) }()
	if err := loadModelCatalog(); err != nil {
		return errors.Join(err, queue.Close(), db.Close())
	}
	if cfg.DocEngine.Type == server.EngineMilvus {
		return errors.Join(fmt.Errorf("Go ingestion requires a writable document engine"), queue.Close(), db.Close())
	}
	if err := engine.Init(&cfg.DocEngine); err != nil {
		return errors.Join(err, queue.Close(), db.Close())
	}
	defer engine.Close()
	// Configured Redis enables per-attempt checkpoints for the NATS worker.
	// Absent Redis configuration still permits a checkpoint-free deployment.
	if cfg.Redis.Host != "" {
		if err := redisengine.Init(&cfg.Redis); err != nil {
			return errors.Join(fmt.Errorf("initialize ingestion checkpoints: %w", err), queue.Close(), db.Close())
		}
		defer func() { err = errors.Join(err, redisengine.Close()) }()
	}
	// Limit concurrent document pipelines, including CPU-heavy PDF parsing.
	ingestor := ingestion.NewIngestor(name, 2)

	reporter := startHeartbeat(common.ServerTypeWorker, name)
	if reporter != nil {
		defer reporter.Stop()
	}
	workerErrors := make(chan error, 1)
	go func() { workerErrors <- ingestor.Start() }()
	select {
	case err = <-workerErrors:
	case <-ctx.Done():
		stop, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		if stopErr := ingestor.Stop(stop); stopErr != nil {
			return stopErr
		}
		err = <-workerErrors
	}
	return errors.Join(err, queue.Close(), db.Close())
}

func startHeartbeat(kind common.ServerType, name string) *utility.ScheduledTask {
	localIP, err := utility.GetLocalIP()
	if err != nil {
		common.Warn("Unable to resolve heartbeat IPv4 address; using loopback", zap.Error(err))
		localIP = "127.0.0.1"
	}
	sender := service.NewHeartbeatSender(common.Logger, kind, name, localIP, -1)
	if err := sender.InitHTTPClient(); err != nil {
		common.Warn("Failed to initialize heartbeat service", zap.Error(err))
	} else {
		reporter := utility.NewScheduledTask("Heartbeat reporter", 3*time.Second, func() {
			if err := sender.SendHeartbeat(); err != nil {
				common.Warn("Failed to report worker heartbeat", zap.Error(err))
			}
		})
		reporter.Start()
		return reporter
	}

	return nil
}
