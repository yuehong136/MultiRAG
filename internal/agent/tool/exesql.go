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

// Package tool — ExeSQL tool (Phase 3 batch 1).
//
// ExeSQL lets an Agent component execute a SQL statement on a
// user-configured external database and return the rows as
// column→value maps. It mirrors the Python `agent/tools/exesql.py`
// semantics: per-invocation open/close of a fresh `database/sql` connection
// scoped to the tool's params (host/port/database/username/password),
// no ORM, no GORM — those layers are for RAGFlow's own metadata DB
// (`internal/dao`) and would be the wrong abstraction here.
//
// Why `database/sql` (not GORM, not sqlx):
//   - The Python equivalent uses `pymysql.connect()` / `psycopg2.connect()`
//     directly with no ORM in the path.
//   - ExeSQL returns `[]map[string]any` (dynamic schema, LLM-supplied
//     SQL), so there is nothing to struct-scan — sqlx's headline
//     feature would be unused.
//   - GORM is for object-relational mapping of RAGFlow's metadata
//     tables. Reusing `internal/dao`'s GORM here would couple the
//     tool to RAGFlow's own DB pool and require an `internal/dao`
//     connection for a tool that has no business touching RAGFlow's
//     metadata at all.
//   - `database/sql` is stdlib, no extra runtime dependency beyond
//     the per-driver package (`go-sql-driver/mysql`, `lib/pq`,
//     `denisenkom/go-mssqldb`).
package tool

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/cloudwego/eino/components/tool"
	"github.com/cloudwego/eino/schema"
	"github.com/go-sql-driver/mysql"
	"math"
	"net"
	"net/url"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

// ExeSQL-specific errors. The previous Phase 3 batch 1 stub returned
// ErrExeSQLDAOMissing because the implementation was a no-op pending
// the (now rejected) GORM wiring. With the real `database/sql`
// implementation in place, the error surface is:
//   - ErrExeSQLNotSelect: SQL failed the SELECT-only safety filter.
//   - ErrExeSQLNoCredentials: the tool has no db_type/host/etc. set
//     (caller forgot to wire the connection params).
//   - ErrExeSQLUnsupportedDB: db_type is one we have not ported yet
//     (IBM DB2).
var (
	ErrExeSQLNotSelect = errors.New(
		"ExeSQL: only SELECT statements are allowed; " +
			"INSERT/UPDATE/DELETE/DDL is rejected for safety",
	)
	ErrExeSQLNoCredentials = errors.New(
		"ExeSQL: connection params not configured (db_type/host/port/database/username/password)",
	)
	ErrExeSQLUnsupportedDB = errors.New(
		"ExeSQL: db_type not yet supported in Go port (IBM DB2 is pending)",
	)
)

const (
	exesqlToolName        = "execute_sql"
	exesqlToolDescription = "Run read-only SQL queries on the configured database."

	exesqlDefaultSQL        = "{sys.query}"
	exesqlDefaultDBType     = "mysql"
	exesqlDefaultPort       = 3306
	exesqlDefaultMaxRecords = 1024
	exesqlDefaultTimeout    = 60 * time.Second
)

// exesqlConnParams mirrors Python's ExeSQLParam fields. SQL is the only
// model-emitted runtime input; the remaining fields are Canvas node
// configuration and are not exposed from Info.
type exesqlConnParams struct {
	SQL        string `json:"sql"`
	DBType     string `json:"db_type"` // mysql | postgres | mariadb | mssql | oceanbase
	Database   string `json:"database"`
	Username   string `json:"username"`
	Host       string `json:"host"`
	Port       int    `json:"port"`
	Password   string `json:"password"`
	MaxRecords int    `json:"max_records"`
}

func defaultExeSQLConnParams() exesqlConnParams {
	return exesqlConnParams{
		SQL:        exesqlDefaultSQL,
		DBType:     exesqlDefaultDBType,
		Port:       exesqlDefaultPort,
		MaxRecords: exesqlDefaultMaxRecords,
	}
}

