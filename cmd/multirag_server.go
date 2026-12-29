package main

import (
	serverconfig "multirag/internal/server/config"
	datasetsvc "multirag/internal/service/dataset"
	docsvc "multirag/internal/service/document"
	filesvc "multirag/internal/service/file"

	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"multirag/internal/admin"
	"multirag/internal/channels"
	"multirag/internal/common"
	knowledgecompile "multirag/internal/ingestion/knowledge_compile"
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
	"path/filepath"
	"regexp"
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
	"multirag/internal/service/nav"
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
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM, syscall.SIGQUIT, syscall.SIGUSR2)
	defer stop()
	serviceName := args.name
	if serviceName == "" {
		serviceName = "multirag-" + args.mode
	}
	if err := common.InitLogger("info", common.FileOutput{}, serviceName); err != nil {
		return err
	}
	defer common.SyncLog()
	if err := server.Init(args.configPath, func(options *serverconfig.Settings) {
		if args.adminHost != "" {
			options.Admin.Host = args.adminHost
		}
		if args.adminPort > 0 {
			options.Admin.Port = args.adminPort
		}
		if args.port > 0 {
			if args.mode == "admin" {
				options.Admin.Port = args.port
			} else {
				options.Server.Port = args.port
			}
		}
		if args.debug {
			options.Log.Level = "debug"
		}
		if options.Log.Level == "" {
			options.Log.Level = "info"
		}
	}); err != nil {
		return fmt.Errorf("load config: %w", err)
	}
	cfg := server.GetConfig()
	logCfg := cfg.Log()
	logPath := logCfg.Path
	if logPath == "" {
		logPath = args.mode + "_server.log"
	}
	common.SyncLog()
	if err := common.InitLogger(logCfg.Level, common.FileOutput{Path: logPath, MaxSize: logCfg.MaxSize, MaxBackups: logCfg.MaxBackups, MaxAge: logCfg.MaxAge, Compress: common.ResolveCompress(logCfg.Compress)}, serviceName); err != nil {
		return fmt.Errorf("configure logging: %w", err)
	}
	if args.mode == "api" || args.mode == "admin" {
		ctx, cancel := context.WithTimeout(ctx, server.DefaultConnectTimeout)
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
		if cfg.Server().Port < 1 || cfg.Server().Port > 65535 {
			return errors.New("invalid configured API port")
		}
		return runAPI(ctx, cfg, args.name, args.migrateDB)
	case "admin":
		if cfg.Admin().Port < 1 || cfg.Admin().Port > 65535 {
			return errors.New("invalid configured admin port")
		}
		return runAdmin(ctx, cfg, args.initSuperuser, args.migrateDB)
	case "ingestor":
		return runIngestor(ctx, cfg, args.name, args.migrateDB)
	case "syncer":
		return runSyncer(ctx, cfg, args.name)
	default:
		return errors.New("unsupported service")
	}
}

func runSyncer(ctx context.Context, cfg *serverconfig.Snapshot, name string) error {
	if err := dao.ConnectDB(ctx); err != nil {
		return err
	}
	db, err := dao.DB.DB()
	if err != nil {
		return err
	}
	defer db.Close()
	worker := syncer.NewSyncer(cfg.FileSyncer().MaxConcurrentSyncs, time.Duration(cfg.FileSyncer().SyncInterval)*time.Second)
	stopHeartbeat := startHeartbeat(ctx, cfg, common.ServerTypeFileSyncer, name, -1)
	defer stopHeartbeat()
	common.Info("Syncer observes pending work. Python handles connector execution.")
	return worker.Run(ctx, dao.DB)
}

