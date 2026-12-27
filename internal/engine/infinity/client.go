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

package infinity

import (
	"context"
	"errors"
	"fmt"
	"net"
	"os"
	"strconv"
	"sync"
	"time"

	"github.com/apache/thrift/lib/go/thrift"
	infinity "github.com/infiniflow/infinity-go-sdk"
	"go.uber.org/zap"

	"multirag/internal/common"
	"multirag/internal/server"
)

const (
	defaultPoolMaxSize        = 4
	defaultMaxIdleConnections = 2
	defaultOperationTimeout   = 30 * time.Second
	defaultSocketTimeout      = 30 * time.Second
)

func resolvePoolMaxSize() int {
	raw := os.Getenv("INFINITY_POOL_MAX_SIZE")
	if raw == "" {
		return defaultPoolMaxSize
	}
	n, err := strconv.Atoi(raw)
	if err != nil || n < 1 {
		common.Warn("Invalid INFINITY_POOL_MAX_SIZE; using default", zap.Int("default", defaultPoolMaxSize))
		return defaultPoolMaxSize
	}
	return n
}

type poolExhaustedError struct {
	caller string
	cause  error
}

func (e *poolExhaustedError) Error() string {
	return fmt.Sprintf("Infinity connection pool exhausted while %s: %v", e.caller, e.cause)
}
func (e *poolExhaustedError) Unwrap() error        { return e.cause }
func (*poolExhaustedError) Code() common.ErrorCode { return common.CodeConnectionPoolExhausted }

type infinityClient struct {
	pool            *infinity.ConnectionPool
	poolMaxOpen     int
	dbName          string
	hostURI         string
	postgresPort    int
	mappingFileName string

	// SDK Close disconnects in-use sessions. Stop new checkouts first, wake
	// waiters and drain synchronous RPCs before closing the underlying pool.
	mu        sync.Mutex
	active    sync.WaitGroup
	shutdown  context.Context
	stop      context.CancelFunc
	closeOnce sync.Once
	closeErr  error
}

// NewInfinityClient validates the endpoint without opening a socket. The first
// health check makes the connection with separate dial and I/O limits.
func NewInfinityClient(cfg *server.InfinityConfig) (*infinityClient, error) {
	if cfg == nil {
		return nil, errors.New("missing Infinity configuration")
	}
	host, port := "127.0.0.1", 23817
	if cfg.URI != "" {
		addr, service, err := net.SplitHostPort(cfg.URI)
		if err != nil || addr == "" {
			return nil, fmt.Errorf("invalid Infinity Thrift address %q", cfg.URI)
		}
		port, err = strconv.Atoi(service)
		if err != nil || port < 1 || port > 65535 {
			return nil, fmt.Errorf("invalid Infinity Thrift port %q", service)
		}
		host = addr
	}
	uri := infinity.NetworkAddress{IP: host, Port: port}
	settings := infinity.DefaultConnectionPoolConfig(uri)
	settings.InitialSize = 0
	settings.MaxOpen = resolvePoolMaxSize()
	settings.MaxIdle = min(settings.MaxOpen, defaultMaxIdleConnections)
	pool, err := infinity.NewConnectionPool(settings, func(infinity.URI) (*infinity.InfinityConnection, error) {
		return infinity.NewInfinityConnectionWithConfig(uri, &thrift.TConfiguration{
			ConnectTimeout: server.DefaultConnectTimeout, SocketTimeout: defaultSocketTimeout,
		})
	})
	if err != nil {
		return nil, fmt.Errorf("create Infinity pool: %w", err)
	}
	shutdown, stop := context.WithCancel(context.Background())
	return &infinityClient{pool: pool, poolMaxOpen: settings.MaxOpen, shutdown: shutdown, stop: stop,
		dbName: cfg.DBName, hostURI: net.JoinHostPort(host, strconv.Itoa(port)), postgresPort: cfg.PostgresPort, mappingFileName: cfg.MappingFileName}, nil
}

func (c *infinityClient) close() error {
	if c == nil || c.pool == nil {
		return nil
	}
	c.closeOnce.Do(func() {
		c.mu.Lock()
		c.stop()
		c.mu.Unlock()
		c.active.Wait()
		c.closeErr = c.pool.Close()
	})
	return c.closeErr
}

func ensureDeadline(ctx context.Context, timeout time.Duration) (context.Context, context.CancelFunc) {
	if _, ok := ctx.Deadline(); ok {
		return context.WithCancel(ctx)
	}
	return context.WithTimeout(ctx, timeout)
}