// ExeSQLConnParams is the DSL-facing connection configuration.
type ExeSQLConnParams = exesqlConnParams

// NewExeSQLConnParams checks and decodes the connection params shared by the
// ExeSQL component and the Agent tool registry.
func NewExeSQLConnParams(params map[string]any) (ExeSQLConnParams, error) {
	if len(params) == 0 {
		return exesqlConnParams{}, fmt.Errorf("agent tool: execute_sql requires node-level params: %w", ErrExeSQLNoCredentials)
	}
	allowed := map[string]bool{"sql": true, "db_type": true, "database": true, "username": true, "host": true, "port": true, "password": true, "max_records": true}
	for key := range params {
		if !allowed[key] {
			return exesqlConnParams{}, fmt.Errorf("agent tool: unknown execute_sql parameter %q", key)
		}
		if key == "port" || key == "max_records" {
			if v, ok := intParam(params, key); !ok || v <= 0 {
				return exesqlConnParams{}, fmt.Errorf("agent tool: %s must be a positive integer", key)
			}
		} else if _, ok := stringParam(params, key); !ok {
			return exesqlConnParams{}, fmt.Errorf("agent tool: %s must be a string", key)
		}
	}
	conn := defaultExeSQLConnParams()
	if v, ok := stringParam(params, "sql"); ok && strings.TrimSpace(v) != "" {
		conn.SQL = v
	}
	if v, ok := stringParam(params, "db_type"); ok {
		conn.DBType = v
	}
	if v, ok := stringParam(params, "database"); ok {
		conn.Database = v
	}
	if v, ok := stringParam(params, "username"); ok {
		conn.Username = v
	}
	if v, ok := stringParam(params, "host"); ok {
		conn.Host = v
	}
	if v, ok := intParam(params, "port"); ok {
		conn.Port = v
	}
	if v, ok := stringParam(params, "password"); ok {
		conn.Password = v
	}
	if v, ok := intParam(params, "max_records"); ok {
		conn.MaxRecords = v
	}
	if err := conn.check(); err != nil {
		return exesqlConnParams{}, fmt.Errorf("agent tool: execute_sql config: %w", err)
	}
	return conn, nil
}

// exesqlArgs is the JSON shape the model sends in. It matches Python's
// ExeSQLParam ToolMeta: SQL is the only runtime parameter.
type exesqlArgs struct {
	SQL string `json:"sql"`
}

// exesqlResult is the JSON envelope returned to the model. The shape
// matches the Python tool's `rows` / `_ERROR` output convention so
// downstream nodes can pattern-match unchanged. `Columns` lets the
// caller preserve order even when `Rows` is empty.
type exesqlResult struct {
	ResultSets []exesqlResultSet `json:"result_sets,omitempty"`
	Empty      bool              `json:"empty,omitempty"`
	Columns    []string          `json:"columns,omitempty"`
	Rows       []map[string]any  `json:"rows,omitempty"`
	Error      string            `json:"_ERROR,omitempty"`
}

// A batch shares the flat tool rows. Retain each statement's schema and
// boundary so the Canvas can render separate results without duplicating rows.
type exesqlResultSet struct {
	Columns []string `json:"columns"`
	Count   int      `json:"count"`
}

// exesqlDialer abstracts `sql.Open` for test injection. Production code
// uses defaultExeSQLDialer (== sql.Open). Tests inject a dialer that
// returns a `*sql.DB` backed by DATA-DOG/go-sqlmock so no real DB is
// required.
//
// The caller starts one read-only transaction for the validated statements.
type exesqlDialer func(driver, dsn string) (*sql.DB, error)

func defaultExeSQLDialer(driver, dsn string) (*sql.DB, error) {
	db, err := sql.Open(driver, dsn)
	if err != nil {
		return nil, err
	}
	// The Python tool does not pool — every call is a fresh connect.
	// Match that: set MaxOpenConns=1 and Close() in InvokableRun so
	// we never leak a connection. Timeouts are honoured by the caller's
	// context.
	db.SetMaxOpenConns(1)
	return db, nil
}

