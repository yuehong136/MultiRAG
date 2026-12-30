package file

import (
	"testing"

	"multirag/internal/dao"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/utility"
)

func TestFileFolderConcurrentInitialization(t *testing.T) {
	f := scratch.New(t)
	previous := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = previous })
	if err := f.DB.AutoMigrate(&entity.File{}, &entity.File2Document{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.Tenant{}, &entity.UserTenant{}); err != nil {
		t.Fatal(err)
	}
	owner := f.Prefix + "o"
	errors := make(chan error, 8)
	for range 4 {
		go func() {
			_, err := NewFileService().ListFiles(t.Context(), owner, "", 1, 20, "name", false, "")
			errors <- err
		}()
		go func() { _, err := coresvc.NewSkillSpaceService().EnsureSkillsFolder(t.Context(), owner); errors <- err }()
	}
	for range 8 {
		if err := <-errors; err != nil {
			t.Error(err)
		}
	}
	if t.Failed() {
		return
	}
	var root, skills, dataset string
	for name, addr := range map[string]*string{"/": &root, "skills": &skills, dao.DatasetFolderName: &dataset} {
		var count int
		if err := f.Read.QueryRow("SELECT count(*),min(id) FROM t_ai_files WHERE tenant_id=$1 AND name=$2", owner, name).Scan(&count, addr); err != nil || count != 1 {
			t.Fatalf("folders %s %d %v", name, count, err)
		}
	}
	late := int64(9000000000000)
	newRow := func(name, parent, tenant, kind, location string) string {
		id := utility.GenerateUUID()
		row := entity.File{ID: id, Name: name, TenantID: tenant, CreatedBy: tenant, ParentID: parent, Type: kind, Location: &location, BaseModel: entity.BaseModel{CreateTime: &late}}
		if err := f.DB.Create(&row).Error; err != nil {
			t.Fatal(err)
		}
		return id
	}
	old := newRow("skills", root, owner, "folder", "")
	sub := newRow("preserved", old, owner, "folder", "")
	oldKB := newRow(dao.DatasetFolderName, root, owner, "folder", "")
	kb := newRow("dataset", oldKB, owner, "folder", "")
	foreign := newRow("skills", root, f.Prefix+"x", "folder", "")
	doc := newRow("skills", root, owner, "doc", "")
	recovery := newRow("skills", root, owner, "folder", "")
	blob := newRow("kept", recovery, owner, "doc", "object")
	list, err := NewFileService().ListFiles(t.Context(), owner, "", 1, 20, "name", false, "")
	if err != nil || list.Total != 4 || len(list.Files) != 4 {
		t.Fatalf("listing: %v %v", err, list)
	}
	for id, parent := range map[string]string{sub: skills, kb: dataset, foreign: root, doc: root, blob: recovery} {
		var actual string
		if err := f.Read.QueryRow("SELECT parent_id FROM t_ai_files WHERE id=$1", id).Scan(&actual); err != nil || actual != parent {
			t.Fatalf("child %s parent %s want %s %v", id, actual, parent, err)
		}
	}
	var count int
	if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_files WHERE id IN ($1,$2)", old, oldKB).Scan(&count); err != nil || count != 0 {
		t.Fatalf("duplicate folders %d %v", count, err)
	}
	if err := f.DB.Migrator().DropTable(&entity.Document{}); err != nil {
		t.Fatal(err)
	}
	if rows, err := NewFileService().ListFiles(t.Context(), owner, root, 1, 20, "name", false, ""); err == nil || rows != nil {
		t.Fatal("unavailable file links rendered as an empty list", err, rows)
	}
}
