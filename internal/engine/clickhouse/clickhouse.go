// Package clickhouse manages the admin process's optional native client.
package clickhouse

import (
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"net"
	"strconv"
	"sync"
	"time"

	ch "github.com/ClickHouse/clickhouse-go/v2"
	"github.com/ClickHouse/clickhouse-go/v2/lib/driver"

	"multirag/internal/common"
)

const connectTimeout = 5 * time.Second

// ValidEndpoint requires a bare host. A malformed DSN may contain credentials
// and must not be shown in the inventory even when the connection fails.
func (cfg Config) ValidEndpoint() bool {
	return common.ValidServiceHost(cfg.Host) && cfg.Port >= 1 && cfg.Port <= 65535
}

// Config holds opt-in connection settings for the admin service.
type Config struct {
	Enabled  bool   `mapstructure:"enabled"`
	Host     string `mapstructure:"host"`
	Port     int    `mapstructure:"port"`
	User     string `mapstructure:"user"`
	Password string `mapstructure:"password" json:"-"`
	Database string `mapstructure:"database"`
	Secure   bool   `mapstructure:"secure"`
}

var (
	mu           sync.RWMutex
	globalDriver *Driver
)

type Driver struct {
	conn driver.Conn
}

func GetDriver() *Driver {
	mu.RLock()
	defer mu.RUnlock()
	return globalDriver
}

// Init publishes only a connected client. A failed probe can be retried.
func Init(config *Config, ctx context.Context) error {
	if config == nil || !config.Enabled {
		return nil
	}
	if !config.ValidEndpoint() || config.User == "" || config.Database == "" {
		return errors.New("invalid ClickHouse settings")
	}
	mu.Lock()
	defer mu.Unlock()
	if err := ctx.Err(); err != nil {
		return err
	}
	if globalDriver != nil {
		return nil
	}
	options := &ch.Options{
		Addr:         []string{net.JoinHostPort(config.Host, strconv.Itoa(config.Port))},
		Auth:         ch.Auth{Database: config.Database, Username: config.User, Password: config.Password},
		DialTimeout:  connectTimeout,
		ReadTimeout:  connectTimeout,
		MaxOpenConns: 10, MaxIdleConns: 5, ConnMaxLifetime: time.Hour,
	}
	if config.Secure {
		options.TLS = &tls.Config{MinVersion: tls.VersionTLS12, ServerName: config.Host}
	}
	conn, err := ch.Open(options)
	if err != nil {
		return fmt.Errorf("open ClickHouse: %w", err)
	}
	probe, cancel := context.WithTimeout(ctx, connectTimeout)
	defer cancel()
	if err := conn.Ping(probe); err != nil {
		return errors.Join(fmt.Errorf("ping ClickHouse: %w", err), conn.Close())
	}
	globalDriver = &Driver{conn: conn}
	return nil
}

func (d *Driver) Ping(ctx context.Context) error {
	mu.RLock()
	defer mu.RUnlock()
	if d == nil || d != globalDriver {
		return errors.New("ClickHouse is not connected")
	}
	return d.conn.Ping(ctx)
}

func (d *Driver) Status() (map[string]any, error) {
	mu.RLock()
	defer mu.RUnlock()
	if d == nil || d != globalDriver {
		return nil, errors.New("ClickHouse is not connected")
	}
	ctx, cancel := context.WithTimeout(context.Background(), connectTimeout)
	defer cancel()
	// Query the configured database on every probe. Cached handshake data
	// alone would still report the server as alive after a disconnect.
	var version string
	if err := d.conn.QueryRow(ctx, "SELECT version()").Scan(&version); err != nil {
		return nil, fmt.Errorf("query ClickHouse: %w", err)
	}
	stats := d.conn.Stats()
	return map[string]any{
		"max_open_conns": stats.MaxOpenConns, "max_idle_conns": stats.MaxIdleConns,
		"open": stats.Open, "idle": stats.Idle, "server_version": version,
	}, nil
}

func Close() error {
	mu.Lock()
	defer mu.Unlock()
	if globalDriver == nil {
		return nil
	}
	conn := globalDriver.conn
	globalDriver = nil
	return conn.Close()
}
