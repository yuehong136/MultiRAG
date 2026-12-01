package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"syscall"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/ingestion"
	"multirag/internal/server"
)

func main() {
	if err := run(); err != nil {
		common.Error("Ingestor stopped", err)
		os.Exit(1)
	}
}

func run() error {
	configPath := flag.String("f", "", "Path to the Go service configuration")
	name := flag.String("name", "default_ingestion", "Ingestion server name")
	flag.Parse()

	if err := server.Init(*configPath); err != nil {
		return fmt.Errorf("load config: %w", err)
	}
	cfg := server.GetConfig()
	if cfg.Log.Level != "" {
		if err := common.Init(cfg.Log.Level); err != nil {
			return err
		}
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

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	ingestor := ingestion.NewIngestor(*name, 2)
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
