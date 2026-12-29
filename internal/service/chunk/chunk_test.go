package chunk

import (
	serverconfig "multirag/internal/server/config"
	docsvc "multirag/internal/service/document"

	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"image"
	"image/png"
	"math"
	"net"
	"net/http"
	"net/url"
	"os"
	"reflect"
	"strings"
	"testing"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/elasticsearch"
	"multirag/internal/engine/infinity"
	"multirag/internal/entity"
	"multirag/internal/entity/models"

	"multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/utility"
)

// Embedding the engine keeps unexpected operations loud on the nil test double.
type parseTestDocEngine struct{ engine.DocEngine }

func (*parseTestDocEngine) RunSQL(context.Context, string, string, []string, string) ([]map[string]interface{}, error) {
	return nil, errors.New("unexpected SQL during chunk management")
}

var _ engine.DocEngine = (*parseTestDocEngine)(nil)

func TestParseDigestPreservesLeadingZeros(t *testing.T) {
	doc := &entity.Document{ID: "doc-26", KbID: "digest-fixture", ParserID: "naive", ParserConfig: entity.JSONMap{}}
	tasks, err := docsvc.BuildDocumentParseTasks(t.Context(), doc, "unused", "unused", 0)
	if err != nil || len(tasks) != 1 {
		t.Fatal(tasks, err)
	}
	// Python xxhash.xxh64.hexdigest() of the frozen Go producer's serialized fields.
	const expected = "004b28002053563c"
	if tasks[0].Digest == nil || *tasks[0].Digest != expected || docsvc.DocumentParseTaskMessage(tasks[0])["digest"] != expected {
		t.Fatal(tasks[0])
	}
}

func TestAddChunkImageAndTagFeatureValidation(t *testing.T) {
	if tags, err := validateTagFeatures(map[string]any{" ok ": 0.5, "n": 1}); err != nil || tags["ok"] != 0.5 || tags["n"] != 1 {
		t.Fatalf("unexpected tags %+v: %v", tags, err)
	}
	for _, raw := range []any{map[string]any{"k": 0}, map[string]any{"k": float32(-0.1)}, true, "bad", map[string]any{" ": 2}, map[string]any{"tag": false}, map[string]any{"tag": math.NaN()}, map[string]any{"tag": math.Inf(1)}} {
		if _, err := validateTagFeatures(raw); err == nil {
			t.Fatalf("accepted invalid tag: %v", raw)
		}
	}
	for _, raw := range []string{"", "not base64", base64.StdEncoding.EncodeToString([]byte("not a raster"))} {
		if _, err := decodeChunkImageBase64(raw); err == nil {
			t.Fatal("invalid image accepted")
		}
	}
	if _, err := mergeChunkEmbeddings([]float64{1}, []float64{1, 2}); err == nil {
		t.Fatal("mixed dimensions accepted")
	}
}

type stubEmbeddingDriver struct {
	models.ModelDriver
	texts []string
}

func (d *stubEmbeddingDriver) Embed(ctx context.Context, _ *string, texts []string, _ *models.APIConfig, _ *models.EmbeddingConfig, _ *common.ModelUsage) ([]models.EmbeddingData, error) {
	d.texts = texts
	return []models.EmbeddingData{{Index: 1, Embedding: []float64{3, 4, 1, 2}}, {Index: 0, Embedding: []float64{1, 2, 3, 4}}}, nil
}

type silentChunkStore struct{ *scratch.Objects }

func (*silentChunkStore) Put(context.Context, string, string, []byte, ...string) error { return nil }

type addChunkTestEngine struct {
	engine.DocEngine
	failAfterInsert bool
}

func (e *addChunkTestEngine) InsertChunks(ctx context.Context, rows []map[string]any, base, kb string) ([]string, error) {
	failed, err := e.DocEngine.InsertChunks(ctx, rows, base, kb)
	if err == nil && e.failAfterInsert {
		e.failAfterInsert = false
		return nil, errors.New("lost index acknowledgement")
	}
	return failed, err
}

