//go:build integration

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

package storage

import (
	"bytes"
	"context"
	"crypto/rand"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/minio/minio-go/v7"

	serverconfig "multirag/internal/server/config"
)

func newTestMinioStorage(t *testing.T) *MinioStorage {
	t.Helper()
	config, err := getMinioConfig()
	if err != nil {
		t.Fatal(err)
	}
	storage, err := NewMinioStorage(config)
	if err != nil {
		t.Fatalf("create MinIO test client: %v", err)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	// Client construction does not perform I/O. Authenticate before any writes.
	if _, err := storage.client.ListBuckets(ctx); err != nil {
		t.Fatalf("authenticate MinIO test endpoint: %v", err)
	}
	return storage
}

// Every bucket is owned by this test, including failed tests. Never delete a
// configured application bucket or another test run's objects.
func testMinioBucket(t *testing.T, storage *MinioStorage) string {
	t.Helper()
	bucket := "multirag-go-test-" + strings.ToLower(rand.Text())
	t.Cleanup(func() {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(t.Context()), 30*time.Second)
		defer cancel()
		if err := storage.RemoveBucket(cleanup, bucket); err != nil {
			response := minio.ToErrorResponse(err)
			if response.Code != "NoSuchBucket" {
				t.Errorf("cleanup owned MinIO bucket: %v", err)
			}
		}
		if storage.BucketExists(cleanup, bucket) {
			t.Errorf("owned MinIO bucket remains after cleanup")
		}
	})
	return bucket
}

func TestNewMinioStorage(t *testing.T) {
	storage := newTestMinioStorage(t)
	if storage.client == nil || storage.config.Host == "" {
		t.Fatal("MinIO client and config are required")
	}
}

func TestMinioStorage_Health(t *testing.T) {
	storage := newTestMinioStorage(t)

	healthy := storage.Health(t.Context())
	// Health check should return true if connection is working
	// Note: This depends on whether a default bucket is configured
	t.Logf("Health check result: %v", healthy)
	if !healthy {
		t.Error("Expected storage to be healthy")
	}
}

func TestMinioStorage_PutAndGet(t *testing.T) {
	storage := newTestMinioStorage(t)

	bucket := testMinioBucket(t, storage)
	key := "test-file.txt"
	content := []byte("Hello, MinIO Test!")

	// Test Put
	err := storage.Put(t.Context(), bucket, key, content)
	if err != nil {
		t.Fatalf("Failed to put object: %v", err)
	}

	// Test Get
	retrieved, err := storage.Get(t.Context(), bucket, key)
	if err != nil {
		t.Fatalf("Failed to get object: %v", err)
	}

	if !bytes.Equal(retrieved, content) {
		t.Errorf("Retrieved content does not match. Expected %s, got %s", content, retrieved)
	}

	// Cleanup
	err = storage.Remove(t.Context(), bucket, key)
	if err != nil {
		t.Logf("Warning: failed to cleanup test object: %v", err)
	}
}

func TestMinioStorage_Put_EmptyData(t *testing.T) {
	storage := newTestMinioStorage(t)

	bucket := testMinioBucket(t, storage)
	key := "empty-file.txt"
	content := []byte{}

	err := storage.Put(t.Context(), bucket, key, content)
	if err != nil {
		t.Fatalf("Failed to put empty object: %v", err)
	}

	// Verify object exists
	exists := storage.ObjExist(t.Context(), bucket, key)
	if !exists {
		t.Error("Expected empty object to exist")
	}

	// Cleanup
	storage.Remove(t.Context(), bucket, key)
}

func TestMinioStorage_Put_LargeData(t *testing.T) {
	storage := newTestMinioStorage(t)

	bucket := testMinioBucket(t, storage)
	key := "large-file.bin"
	// Create 1MB of data
	content := make([]byte, 1024*1024)
	for i := range content {
		content[i] = byte(i % 256)
	}

	err := storage.Put(t.Context(), bucket, key, content)
	if err != nil {
		t.Fatalf("Failed to put large object: %v", err)
	}

	retrieved, err := storage.Get(t.Context(), bucket, key)
	if err != nil {
		t.Fatalf("Failed to get large object: %v", err)
	}

	if !bytes.Equal(retrieved, content) {
		t.Error("Retrieved large content does not match original")
	}

	// Cleanup
	storage.Remove(t.Context(), bucket, key)
}