// ExeSQLTool is the Phase 3 batch 1 implementation of the ExeSQL tool.
// It validates SELECT-only at the parser level and executes the
// statement against a user-configured external DB via `database/sql`.
type ExeSQLTool struct {
	conn          exesqlConnParams
	dialer        exesqlDialer
	trustedDialer bool
}

// NewExeSQLTool returns an ExeSQLTool wired to the given connection
// params. The dialer defaults to `sql.Open`; tests can pass a
// sqlmock-backed dialer via WithExeSQLDialer.
func NewExeSQLTool(conn exesqlConnParams) *ExeSQLTool {
	defaults := defaultExeSQLConnParams()
	if conn.SQL == "" {
		conn.SQL = defaults.SQL
	}
	if conn.DBType == "" {
		conn.DBType = defaults.DBType
	}
	if conn.Port == 0 {
		conn.Port = defaults.Port
	}
	if conn.MaxRecords == 0 {
		conn.MaxRecords = defaults.MaxRecords
	}
	return &ExeSQLTool{
		conn:   conn,
		dialer: defaultExeSQLDialer,
	}
}

// WithExeSQLDialer swaps the connection opener. Returns the tool for
// chaining. Used by tests; production code should leave it alone.
func (e *ExeSQLTool) WithExeSQLDialer(d exesqlDialer) *ExeSQLTool {
	if d != nil {
		e.dialer = d
		e.trustedDialer = true
	}
	return e
}

// Info exposes only the query. The database is selected by the saved node.
func (e *ExeSQLTool) Info(_ context.Context) (*schema.ToolInfo, error) {
	return &schema.ToolInfo{
		Name: exesqlToolName,
		Desc: exesqlToolDescription,
		ParamsOneOf: schema.NewParamsOneOfByParams(map[string]*schema.ParameterInfo{
			"sql": {
				Type:     schema.String,
				Desc:     "The SQL statement to execute. Must be a SELECT (read-only).",
				Required: true,
			},
		}),
	}, nil
}

// InvokableRun validates every statement and opens a fresh connection with
// an enforced read-only transaction. Query failures propagate to the caller.
func (e *ExeSQLTool) InvokableRun(ctx context.Context, argumentsInJSON string, _ ...tool.Option) (string, error) {
	if argumentsInJSON == "" {
		return exesqlErrorResult(errors.New("exesql: empty arguments")), errors.New("exesql: empty arguments")
	}
	args := exesqlArgs{SQL: e.conn.SQL}
	if err := json.Unmarshal([]byte(argumentsInJSON), &args); err != nil {
		return exesqlErrorResult(fmt.Errorf("exesql: parse arguments: %w", err)),
			fmt.Errorf("exesql: parse arguments: %w", err)
	}
	if strings.TrimSpace(args.SQL) == "" {
		return exesqlErrorResult(errors.New("exesql: empty sql")), errors.New("exesql: empty sql")
	}
	conn := e.conn
	statements, err := splitSQLStatements(args.SQL, conn.DBType)
	if err != nil {
		return exesqlErrorResult(err), err
	}
	if err := conn.check(); err != nil {
		return exesqlErrorResult(err), err
	}

	driver, dsn, err := exesqlDriverAndDSN(conn)
	if err != nil {
		return exesqlErrorResult(err), err
	}
	if !e.trustedDialer {
		ip, err := ValidateDBHost(ctx, conn.Host)
		if err != nil {
			return exesqlErrorResult(err), err
		}
		conn.Host = ip
		driver, dsn, err = exesqlDriverAndDSN(conn)
		if err != nil {
			return exesqlErrorResult(err), err
		}
	}

	db, err := e.dialer(driver, dsn)
	if err != nil {
		return exesqlErrorResult(fmt.Errorf("exesql: open %s: %w", driver, err)),
			fmt.Errorf("exesql: open %s: %w", driver, err)
	}
	defer db.Close()

	// Apply a wall-clock timeout if the caller did not provide one.
	if _, ok := ctx.Deadline(); !ok {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, exesqlDefaultTimeout)
		defer cancel()
	}

	if err := db.PingContext(ctx); err != nil {
		return exesqlErrorResult(fmt.Errorf("exesql: ping: %w", err)),
			fmt.Errorf("exesql: ping: %w", err)
	}

	tx, err := db.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		err = fmt.Errorf("exesql: read-only transaction unavailable: %w", err)
		return exesqlErrorResult(err), err
	}
	defer tx.Rollback()
	res, err := exesqlExecute(ctx, tx, statements, conn.MaxRecords)
	if err != nil {
		return exesqlErrorResult(err), err
	}
	return exesqlMarshalResult(res)
}

