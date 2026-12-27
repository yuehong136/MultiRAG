//go:build integration

package task

import (
	"reflect"
	"testing"

	"multirag/internal/testsupport/scratch"
)

func TestDataflowImageScratch(t *testing.T) {
	f := scratch.New(t)
	if err := f.Store.Put(f.Prefix, "kept", []byte("old")); err != nil {
		t.Fatal(err)
	}
	if err := f.DB.Exec("CREATE TABLE image_rows (id text PRIMARY KEY)").Error; err != nil {
		t.Fatal(err)
	}
	run := func(fail bool) error {
		chunks := []map[string]any{{"id": "kept", "img_id": f.Prefix + "-kept", "image": "invalid!"}, {"id": "new", "image": "data:image/png;base64,dGVzdA=="}}
		images := make(chunkImages)
		for _, chunk := range chunks {
			if err := images.collect(chunk, f.Prefix); err != nil {
				t.Fatal(err)
			}
		}
		return images.upload(t.Context(), f.Store, f.Prefix, chunks, func() error {
			f.ReadObject(t, f.Prefix, "new", []byte("test"))
			if fail {
				return f.DB.Exec("INSERT INTO image_rows VALUES (NULL)").Error
			}
			return f.DB.Exec("INSERT INTO image_rows VALUES (?)", chunks[1]["img_id"]).Error
		})
	}
	if err := run(true); err == nil {
		t.Fatal("expected database error")
	}
	if got := f.ObjectKeys(t); !reflect.DeepEqual(got, []string{f.Prefix + "/kept"}) {
		t.Fatal("rollback left keys", got)
	}
	f.ReadObject(t, f.Prefix, "kept", []byte("old"))
	var count int
	if err := f.Read.QueryRow("SELECT count(*) FROM image_rows").Scan(&count); err != nil || count != 0 {
		t.Fatal(count, err)
	}
	if err := run(false); err != nil {
		t.Fatal(err)
	}
	var saved string
	if err := f.Read.QueryRow("SELECT id FROM image_rows").Scan(&saved); err != nil || saved != f.Prefix+"-new" {
		t.Fatal(saved, err)
	}
	f.ReadObject(t, f.Prefix, "new", []byte("test"))
	f.ReadObject(t, f.Prefix, "kept", []byte("old"))
}
