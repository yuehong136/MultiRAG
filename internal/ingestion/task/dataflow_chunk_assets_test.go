package task

import (
	"context"
	"errors"
	"testing"
	"time"

	"multirag/internal/common"
	"multirag/internal/storage"
)

type dataflowImageStore struct {
	storage.Storage
	puts     int
	failAt   int
	probeErr error
}

func (s *dataflowImageStore) ObjectExists(ctx context.Context, bucket, key string) (bool, error) {
	if s.probeErr != nil {
		return false, s.probeErr
	}
	return s.Storage.ObjectExists(ctx, bucket, key)
}

func (s *dataflowImageStore) Put(ctx context.Context, bucket, key string, data []byte, tenant ...string) error {
	s.puts++
	if err := s.Storage.Put(ctx, bucket, key, data, tenant...); err != nil {
		return err
	}
	if s.puts == s.failAt {
		return errors.New("lost upload acknowledgement")
	}
	return nil
}

func TestDataflowImageReferenceAndReplay(t *testing.T) {
	store := &dataflowImageStore{Storage: storage.NewMemoryStorage()}
	factory := storage.GetStorageFactory()
	old := factory.GetStorage()
	factory.SetStorage(store)
	t.Cleanup(func() { factory.SetStorage(old) })
	key := func(text string) string { return common.ChunkID("doc-1", text) }
	first, second := key("existing"), key("new")
	if err := store.Storage.Put(t.Context(), "kb-1", first, []byte("original")); err != nil {
		t.Fatal(err)
	}
	rows := []map[string]any{
		{"text": "existing", "img_id": "kb-1-" + first, "image": "stale!", "q_2_vec": []float64{1, 2}},
		{"text": "new", "image": []byte("test"), "q_2_vec": []float64{1, 2}},
		{"text": "new", "image": "data:image/png;base64,dGVzdA==", "q_2_vec": []float64{1, 2}},
		{"text": "none", "q_2_vec": []float64{1, 2}},
	}
	indexed := 0
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow", 0, 0).WithChunkCounter(&stubChunkCounter{}).WithInsertChunksFunc(func(_ context.Context, chunks []map[string]any, _, _ string) ([]string, error) {
		indexed++
		if len(chunks) != 3 {
			t.Fatal("unexpected distinct chunks", len(chunks))
		}
		for i, want := range []string{"kb-1-" + first, "kb-1-" + second, ""} {
			if got := chunks[i]["img_id"]; got != want || chunks[i]["image"] != nil {
				t.Fatalf("image %d: got %v, want %q and no payload", i, got, want)
			}
		}
		return nil, nil
	})
	run := func() error { return svc.processOutput(t.Context(), time.Now(), map[string]any{"chunks": rows}) }
	for range 2 {
		if err := run(); err != nil {
			t.Fatal(err)
		}
	}
	if indexed != 2 || store.puts != 1 || rows[0]["image"] != "stale!" {
		t.Fatal("mutated input or repeated write", indexed, store.puts)
	}
	for id, want := range map[string]string{first: "original", second: "test"} {
		got, err := store.Get(t.Context(), "kb-1", id)
		if err != nil || string(got) != want {
			t.Fatal(id, err)
		}
	}
	rows[2]["image"] = "eA=="
	if err := run(); err == nil {
		t.Fatal("conflicting payload accepted")
	}
	rows = rows[:1]
	store.probeErr = errors.New("probe unavailable")
	if err := run(); !errors.Is(err, store.probeErr) {
		t.Fatal("storage error lost", err)
	}
	store.probeErr = nil
	if err := store.Remove(t.Context(), "kb-1", first); err != nil {
		t.Fatal(err)
	}
	if err := run(); err == nil || indexed != 2 || store.puts != 1 {
		t.Fatal("missing reference indexed or overwritten", err)
	}
}

func TestDataflowImageWriteRollback(t *testing.T) {
	store := &dataflowImageStore{Storage: storage.NewMemoryStorage(), failAt: 2}
	rows := []map[string]any{{"id": "a", "image": "YQ=="}, {"id": "b", "image": "Yg=="}}
	images := make(chunkImages)
	for _, r := range rows {
		if err := images.collect(r, "kb"); err != nil {
			t.Fatal(err)
		}
	}
	err := images.upload(t.Context(), store, "kb", rows, func() error { t.Fatal("indexed after failed put"); return nil })
	if err == nil || store.puts != 2 || store.ObjExist(t.Context(), "kb", "a") || store.ObjExist(t.Context(), "kb", "b") {
		t.Fatal("lost acknowledgment leaked object", err, store.puts)
	}
}

func TestImageUploadConcurrency(t *testing.T) {
	limit := imageUploadConcurrency()
	if !imageUploads.TryAcquire(limit) {
		t.Fatal("an earlier upload leaked a permit")
	}
	defer imageUploads.Release(limit)
	store := &dataflowImageStore{Storage: storage.NewMemoryStorage()}
	ctx, cancel := context.WithTimeout(t.Context(), 50*time.Millisecond)
	defer cancel()
	wrote, err := (chunkImage{binary: []byte("test")}).store(ctx, store, "kb", "key")
	if !errors.Is(err, context.DeadlineExceeded) || wrote || store.puts != 0 {
		t.Fatalf("canceled wait: wrote %v, err %v, puts %d", wrote, err, store.puts)
	}
	for raw, want := range map[string]int64{"": 10, "bad": 10, "0": 10, "-3": 10, "4": 4} {
		t.Setenv("MAX_CONCURRENT_MINIO", raw)
		if got := imageUploadConcurrency(); got != want {
			t.Errorf("limit for %q = %d, want %d", raw, got, want)
		}
	}
}

func TestDataflowImageIdentityRequired(t *testing.T) {
	for _, row := range []map[string]any{nil, {"image": "YQ=="}, {"id": 1}, {"id": "", "img_id": "kb-"}, {"id": "x", "img_id": "other-x"}, {"id": "x", "image": "data:image/png;base64,"}} {
		if err := make(chunkImages).collect(row, "kb"); err == nil {
			t.Fatal("invalid image accepted", row)
		}
	}
}