// exesqlExecute preserves literal bytes and aborts on any query failure.
func exesqlExecute(ctx context.Context, db *sql.Tx, statements []string, maxRows int) (*exesqlResult, error) {
	res := &exesqlResult{}
	for _, stmt := range statements {
		stmt = strings.TrimSpace(stmt)
		cols, rows, err := exesqlQueryOne(ctx, db, stmt, maxRows)
		if err != nil {
			return nil, fmt.Errorf("exesql: query failed: %w", err)
		}
		if len(res.Columns) == 0 && len(cols) > 0 {
			res.Columns = cols
		}
		if len(statements) > 1 {
			res.ResultSets = append(res.ResultSets, exesqlResultSet{Columns: cols, Count: len(rows)})
		}
		res.Rows = append(res.Rows, rows...)
	}
	if len(res.Rows) == 0 {
		res.Empty = true
		// Mirror the Python tool's "no record" sentinel so downstream
		// nodes (VariableAggregator, Message) can match on it.
		// Trigger on zero row data; keep any columns that the first
		// statement populated so the schema survives.
		res.Rows = []map[string]any{{"content": "No record in the database!"}}
	}
	return res, nil
}

// exesqlQueryOne runs a single statement and returns columns + rows.
// Rows are returned as column→value maps with `time.Time` flattened
// to "YYYY-MM-DD" (Python pandas `.dt.strftime('%Y-%m-%d')` parity).
func exesqlQueryOne(ctx context.Context, db *sql.Tx, stmt string, maxRows int) ([]string, []map[string]any, error) {
	rows, err := db.QueryContext(ctx, stmt)
	if err != nil {
		return nil, nil, err
	}
	defer rows.Close()

	cols, err := rows.Columns()
	if err != nil {
		return nil, nil, err
	}

	out := make([]map[string]any, 0, 16)
	for rows.Next() {
		if len(out) >= maxRows {
			break
		}
		raw := make([]any, len(cols))
		ptrs := make([]any, len(cols))
		for i := range raw {
			ptrs[i] = &raw[i]
		}
		if err := rows.Scan(ptrs...); err != nil {
			return nil, nil, err
		}
		row := make(map[string]any, len(cols))
		for i, c := range cols {
			row[c] = exesqlNormalizeCell(raw[i])
		}
		out = append(out, row)
	}
	if err := rows.Err(); err != nil {
		return nil, nil, err
	}
	return cols, out, nil
}

// exesqlNormalizeCell mirrors the Python tool's per-cell conversions:
//   - time.Time -> "YYYY-MM-DD" (Python: df[col].dt.strftime('%Y-%m-%d'))
//   - []byte  -> string (most drivers return text columns as []byte;
//     decoding to string gives JSON-friendly output and matches the
//     Python "df.to_dict(orient='records')" serialization).
//   - nil / NaN / Inf -> JSON null (Python: df.where(pd.notnull(df), None))
//   - everything else passes through unchanged.
func exesqlNormalizeCell(v any) any {
	switch x := v.(type) {
	case nil:
		return nil
	case time.Time:
		return x.Format("2006-01-02")
	case []byte:
		return string(x)
	case float64:
		// JSON does not represent NaN / Inf; the Python tool drops
		// them via `convert_decimals` -> None.
		if isBadFloat(x) {
			return nil
		}
		return x
	}
	return v
}

