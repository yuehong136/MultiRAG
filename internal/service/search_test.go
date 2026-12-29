package service

import (
	"errors"
	"strings"
	"testing"

	"github.com/glebarez/sqlite"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"

	"multirag/internal/dao"
	"multirag/internal/entity"
)

func TestSearchServiceOwnerAndDeletion(t *testing.T) {
	db, err := gorm.Open(sqlite.Open(":memory:"), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal(err)
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	pool.SetMaxOpenConns(1)
	previous := dao.DB
	dao.DB = db
	defer func() { dao.DB = previous }()
	if err := db.AutoMigrate(&entity.Search{}); err != nil {
		t.Fatal(err)
	}
	s := NewSearchService()
	for _, name := range []string{"", "  ", strings.Repeat("超", 100)} {
		if _, err := s.CreateSearch(t.Context(), "owner", name, nil, nil); err == nil {
			t.Fatal("invalid name accepted")
		}
	}
	created, err := s.CreateSearch(t.Context(), "owner", " My Search ", nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	id := created.SearchID
	var stored entity.Search
	if err := db.First(&stored, "id = ?", id).Error; err != nil {
		t.Fatal(err)
	}
	defaults := searchOptions(stored.SearchConfig["llm_setting"])
	if len(defaults) != 8 || defaults["temperature"] != 0.1 || defaults["top_p_enabled"] != true {
		t.Fatal(defaults)
	}
	read := func(name, status string) {
		t.Helper()
		var n int
		if err := pool.QueryRow("SELECT COUNT(*) FROM t_ai_search WHERE id=? AND name=? AND status=?", id, name, status).Scan(&n); err != nil || n != 1 {
			t.Fatalf("stored search %q/%q: %d %v", name, status, n, err)
		}
	}
	req := &UpdateSearchRequest{Name: "Updated", SearchConfig: map[string]any{"summary": true}}
	denied := func(actor, target string) {
		t.Helper()
		if ok, err := s.searchDAO.Accessible4Deletion(t.Context(), dao.DB, target, actor); ok || err != nil {
			t.Fatalf("access: %v %v", ok, err)
		}
		if _, err := s.UpdateSearch(t.Context(), actor, target, req); !errors.Is(err, ErrSearchWriteDenied) || err.Error() != "no authorization" {
			t.Fatalf("update: %v", err)
		}
		if err := s.DeleteSearch(t.Context(), actor, target); !errors.Is(err, ErrSearchWriteDenied) || err.Error() != "no authorization" {
			t.Fatalf("delete: %v", err)
		}
	}
	denied("other", id)
	denied("owner", "missing")
	read("My Search", "1")
	updated, err := s.UpdateSearch(t.Context(), "owner", id, req)
	if err != nil || updated.Name != "Updated" || updated.SearchConfig["summary"] != true {
		t.Fatalf("update: %+v %v", updated, err)
	}
	if err := s.DeleteSearch(t.Context(), "owner", id); err != nil {
		t.Fatal(err)
	}
	denied("owner", id)
	read("Updated", "0")
	if err := db.Migrator().DropTable(&entity.Search{}); err != nil {
		t.Fatal(err)
	}
	if ok, err := s.searchDAO.Accessible4Deletion(t.Context(), dao.DB, id, "owner"); ok || err == nil {
		t.Fatal("storage failure was treated as missing")
	}
	if _, err := s.CreateSearch(t.Context(), "owner", "valid", nil, nil); err == nil || !strings.Contains(err.Error(), "check search name") {
		t.Fatalf("lookup: %v", err)
	}
}