func runAPI(ctx context.Context, config *serverconfig.Snapshot, name string, migrateDB bool) error {
	common.Info("Server mode", zap.String("mode", config.Server().Mode))

	server.PrintAll()

	// Initialize database
	if err := dao.InitDB(ctx, migrateDB); err != nil {
		return fmt.Errorf("initialize database: %w", err)
	}

	if err := loadModelCatalog(); err != nil {
		return fmt.Errorf("load global model catalog: %w", err)
	}

	// Initialize doc engine
	if err := engine.Init(); err != nil {
		return fmt.Errorf("initialize doc engine: %w", err)
	}
	defer engine.Close()

	// Initialize Redis cache
	if err := redisengine.Init(ctx); err != nil {
		return fmt.Errorf("initialize Redis: %w", err)
	}
	defer redisengine.Close()

	if err := storage.Init(ctx, config.StorageEngine()); err != nil {
		return fmt.Errorf("initialize storage factory: %w", err)
	}
	defer storage.CloseStorage()

	// Initialize server variables (runtime variables that can change during operation)
	// This must be done after Cache is initialized
	if err := server.InitVariables(ctx, redisengine.Get()); err != nil {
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

	if config.Ingestor().MQType != "" {
		if err := engine.InitMessageQueueEngine(); err != nil {
			return fmt.Errorf("initialize document queue: %w", err)
		}
		defer engine.GetMessageQueueEngine().Close()
	}
	defer common.Info("Server exited")
	return startServer(ctx, config, name)
}

func startServer(ctx context.Context, config *serverconfig.Snapshot, name string) error {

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
		tool.SetRetrievalService(service.NewCanvasRetrieval(store))
		defer tool.SetRetrievalService(nil)
		nav.SetNavService(service.NewDatasetNavigation(dao.DB, store))
		defer nav.SetNavService(nil)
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

	// Explicitly enabled standalone transports only. Shared schemas remain managed
	// by the production channel supervisor.
	projectRoot := common.GetEnv(common.EnvRAGProjectBaseURL)
	if projectRoot == "" {
		projectRoot = utility.GetProjectRoot()
	}
	entry := filepath.Join(projectRoot, "api", "channels", "whatsapp", "gateway-node", "index.js")
	runtime, stopChannels := channels.Start(ctx, dao.DB, entry, os.Getenv("MULTIRAG_WHATSAPP_DATA_DIR"), os.Getenv("MULTIRAG_CHANNEL_CREDENTIALS_FILE"), chatSessionService.HandleChannelMessage)
	defer stopChannels()
	chatChannelService.SetRuntime(runtime)

	// Setup routes
	r.Setup(ginEngine)
	coreBlobs, blobErr := skills.NewObjectStore(config.StorageEngine().Minio)
	if blobErr != nil {
		coreBlobs = nil
	}
	var coreStore service.SkillBlobStore
	if coreBlobs != nil {
		coreStore = coreBlobs
	}
	return server.WithExtensions(
		func() error { return serveAPI(ctx, config, name, ginEngine) },
		func() (func(), error) {
			return handler.AttachSkillCore(ginEngine, config.DocEngine(), skills.New(dao.DB, nil, nil, nil).Authenticate, func(ctx context.Context, tenant string) (any, error) {
				return (&skills.LegacyModels{DB: dao.DB, Providers: dao.GetModelProviderManager()}).List(ctx, tenant)
			}, coreStore)
		},
		func() (func(), error) { return skills.Attach(ginEngine, config), nil },
	)
}

func serveAPI(ctx context.Context, config *serverconfig.Snapshot, name string, ginEngine *gin.Engine) error {

	// Create HTTP server
	addr := net.JoinHostPort(config.Server().Host, strconv.Itoa(config.Server().Port))
	srv := &http.Server{
		Addr:    addr,
		Handler: restHandler(ginEngine),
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
		common.Info(fmt.Sprintf("Server starting on port: %d", config.Server().Port))
		listenErr <- srv.ListenAndServe()
	}()

	if name == "" {
		name = fmt.Sprintf("multirag-server-%d", config.Server().Port)
	}
	stopHeartbeat := startHeartbeat(ctx, config, common.ServerTypeAPI, name, config.Server().Port)
	defer stopHeartbeat()

	select {
	case err := <-listenErr:
		return fmt.Errorf("serve API: %w", err)
	case <-ctx.Done():
	}

	common.Info("Shutting down server...")

	// Create context with timeout for graceful shutdown
	shutdownCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
	defer cancel()

	// Shutdown server
	return shutdownServer(shutdownCtx, srv)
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

func runAdmin(ctx context.Context, cfg *serverconfig.Snapshot, initSuperuser, migrateDB bool) (err error) {
	setAdminGinMode(cfg.Server().Mode)
	common.Info("Server mode", zap.String("mode", gin.Mode()))

	// Initialize database
	if err := dao.InitDB(ctx, migrateDB); err != nil {
		return fmt.Errorf("initialize admin database: %w", err)
	}

	if err := loadModelCatalog(); err != nil {
		return fmt.Errorf("load global model catalog: %w", err)
	}

	// Initialize doc engine
	if err := engine.Init(); err != nil {
		return fmt.Errorf("initialize doc engine: %w", err)
	}
	defer engine.Close()

	// Initialize Redis cache
	if err := redisengine.Init(ctx); err != nil {
		return fmt.Errorf("initialize Redis: %w", err)
	}
	defer redisengine.Close()

	if err := storage.Init(ctx, cfg.StorageEngine()); err != nil {
		common.Warn("Admin storage unavailable", zap.Error(err))
	} else {
		defer storage.CloseStorage()
	}
	// The admin server can still serve reads when the ingestion queue is unavailable.
	if err := engine.InitMessageQueueEngine(); err != nil {
		common.Warn("Ingestion message queue unavailable", zap.Error(err))
	} else {
		defer engine.GetMessageQueueEngine().Close()
	}

	// Initialize server variables (runtime variables that can change during operation)
	// This must be done after Cache is initialized
	if err := server.InitVariables(ctx, redisengine.Get()); err != nil {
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
	if cfg.ClickHouse().Enabled {
		analytics := cfg.ClickHouse()
		if err := clickhouse.Init(&analytics, ctx); err != nil {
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
	addr := fmt.Sprintf(":%d", cfg.Admin().Port)
	srv := &http.Server{
		Addr:    addr,
		Handler: restHandler(ginEngine),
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
		common.Info(fmt.Sprintf("Starting MultiRAG admin server on port: %d", cfg.Admin().Port))
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			listenErr <- fmt.Errorf("start admin server: %w", err)
		}
	}()

	select {
	case err := <-listenErr:
		return err
	case <-ctx.Done():
	}

	common.Info("Shutting down server...")

	// Create context with timeout for graceful shutdown
	shutdownCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
	defer cancel()

	// Shutdown server
	if err := srv.Shutdown(shutdownCtx); err != nil {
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

func runIngestor(ctx context.Context, cfg *serverconfig.Snapshot, name string, migrateDB bool) (err error) {
	if err := engine.InitMessageQueueEngine(); err != nil {
		return fmt.Errorf("initialize message queue: %w", err)
	}
	queue := engine.GetMessageQueueEngine()
	defer func() { err = errors.Join(err, queue.Close()) }()
	if err := dao.InitDB(ctx, migrateDB); err != nil {
		return err
	}
	db, err := dao.DB.DB()
	if err != nil {
		return err
	}

	defer func() { err = errors.Join(err, db.Close()) }()

	if err := tokenizer.Init(&tokenizer.PoolConfig{}); err != nil {
		return err
	}
	defer tokenizer.Close()
	if err := storage.Init(ctx, cfg.StorageEngine()); err != nil {
		return err
	}
	defer func() { err = errors.Join(err, storage.CloseStorage()) }()
	if err := loadModelCatalog(); err != nil {
		return err
	}
	if cfg.DocEngine().Type == serverconfig.EngineMilvus {
		return errors.New("Go ingestion requires a writable document engine")
	}
	if err := engine.Init(); err != nil {
		return err
	}
	defer engine.Close()
	// Configured Redis enables per-attempt checkpoints for the NATS worker.
	// Absent Redis configuration still permits a checkpoint-free deployment.
	if cfg.Redis().Host != "" {
		if err := redisengine.Init(ctx); err != nil {
			return fmt.Errorf("initialize ingestion checkpoints: %w", err)
		}
		defer func() { err = errors.Join(err, redisengine.Close()) }()
	}
	nav.SetNavService(service.NewDatasetNavigation(dao.DB, engine.Get()))
	defer nav.SetNavService(nil)
	knowledgecompile.SetCompilerConcurrency(cfg.Ingestor().CompilerPoolSize)
	// Limit concurrent document pipelines, including CPU-heavy PDF parsing.
	ingestor := ingestion.NewIngestor(name, 2)

	stopHeartbeat := startHeartbeat(ctx, cfg, common.ServerTypeWorker, name, -1)
	defer stopHeartbeat()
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
	return err
}

func startHeartbeat(ctx context.Context, cfg *serverconfig.Snapshot, kind common.ServerType, name string, port int) func() {
	localIP, err := utility.GetLocalIP()
	if err != nil {
		common.Warn("Unable to resolve heartbeat IPv4 address; using loopback", zap.Error(err))
		localIP = "127.0.0.1"
	}
	sender := service.NewHeartbeatSender(common.Logger, kind, name, localIP, port)
	if err := sender.InitHTTPClient(); err != nil {
		common.Warn("Failed to initialize heartbeat service", zap.Error(err))
		local.SetAdminStatus(1, err.Error())
		return func() {}
	}
	return scheduleHeartbeat(ctx, cfg.General().HeartbeatInterval, sender.SendHeartbeat)
}

// scheduleHeartbeat runs one request at a time. Both the service context and
// an early exit from the caller interrupt an in-flight report.
func scheduleHeartbeat(parent context.Context, interval time.Duration, report func(context.Context) error) func() {
	ctx, cancel := context.WithCancel(parent)
	done := make(chan struct{})
	go func() {
		defer close(done)
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				if ctx.Err() != nil {
					return
				}
				err := report(ctx)
				if ctx.Err() != nil {
					return
				}
				if err != nil {
					local.SetAdminStatus(1, err.Error())
					common.Warn("Failed to report heartbeat", zap.Error(err))
				} else {
					local.SetAdminStatus(0, "")
				}
			}
		}
	}()
	return func() {
		cancel()
		<-done
	}
}

// restHandler accepts repeated separators without allowing path.Clean to
// change the selected resource via dot segments or an empty path parameter.
func restHandler(engine *gin.Engine) http.Handler {
	// Check ambiguous parameter slots only on requests with repeated slashes.
	patterns := make(map[string][]*regexp.Regexp)
	for _, route := range engine.Routes() {
		if !strings.Contains(route.Path, "/:") {
			continue
		}
		parts := strings.Split(strings.Trim(route.Path, "/"), "/")
		for i, part := range parts {
			if strings.HasPrefix(part, ":") {
				parts[i] = "([^/]*)"
			} else if strings.HasPrefix(part, "*") {
				parts[i] = ".*"
			} else {
				parts[i] = regexp.QuoteMeta(part)
			}
		}
		patterns[route.Method] = append(patterns[route.Method], regexp.MustCompile("^/+"+strings.Join(parts, "/+")+"/*$"))
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := r.URL.Path
		if strings.Contains(path, "//") {
			if strings.Contains(strings.ToLower(r.URL.RawPath), "%2f") {
				http.NotFound(w, r)
				return
			}
			parts := strings.Split(path, "/")
			for _, part := range parts {
				if part == "." || part == ".." {
					http.NotFound(w, r)
					return
				}
			}
			// In particular, DELETE /chats//sessions must not become a request
			// to delete a chat named "sessions".
			for _, pattern := range patterns[r.Method] {
				if match := pattern.FindStringSubmatch(path); match != nil {
					for _, value := range match[1:] {
						if value == "" {
							http.NotFound(w, r)
							return
						}
					}
				}
			}
			r = r.Clone(r.Context())
			for strings.Contains(path, "//") {
				path = strings.ReplaceAll(path, "//", "/")
			}
			r.URL.Path = path
			r.URL.RawPath = ""
		}
		engine.ServeHTTP(w, r)
	})
}