func isBadFloat(f float64) bool {
	// NaN != NaN; Abs(Inf) > max finite. Avoid importing math.
	if math.IsNaN(f) || math.IsInf(f, 0) {
		return true
	}

	return false
}

// exesqlErrorResult returns the JSON envelope for an error path.
func exesqlErrorResult(err error) string {
	b, _ := json.Marshal(exesqlResult{Error: err.Error()})
	return string(b)
}

func exesqlMarshalResult(r *exesqlResult) (string, error) {
	b, err := json.Marshal(r)
	if err != nil {
		return "", fmt.Errorf("exesql: marshal result: %w", err)
	}
	return string(b), nil
}

// exesqlDriverAndDSN maps a (db_type, conn) tuple to the registered
// driver name and DSN. OceanBase reuses the MySQL driver with a
// utf8mb4 charset — same trick the Python tool pulls in
// `pymysql.connect(..., charset='utf8mb4')`.
func exesqlDriverAndDSN(c exesqlConnParams) (driver, dsn string, err error) {
	switch strings.ToLower(c.DBType) {
	case "mysql", "mariadb", "oceanbase":
		config := mysql.NewConfig()
		config.User = c.Username
		config.Passwd = c.Password
		config.Net = "tcp"
		config.Addr = net.JoinHostPort(c.Host, strconv.Itoa(c.Port))
		config.DBName = c.Database
		config.ParseTime = true
		config.Params = map[string]string{"charset": "utf8mb4"}
		return "mysql", config.FormatDSN(), nil
	case "postgres", "postgresql":
		u := url.URL{Scheme: "postgres", User: url.UserPassword(c.Username, c.Password), Host: net.JoinHostPort(c.Host, strconv.Itoa(c.Port)), Path: "/" + c.Database}
		q := url.Values{"sslmode": []string{"disable"}}
		u.RawQuery = q.Encode()
		return "postgres", u.String(), nil
	case "mssql", "sqlserver":
		u := url.URL{Scheme: "sqlserver", User: url.UserPassword(c.Username, c.Password), Host: net.JoinHostPort(c.Host, strconv.Itoa(c.Port))}
		q := url.Values{"database": []string{c.Database}}
		u.RawQuery = q.Encode()
		return "sqlserver", u.String(), nil
	case "trino":
		return "trino", trinoDSN(c), nil
	case "ibm db2":
		return "", "", fmt.Errorf("%w: ibm db2", ErrExeSQLUnsupportedDB)
	default:
		return "", "", fmt.Errorf("ExeSQL: unknown db_type %q", c.DBType)
	}
}

// check returns ErrExeSQLNoCredentials when the required fields are
// missing. Mirrors the Python ExeSQLParam.check() but stripped of
// the UI-specific "empty value" messages.
func (c exesqlConnParams) check() error {
	if c.MaxRecords < 0 || c.MaxRecords > 10000 {
		return fmt.Errorf("ExeSQL: max_records must be in [1,10000]")
	}
	if strings.TrimSpace(c.DBType) == "" || strings.TrimSpace(c.Host) == "" || strings.TrimSpace(c.Username) == "" || strings.TrimSpace(c.Database) == "" {
		return ErrExeSQLNoCredentials
	}
	if c.Port <= 0 || c.Port > 65535 {
		return fmt.Errorf("ExeSQL: invalid port %d", c.Port)
	}
	return nil
}

