package infinity

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"sort"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
	infinity "github.com/infiniflow/infinity-go-sdk"
	"multirag/internal/engine/types"
	serverconfig "multirag/internal/server/config"

	"multirag/internal/testsupport"
)

// Independent verifier bypasses the application pool.
func openMemoryConnection(ctx context.Context, cfg *serverconfig.InfinityConfig) (*infinity.InfinityConnection, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if cfg == nil || cfg.DBName == "" {
		return nil, types.ErrMemoryWriteUnavailable
	}
	host, textPort, err := net.SplitHostPort(cfg.URI)
	if err != nil || host == "" {
		return nil, fmt.Errorf("invalid Infinity endpoint")
	}
	port, err := strconv.Atoi(textPort)
	if err != nil || port < 1 || port > 65535 {
		return nil, fmt.Errorf("invalid Infinity port")
	}
	return infinity.Connect(infinity.NetworkAddress{IP: host, Port: port})
}

func infinityScratchConfig(t *testing.T) (serverconfig.InfinityConfig, string) {
	t.Helper()
	path := os.Getenv("MULTIRAG_AFTERDCF_G_INFINITY_CONFIG")
	if path == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("isolated Infinity config required")
		}
		t.Skip("requires isolated Infinity Thrift service")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal("read private Infinity config")
	}
	var cfg serverconfig.InfinityConfig
	if json.Unmarshal(raw, &cfg) != nil {
		t.Fatal("invalid Infinity config")
	}
	host, _, err := net.SplitHostPort(cfg.URI)
	if err != nil || (host != "127.0.0.1" && host != "localhost" && host != "::1") || cfg.DBName != "default_db" {
		t.Fatal("isolated loopback/default_db Infinity required")
	}
	return cfg, path
}

