package dataset

import (
	"context"
	"errors"
	"reflect"
	"testing"
	"time"

	"multirag/internal/common"
	"multirag/internal/engine"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity"
)

type deleteIndexDocEngine struct {
	engine.DocEngine
	calls    int
	filter   map[string]any
	base, id string
	err      error
}

func (e *deleteIndexDocEngine) DeleteChunks(ctx context.Context, filter map[string]any, base, id string) (int64, error) {
	e.calls++
	e.filter, e.base, e.id = filter, base, id
	return 1, e.err
}

func TestDatasetServiceDeleteIndex(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.Document{}, &entity.Task{}); err != nil {
		t.Fatal(err)
	}
	if err := redisengine.InitWithConfig(t.Context(), f.Config.Redis); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := redisengine.Close(); err != nil {
			t.Error(err)
		}
	})
	ctx := t.Context()
	s := NewDatasetService()
	kbID := f.Prefix + "kb"
	active := "1"
	if err := f.DB.Create(&entity.Knowledgebase{ID: kbID, TenantID: "team", CreatedBy: "team", Permission: "team", Status: &active, Name: "target", ParserConfig: entity.JSONMap{}}).Error; err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{kbID, deniedKB} {
		if err := f.DB.Create(&entity.Document{ID: id, KbID: id, ParserID: "naive", ParserConfig: entity.JSONMap{}, CreatedBy: "team", Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, tc := range []struct {
		name, kind string
		wipe       bool
		product    string
		values     []any
	}{
		{"pause", "graph", false, "", nil},
		{"graph", "graph", true, "knowledge_graph_kwd", []any{"graph", "subgraph", "entity", "relation", "community_report"}},
		{"raptor", "raptor", true, "raptor_kwd", []any{"raptor"}},
		{"mindmap", "mindmap", true, "", nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			id := f.Prefix + tc.name
			taskField, finishField := datasetIndexTaskIDColumn(tc.kind), datasetIndexTaskFinishAtColumn(tc.kind)
			if err := f.DB.Model(&entity.Knowledgebase{}).Where("id=?", kbID).Updates(map[string]any{taskField: id, finishField: time.Now()}).Error; err != nil {
				t.Fatal(err)
			}
			if err := f.DB.Create(&entity.Task{ID: id, DocID: kbID, TaskType: indexTypeToTaskType[tc.kind]}).Error; err != nil {
				t.Fatal(err)
			}
			marker := "graphrag:phase:" + kbID + ":"
			phaseKeys := []string{marker + "resolution_done", marker + "community_done"}
			f.Journal.Event("reserve-index-task", map[string]any{"task": id, "phase_keys": phaseKeys, "cancel_key": id + "-cancel"})
			for _, key := range phaseKeys {
				if err := f.Redis.Set(ctx, key, "set", 0).Err(); err != nil {
					t.Fatal(err)
				}
			}
			read := func(cleared bool) {
				t.Helper()
				var actual string
				var finished bool
				var num int
				err := f.Read.QueryRow("SELECT "+taskField+", "+finishField+" IS NOT NULL, (SELECT count(*) FROM t_ai_tasks WHERE id=$1) FROM t_ai_knowledgebases WHERE id=$2", id, kbID).Scan(&actual, &finished, &num)
				if err != nil || cleared && (actual != "" || finished || num != 0) || !cleared && (actual != id || !finished || num != 1) {
					t.Fatal(actual, finished, num, err)
				}
			}
			store := &deleteIndexDocEngine{}
			for _, bad := range [][3]string{{"owner", "wrong", id}, {"owner", tc.kind, "stale"}, {"outsider", tc.kind, id}} {
				if code, err := s.DeleteIndex(ctx, bad[0], kbID, bad[1], tc.wipe, bad[2], store); err == nil || code == common.CodeSuccess {
					t.Fatal("accepted unsafe deletion", bad)
				}
			}
			if err := f.DB.Model(&entity.Task{}).Where("id=?", id).Update("doc_id", deniedKB).Error; err != nil {
				t.Fatal(err)
			}
			if code, err := s.DeleteIndex(ctx, "owner", kbID, tc.kind, tc.wipe, id, store); err == nil || code != common.CodeDataError {
				t.Fatal("cross-dataset pointer", code, err)
			}
			if err := f.DB.Model(&entity.Task{}).Where("id=?", id).Update("doc_id", kbID).Error; err != nil {
				t.Fatal(err)
			}
			read(false)
			if n, err := f.Redis.Exists(ctx, id+"-cancel").Result(); err != nil || n != 0 || store.calls != 0 {
				t.Fatal("rejected deletion had side effects", n, store.calls, err)
			}
			if tc.product != "" {
				store.err = errors.New("store failed")
				if code, err := s.DeleteIndex(ctx, "owner", kbID, tc.kind, true, id, store); !errors.Is(err, store.err) || code != common.CodeServerError {
					t.Fatal(code, err)
				}
				read(false)
				if n, err := f.Redis.Exists(ctx, phaseKeys...).Result(); err != nil || n != 2 {
					t.Fatal("early marker cleanup", n, err)
				}
				store = &deleteIndexDocEngine{}
			}
			if code, err := s.DeleteIndex(ctx, "owner", kbID, tc.kind, tc.wipe, id, store); err != nil || code != 0 {
				t.Fatal(code, err)
			}
			if tc.product == "" && store.calls != 0 {
				t.Fatal("unexpected store mutation")
			}
			if tc.product != "" && (store.calls != 1 || store.id != kbID || store.base != "multirag_team" || !reflect.DeepEqual(store.filter, map[string]any{"kb_id": kbID, tc.product: tc.values})) {
				t.Fatalf("wrong deletion scope %+v", store)
			}
			read(true)
			if v, err := f.Redis.Get(ctx, id+"-cancel").Result(); err != nil || v != "x" {
				t.Fatal(v, err)
			}
			if ttl, err := f.Redis.PTTL(ctx, id+"-cancel").Result(); err != nil || ttl < 59*time.Minute || ttl > time.Hour {
				t.Fatalf("index cancellation TTL = %v, err %v", ttl, err)
			}
			want := int64(2)
			if tc.name == "graph" {
				want = 0
			}
			if n, err := f.Redis.Exists(ctx, phaseKeys...).Result(); err != nil || n != want {
				t.Fatal("wrong marker cleanup", n, err)
			}
			f.Journal.Event("independent-index-readback", map[string]any{"case": tc.name, "unbound": true, "cancelled": true, "phase_count": want, "store_calls": store.calls})
		})
	}
}