// splitSQLStatements validates the complete batch before DNS resolution or
// database access. Split on the mask but execute the original literal bytes.
func splitSQLStatements(s, dbType string) ([]string, error) {
	s = strings.TrimSpace(s)
	if match := exesqlFenceRe.FindStringSubmatch(s); match != nil {
		s = match[1]
	}
	masked, invalid := maskSQLLiteralsAndComments(s, dbType)
	if invalid {
		return nil, ErrExeSQLNotSelect
	}
	if markers := exesqlChunkIDRe.FindAllStringIndex(masked, -1); len(markers) > 0 {
		clean, visible := []byte(s), []byte(masked)
		for _, bounds := range markers {
			for i := bounds[0]; i < bounds[1]; i++ {
				clean[i], visible[i] = ' ', ' '
			}
		}
		s, masked = string(clean), string(visible)
	}
	statements := make([]string, 0, strings.Count(masked, ";")+1)
	start := 0
	for i := 0; i <= len(masked); i++ {
		if i < len(masked) && masked[i] != ';' {
			continue
		}
		if fragment := strings.TrimSpace(masked[start:i]); fragment != "" {
			if !isReadOnlySQLStatement(fragment) {
				return nil, ErrExeSQLNotSelect
			}
			statements = append(statements, s[start:i])
		}
		start = i + 1
	}
	if len(statements) == 0 {
		return nil, ErrExeSQLNotSelect
	}
	return statements, nil
}

var exesqlFenceRe = regexp.MustCompile("(?is)^```(?:sql)?\\s*(.*?)\\s*```$")
var exesqlChunkIDRe = regexp.MustCompile(`\[ID:[0-9]+\]`)

var writeCapableSQLKeywords = map[string]struct{}{
	"INSERT": {}, "UPDATE": {}, "DELETE": {}, "REPLACE": {}, "MERGE": {}, "TRUNCATE": {},
	"CREATE": {}, "DROP": {}, "ALTER": {}, "RENAME": {}, "GRANT": {}, "REVOKE": {},
	"LOCK": {}, "UNLOCK": {}, "CALL": {}, "EXEC": {}, "EXECUTE": {}, "COPY": {},
	"VACUUM": {}, "ANALYZE": {}, "SET": {}, "RESET": {}, "USE": {}, "KILL": {},
	"LOAD": {}, "CHECKPOINT": {}, "BEGIN": {}, "COMMIT": {}, "ROLLBACK": {}, "START": {},
	"SHUTDOWN": {}, "INTO": {}, "OUTFILE": {}, "DUMPFILE": {}, "FOR": {}, "PRAGMA": {},
}

func isReadOnlySQLStatement(masked string) bool {
	words := sqlKeywordRe.FindAllString(masked, -1)
	if len(words) == 0 {
		return false
	}
	switch strings.ToUpper(words[0]) {
	case "SELECT", "WITH", "SHOW", "DESCRIBE", "DESC", "EXPLAIN":
	default:
		return false
	}
	for _, word := range words[1:] {
		if _, bad := writeCapableSQLKeywords[strings.ToUpper(word)]; bad {
			return false
		}
	}
	return true
}

var sqlKeywordRe = regexp.MustCompile(`[A-Za-z_][A-Za-z0-9_$]*`)

