package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/gin-gonic/gin"
	"go.uber.org/zap"

	"multirag/internal/admin"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/server"
	"multirag/internal/utility"
)

func printHelp() {
	fmt.Fprintf(os.Stderr, "Usage: %s [OPTIONS]\n\nMultiRAG Admin Server\n\n", os.Args[0])
	fmt.Fprintln(os.Stderr, "  --config string   Path to configuration file")
	fmt.Fprintln(os.Stderr, "  -v, --version     Print version information and exit")
	fmt.Fprintln(os.Stderr, "  --debug           Enable debug-level logging")
	fmt.Fprintln(os.Stderr, "  --init-superuser  Initialize superuser account")
	fmt.Fprintln(os.Stderr, "  -h, --help        Show this help message and exit")
}

func main() {
	var configPath string
	flag.StringVar(&configPath, "config", "", "Path to configuration file")
	var debugFlag bool
	flag.BoolVar(&debugFlag, "debug", false, "Enable debug-level logging")
	var versionFlag bool
	flag.BoolVar(&versionFlag, "version", false, "Print version information and exit")
	flag.BoolVar(&versionFlag, "v", false, "Print version information and exit")
	initSuperuser := flag.Bool("init-superuser", false, "Initialize superuser account")
	flag.Usage = printHelp
	flag.Parse()
	if versionFlag {
		fmt.Printf("MultiRAG version: %s\n", utility.GetMultiRAGVersion())
		return
	}

	// Initialize logger
	if err := common.Init("info"); err != nil {
		panic("failed to initialize logger: " + err.Error())
	}

	defer common.Sync()
	server.SetLogger(common.Logger)

	// Initialize configuration
	if err := server.Init(configPath); err != nil {
		common.Error("Failed to initialize configuration", err)
		common.Sync()
		os.Exit(1)
	}

	cfg := server.GetConfig()

	if debugFlag {
		cfg.Log.Level = "debug"
	}

	// Update the shared level without replacing captured loggers
	if cfg.Log.Level != "" && cfg.Log.Level != "info" {
		if err := common.Init(cfg.Log.Level); err != nil {
			common.Error("Failed to apply configured log level", err)
		}
	}

	common.Info("Server mode", zap.String("mode", cfg.Server.Mode))

	// Set Gin mode
	if cfg.Server.Mode == "release" {
		gin.SetMode(gin.ReleaseMode)
	} else {
		gin.SetMode(gin.DebugMode)
	}

	// Initialize database
	if err := dao.InitDB(); err != nil {
		common.Error("Failed to initialize database", err)
		common.Sync()
		os.Exit(1)
	}

	if err := dao.GetModelProviderManager().LoadAllModels(filepath.Join(utility.GetProjectBaseDirectory(), "configs", "all_models.json")); err != nil {
		common.Fatal("Failed to load global model catalog", zap.Error(err))
	}

	// Initialize doc engine
	if err := engine.Init(&cfg.DocEngine); err != nil {
		common.Fatal("Failed to initialize doc engine", zap.Error(err))
	}
	defer engine.Close()

	// Initialize Redis cache
	if err := redisengine.Init(&cfg.Redis); err != nil {
		common.Fatal("Failed to initialize Redis", zap.Error(err))
	}
	defer redisengine.Close()

	// The admin server can still serve reads when the ingestion queue is unavailable.
	if err := engine.InitMessageQueueEngine(cfg.TaskExecutor.MessageQueueType); err != nil {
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

	if *initSuperuser {
		if err := adminService.InitDefaultAdmin(); err != nil {
			common.Fatal("Failed to initialize default admin user", zap.Error(err))
		}
	}

	// Initialize router
	r := admin.NewRouter(adminHandler)

	// Create Gin engine
	ginEngine := gin.New()

	// Middleware
	if cfg.Server.Mode == "debug" {
		ginEngine.Use(gin.Logger())
	}
	ginEngine.Use(gin.Recovery())
	// Log request URL for every request
	ginEngine.Use(func(c *gin.Context) {
		common.Info("HTTP Request", zap.String("url", c.Request.URL.String()), zap.String("method", c.Request.Method))
		c.Next()
	})

	// Setup routes
	r.Setup(ginEngine)

	// Create HTTP server
	addr := fmt.Sprintf(":%d", cfg.Admin.Port)
	srv := &http.Server{
		Addr:    addr,
		Handler: ginEngine,
	}

	// Print version
	common.Info("MultiRAG version", zap.String("version", utility.GetMultiRAGVersion()))

	// Print all configuration settings
	server.PrintAll()

	// Print MultiRAG Admin logo
	common.Info("" +
		"\n     __  ___      ____  _ ____  ___   ______   ___       __          _     \n" +
		"    /  |/  /_  __/ / /_(_) __ \\/   | / ____/  /   | ____/ /___ ___  (_)___ \n" +
		"   / /|_/ / / / / / __/ / /_/ / /| |/ / __   / /| |/ __  / __ `__ \\/ / __ \\\n" +
		"  / /  / / /_/ / / /_/ / _, _/ ___ / /_/ /  / ___ / /_/ / / / / / / / / / /\n" +
		" /_/  /_/\\__,_/_/\\__/_/_/ |_/_/  |_\\____/  /_/  |_\\__,_/_/ /_/ /_/_/_/ /_/ \n")

	// Start server in a goroutine
	go func() {
		common.Info(fmt.Sprintf("Admin Go Version: %s", utility.GetMultiRAGVersion()))
		common.Info(fmt.Sprintf("Starting MultiRAG admin server on port: %d", cfg.Admin.Port))
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			common.Fatal("Failed to start server", zap.Error(err))
		}
	}()

	// Wait for interrupt signal to gracefully shutdown
	quit := make(chan os.Signal, 1)
	signal.Notify(quit, syscall.SIGINT, syscall.SIGTERM, syscall.SIGQUIT, syscall.SIGUSR2)
	sig := <-quit

	common.Info("Received signal", zap.String("signal", sig.String()))
	common.Info("Shutting down server...")

	// Create context with timeout for graceful shutdown
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()

	// Shutdown server
	if err := srv.Shutdown(ctx); err != nil {
		common.Fatal("Server forced to shutdown", zap.Error(err))
	}

	common.Info("Server exited")
}