func (c *infinityClient) checkoutConn(ctx context.Context, caller string) (*infinity.InfinityConnection, func(), error) {
	if err := ctx.Err(); err != nil {
		return nil, nil, err
	}
	if c == nil || c.pool == nil {
		return nil, nil, errors.New("Infinity client not initialized")
	}
	c.mu.Lock()
	if c.shutdown.Err() != nil {
		c.mu.Unlock()
		return nil, nil, net.ErrClosed
	}
	c.active.Add(1)
	c.mu.Unlock()

	wait, cancel := ensureDeadline(ctx, defaultOperationTimeout)
	stop := context.AfterFunc(c.shutdown, cancel)
	conn, err := c.pool.GetContext(wait)
	stop()
	cancel()
	if err != nil {
		defer c.active.Done()
		if c.shutdown.Err() != nil {
			return nil, nil, net.ErrClosed
		}
		if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled) {
			stats := c.pool.Stats()
			if stats.InUseConnections >= c.poolMaxOpen {
				return nil, nil, &poolExhaustedError{caller: caller, cause: err}
			}
		}
		return nil, nil, err
	}
	release := sync.OnceFunc(func() {
		defer c.active.Done()
		if err := c.pool.Put(conn); err != nil {
			common.Warn("Infinity connection release failed", zap.String("caller", caller), zap.Error(err))
		}
	})
	if c.shutdown.Err() != nil {
		release()
		return nil, nil, net.ErrClosed
	}
	if err := ctx.Err(); err != nil {
		release()
		return nil, nil, err
	}
	return conn, release, nil
}

func (c *infinityClient) checkoutDatabase(ctx context.Context, caller string) (*infinity.Database, func(), error) {
	conn, release, err := c.checkoutConn(ctx, caller)
	if err != nil {
		return nil, nil, err
	}
	db, err := conn.GetDatabase(c.dbName)
	if err != nil {
		release()
		return nil, nil, err
	}
	if err := ctx.Err(); err != nil {
		release()
		return nil, nil, err
	}
	return db, release, nil
}

func (c *infinityClient) checkHealth(ctx context.Context) error {
	conn, release, err := c.checkoutConn(ctx, "checking health")
	if err != nil {
		return err
	}
	defer release()
	node, err := conn.ShowCurrentNode()
	if err != nil {
		return err
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	// The generated Thrift type is internal to the SDK.
	result, ok := node.(interface {
		GetErrorCode() int64
		GetServerStatus() string
	})
	if !ok || result.GetErrorCode() != 0 {
		return errors.New("invalid Infinity node status")
	}
	switch result.GetServerStatus() {
	case "started", "alive":
		return nil
	}
	return errors.New("Infinity node not ready")
}

func (c *infinityClient) WaitForHealthy(ctx context.Context, timeout time.Duration) error {
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	for {
		err := c.checkHealth(ctx)
		if err == nil || errors.Is(err, net.ErrClosed) {
			return err
		}
		select {
		case <-ctx.Done():
			return fmt.Errorf("waiting for Infinity health: %w", errors.Join(ctx.Err(), err))
		case <-c.shutdown.Done():
			return net.ErrClosed
		case <-time.After(5 * time.Second):
		}
	}
}

// Engine Infinity engine implementation using Go SDK
type infinityEngine struct {
	config                 *server.InfinityConfig
	client                 *infinityClient
	mappingFileName        string
	docMetaMappingFileName string
}

// NewEngine creates an Infinity engine
func NewEngine(cfg interface{}) (*infinityEngine, error) {
	infConfig, ok := cfg.(*server.InfinityConfig)
	if !ok {
		return nil, fmt.Errorf("invalid infinity config type, expected *config.InfinityConfig")
	}

	client, err := NewInfinityClient(infConfig)
	if err != nil {
		return nil, err
	}

	mappingFileName := infConfig.MappingFileName
	if mappingFileName == "" {
		mappingFileName = "infinity_mapping.json"
	}
	docMetaMappingFileName := infConfig.DocMetaMappingFileName
	if docMetaMappingFileName == "" {
		docMetaMappingFileName = "doc_meta_infinity_mapping.json"
	}

	engine := &infinityEngine{
		config:                 infConfig,
		client:                 client,
		mappingFileName:        mappingFileName,
		docMetaMappingFileName: docMetaMappingFileName,
	}

	// Wait for Infinity to be healthy
	if err := client.WaitForHealthy(context.Background(), 120*time.Second); err != nil {
		return nil, errors.Join(fmt.Errorf("Infinity not healthy: %w", err), client.close())
	}

	// MigrateDB creates the database if it doesn't exist
	if err := engine.MigrateDB(context.Background()); err != nil {
		return nil, errors.Join(fmt.Errorf("failed to migrate database: %w", err), client.close())
	}

	return engine, nil
}

// Type returns the engine type
func (e *infinityEngine) Type() string {
	return "infinity"
}

// SupportsPageRank returns false because Infinity does not support pagerank.
func (e *infinityEngine) SupportsPageRank() bool {
	return false
}

// Ping verifies node readiness over a dedicated checkout.
func (e *infinityEngine) Ping(ctx context.Context) error { return e.client.checkHealth(ctx) }
func (e *infinityEngine) Close() error                   { return e.client.close() }

// MigrateDB creates the database if it does not exist.
func (e *infinityEngine) MigrateDB(ctx context.Context) error {
	conn, release, err := e.client.checkoutConn(ctx, "creating database")
	if err != nil {
		return err
	}
	defer release()
	_, err = conn.CreateDatabase(e.client.dbName, infinity.ConflictTypeIgnore, "")
	if err != nil {
		return fmt.Errorf("failed to create database: %w", err)
	}
	return nil
}