// maskSQLLiteralsAndComments replaces non-executable SQL regions with spaces
// without changing byte offsets. An invalid flag rejects unclosed regions
// and executable comments.
func maskSQLLiteralsAndComments(s, dbType string) (string, bool) {
	masked := []byte(s)
	dialect := strings.ToLower(dbType)
	isMySQL := dialect == "mysql" || dialect == "mariadb" || dialect == "oceanbase"
	isPostgres := dialect == "postgres" || dialect == "postgresql"
	isMSSQL := dialect == "mssql" || dialect == "sqlserver"

	mask := func(start, end int) {
		for i := start; i < end; i++ {
			masked[i] = ' '
		}
	}

	for i := 0; i < len(s); {
		if i+1 < len(s) && s[i] == '-' && s[i+1] == '-' &&
			(!isMySQL || i+2 == len(s) || s[i+2] <= ' ') {
			end := i + 2
			for end < len(s) && s[end] != '\n' && s[end] != '\r' {
				end++
			}
			mask(i, end)
			i = end
			continue
		}
		if isMySQL && s[i] == '#' {
			end := i + 1
			for end < len(s) && s[end] != '\n' && s[end] != '\r' {
				end++
			}
			mask(i, end)
			i = end
			continue
		}
		if i+1 < len(s) && s[i] == '/' && s[i+1] == '*' {
			if isMySQL && (i+2 < len(s) && s[i+2] == '!' ||
				i+3 < len(s) && s[i+2] == 'M' && s[i+3] == '!') {
				return "", true
			}
			end := scanSQLBlockComment(s, i, isPostgres || isMSSQL)
			if end < 0 {
				return "", true
			}
			mask(i, end)
			i = end
			continue
		}
		if s[i] == '\'' || s[i] == '"' || isMySQL && s[i] == '`' {
			backslashEscapes := isMySQL || isPostgres && s[i] == '\'' && isPostgresEscapeString(s, i)
			end := scanSQLQuotedText(s, i, s[i], backslashEscapes)
			if end < 0 {
				return "", true
			}
			mask(i, end)
			i = end
			continue
		}
		if isMSSQL && s[i] == '[' {
			end := scanSQLQuotedText(s, i, ']', false)
			if end < 0 {
				return "", true
			}
			mask(i, end)
			i = end
			continue
		}
		if isPostgres && s[i] == '$' {
			if delimiter := postgresDollarQuoteDelimiter(s, i); delimiter != "" {
				end := i + len(delimiter)
				if closeAt := strings.Index(s[end:], delimiter); closeAt >= 0 {
					end += closeAt + len(delimiter)
				} else {
					return "", true
				}
				mask(i, end)
				i = end
				continue
			}
		}
		i++
	}
	return string(masked), false
}

func scanSQLBlockComment(s string, start int, nested bool) int {
	depth := 1
	for i := start + 2; i < len(s); {
		if nested && i+1 < len(s) && s[i] == '/' && s[i+1] == '*' {
			depth++
			i += 2
			continue
		}
		if i+1 < len(s) && s[i] == '*' && s[i+1] == '/' {
			depth--
			i += 2
			if depth == 0 {
				return i
			}
			continue
		}
		i++
	}
	return -1
}

func scanSQLQuotedText(s string, start int, quote byte, backslashEscapes bool) int {
	for i := start + 1; i < len(s); {
		if backslashEscapes && s[i] == '\\' && i+1 < len(s) {
			i += 2
			continue
		}
		if s[i] != quote {
			i++
			continue
		}
		if i+1 < len(s) && s[i+1] == quote {
			i += 2
			continue
		}
		return i + 1
	}
	return -1
}

func isPostgresEscapeString(s string, quoteAt int) bool {
	if quoteAt == 0 || s[quoteAt-1] != 'E' && s[quoteAt-1] != 'e' {
		return false
	}
	return quoteAt == 1 || !isSQLIdentifierByte(s[quoteAt-2])
}

func postgresDollarQuoteDelimiter(s string, start int) string {
	if start > 0 && isSQLIdentifierByte(s[start-1]) {
		return ""
	}
	for i := start + 1; i < len(s); i++ {
		if s[i] == '$' {
			return s[start : i+1]
		}
		if i == start+1 {
			if !isSQLIdentifierStartByte(s[i]) {
				return ""
			}
			continue
		}
		if !isSQLIdentifierByte(s[i]) {
			return ""
		}
	}
	return ""
}

func isSQLIdentifierStartByte(b byte) bool {
	return b == '_' || b >= 'A' && b <= 'Z' || b >= 'a' && b <= 'z'
}

func isSQLIdentifierByte(b byte) bool {
	return isSQLIdentifierStartByte(b) || b >= '0' && b <= '9' || b == '$'
}

func (e *ExeSQLTool) ComponentSpec() ComponentSpec {
	return ComponentSpec{
		Inputs: map[string]string{
			"sql": "SQL statement to execute (SELECT-only; DML/DDL rejected).",
		},
		Outputs: map[string]string{
			"formalized_content": "SQL result rendered as Markdown.",
			"json":               "Raw SQL statement results.",
		},
		InputForm: map[string]any{
			"sql": map[string]any{"name": "SQL", "type": "line"},
		},
	}
}