func TestMemoryMessageInfinityScratch(t *testing.T) {
	cfg, path := infinityScratchConfig(t)
	j := testsupport.NewCase(t)
	tenant := "gdcf" + strings.ReplaceAll(uuid.NewString(), "-", "")[:16]
	memoryID := tenant + "memory"
	name := "memory_" + tenant + "_" + memoryID
	j.Event("reserve-infinity-table", map[string]any{"endpoint": cfg.URI, "database": cfg.DBName, "table": name, "config_file": path, "schema": "configs/message_infinity_mapping.json; no kb_id"})
	conn, err := openMemoryConnection(t.Context(), &cfg)
	if err != nil {
		t.Fatal("connect real Infinity SDK", err)
	}
	t.Cleanup(func() { conn.Disconnect() })
	db, err := conn.GetDatabase(cfg.DBName)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := db.GetTable(name); !missingMemoryTable(err) {
		t.Fatal("scratch table precondition", err)
	}
	t.Cleanup(func() {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(t.Context()), 10*time.Second)
		defer cancel()
		if _, err := db.DropTable(name, infinity.ConflictTypeIgnore); err != nil {
			t.Error("drop scratch memory table", err)
		}
		verify, err := openMemoryConnection(cleanup, &cfg)
		if err != nil {
			t.Error("independent Infinity cleanup connection", err)
			return
		}
		defer verify.Disconnect()
		checkDB, err := verify.GetDatabase(cfg.DBName)
		if err != nil {
			t.Error("independent Infinity cleanup database", err)
			return
		}
		_, err = checkDB.GetTable(name)
		absent := missingMemoryTable(err)
		j.Event("cleanup-infinity-table", map[string]any{"endpoint": cfg.URI, "database": cfg.DBName, "table": name, "absent": absent})
		if !absent {
			t.Error("independent Infinity cleanup readback", err)
		}
	})
	mapping, err := os.ReadFile("../../../configs/message_infinity_mapping.json")
	if err != nil {
		t.Fatal(err)
	}
	var definitions map[string]struct {
		Type    string      `json:"type"`
		Default interface{} `json:"default"`
		Comment string      `json:"comment"`
	}
	if json.Unmarshal(mapping, &definitions) != nil {
		t.Fatal("parse actual memory schema")
	}
	var keys []string
	for key := range definitions {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	var columns infinity.TableSchema
	for _, key := range keys {
		field := definitions[key]
		value := field.Default
		if field.Type == "integer" {
			value = int64(value.(float64))
		}
		columns = append(columns, &infinity.ColumnDefinition{Name: key, DataType: field.Type, Default: value, Comment: field.Comment})
	}
	columns = append(columns, &infinity.ColumnDefinition{Name: "q_4_vec", DataType: "vector,4,float"})
	table, err := db.CreateTable(name, columns, infinity.ConflictTypeError)
	if err != nil {
		t.Fatal("create actual memory schema", err)
	}
	if _, err = table.CreateIndex("ft_message", infinity.NewIndexInfo("content", infinity.IndexTypeFullText, map[string]string{"ANALYZER": "standard"}), infinity.ConflictTypeError, ""); err != nil {
		t.Fatal("message full text index", err)
	}
	var rows []map[string]interface{}
	for _, id := range []int64{0, 1, 2, 3} {
		memory := memoryID
		if id == 3 {
			memory = "foreign"
		}
		rows = append(rows, map[string]interface{}{"id": fmt.Sprintf("%s_%d", memoryID, id), "memory_id": memory, "message_id": id, "message_type_kwd": "raw", "valid_at": fmt.Sprintf("2026-01-01 00:00:0%d", id), "session_id": "session", "status_int": int64(1), "content": "lighthouse", "q_4_vec": []float32{1, 0, 0, 0}})
	}
	if _, err := table.Insert(rows); err != nil {
		t.Fatal("seed actual memory rows", err)
	}
	e, err := NewEngine(cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer e.Close()
	at := time.Date(2026, 10, 31, 12, 34, 56, 987000000, time.UTC)
	if ok, err := e.ForgetMemoryMessage(t.Context(), tenant, memoryID, 0, at); err != nil || !ok {
		t.Fatal("actual zero-id write", err)
	}
	read := func(id int64) *infinityMemoryMessage {
		t.Helper()
		verify, err := openMemoryConnection(t.Context(), &cfg)
		if err != nil {
			t.Fatal("independent message connection", err)
		}
		defer verify.Disconnect()
		checkDB, err := verify.GetDatabase(cfg.DBName)
		if err != nil {
			t.Fatal(err)
		}
		checkTable, err := checkDB.GetTable(name)
		if err != nil {
			t.Fatal(err)
		}
		row, err := readMemoryMessage(sdkMemoryTable{checkTable}, fmt.Sprintf("%s_%d", memoryID, id), memoryID, id)
		if err != nil {
			t.Fatal("independent actual message readback", err)
		}
		return row
	}
	t.Run("scoped status and ranked search", func(t *testing.T) {
		index := "memory_" + tenant
		key := memoryID + "_1"
		if err := e.UpdateChunks(t.Context(), map[string]any{"id": key}, map[string]any{"status": 0}, index, memoryID); err != nil {
			t.Fatal("status", err)
		}
		verified, err := (sdkMemoryTable{table}).query([]string{"status_int", "content"}, "id='"+key+"'")
		if err != nil || fmt.Sprint(verified.Data["status_int"]) != "[0]" || fmt.Sprint(verified.Data["content"]) != "[lighthouse]" {
			t.Fatal("independent status/content readback", err)
		}
		if err = e.UpdateChunks(t.Context(), map[string]any{"id": memoryID + "_3"}, map[string]any{"status": 0}, index, memoryID); err == nil {
			t.Fatal("foreign status accepted")
		}
		if err = e.UpdateChunks(t.Context(), map[string]any{"id": memoryID + "_99"}, map[string]any{"status": 0}, index, memoryID); !errors.Is(err, types.ErrMemoryMessageNotFound) {
			t.Fatal("missing status acknowledged", err)
		}
		item, err := e.GetChunk(t.Context(), index, key, []string{memoryID})
		if err != nil || item.(map[string]any)["status"] != false || item.(map[string]any)["content"] != "lighthouse" {
			t.Fatal("content readback", err)
		}
		req := &types.SearchRequest{IndexNames: []string{index}, Limit: 5, Filter: map[string]any{"memory_id": []string{memoryID}, "must_not": map[string]any{"exists": "forget_at"}, "session_id": "session", "message_type": "raw", "source_id": []any{0}}, OrderBy: (&types.OrderByExpr{}).Desc("valid_at")}
		result, err := e.Search(t.Context(), req)
		if err != nil || result.Total != 2 || len(result.Chunks) != 2 || result.Chunks[0]["id"] != memoryID+"_2" || result.Chunks[1]["status"] != false {
			t.Fatal("recent excludes forgotten and foreign, includes disabled", err, result)
		}
		req.Filter["status"] = 1
		req.OrderBy = nil
		req.MatchExprs = []any{
			&types.MatchTextExpr{Fields: []string{"content"}, MatchingText: "lighthouse", TopN: 10},
			&types.MatchDenseExpr{VectorColumnName: "q_4_vec", EmbeddingData: []float64{1, 0, 0, 0}, EmbeddingDataType: "float", DistanceType: "cosine", TopN: 5, ExtraOptions: map[string]any{"similarity": 0.2}},
			&types.FusionExpr{Method: "weighted_sum", TopN: 5, FusionParams: map[string]any{"weights": "0.7,0.3"}},
		}
		result, err = e.Search(t.Context(), req)
		if err != nil || len(result.Chunks) != 1 || result.Chunks[0]["id"] != memoryID+"_2" || result.Chunks[0]["message_type"] != "raw" || result.Chunks[0]["status"] != true {
			t.Fatal("hybrid visible only", err, result)
		}
	})
	first := read(0)
	if first == nil || first.forgottenAt != at.Format(memoryTimeFormat) || first.forgottenMillis != float64(float32(at.Truncate(time.Second).UnixMilli())) {
		t.Fatal("actual timestamp milliseconds/float schema", first)
	}
	if ok, err := e.ForgetMemoryMessage(t.Context(), tenant, memoryID, 0, at.Add(time.Hour)); err != nil || !ok {
		t.Fatal("repeat forget", err)
	}
	if again := read(0); *again != *first {
		t.Fatal("first forgetting timestamp changed")
	}
	if neighbor := read(1); neighbor == nil || neighbor.forgottenAt != "" || neighbor.forgottenMillis != 0 {
		t.Fatal("neighbor changed")
	}
	if ok, err := e.ForgetMemoryMessage(t.Context(), tenant, memoryID, 99, at); err != nil || ok {
		t.Fatal("explicit absent row", err)
	}
	if ok, err := e.ForgetMemoryMessage(t.Context(), tenant, memoryID, 3, at); err == nil || ok {
		t.Fatal("foreign identity accepted")
	}
	if ok, err := e.ForgetMemoryMessage(t.Context(), tenant, memoryID+"absent", 0, at); err == nil || ok {
		t.Fatal("missing table treated as success")
	}
	var wg sync.WaitGroup
	failures := make(chan error, 8)
	for i := range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ok, err := e.ForgetMemoryMessage(t.Context(), tenant, memoryID, 2, at.Add(time.Duration(i)*time.Hour))
			if err != nil || !ok {
				failures <- fmt.Errorf("concurrent message write: %w", err)
			}
		}()
	}
	wg.Wait()
	close(failures)
	for err := range failures {
		t.Error(err)
	}
	winner := read(2)
	validWinner := false
	for i := range 8 {
		candidate := at.Add(time.Duration(i) * time.Hour).Truncate(time.Second)
		if winner != nil && winner.forgottenAt == candidate.Format(memoryTimeFormat) && winner.forgottenMillis == float64(float32(candidate.UnixMilli())) {
			validWinner = true
		}
	}
	if !validWinner {
		t.Fatal("concurrent timestamp pair not one atomic winner")
	}
	if _, err := db.DropTable(name, infinity.ConflictTypeError); err != nil {
		t.Fatal("drop owned table before missing-store assertion", err)
	}
	if ok, err := e.ForgetMemoryMessage(t.Context(), tenant, memoryID, 0, at); err == nil || ok {
		t.Fatal("removed table acknowledged forgetting")
	}
	j.Event("memory-infinity-verified", map[string]any{"table": name, "message_zero": true, "milliseconds": true, "first_timestamp": true, "concurrent_workers": 8, "missing_table_error": true})
}

func missingMemoryTable(err error) bool {
	var failure *infinity.InfinityException
	return errors.As(err, &failure) && infinity.ErrorCode(failure.ErrorCode) == infinity.ErrorCodeTableNotExist
}
