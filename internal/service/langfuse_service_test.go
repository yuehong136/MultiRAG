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

package service

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

func setupLangfuseServiceTestDB(t *testing.T) *gorm.DB {
	t.Helper()

	db := scratch.New(t).DB
	if err := db.AutoMigrate(&entity.TenantLangfuse{}); err != nil {
		t.Fatalf("failed to migrate test schema: %v", err)
	}

	origDB := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = origDB })
	return db
}

// stubLangfuseVerifier is a controllable langfuseVerifier for tests.
type stubLangfuseVerifier struct {
	authOK   bool
	authErr  error
	projID   string
	projName string
	projErr  error
}

func (s stubLangfuseVerifier) AuthCheck(_ context.Context, _, _, _ string) (bool, error) {
	return s.authOK, s.authErr
}

func (s stubLangfuseVerifier) GetProject(_ context.Context, _, _, _ string) (string, string, error) {
	return s.projID, s.projName, s.projErr
}

func newLangfuseServiceForTest(v langfuseVerifier) *LangfuseService {
	return &LangfuseService{langfuseDAO: dao.NewLangfuse(), verifier: v}
}

func TestLangfuseService_SetAPIKey_MissingFields(t *testing.T) {
	setupLangfuseServiceTestDB(t)
	svc := newLangfuseServiceForTest(stubLangfuseVerifier{authOK: true})

	_, code, err := svc.SetAPIKey(t.Context(), "tenant-1", "", "pk", "host")
	if code != common.CodeDataError || err == nil || err.Error() != "Missing required fields" {
		t.Fatalf("expected Missing required fields/CodeDataError, got code=%d err=%v", code, err)
	}
}

func TestLangfuseService_SetAPIKey_InvalidKeys(t *testing.T) {
	setupLangfuseServiceTestDB(t)
	svc := newLangfuseServiceForTest(stubLangfuseVerifier{authOK: false})

	_, code, err := svc.SetAPIKey(t.Context(), "tenant-1", "sk", "pk", "host")
	if code != common.CodeDataError || err == nil || err.Error() != "Invalid Langfuse keys" {
		t.Fatalf("expected Invalid Langfuse keys/CodeDataError, got code=%d err=%v", code, err)
	}
}

func TestLangfuseService_SetAPIKey_VerifierError(t *testing.T) {
	setupLangfuseServiceTestDB(t)
	svc := newLangfuseServiceForTest(stubLangfuseVerifier{authErr: errors.New("network down")})

	_, code, err := svc.SetAPIKey(t.Context(), "tenant-1", "sk", "pk", "host")
	if code != common.CodeServerError || err == nil || err.Error() != "Unable to verify Langfuse project" {
		t.Fatalf("expected verifier error/CodeServerError, got code=%d err=%v", code, err)
	}
}

func TestLangfuseService_SetAPIKey_CreateThenUpdate(t *testing.T) {
	f := scratch.New(t)
	db := f.DB
	if err := db.AutoMigrate(&entity.TenantLangfuse{}); err != nil {
		t.Fatal(err)
	}
	old := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = old })
	svc := newLangfuseServiceForTest(stubLangfuseVerifier{authOK: true})

	// Create
	row, code, err := svc.SetAPIKey(t.Context(), "tenant-1", "sk-1", "pk-1", "https://a.langfuse.com")
	if err != nil || code != common.CodeSuccess {
		t.Fatalf("create failed: code=%d err=%v", code, err)
	}
	if row.SecretKey != "sk-1" || row.Host != "https://a.langfuse.com" {
		t.Fatalf("unexpected row: %+v", row)
	}

	var count int64
	db.Model(&entity.TenantLangfuse{}).Where("tenant_id = ?", "tenant-1").Count(&count)
	if count != 1 {
		t.Fatalf("expected 1 row after create, got %d", count)
	}

	// Update (same tenant) should not create a second row
	_, code, err = svc.SetAPIKey(t.Context(), "tenant-1", "sk-2", "pk-2", "https://b.langfuse.com")
	if err != nil || code != common.CodeSuccess {
		t.Fatalf("update failed: code=%d err=%v", code, err)
	}
	db.Model(&entity.TenantLangfuse{}).Where("tenant_id = ?", "tenant-1").Count(&count)
	if count != 1 {
		t.Fatalf("expected still 1 row after update, got %d", count)
	}
	var confirmed bool
	if err := f.Read.QueryRow("SELECT count(*)=1 FROM t_ai_tenant_langfuse WHERE tenant_id=$1 AND secret_key=$2 AND public_key=$3", "tenant-1", "sk-2", "pk-2").Scan(&confirmed); err != nil || !confirmed {
		t.Fatal("unconfirmed rotation")
	}
	if info, _, _, err := svc.GetAPIKey(t.Context(), "other"); err != nil || info != nil {
		t.Fatal("cross-tenant read")
	}
	stored, _ := dao.NewLangfuse().GetByTenantID(t.Context(), dao.DB, "tenant-1")
	if stored == nil || stored.SecretKey != "sk-2" || stored.Host != "https://b.langfuse.com" {
		t.Fatalf("update not persisted: %+v", stored)
	}
}

