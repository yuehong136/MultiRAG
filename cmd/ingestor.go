package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"syscall"
	"time"

	"go.uber.org/zap"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/ingestion"
	"multirag/internal/server"
	"multirag/internal/service"
	"multirag/internal/utility"
)

func printIngestionServerHelp() {
	fmt.Fprintf(os.Stderr, "Usage: %s [OPTIONS]\n\nMultiRAG Ingestor\n\n", os.Args[0])
	fmt.Fprintln(os.Stderr, "  -f string         Path to configuration file")
	fmt.Fprintln(os.Stderr, "  --name string     Ingestion server name (default: default_ingestion)")
	fmt.Fprintln(os.Stderr, "  --admin-host      Heartbeat destination host (overrides config file)")
	fmt.Fprintln(os.Stderr, "  --admin-port      Heartbeat destination port (overrides config file)")
	fmt.Fprintln(os.Stderr, "  -v, --version     Print version information and exit")
	fmt.Fprintln(os.Stderr, "  --debug           Enable debug-level logging")
	fmt.Fprintln(os.Stderr, "  -h, --help        Show this help message and exit")
}

func main() {
	if err := run(); err != nil {
		common.Error("Ingestor stopped", err)
		os.Exit(1)
	}
}

func run() error {
	configPath := flag.String("f", "", "Path to the Go service configuration")
	name := flag.String("name", "default_ingestion", "Ingestion server name")
	var debugFlag bool
	flag.BoolVar(&debugFlag, "debug", false, "Enable debug-level logging")
	var versionFlag bool
	flag.BoolVar(&versionFlag, "version", false, "Print version information and exit")
	flag.BoolVar(&versionFlag, "v", false, "Print version information and exit")
	adminHost := flag.String("admin-host", "", "Admin server host (overrides config file)")
	adminPort := flag.Int("admin-port", 0, "Admin server port (overrides config file)")
	flag.Usage = printIngestionServerHelp
	flag.Parse()
	if versionFlag {
		fmt.Printf("MultiRAG version: %s\n", utility.GetMultiRAGVersion())
		return nil
	}

	if err := common.Init("info", common.FileOutput{}); err != nil {
		return err
	}
	defer common.Sync()
	server.SetLogger(common.Logger)
	if err := server.Init(*configPath); err != nil {
		return fmt.Errorf("load config: %w", err)
	}
	cfg := server.GetConfig()
	if *adminHost != "" {
		cfg.Admin.Host = *adminHost
	}
	if *adminPort > 0 {
		cfg.Admin.Port = *adminPort
	}
	if debugFlag {
		cfg.Log.Level = "debug"
	}
	if cfg.Log.Level == "" {
		cfg.Log.Level = "info"
	}
	fileOut := common.FileOutput{
		Path:       "ingestion_server.log",
		MaxSize:    cfg.Log.MaxSize,
		MaxBackups: cfg.Log.MaxBackups,
		MaxAge:     cfg.Log.MaxAge,
		Compress:   common.ResolveCompress(cfg.Log.Compress),
	}
	if cfg.Log.Path != "" {
		fileOut.Path = cfg.Log.Path
	}
	if err := common.Init(cfg.Log.Level, fileOut); err != nil {
		return fmt.Errorf("configure logging: %w", err)
	}

	if err := engine.InitMessageQueueEngine(cfg.TaskExecutor.MessageQueueType); err != nil {
		return fmt.Errorf("initialize message queue: %w", err)
	}
	queue := engine.GetMessageQueueEngine()
	if err := dao.InitDB(); err != nil {
		return errors.Join(err, queue.Close())
	}
	db, err := dao.DB.DB()
	if err != nil {
		return errors.Join(err, queue.Close())
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM, syscall.SIGQUIT, syscall.SIGUSR2)
	defer stop()
	ingestor := ingestion.NewIngestor(*name, 2)

	localIP, err := utility.GetLocalIP()
	if err != nil {
		common.Warn("Unable to resolve heartbeat IPv4 address; using loopback", zap.Error(err))
		localIP = "127.0.0.1"
	}
	sender := service.NewHeartbeatSender(common.Logger, common.ServerTypeWorker, "ingestor-"+*name, localIP, -1)
	if err := sender.InitHTTPClient(); err != nil {
		common.Warn("Failed to initialize heartbeat service", zap.Error(err))
	} else {
		reporter := utility.NewScheduledTask("Heartbeat reporter", 3*time.Second, func() {
			if err := sender.SendHeartbeat(); err != nil {
				common.Warn("Failed to report ingestor heartbeat", zap.Error(err))
			}
		})
		reporter.Start()
		defer reporter.Stop()
	}
	workerErrors := make(chan error, 1)
	go func() { workerErrors <- ingestor.Start() }()
	select {
	case err = <-workerErrors:
	case <-ctx.Done():
		ingestor.Stop()
		err = <-workerErrors
	}
	return errors.Join(err, queue.Close(), db.Close())
}
