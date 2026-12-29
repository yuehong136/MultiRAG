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

package serenedb

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net"
	"net/url"
	"os"
	"strings"
	"time"

	"multirag/internal/server/config"

	_ "github.com/lib/pq"
)

const (
	defaultHost     = "serenedb"
	defaultPort     = 7890
	defaultUser     = "postgres"
	defaultDBName   = "postgres"
	defaultSSLMode  = "disable"
	poolMaxOpen     = 8
	poolMaxIdle     = 2
	connMaxLifetime = 30 * time.Minute
)

// quoteDSNValue wraps a lib/pq keyword-DSN value in single quotes, escaping
// backslashes and quotes, so hosts/users/passwords with spaces or special
// characters do not break the DSN.
func quoteDSNValue(v string) string {
	r := strings.ReplaceAll(v, `\`, `\\`)
	r = strings.ReplaceAll(r, `'`, `\'`)
	return "'" + r + "'"
}

// Engine implements engine.DocEngine backed by SereneDB.
type Engine struct {
	db *sql.DB
}

// NewEngine constructs the engine from the SereneDB config, mirroring the
// elasticsearch/infinity factories in engine/global.go.
func NewEngine(cfg config.SereneDBConfig) (*Engine, error) {
	dsn, err := buildDSN(cfg)
	if err != nil {
		return nil, err
	}

	db, err := sql.Open("postgres", dsn)
	if err != nil {
		return nil, errors.New("serenedb: open failed")
	}
	db.SetMaxOpenConns(poolMaxOpen)
	db.SetMaxIdleConns(poolMaxIdle)
	db.SetConnMaxLifetime(connMaxLifetime)

	e := &Engine{db: db}

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := db.PingContext(ctx); err != nil {
		_ = db.Close()
		return nil, errors.New("serenedb: connection failed")
	}
	return e, nil
}

// buildDSN assembles a lib/pq keyword DSN. SERENEDB_DSN overrides everything
// (matching the Python connector); otherwise config values fill in, then the
// documented defaults.
func buildDSN(cfg config.SereneDBConfig) (string, error) {
	if env := os.Getenv("SERENEDB_DSN"); env != "" {
		// A complete URL replaces the configuration. Never inherit the
		// application database via PGHOST defaults on malformed overrides.
		u, err := url.Parse(env)
		if err != nil || (u.Scheme != "postgresql" && u.Scheme != "postgres") || u.Hostname() == "" || u.User.Username() == "" || len(u.Path) < 2 || u.Fragment != "" {
			return "", errors.New("serenedb: invalid connection URL")
		}
		q, err := url.ParseQuery(u.RawQuery)
		if err != nil {
			return "", errors.New("serenedb: invalid connection parameters")
		}
		for _, k := range []string{"host", "port", "user", "password", "dbname", "service", "hostaddr"} {
			if q.Has(k) {
				return "", errors.New("serenedb: duplicate or unsupported endpoint parameter")
			}
		}
		if q.Get("sslmode") == "" {
			q.Set("sslmode", defaultSSLMode)
		}
		if u.Port() == "" {
			u.Host = net.JoinHostPort(u.Hostname(), "7890")
		}
		q.Set("connect_timeout", "10")
		u.RawQuery = q.Encode()
		return u.String(), nil
	}
	host, port, user, password, dbName := defaultHost, defaultPort, defaultUser, "", defaultDBName
	sslMode := defaultSSLMode
	if cfg.Host != "" {
		host = cfg.Host
	}
	if cfg.Port != 0 {
		port = cfg.Port
	}
	if cfg.User != "" {
		user = cfg.User
	}
	password = cfg.Password
	if cfg.DBName != "" {
		dbName = cfg.DBName
	}
	if cfg.SSLMode != "" {
		sslMode = cfg.SSLMode
	}
	parts := []string{
		fmt.Sprintf("host=%s", quoteDSNValue(host)),
		fmt.Sprintf("port=%d", port),
		fmt.Sprintf("user=%s", quoteDSNValue(user)),
		fmt.Sprintf("dbname=%s", quoteDSNValue(dbName)),
		fmt.Sprintf("sslmode=%s", quoteDSNValue(sslMode)),
	}
	if password != "" {
		parts = append(parts, fmt.Sprintf("password=%s", quoteDSNValue(password)))
	}
	return strings.Join(append(parts, "connect_timeout=10"), " "), nil
}

// Type returns the engine type string.
func (e *Engine) Type() string {
	return "serenedb"
}

// SupportsPageRank reports dataset-level pagerank support. Like Elasticsearch,
// SereneDB folds pagerank_fea into every scored query and stores it in a real
// column that UpdateChunks can set, so the dataset-level toggle is supported.
func (e *Engine) SupportsPageRank() bool {
	return true
}

// Ping verifies connectivity.
func (e *Engine) Ping(ctx context.Context) error {
	if err := e.db.PingContext(ctx); err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return errors.New("serenedb: ping failed")
	}
	return nil
}

// Close releases the connection pool.
func (e *Engine) Close() error {
	if e.db == nil {
		return nil
	}
	return e.db.Close()
}

// exec runs a statement that returns no rows.
func (e *Engine) exec(ctx context.Context, query string, args ...interface{}) error {
	_, err := e.db.ExecContext(ctx, query, args...)
	return err
}

// queryMaps runs a query and shapes each row into a map keyed by column name,
// decoding JSON and array columns to structured values.
type sqlQueryer interface {
	QueryContext(context.Context, string, ...interface{}) (*sql.Rows, error)
}

func (e *Engine) queryMaps(ctx context.Context, query string, args ...interface{}) ([]map[string]interface{}, error) {
	return queryMapsWith(ctx, e.db, query, args...)
}

func queryMapsWith(ctx context.Context, db sqlQueryer, query string, args ...interface{}) ([]map[string]interface{}, error) {
	rows, err := db.QueryContext(ctx, query, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	cols, err := rows.Columns()
	if err != nil {
		return nil, err
	}
	var out []map[string]interface{}
	for rows.Next() {
		vals := make([]interface{}, len(cols))
		ptrs := make([]interface{}, len(cols))
		for i := range vals {
			ptrs[i] = &vals[i]
		}
		if err := rows.Scan(ptrs...); err != nil {
			return nil, err
		}
		entity := make(map[string]interface{}, len(cols))
		for i, col := range cols {
			v, err := decodeValue(col, vals[i])
			if err != nil {
				return nil, err
			}
			if v == nil {
				continue
			}
			entity[col] = v
		}
		out = append(out, entity)
	}
	return out, rows.Err()
}

// tableExists reports whether a relation exists. It validates the identifier
// (table names cannot be parameterized) and queries the catalog, so a missing
// table returns (false, nil) while a connectivity or permission failure is
// surfaced as an error instead of being masked as "absent".
func (e *Engine) tableExists(ctx context.Context, tableName string) (bool, error) {
	if !validIdentifier(tableName) {
		return false, fmt.Errorf("serenedb: invalid table name")
	}
	rows, err := e.db.QueryContext(ctx,
		"SELECT 1 FROM information_schema.tables WHERE table_name = $1 AND table_schema = current_schema() LIMIT 1",
		tableName)
	if err != nil {
		return false, err
	}
	defer rows.Close()
	return rows.Next(), rows.Err()
}
