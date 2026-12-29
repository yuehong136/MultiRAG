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

package engine

import (
	"fmt"
	"sync"

	"go.uber.org/zap"

	"multirag/internal/common"
	"multirag/internal/engine/elasticsearch"
	"multirag/internal/engine/infinity"
	"multirag/internal/engine/milvus"
	"multirag/internal/engine/nats"
	"multirag/internal/engine/serenedb"
	"multirag/internal/server"
	serverconfig "multirag/internal/server/config"
	"multirag/internal/tokenizer"
)

var (
	engineMu           sync.RWMutex
	queueMu            sync.RWMutex
	messageQueueEngine MessageQueue
	globalEngine       DocEngine
	engineType         EngineType
)

// Init selects the document backend from the current process snapshot.
func Init() error {
	cfg := server.GetConfig()
	if cfg == nil {
		return fmt.Errorf("document engine configuration is required")
	}
	return InitWithConfig(cfg.DocEngine())
}

// InitWithConfig opens an explicitly selected backend. A failed attempt must
// not publish a tokenizer mode or prevent initialization from being retried.
func InitWithConfig(cfg serverconfig.DocEngineConfig) error {
	engineMu.Lock()
	defer engineMu.Unlock()
	if globalEngine != nil {
		if engineType != EngineType(cfg.Type) {
			return fmt.Errorf("another document engine is already active")
		}
		return nil
	}
	engine, err := openEngine(cfg)
	if err != nil {
		return fmt.Errorf("failed to create doc engine: %w", err)
	}
	globalEngine, engineType = engine, EngineType(cfg.Type)
	tokenizer.SetEngineType(string(cfg.Type))
	common.Info("Doc engine initialized", zap.String("type", string(cfg.Type)))
	return nil
}

func openEngine(cfg serverconfig.DocEngineConfig) (DocEngine, error) {
	switch cfg.Type {
	case serverconfig.EngineElasticsearch:
		if cfg.ES == nil {
			return nil, fmt.Errorf("missing Elasticsearch configuration")
		}
		return elasticsearch.NewEngine(*cfg.ES)
	case serverconfig.EngineInfinity:
		if cfg.Infinity == nil {
			return nil, fmt.Errorf("missing Infinity configuration")
		}
		return infinity.NewEngine(*cfg.Infinity)
	case serverconfig.EngineSereneDB:
		if cfg.SereneDB == nil {
			return nil, fmt.Errorf("missing SereneDB configuration")
		}
		return serenedb.NewEngine(*cfg.SereneDB)
	case serverconfig.EngineMilvus:
		if cfg.Milvus == nil {
			return nil, fmt.Errorf("missing Milvus configuration")
		}
		return milvus.NewEngine(*cfg.Milvus)
	default:
		return nil, fmt.Errorf("unsupported doc engine type: %s", cfg.Type)
	}
}

func GetEngineType() EngineType {
	engineMu.RLock()
	defer engineMu.RUnlock()
	return engineType
}

func Get() DocEngine {
	engineMu.RLock()
	defer engineMu.RUnlock()
	return globalEngine
}

func Close() error {
	engineMu.Lock()
	defer engineMu.Unlock()
	if globalEngine == nil {
		return nil
	}
	engine := globalEngine
	globalEngine = nil
	engineType = ""
	tokenizer.SetEngineType("")
	return engine.Close()
}

func GetMessageQueueEngine() MessageQueue {
	queueMu.RLock()
	defer queueMu.RUnlock()
	return messageQueueEngine
}

func InitMessageQueueEngine() error {
	cfg := server.GetConfig()
	if cfg == nil {
		return fmt.Errorf("message queue configuration is required")
	}
	if cfg.Ingestor().MQType != "nats" {
		return fmt.Errorf("NATS message queue is not configured")
	}
	n := cfg.NATS()
	if !common.ValidServiceHost(n.Host) || n.Port < 1 || n.Port > 65535 {
		return fmt.Errorf("invalid NATS host or port")
	}
	queueMu.Lock()
	defer queueMu.Unlock()
	if messageQueueEngine != nil && messageQueueEngine.CheckStatus() != "CLOSED" {
		return fmt.Errorf("a message queue is already active")
	}
	queue := nats.NewNatsEngine(n.Host, n.Port)
	if err := queue.Init(); err != nil {
		return err
	}
	messageQueueEngine = queue
	return nil
}