func TestLangfuseService_GetAPIKey_NoRecord(t *testing.T) {
	setupLangfuseServiceTestDB(t)
	svc := newLangfuseServiceForTest(stubLangfuseVerifier{})

	data, code, message, err := svc.GetAPIKey(t.Context(), "tenant-1")
	if err != nil || code != common.CodeSuccess || data != nil {
		t.Fatalf("unexpected: code=%d data=%v err=%v", code, data, err)
	}
	if message != "Have not record any Langfuse keys." {
		t.Fatalf("unexpected message: %q", message)
	}
}

func TestLangfuseService_GetAPIKey_Unauthorized(t *testing.T) {
	setupLangfuseServiceTestDB(t)
	if err := dao.NewLangfuse().Create(t.Context(), dao.DB, &entity.TenantLangfuse{TenantID: "tenant-1", SecretKey: "sk", PublicKey: "pk", Host: "host"}); err != nil {
		t.Fatalf("seed failed: %v", err)
	}
	svc := newLangfuseServiceForTest(stubLangfuseVerifier{projErr: ErrLangfuseUnauthorized})

	data, code, message, err := svc.GetAPIKey(t.Context(), "tenant-1")
	if data != nil || code != common.CodeDataError || err == nil {
		t.Fatalf("unexpected: code=%d data=%v err=%v", code, data, err)
	}
	if message != "Invalid Langfuse keys loaded" {
		t.Fatalf("unexpected message: %q", message)
	}
}

func TestLangfuseService_GetAPIKey_ApiError(t *testing.T) {
	setupLangfuseServiceTestDB(t)
	if err := dao.NewLangfuse().Create(t.Context(), dao.DB, &entity.TenantLangfuse{TenantID: "tenant-1", SecretKey: "sk", PublicKey: "pk", Host: "host"}); err != nil {
		t.Fatalf("seed failed: %v", err)
	}
	svc := newLangfuseServiceForTest(stubLangfuseVerifier{projErr: &LangfuseAPIError{StatusCode: 500}})

	data, code, message, err := svc.GetAPIKey(t.Context(), "tenant-1")
	if data != nil || code != common.CodeServerError || !IsLangfuseAPIError(err) {
		t.Fatalf("unexpected: code=%d data=%v err=%v", code, data, err)
	}
	if message != "Unable to verify Langfuse project" {
		t.Fatalf("unexpected message: %q", message)
	}
}

func TestLangfuseService_GetAPIKey_NonAPIError(t *testing.T) {
	setupLangfuseServiceTestDB(t)
	if err := dao.NewLangfuse().Create(t.Context(), dao.DB, &entity.TenantLangfuse{TenantID: "tenant-1", SecretKey: "sk", PublicKey: "pk", Host: "host"}); err != nil {
		t.Fatalf("seed failed: %v", err)
	}
	svc := newLangfuseServiceForTest(stubLangfuseVerifier{projErr: errors.New("json parse failed")})

	data, code, message, err := svc.GetAPIKey(t.Context(), "tenant-1")
	if data != nil || code != common.CodeServerError || message != "Unable to verify Langfuse project" || err == nil {
		t.Fatalf("unexpected: code=%d message=%q data=%v err=%v", code, message, data, err)
	}
}

