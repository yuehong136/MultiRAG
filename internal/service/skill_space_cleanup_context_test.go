package service

import (
	"context"
	"errors"
	"testing"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

func TestSkillSpaceRequestContext(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	old := dao.DB
	dao.DB = s.DB
	t.Cleanup(func() { dao.DB = old })
	if err := s.DB.AutoMigrate(&entity.SkillSpace{}, &entity.File{}); err != nil {
		t.Fatal(err)
	}
	if err := s.DB.Exec("ALTER TABLE t_ai_files ADD CONSTRAINT folder_name CHECK (name <> 'blocked')").Error; err != nil {
		t.Fatal(err)
	}
	space := &entity.SkillSpace{ID: "space", TenantID: "owner", Name: "original", FolderID: "folder"}
	if err := s.DB.Create(space).Error; err != nil {
		t.Fatal(err)
	}
	if err := s.DB.Create(&entity.File{ID: space.FolderID, TenantID: space.TenantID, CreatedBy: space.TenantID, Name: space.Name, Type: "folder", ParentID: "root"}).Error; err != nil {
		t.Fatal(err)
	}
	check := func(want string) {
		t.Helper()
		var name, folder, status string
		err := s.Read.QueryRowContext(ctx, "SELECT s.name, f.name, s.status FROM t_ai_go_skill_spaces s JOIN t_ai_files f ON f.id=s.folder_id WHERE s.id=$1", space.ID).Scan(&name, &folder, &status)
		if err != nil || name != want || folder != want || status != entity.SpaceStatusActive {
			t.Fatalf("space %q folder %q status %q: %v", name, folder, status, err)
		}
	}
	svc := NewSkillSpaceService()
	dead, cancel := context.WithCancel(ctx)
	cancel()
	if _, code, err := svc.UpdateSpace(dead, space.ID, space.TenantID, &UpdateSpaceRequest{Name: "canceled"}); code != common.CodeOperatingError || !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled update: %d %v", code, err)
	}
	if code, err := svc.DeleteSpace(dead, space.ID, space.TenantID, nil); code != common.CodeOperatingError || !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled delete: %d %v", code, err)
	}
	if _, code, err := svc.UpdateSpace(ctx, space.ID, space.TenantID, &UpdateSpaceRequest{Name: "blocked"}); code != common.CodeOperatingError || err == nil {
		t.Fatalf("constraint failure: %d %v", code, err)
	}
	check("original")
	if _, code, err := svc.UpdateSpace(ctx, space.ID, space.TenantID, &UpdateSpaceRequest{Name: "allowed"}); code != common.CodeSuccess || err != nil {
		t.Fatalf("rename: %d %v", code, err)
	}
	check("allowed")
}