func TestAddChunkScratch(t *testing.T) {
	t.Chdir("../../..")
	engines := []string{"elasticsearch"}
	if os.Getenv("MULTIRAG_ADD_CHUNK_INFINITY") != "" {
		engines = append(engines, "infinity")
	}
	for _, kind := range engines {
		t.Run(kind, func(t *testing.T) {
			f := scratch.New(t)
			factory := storage.GetStorageFactory()
			oldStore, oldDB := factory.GetStorage(), dao.DB
			factory.SetStorage(f.Store)
			dao.DB = f.DB
			t.Cleanup(func() { factory.SetStorage(oldStore); dao.DB = oldDB })
			if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}, &entity.Document{}); err != nil {
				t.Fatal(err)
			}
			owner, active, kb, doc, docName := f.Prefix, "1", utility.GenerateUUID(), utility.GenerateUUID(), "doc.txt"
			for _, row := range []any{&entity.User{ID: owner, Email: owner + "@example.invalid", IsActive: true, Status: &active}, &entity.Tenant{ID: owner, Status: &active}, &entity.UserTenant{ID: utility.GenerateUUID(), UserID: owner, TenantID: owner, Role: "owner", Status: &active}, &entity.Knowledgebase{ID: kb, TenantID: owner, CreatedBy: owner, Status: &active, Name: "reports", ParserID: "manual", EmbdID: "embed", ParserConfig: entity.JSONMap{}}, &entity.Document{ID: doc, KbID: kb, Name: &docName, Status: &active, CreatedBy: owner, ParserID: "manual", ParserConfig: entity.JSONMap{}}} {
				if err := f.DB.Create(row).Error; err != nil {
					t.Fatal(err)
				}
			}
			var store engine.DocEngine
			var err error
			if kind == "infinity" {
				uri := os.Getenv("MULTIRAG_ADD_CHUNK_INFINITY")
				if host, _, err := net.SplitHostPort(uri); err != nil || host != "127.0.0.1" {
					t.Fatal("loopback Infinity required")
				}
				store, err = infinity.NewEngine(serverconfig.InfinityConfig{URI: uri, DBName: "default_db"})
			} else {
				endpoint, parseErr := url.Parse(f.Config.Elasticsearch.Hosts)
				if parseErr != nil || endpoint.Hostname() != "127.0.0.1" || endpoint.Scheme != "http" {
					t.Fatal("loopback Elasticsearch required")
				}
				store, err = elasticsearch.NewEngine(f.Config.Elasticsearch)
			}
			if err != nil {
				t.Fatal(err)
			}
			defer store.Close()
			ctx := t.Context()
			base := "multirag_" + owner
			if exists, err := store.ChunkStoreExists(ctx, base, kb); err != nil || exists {
				t.Fatal("scratch index precondition", err)
			}
			f.Journal.Event("reserve-add-chunk-index", map[string]any{"engine": kind, "index": base, "dataset": kb})
			defer func() {
				if kind == "infinity" {
					if err := store.DropChunkStore(ctx, base, kb); err != nil {
						t.Error(err)
					}
				} else {
					req, err := http.NewRequestWithContext(ctx, http.MethodDelete, f.Config.Elasticsearch.Hosts+"/"+base, nil)
					if err != nil {
						t.Error(err)
						return
					}
					req.SetBasicAuth(f.Config.Elasticsearch.Username, f.Config.Elasticsearch.Password)
					res, err := http.DefaultClient.Do(req)
					if err != nil {
						t.Error(err)
						return
					}
					res.Body.Close()
				}
				exists, err := store.ChunkStoreExists(ctx, base, kb)
				f.Journal.Event("cleanup-add-chunk-index", map[string]any{"confirmed": err == nil && !exists})
				if err != nil || exists {
					t.Error("index cleanup unconfirmed", err)
				}
			}()
			writer := &addChunkTestEngine{DocEngine: store}
			svc := NewChunkService(writer)
			driver := &stubEmbeddingDriver{}
			svc.getEmbeddingModelFunc = func(ctx context.Context, k *entity.Knowledgebase) (*models.EmbeddingModel, error) {
				if k.TenantID != owner || k.EmbdID != "embed" {
					t.Fatal("wrong model binding")
				}
				return models.NewEmbeddingModel(driver, &k.EmbdID, &models.APIConfig{Context: ctx}), nil
			}
			svc.tokenizeFunc = func(text string) (string, error) { return text, nil }
			svc.fineGrainedTokenizeFunc = svc.tokenizeFunc
			svc.numTokensFunc = func(text string) int { return len(text) }
			var buf bytes.Buffer
			if err := png.Encode(&buf, image.NewRGBA(image.Rect(0, 0, 2, 3))); err != nil {
				t.Fatal(err)
			}
			raw := base64.StdEncoding.EncodeToString(buf.Bytes())
			req := &service.AddChunkRequest{DatasetID: kb, DocumentID: doc, Content: "chunk body", ImportantKeywords: []string{"first", "second"}, Questions: []string{"  question ", "", "next"}, TagKwd: []string{"test"}, TagFeas: map[string]any{"test": 0.5}, ImageBase64: &raw}
			for _, wrong := range []string{"outsider", "wrong doc", "empty", "invalid image", "invalid tag"} {
				r, actor := *req, owner
				switch wrong {
				case "outsider":
					actor = wrong
				case "wrong doc":
					r.DocumentID = wrong
				case "empty":
					r.Content = " "
				case "invalid image":
					r.ImageBase64 = &wrong
				case "invalid tag":
					r.TagFeas = true
				}
				if _, err := svc.AddChunk(ctx, &r, actor); err == nil || driver.texts != nil || len(f.ObjectKeys(t)) != 0 {
					t.Fatal("invalid request reached storage or model", wrong, err)
				}
			}
			id := common.ChunkID(doc, req.Content)
			wantTokens := len(req.Content)
			verifyStats := func() {
				t.Helper()
				var d, k, dt, kt int
				var run, hash string
				if err := f.Read.QueryRow("SELECT run,content_hash FROM t_ai_documents WHERE id=$1", doc).Scan(&run, &hash); err != nil || run != "0" || hash != "" {
					t.Fatal("manual chunk changed document defaults", run, hash, err)
				}
				if err := f.Read.QueryRow("SELECT d.chunk_num,k.chunk_num,d.token_num,k.token_num FROM t_ai_documents d JOIN t_ai_knowledgebases k ON k.id=d.kb_id WHERE d.id=$1", doc).Scan(&d, &k, &dt, &kt); err != nil || d != 1 || d != k || dt != wantTokens || dt != kt {
					t.Fatal("drift", d, k, dt, kt, err)
				}
			}
			verifyIndex := func() {
				t.Helper()
				data, err := store.GetChunk(ctx, base, id, []string{kb})
				if err != nil || data == nil {
					t.Fatal("missing chunk", err)
				}
				row := data.(map[string]any)
				if row["doc_id"] != doc || row["kb_id"] != kb || row["content_with_weight"] != req.Content || row["img_id"] != kb+"-"+id {
					t.Fatal(row)
				}
				var vector []float64
				encoded, _ := json.Marshal(row["q_4_vec"])
				if json.Unmarshal(encoded, &vector) != nil || len(vector) != 4 || math.Abs(vector[0]-2.8) > 1e-4 || math.Abs(vector[1]-3.8) > 1e-4 {
					t.Fatal("vector mismatch", row)
				}
				tag, _ := json.Marshal(row["tag_feas"])
				if raw, ok := row["tag_feas"].(string); ok {
					tag = []byte(raw)
				}
				if string(tag) != `{"test":0.5}` || !reflect.DeepEqual(utility.ConvertToStringSlice(row["tag_kwd"]), []string{"test"}) ||
					!reflect.DeepEqual(utility.ConvertToStringSlice(row["important_kwd"]), []string{"first", "second"}) ||
					!reflect.DeepEqual(utility.ConvertToStringSlice(row["question_kwd"]), []string{"question", "next"}) {
					t.Fatal("stored metadata mismatch", row)
				}
			}
			for i := 1; i <= 2; i++ {
				resp, err := svc.AddChunk(ctx, req, owner)
				if err != nil {
					t.Fatal(err)
				}
				if resp.Chunk["id"] != id || resp.Chunk["document"] != docName || resp.Chunk["image_id"] != kb+"-"+id || resp.Chunk["doc_type_kwd"] != "image" || !reflect.DeepEqual(driver.texts, []string{docName, "question\nnext"}) {
					t.Fatal(resp, driver.texts)
				}
				verifyIndex()
				if i == 1 {
					f.ReadObject(t, kb, id, buf.Bytes())
				}
				img, err := f.Store.Get(t.Context(), kb, id)
				if err != nil {
					t.Fatal(err)
				}
				cfg, _, err := image.DecodeConfig(bytes.NewReader(img))
				if err != nil || cfg.Height != 3*i || cfg.Width != 2 {
					t.Fatal("bad merged image", cfg, err)
				}
				verifyStats()
			}
			previous, err := f.Store.Get(t.Context(), kb, id)
			if err != nil {
				t.Fatal(err)
			}
			replaced := *req
			replaced.TagFeas = map[string]any{"new": 2}
			replaced.ImportantKeywords = []string{"changed"}
			replaced.Questions = nil
			writer.failAfterInsert = true
			if _, err = svc.AddChunk(ctx, &replaced, owner); err == nil || writer.failAfterInsert {
				t.Fatal("post-index failure not exercised", err)
			}
			f.ReadObject(t, kb, id, previous)
			verifyStats()
			verifyIndex()
			factory.SetStorage(&silentChunkStore{f.Store})
			if _, err := svc.AddChunk(ctx, &replaced, owner); err == nil || !strings.Contains(err.Error(), "image write could not be verified") {
				t.Fatal("silent object failure not detected", err)
			}
			factory.SetStorage(f.Store)
			f.ReadObject(t, kb, id, previous)
			verifyStats()
			verifyIndex()
			f.Store.PutFailure = true
			if _, err := svc.AddChunk(ctx, &replaced, owner); err == nil || !strings.Contains(err.Error(), "controlled persisted object failure") {
				t.Fatal("object failure not exercised", err)
			}
			f.Store.PutFailure = false
			f.ReadObject(t, kb, id, previous)
			verifyStats()
			verifyIndex()
			if err := f.DB.Exec("ALTER TABLE t_ai_documents ADD CONSTRAINT reject_next_chunk CHECK (chunk_num <= 1)").Error; err != nil {
				t.Fatal(err)
			}
			req.Content = "different body"
			if _, err := svc.AddChunk(ctx, req, owner); err == nil || !strings.Contains(err.Error(), "reject_next_chunk") {
				t.Fatal("failed SQL accounting not exercised", err)
			}
			if data, err := store.GetChunk(ctx, base, common.ChunkID(doc, req.Content), []string{kb}); err != nil || data != nil {
				t.Fatal("failed chunk survived", data, err)
			}
			if rows := f.ObjectKeys(t); len(rows) != 1 || rows[0] != kb+"/"+id {
				t.Fatal("unexpected image objects", rows)
			}
			verifyStats()
			f.Journal.Event("add-chunk-readback", map[string]any{"engine": kind, "chunk": id, "logical_chunks": 1, "image_height": 6, "sql_and_index_failures": true})
			remove := &service.RemoveChunksRequest{DatasetID: kb, DocID: doc, ChunkIDs: []string{id, "missing"}}
			if n, err := svc.RemoveChunks(ctx, remove, owner); n != 1 || err != nil {
				t.Fatal(n, err)
			}
			if data, err := store.GetChunk(ctx, base, id, []string{kb}); err != nil || data != nil {
				t.Fatal("deleted chunk survived", data, err)
			}
			if n, err := svc.RemoveChunks(ctx, remove, owner); n != 0 || err != nil {
				t.Fatal(n, err)
			}
			var d, k, dt, kt int
			if err := f.Read.QueryRow("SELECT d.chunk_num,k.chunk_num,d.token_num,k.token_num FROM t_ai_documents d JOIN t_ai_knowledgebases k ON k.id=d.kb_id WHERE d.id=$1", doc).Scan(&d, &k, &dt, &kt); err != nil || d != 0 || k != 0 || dt != wantTokens || kt != wantTokens {
				t.Fatal(d, k, dt, kt, err)
			}
		})
	}
}