func TestMinioStorage_Get_NonExistent(t *testing.T) {
	storage := newTestMinioStorage(t)

	bucket := testMinioBucket(t, storage)
	key := "non-existent-file.txt"

	_, err := storage.Get(t.Context(), bucket, key)
	if err == nil {
		t.Error("Expected error when getting non-existent object")
	}
}

func TestMinioStorage_Remove(t *testing.T) {
	storage := newTestMinioStorage(t)

	bucket := testMinioBucket(t, storage)
	key := "file-to-delete.txt"
	content := []byte("Delete me")

	// First, put an object
	err := storage.Put(t.Context(), bucket, key, content)
	if err != nil {
		t.Fatalf("Failed to put object: %v", err)
	}

	// Verify it exists
	exists := storage.ObjExist(t.Context(), bucket, key)
	if !exists {
		t.Fatal("Expected object to exist before removal")
	}

	// Remove it
	err = storage.Remove(t.Context(), bucket, key)
	if err != nil {
		t.Fatalf("Failed to remove object: %v", err)
	}

	// Verify it's gone
	exists = storage.ObjExist(t.Context(), bucket, key)
	if exists {
		t.Error("Expected object to not exist after removal")
	}
}

func TestMinioStorage_Remove_NonExistent(t *testing.T) {
	storage := newTestMinioStorage(t)

	bucket := testMinioBucket(t, storage)
	key := "non-existent-file.txt"

	// Removing a non-existent object should not error
	err := storage.Remove(t.Context(), bucket, key)
	if err != nil {
		t.Logf("Remove non-existent object returned error (may be acceptable): %v", err)
	}
}

func TestMinioStorage_ObjExist(t *testing.T) {
	storage := newTestMinioStorage(t)

	bucket := testMinioBucket(t, storage)
	key := "existence-test.txt"
	content := []byte("Test content")

	// Check non-existent object
	exists := storage.ObjExist(t.Context(), bucket, key)
	if exists {
		t.Error("Expected non-existent object to return false")
	}

	// Create object
	err := storage.Put(t.Context(), bucket, key, content)
	if err != nil {
		t.Fatalf("Failed to put object: %v", err)
	}

	// Check existing object
	exists = storage.ObjExist(t.Context(), bucket, key)
	if !exists {
		t.Error("Expected existing object to return true")
	}

	// Cleanup
	storage.Remove(t.Context(), bucket, key)
}

func TestMinioStorage_GetPresignedURL(t *testing.T) {
	storage := newTestMinioStorage(t)

	bucket := testMinioBucket(t, storage)
	key := "presigned-test.txt"
	content := []byte("Presigned URL test content")

	// Create object first
	err := storage.Put(t.Context(), bucket, key, content)
	if err != nil {
		t.Fatalf("Failed to put object: %v", err)
	}

	// Get presigned URL
	url, err := storage.GetPresignedURL(t.Context(), bucket, key, 5*time.Minute)
	if err != nil {
		t.Fatalf("Failed to get presigned URL: %v", err)
	}

	if url == "" {
		t.Error("Expected presigned URL to be non-empty")
	}

	// Validate the signature and actual readback without logging the signed URL.
	response, err := (&http.Client{Timeout: 10 * time.Second}).Get(url)
	if err != nil {
		t.Fatal("presigned object request failed")
	}
	defer response.Body.Close()
	actual, err := io.ReadAll(response.Body)
	if err != nil || response.StatusCode != http.StatusOK || !bytes.Equal(actual, content) {
		t.Fatalf("presigned readback failed: status %d, read error %v", response.StatusCode, err)
	}

	// Cleanup
	storage.Remove(t.Context(), bucket, key)
}