func formatExeSQLCanvasOutput(decoded map[string]any) (map[string]any, error) {
	rows, ok := decoded["rows"].([]any)
	if !ok {
		return nil, fmt.Errorf("canvas: ExeSQL: missing rows")
	}
	for _, value := range rows {
		if _, ok := value.(map[string]any); !ok {
			return nil, fmt.Errorf("canvas: ExeSQL: invalid row")
		}
	}
	// Rows named "content" are ordinary database values. Only the explicit
	// zero-row envelope signals an empty statement.
	if decoded["empty"] == true {
		rows = nil
	}
	jsonResult := []any{}
	rendered := []string{}
	addResult := func(columns, group []any) {
		if len(group) == 0 {
			const empty = "No record in the database!"
			jsonResult = append(jsonResult, map[string]any{"content": empty})
			rendered = append(rendered, empty)
			return
		}
		jsonResult = append(jsonResult, group)
		rendered = append(rendered, renderExeSQLMarkdown(columns, group))
	}
	if raw, ok := decoded["result_sets"]; ok {
		sets, valid := raw.([]any)
		if !valid || len(sets) == 0 {
			return nil, fmt.Errorf("canvas: ExeSQL: invalid result sets")
		}
		for _, item := range sets {
			set, _ := item.(map[string]any)
			columns, ok := set["columns"].([]any)
			count, _ := set["count"].(json.Number)
			n, err := count.Int64()
			if !ok || err != nil || n < 0 || n > int64(len(rows)) {
				return nil, fmt.Errorf("canvas: ExeSQL: invalid result boundary")
			}
			addResult(columns, rows[:n])
			rows = rows[n:]
		}
		if len(rows) != 0 {
			return nil, fmt.Errorf("canvas: ExeSQL: result count mismatch")
		}
	} else {
		columns, _ := decoded["columns"].([]any)
		addResult(columns, rows)
	}
	return map[string]any{
		"formalized_content": strings.Join(rendered, "\n\n"),
		"json":               jsonResult,
	}, nil
}

func renderExeSQLMarkdown(columns, rows []any) string {
	columnNames := make([]string, 0, len(columns))
	for _, column := range columns {
		columnNames = append(columnNames, fmt.Sprint(column))
	}
	if len(columnNames) == 0 {
		if first, ok := rows[0].(map[string]any); ok {
			for column := range first {
				columnNames = append(columnNames, column)
			}
			sort.Strings(columnNames)
		}
	}
	if len(columnNames) == 0 {
		return ""
	}
	var builder strings.Builder
	escape := strings.NewReplacer("|", "\\|", "\r\n", "<br>", "\n", "<br>", "\r", "<br>")
	headings := make([]string, len(columnNames))
	for i, col := range columnNames {
		headings[i] = escape.Replace(col)
	}
	fmt.Fprintf(&builder, "| %s |\n", strings.Join(headings, " | "))
	separators := make([]string, len(columnNames))
	for i := range separators {
		separators[i] = "---"
	}
	fmt.Fprintf(&builder, "| %s |\n", strings.Join(separators, " | "))
	for _, value := range rows {
		row := value.(map[string]any)
		cells := make([]string, len(columnNames))
		for i, column := range columnNames {
			if row[column] != nil {
				cells[i] = escape.Replace(fmt.Sprint(row[column]))
			}
		}
		fmt.Fprintf(&builder, "| %s |\n", strings.Join(cells, " | "))
	}
	return strings.TrimSuffix(builder.String(), "\n")
}

func exeSQLFailure(message string) map[string]any {
	return map[string]any{"formalized_content": "", "json": []any{}, "_ERROR": message}
}

func (e *ExeSQLTool) BuildComponentOutputs(envelope map[string]any) map[string]any {
	if message, _ := envelope["_ERROR"].(string); message != "" {
		return exeSQLFailure(message)
	}
	out, err := formatExeSQLCanvasOutput(envelope)
	if err != nil {
		return exeSQLFailure(err.Error())
	}
	return out
}
