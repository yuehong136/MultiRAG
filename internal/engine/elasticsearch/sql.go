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

package elasticsearch

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"regexp"
	"strings"
	"time"

	"github.com/elastic/go-elasticsearch/v8/esapi"
	"go.uber.org/zap"

	"multirag/internal/common"
	"multirag/internal/engine/types"
	"multirag/internal/tokenizer"
)

const (
	esSQLRequestTimeout = 2 * time.Second
	esSQLFetchSize      = 128
)

const esSQLRetryAttempts = 2
const esSQLRetryDelay = 3 * time.Second

var whitespaceRe = regexp.MustCompile("[ `]+")
var lktksMatchRe = regexp.MustCompile(` ("?[a-z_]+_l?tks"?)( like | ?= ?)'((?:[^']|'')+)'`)

// Preprocess normalizes SQL for ES: collapses whitespace/backticks,
// strips '%', and rewrites `<field>_l?tks like/= 'value'` into a
// tokenized MATCH() call.
func Preprocess(sql string) string {
	sql = whitespaceRe.ReplaceAllString(sql, " ")
	sql = strings.ReplaceAll(sql, "%", "")

	return rewriteTokenPredicates(sql)
}

func rewriteTokenPredicates(sql string) string {
	var out strings.Builder
	last, end := 0, 0
	inside := false
	for _, m := range lktksMatchRe.FindAllStringSubmatchIndex(sql, -1) {
		for ; end < m[0]; end++ {
			if sql[end] == '\'' {
				inside = !inside
			}
		}
		if inside {
			continue
		}
		field := sql[m[2]:m[3]]
		value := strings.ReplaceAll(sql[m[6]:m[7]], "''", "'")
		tokenized, err := tokenizer.Tokenize(value)
		if err != nil {
			continue
		}
		fine, err := tokenizer.FineGrainedTokenize(tokenized)
		if err != nil {
			continue
		}
		out.WriteString(sql[last:m[0]])
		fmt.Fprintf(&out, " MATCH(%s, '%s', 'operator=OR;minimum_should_match=30%%') ", field, strings.ReplaceAll(fine, "'", "''"))
		last = m[1]
	}
	out.WriteString(sql[last:])
	return out.String()
}

// RunSQL posts SQL to `/_sql`, translates the response into chunk-shaped maps.
// Returns (nil, nil) on empty rows; (nil, error) when retries exhausted.
func (e *elasticsearchEngine) RunSQL(ctx context.Context, tableName string, sqlText string, kbIDs []string, format string) ([]map[string]interface{}, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if e == nil || e.client == nil {
		return nil, fmt.Errorf("Elasticsearch RunSQL: client not initialized")
	}
	if sqlText == "" {
		return nil, fmt.Errorf("Elasticsearch RunSQL: empty SQL")
	}

	common.Debug("ESConnection.sql get sql", zap.String("sql", sqlText))
	scoped, err := types.ScopedSelect(whitespaceRe.ReplaceAllString(strings.ReplaceAll(sqlText, "%", ""), " "), tableName, kbIDs, false, nil)
	if err != nil {
		return nil, err
	}
	sqlText = rewriteTokenPredicates(scoped)
	common.Debug("ESConnection.sql to es", zap.String("sql", sqlText))

	var lastErr error
	for attempt := 0; attempt < esSQLRetryAttempts; attempt++ {
		rows, err := e.runSQLOnce(ctx, sqlText, kbIDs, format)
		if err == nil {
			return rows, nil
		}
		lastErr = err
		if !isTimeoutError(err) {
			common.Warn("ESConnection.sql got exception",
				zap.String("sql", sqlText),
				zap.Error(err))
			return nil, fmt.Errorf("SQL error: %w\n\nSQL: %s", err, sqlText)
		}
		common.Warn("ES request timeout",
			zap.String("sql", sqlText),
			zap.Int("attempt", attempt+1),
			zap.Error(err))
		if attempt < esSQLRetryAttempts-1 {
			select {
			case <-ctx.Done():
				return nil, ctx.Err()
			case <-time.After(esSQLRetryDelay):
			}
		}
	}
	common.Error(fmt.Sprintf("ESConnection.sql timeout after %d attempts. SQL: %s", esSQLRetryAttempts, sqlText), lastErr)
	return nil, fmt.Errorf("Elasticsearch RunSQL: timeout after %d attempts: %w", esSQLRetryAttempts, lastErr)
}

func (e *elasticsearchEngine) runSQLOnce(ctx context.Context, sqlText string, kbIDs []string, format string) ([]map[string]interface{}, error) {
	ctx, cancel := context.WithTimeout(ctx, esSQLRequestTimeout)
	defer cancel()

	body := map[string]interface{}{
		"query":      sqlText,
		"filter":     map[string]interface{}{"bool": map[string]interface{}{"filter": buildFilterClauses(kbIDs, 1)}},
		"fetch_size": esSQLFetchSize,
	}
	var columns []struct{ Name string }
	var out []map[string]interface{}
	var cursor string
	defer func() {
		if cursor == "" {
			return
		}
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), esSQLRequestTimeout)
		defer cancel()
		data, _ := json.Marshal(map[string]string{"cursor": cursor})
		req := esapi.SQLClearCursorRequest{Body: bytes.NewReader(data)}
		resp, err := req.Do(cleanup, e.client)
		if err == nil {
			resp.Body.Close()
		}
	}()
	for {
		data, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		req := esapi.SQLQueryRequest{Body: bytes.NewReader(data), Format: format}
		res, err := req.Do(ctx, e.client)
		if err != nil {
			return nil, fmt.Errorf("request failed: %w", err)
		}
		if res.IsError() {
			data, err := io.ReadAll(io.LimitReader(res.Body, 8192))
			res.Body.Close()
			if err != nil {
				return nil, err
			}
			return nil, fmt.Errorf("status=%d body=%s", res.StatusCode, data)
		}
		var page struct {
			Columns []struct{ Name string }
			Rows    *[][]interface{}
			Cursor  string
		}
		err = json.NewDecoder(res.Body).Decode(&page)
		res.Body.Close()
		if err != nil {
			return nil, fmt.Errorf("decode SQL response: %w", err)
		}
		cursor = page.Cursor
		if page.Rows == nil {
			return nil, fmt.Errorf("missing SQL result rows")
		}
		if len(columns) == 0 {
			columns = page.Columns
		}
		for _, row := range *page.Rows {
			if len(row) != len(columns) || len(columns) == 0 {
				return nil, fmt.Errorf("SQL row width does not match column headers")
			}
			record := make(map[string]interface{}, len(columns))
			for i, col := range columns {
				record[col.Name] = row[i]
			}
			out = append(out, record)
		}
		if cursor == "" {
			return out, nil
		}
		if len(*page.Rows) == 0 {
			return nil, fmt.Errorf("SQL cursor did not advance")
		}
		body = map[string]interface{}{"cursor": cursor}
	}
}

// isTimeoutError detects connection-level and per-attempt timeouts
// via context.DeadlineExceeded, net.Error.Timeout(), and substring
// matches (for SDKs that wrap without typed errors).
func isTimeoutError(err error) bool {
	if err == nil {
		return false
	}
	if errors.Is(err, context.DeadlineExceeded) {
		return true
	}
	var netErr net.Error
	if errors.As(err, &netErr) && netErr.Timeout() {
		return true
	}
	msg := err.Error()
	for _, sub := range []string{"i/o timeout", "deadline exceeded", "connection timeout", "context deadline"} {
		if strings.Contains(msg, sub) {
			return true
		}
	}
	return false
}