func TestMinioStorage_GetPresignedURL_NonExistent(t *testing.T) {
	storage := newTestMinioStorage(t)

	bucket := testMinioBucket(t, storage)
	key := "non-existent-presigned.txt"

	_, err := storage.GetPresignedURL(t.Context(), bucket, key, 5*time.Minute)
	if err == nil {
		t.Log("Note: Some MinIO versions may allow presigned URLs for non-existent objects")
	}
}

func TestMinioStorage_BucketExists(t *testing.T) {
	storage := newTestMinioStorage(t)

	bucket := testMinioBucket(t, storage)

	// Check non-existent bucket
	exists := storage.BucketExists(t.Context(), bucket)
	if exists {
		t.Error("Expected non-existent bucket to return false")
	}

	// Create bucket by putting an object
	err := storage.Put(t.Context(), bucket, "test.txt", []byte("test"))
	if err != nil {
		t.Fatalf("Failed to create bucket: %v", err)
	}

	// Check existing bucket
	exists = storage.BucketExists(t.Context(), bucket)
	if !exists {
		t.Error("Expected existing bucket to return true")
	}

	// Cleanup
	storage.RemoveBucket(t.Context(), bucket)
}

func TestMinioStorage_RemoveBucket(t *testing.T) {
	storage := newTestMinioStorage(t)

	bucket := testMinioBucket(t, storage)

	// Create bucket with some objects
	err := storage.Put(t.Context(), bucket, "file1.txt", []byte("content1"))
	if err != nil {
		t.Fatalf("Failed to put object: %v", err)
	}

	err = storage.Put(t.Context(), bucket, "file2.txt", []byte("content2"))
	if err != nil {
		t.Fatalf("Failed to put object: %v", err)
	}

	// Verify bucket exists
	exists := storage.BucketExists(t.Context(), bucket)
	if !exists {
		t.Fatal("Expected bucket to exist before removal")
	}

	// Remove bucket
	err = storage.RemoveBucket(t.Context(), bucket)
	if err != nil {
		t.Fatalf("Failed to remove bucket: %v", err)
	}

	// Verify bucket is gone
	exists = storage.BucketExists(t.Context(), bucket)
	if exists {
		t.Error("Expected bucket to not exist after removal")
	}
}

func TestMinioStorage_Copy(t *testing.T) {
	storage := newTestMinioStorage(t)

	srcBucket := testMinioBucket(t, storage)
	srcKey := "source-file.txt"
	destBucket := testMinioBucket(t, storage)
	destKey := "copied-file.txt"
	content := []byte("Content to copy")

	// Create source object
	err := storage.Put(t.Context(), srcBucket, srcKey, content)
	if err != nil {
		t.Fatalf("Failed to put source object: %v", err)
	}

	// Copy object
	success := storage.Copy(t.Context(), srcBucket, srcKey, destBucket, destKey)
	if !success {
		t.Fatal("Failed to copy object")
	}

	// Verify destination exists
	exists := storage.ObjExist(t.Context(), destBucket, destKey)
	if !exists {
		t.Error("Expected copied object to exist")
	}

	// Verify content matches
	retrieved, err := storage.Get(t.Context(), destBucket, destKey)
	if err != nil {
		t.Fatalf("Failed to get copied object: %v", err)
	}

	if !bytes.Equal(retrieved, content) {
		t.Error("Copied content does not match original")
	}

	// Cleanup
	storage.Remove(t.Context(), srcBucket, srcKey)
	storage.Remove(t.Context(), destBucket, destKey)
}

func TestMinioStorage_Copy_NonExistentSource(t *testing.T) {
	storage := newTestMinioStorage(t)

	srcBucket := testMinioBucket(t, storage)
	srcKey := "non-existent-source.txt"
	destBucket := testMinioBucket(t, storage)
	destKey := "should-not-exist.txt"

	success := storage.Copy(t.Context(), srcBucket, srcKey, destBucket, destKey)
	if success {
		t.Error("Expected copy of non-existent object to fail")
	}

	// Verify destination does not exist
	exists := storage.ObjExist(t.Context(), destBucket, destKey)
	if exists {
		t.Error("Expected destination object to not exist after failed copy")
		storage.Remove(t.Context(), destBucket, destKey)
	}
}