func TestLangfuseService_GetAPIKey_Success(t *testing.T) {
	setupLangfuseServiceTestDB(t)
	if err := dao.NewLangfuse().Create(t.Context(), dao.DB, &entity.TenantLangfuse{TenantID: "tenant-1", SecretKey: "sk", PublicKey: "pk", Host: "https://a.langfuse.com"}); err != nil {
		t.Fatalf("seed failed: %v", err)
	}
	svc := newLangfuseServiceForTest(stubLangfuseVerifier{projID: "proj-1", projName: "My Project"})

	data, code, message, err := svc.GetAPIKey(t.Context(), "tenant-1")
	if err != nil || code != common.CodeSuccess || message != "success" {
		t.Fatalf("unexpected: code=%d message=%q err=%v", code, message, err)
	}
	if data == nil {
		t.Fatalf("expected data, got nil")
	}
	if data.TenantID != "tenant-1" || data.Host != "https://a.langfuse.com" ||

		data.ProjectID != "proj-1" || data.ProjectName != "My Project" {
		t.Fatalf("unexpected data: %+v", data)
	}
}

func TestLangfuseService_DeleteAPIKey_NoRecord(t *testing.T) {
	setupLangfuseServiceTestDB(t)
	svc := newLangfuseServiceForTest(stubLangfuseVerifier{})

	ok, code, message, err := svc.DeleteAPIKey(t.Context(), "tenant-1")
	if ok || code != common.CodeSuccess || err != nil {
		t.Fatalf("unexpected: ok=%v code=%d err=%v", ok, code, err)
	}
	if message != "Have not record any Langfuse keys." {
		t.Fatalf("unexpected message: %q", message)
	}
}

func TestLangfuseService_DeleteAPIKey_Success(t *testing.T) {
	db := setupLangfuseServiceTestDB(t)
	if err := dao.NewLangfuse().Create(t.Context(), dao.DB, &entity.TenantLangfuse{TenantID: "tenant-1", SecretKey: "sk", PublicKey: "pk", Host: "host"}); err != nil {
		t.Fatalf("seed failed: %v", err)
	}
	svc := newLangfuseServiceForTest(stubLangfuseVerifier{})

	ok, code, message, err := svc.DeleteAPIKey(t.Context(), "tenant-1")
	if !ok || code != common.CodeSuccess || message != "" || err != nil {
		t.Fatalf("unexpected: ok=%v code=%d message=%q err=%v", ok, code, message, err)
	}

	var count int64
	db.Model(&entity.TenantLangfuse{}).Where("tenant_id = ?", "tenant-1").Count(&count)
	if count != 0 {
		t.Fatalf("expected row deleted, count=%d", count)
	}
}

func TestLangfuseProjectBoundary(t *testing.T) {
	for _, target := range []string{"http://127.0.0.1", "https://127.0.0.1", "https://public.invalid?password=xx", "https://username@public.invalid", "https://169.254.169.254"} {
		if _, err := verifiedLangfuseClient(t.Context(), target, "public-key", "secret-key"); !errors.Is(err, ErrLangfuseUnsafeHost) {
			t.Fatal("unsafe endpoint")
		}
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		public, secret, ok := r.BasicAuth()
		if !ok || public != "public-key" || secret != "secret-key" || r.Method != "GET" {
			t.Error("credential header missing")
		}
		switch r.URL.Path {
		case "/api/public/projects":
			fmt.Fprint(w, `{"data":[{"id":"project-1","name":"project"}]}`)
		case "/denied/api/public/projects":
			http.Error(w, "secret-key", 401)
		case "/reflect/api/public/projects":
			fmt.Fprint(w, `{"data":[{"id":"project-1","name":"secret-key"}]}`)
		default:
			http.Error(w, "secret-key", 502)
		}
	}))
	defer server.Close()
	for _, suffix := range []string{"", "/denied", "/reflect", "/failed"} {
		c := NewLangfuseClient(server.URL+suffix, "public-key", "secret-key")
		id, name, err := c.GetProject(t.Context())
		if err != nil && strings.Contains(err.Error(), "secret-key") {
			t.Fatal("reflected credential")
		}
		if suffix == "" && (err != nil || id != "project-1" || name != "project") || suffix != "" && err == nil {
			t.Fatal("invalid project response handling")
		}
		if suffix == "/denied" {
			if valid, err := c.AuthCheck(t.Context()); valid || err != nil {
				t.Fatal("unauthorized accepted")
			}
		}
		c.Shutdown(t.Context())
	}
}