type deleteChunkEngine struct {
	engine.DocEngine
	deleted int64
	err     error
}

func (e *deleteChunkEngine) DeleteChunks(_ context.Context, cond map[string]any, base, kb string) (int64, error) {
	if cond["doc_id"] != "doc" || kb != "kb" || !strings.HasPrefix(base, "multirag_") {
		return 0, errors.New("incorrect deletion scope")
	}
	return e.deleted, e.err
}

func TestRemoveChunksDecrementsStatsAfterDelete(t *testing.T) {
	f := scratch.New(t)
	oldDB := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = oldDB })
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}, &entity.Document{}); err != nil {
		t.Fatal(err)
	}
	actor, valid := f.Prefix, "1"
	for _, row := range []any{
		&entity.User{ID: actor, Email: actor + "@example.invalid", IsActive: true, Status: &valid},
		&entity.Tenant{ID: actor, Status: &valid},
		&entity.UserTenant{ID: utility.GenerateUUID(), UserID: actor, TenantID: actor, Role: "owner", Status: &valid},
		&entity.Knowledgebase{ID: "kb", TenantID: actor, CreatedBy: actor, Status: &valid, Name: "reports", ParserID: "manual", EmbdID: "embed", ParserConfig: entity.JSONMap{}, TokenNum: 100, ChunkNum: 10},
		&entity.Document{ID: "doc", KbID: "kb", CreatedBy: actor, Status: &valid, ParserID: "manual", ParserConfig: entity.JSONMap{}, TokenNum: 70, ChunkNum: 7},
	} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	engine := &deleteChunkEngine{}
	svc := NewChunkService(engine)
	req := &service.RemoveChunksRequest{DocID: "doc", DatasetID: "kb", ChunkIDs: []string{"1", "2", "3", "4"}}
	check := func(wantDoc, wantKB int) {
		t.Helper()
		var d, k, dt, kt int
		if err := f.Read.QueryRow("SELECT d.chunk_num,k.chunk_num,d.token_num,k.token_num FROM t_ai_documents d JOIN t_ai_knowledgebases k ON k.id=d.kb_id WHERE d.id='doc'").Scan(&d, &k, &dt, &kt); err != nil || d != wantDoc || k != wantKB || dt != 70 || kt != 100 {
			t.Fatal(d, k, dt, kt, err)
		}
	}
	engine.deleted = 3
	if n, err := svc.RemoveChunks(t.Context(), req, actor); n != 3 || err != nil {
		t.Fatal(n, err)
	}
	check(4, 7)
	engine.err = errors.New("deletion failed")
	if _, err := svc.RemoveChunks(t.Context(), req, actor); !errors.Is(err, engine.err) {
		t.Fatal(err)
	}
	check(4, 7)
	engine.err = nil
	engine.deleted = 0
	req.ChunkIDs = nil
	req.DeleteAll = true
	if n, err := svc.RemoveChunks(t.Context(), req, actor); n != 0 || err != nil {
		t.Fatal(n, err)
	}
	check(4, 7)
	if err := f.DB.Exec("ALTER TABLE t_ai_knowledgebases ADD CONSTRAINT reject_decrement CHECK (chunk_num >= 7)").Error; err != nil {
		t.Fatal(err)
	}
	engine.deleted = 2
	if n, err := svc.RemoveChunks(t.Context(), req, actor); n != 2 || err == nil || !strings.Contains(err.Error(), "reject_decrement") {
		t.Fatal(n, err)
	}
	check(4, 7)
	if err := f.DB.Exec("ALTER TABLE t_ai_knowledgebases DROP CONSTRAINT reject_decrement").Error; err != nil {
		t.Fatal(err)
	}
	engine.deleted = 9
	if n, err := svc.RemoveChunks(t.Context(), req, actor); n != 9 || err != nil {
		t.Fatal(n, err)
	}
	check(0, 0)
}