func TestMinioStorage_Move(t *testing.T) {
	storage := newTestMinioStorage(t)

	srcBucket := testMinioBucket(t, storage)
	srcKey := "file-to-move.txt"
	destBucket := testMinioBucket(t, storage)
	destKey := "moved-file.txt"
	content := []byte("Content to move")

	// Create source object
	err := storage.Put(t.Context(), srcBucket, srcKey, content)
	if err != nil {
		t.Fatalf("Failed to put source object: %v", err)
	}

	// Move object
	success := storage.Move(t.Context(), srcBucket, srcKey, destBucket, destKey)
	if !success {
		t.Fatal("Failed to move object")
	}

	// Verify source is gone
	exists := storage.ObjExist(t.Context(), srcBucket, srcKey)
	if exists {
		t.Error("Expected source object to not exist after move")
	}

	// Verify destination exists
	exists = storage.ObjExist(t.Context(), destBucket, destKey)
	if !exists {
		t.Error("Expected moved object to exist")
	}

	// Verify content matches
	retrieved, err := storage.Get(t.Context(), destBucket, destKey)
	if err != nil {
		t.Fatalf("Failed to get moved object: %v", err)
	}

	if !bytes.Equal(retrieved, content) {
		t.Error("Moved content does not match original")
	}

	// Cleanup
	storage.Remove(t.Context(), destBucket, destKey)
}

func TestMinioStorage_Move_NonExistentSource(t *testing.T) {
	storage := newTestMinioStorage(t)

	srcBucket := testMinioBucket(t, storage)
	srcKey := "non-existent-source.txt"
	destBucket := testMinioBucket(t, storage)
	destKey := "should-not-exist.txt"

	success := storage.Move(t.Context(), srcBucket, srcKey, destBucket, destKey)
	if success {
		t.Error("Expected move of non-existent object to fail")
	}
}

func TestMinioStorage_MultipleObjectsInBucket(t *testing.T) {
	storage := newTestMinioStorage(t)

	bucket := testMinioBucket(t, storage)
	numObjects := 10

	// Create multiple objects
	for i := 0; i < numObjects; i++ {
		key := fmt.Sprintf("file-%d.txt", i)
		content := []byte(fmt.Sprintf("Content %d", i))
		err := storage.Put(t.Context(), bucket, key, content)
		if err != nil {
			t.Fatalf("Failed to put object %d: %v", i, err)
		}
	}

	// Verify all objects exist
	for i := 0; i < numObjects; i++ {
		key := fmt.Sprintf("file-%d.txt", i)
		exists := storage.ObjExist(t.Context(), bucket, key)
		if !exists {
			t.Errorf("Expected object %s to exist", key)
		}
	}

	// Verify content
	for i := 0; i < numObjects; i++ {
		key := fmt.Sprintf("file-%d.txt", i)
		expectedContent := []byte(fmt.Sprintf("Content %d", i))
		retrieved, err := storage.Get(t.Context(), bucket, key)
		if err != nil {
			t.Errorf("Failed to get object %s: %v", key, err)
			continue
		}
		if !bytes.Equal(retrieved, expectedContent) {
			t.Errorf("Content mismatch for object %s", key)
		}
	}

	// Cleanup - remove bucket with all objects
	err := storage.RemoveBucket(t.Context(), bucket)
	if err != nil {
		t.Logf("Warning: failed to cleanup bucket: %v", err)
	}
}

func TestMinioStorage_SpecialCharactersInKey(t *testing.T) {
	storage := newTestMinioStorage(t)

	bucket := testMinioBucket(t, storage)
	specialKeys := []string{
		"file with spaces.txt",
		"file-with-dashes.txt",
		"file_with_underscores.txt",
		"file.multiple.dots.txt",
		"path/to/nested/file.txt",
		"unicode-文件.txt",
	}

	for _, key := range specialKeys {
		content := []byte(fmt.Sprintf("Content for %s", key))

		err := storage.Put(t.Context(), bucket, key, content)
		if err != nil {
			t.Errorf("Failed to put object with key '%s': %v", key, err)
			continue
		}

		retrieved, err := storage.Get(t.Context(), bucket, key)
		if err != nil {
			t.Errorf("Failed to get object with key '%s': %v", key, err)
			continue
		}

		if !bytes.Equal(retrieved, content) {
			t.Errorf("Content mismatch for key '%s'", key)
		}

		// Cleanup
		storage.Remove(t.Context(), bucket, key)
	}
}

func TestMinioStorage_TenantID(t *testing.T) {
	storage := newTestMinioStorage(t)

	bucket := testMinioBucket(t, storage)
	key := "tenant-test.txt"
	content := []byte("Tenant test content")
	tenantID := "tenant-123"

	// Put with tenant ID
	err := storage.Put(t.Context(), bucket, key, content, tenantID)
	if err != nil {
		t.Fatalf("Failed to put object with tenant ID: %v", err)
	}

	// Get with tenant ID
	retrieved, err := storage.Get(t.Context(), bucket, key, tenantID)
	if err != nil {
		t.Fatalf("Failed to get object with tenant ID: %v", err)
	}

	if !bytes.Equal(retrieved, content) {
		t.Error("Content mismatch for tenant-specific object")
	}

	// Check existence with tenant ID
	exists := storage.ObjExist(t.Context(), bucket, key, tenantID)
	if !exists {
		t.Error("Expected object to exist with tenant ID")
	}

	// Cleanup
	storage.Remove(t.Context(), bucket, key, tenantID)
}

func TestListObjectsScopedAcrossStores(t *testing.T) {
	root := newTestMinioStorage(t)
	physical := testMinioBucket(t, root)
	if err := root.Put(t.Context(), physical, "stage/tenant/folder/key", []byte("owned")); err != nil {
		t.Fatal(err)
	}
	if err := root.Put(t.Context(), physical, "stage/tenant2/other", []byte("foreign")); err != nil {
		t.Fatal(err)
	}
	cfg := root.config
	cfg.Bucket, cfg.PrefixPath = physical, "stage"
	store, err := NewMinioStorage(cfg)
	if err != nil {
		t.Fatal(err)
	}
	endpoint := "http://" + cfg.Host
	if cfg.Secure {
		endpoint = "https://" + cfg.Host
	}
	region := cfg.Region
	if region == "" {
		region = "us-east-1"
	}
	awsStore, err := NewS3Storage(t.Context(), serverconfig.S3Config{AccessKey: cfg.User, SecretKey: cfg.Password, EndpointURL: endpoint, Region: region, Bucket: physical, PrefixPath: "stage", AddressingStyle: "path"})
	if err != nil {
		t.Fatal(err)
	}
	ossStore, err := NewOSSStorage(t.Context(), serverconfig.OSSConfig{AccessKey: cfg.User, SecretKey: cfg.Password, EndpointURL: endpoint, Region: region, Bucket: physical, PrefixPath: "stage", AddressingStyle: "path"})
	if err != nil {
		t.Fatal(err)
	}
	for _, s := range []Storage{store, awsStore, ossStore} {
		names, err := s.ListObjects(t.Context(), "tenant")
		if err != nil || len(names) != 1 || names[0] != "folder/key" {
			t.Fatalf("%T names %v err %v", s, names, err)
		}
	}
}

func TestRuntimeUploadStorageSnapshotsPreserveOwners(t *testing.T) {
	root := newTestMinioStorage(t)
	endpoint := "http://" + root.config.Host
	if root.config.Secure {
		endpoint = "https://" + root.config.Host
	}
	region := root.config.Region
	if region == "" {
		region = "us-east-1"
	}
	for _, kind := range []serverconfig.StorageType{serverconfig.StorageMinio, serverconfig.StorageOSS, serverconfig.StorageS3} {
		for _, prefix := range []string{"", "stage"} {
			t.Run(string(kind)+"/"+prefix, func(t *testing.T) {
				isolateStorage(t)
				bucket := testMinioBucket(t, root)
				if err := root.client.MakeBucket(t.Context(), bucket, minio.MakeBucketOptions{Region: region}); err != nil {
					t.Fatal(err)
				}
				local := root.config
				local.Bucket, local.PrefixPath = bucket, prefix
				cfg := serverconfig.StorageConfig{
					Type: kind, Minio: &local,
					S3: &serverconfig.S3Config{
						AccessKey: local.User, SecretKey: local.Password, Region: region,
						EndpointURL: endpoint, AddressingStyle: "path", Bucket: bucket, PrefixPath: prefix,
					},
					OSS: &serverconfig.OSSConfig{
						AccessKey: local.User, SecretKey: local.Password, Region: region,
						EndpointURL: endpoint, AddressingStyle: "path", Bucket: bucket, PrefixPath: prefix,
					},
				}
				if err := Init(t.Context(), cfg); err != nil {
					t.Fatal(err)
				}
				cfg.S3.PrefixPath, cfg.OSS.PrefixPath, cfg.Minio.PrefixPath = "changed", "changed", "changed"
				uploads := ForRuntimeUploads(GetStorageFactory().GetStorage())
				const key = "shared-id"
				for _, actor := range []string{"alice-downloads", "bob-downloads"} {
					if err := uploads.Put(t.Context(), actor, key, []byte(actor)); err != nil {
						t.Fatal(err)
					}
				}
				path := func(actor string) string {
					if prefix != "" {
						return prefix + "/" + actor + "/" + key
					}
					return actor + "/" + key
				}
				// Read the physical namespace independently of the configured client.
				data, err := root.Get(t.Context(), bucket, path("alice-downloads"))
				if err != nil || string(data) != "alice-downloads" {
					t.Fatalf("first object %q, %v", data, err)
				}
				if err := uploads.Remove(t.Context(), "alice-downloads", key); err != nil {
					t.Fatal(err)
				}
				if exists, err := root.ObjectExists(t.Context(), bucket, path("alice-downloads")); exists || err != nil {
					t.Fatalf("first object remains: %t, %v", exists, err)
				}
				data, err = root.Get(t.Context(), bucket, path("bob-downloads"))
				if err != nil || string(data) != "bob-downloads" {
					t.Fatalf("other owner's object %q, %v", data, err)
				}

				// Remove a logical bucket without touching the physical bucket,
				// the actor with a shared name prefix, or another actor's keys.
				owned := "bob"
				ownedKey := "nested/object #1"
				if err := uploads.Put(t.Context(), owned, ownedKey, []byte("owned")); err != nil {
					t.Fatal(err)
				}
				if err := uploads.RemoveEmptyBucket(t.Context(), owned); err == nil {
					t.Fatal("nonempty namespace was discarded")
				}
				if err := uploads.RemoveBucket(t.Context(), owned); err != nil {
					t.Fatal(err)
				}
				if exists, err := uploads.ObjectExists(t.Context(), owned, ownedKey); err != nil || exists {
					t.Fatalf("owned object remained: %v %v", exists, err)
				}
				if kind != serverconfig.StorageOSS {
					if err := uploads.RemoveEmptyBucket(t.Context(), owned); err != nil {
						t.Fatal(err)
					}
				}
				if data, err := root.Get(t.Context(), bucket, path("bob-downloads")); err != nil || string(data) != "bob-downloads" {
					t.Fatalf("bucket cleanup changed another namespace: %v", err)
				}
				if !uploads.Copy(t.Context(), "bob-downloads", key, owned, ownedKey) || !uploads.Move(t.Context(), owned, ownedKey, owned, "moved") {
					t.Fatal("copy/move of scoped object failed")
				}
				if data, err := uploads.Get(t.Context(), owned, "moved"); err != nil || string(data) != "bob-downloads" {
					t.Fatalf("moved payload: %v", err)
				}
				if exists, err := uploads.ObjectExists(t.Context(), owned, ownedKey); exists || err != nil {
					t.Fatal("move left source", err)
				}
				if err := uploads.RemoveBucket(t.Context(), owned); err != nil {
					t.Fatal(err)
				}
				if err := uploads.Remove(t.Context(), "bob-downloads", key); err != nil {
					t.Fatal(err)
				}
			})
		}
	}
}
