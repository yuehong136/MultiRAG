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
	"crypto/tls"
	"fmt"
	"net/http"
	"strings"
	"time"

	serverconfig "multirag/internal/server/config"

	"github.com/minio/minio-go/v7"
	"github.com/minio/minio-go/v7/pkg/credentials"
)

// MinioStorage implements Storage interface for MinIO
type MinioStorage struct {
	client     *minio.Client
	bucket     string // default bucket
	prefixPath string // default prefix path
	config     serverconfig.MinioConfig
}

// NewMinioStorage creates a new MinIO storage instance
func NewMinioStorage(cfg serverconfig.MinioConfig) (*MinioStorage, error) {
	storage := &MinioStorage{
		bucket:     cfg.Bucket,
		prefixPath: cfg.PrefixPath,
		config:     cfg,
	}

	if err := storage.connect(); err != nil {
		return nil, err
	}

	return storage, nil
}

func (*MinioStorage) Type() string { return "minio" }

func (m *MinioStorage) connect() error {
	var transport http.RoundTripper

	// Configure transport for SSL/TLS verification
	if m.config.Secure {
		verify := m.config.Verify
		transport = &http.Transport{
			TLSClientConfig: &tls.Config{
				InsecureSkipVerify: !verify,
			},
		}
	}

	client, err := minio.New(m.config.Host, &minio.Options{
		Creds:     credentials.NewStaticV4(m.config.User, m.config.Password, ""),
		Secure:    m.config.Secure,
		Transport: transport,
		Region:    m.config.Region,
	})
	if err != nil {
		return fmt.Errorf("failed to connect to MinIO: %w", err)
	}

	m.client = client
	return nil
}

func (m *MinioStorage) resolveBucketAndPath(bucket, fnm string) (string, string) {
	actualBucket := bucket
	if m.bucket != "" {
		actualBucket = m.bucket
	}

	actualPath := fnm
	if m.bucket != "" {
		if m.prefixPath != "" {
			actualPath = fmt.Sprintf("%s/%s/%s", m.prefixPath, bucket, fnm)
		} else {
			actualPath = fmt.Sprintf("%s/%s", bucket, fnm)
		}
	} else if m.prefixPath != "" {
		actualPath = fmt.Sprintf("%s/%s", m.prefixPath, fnm)
	}

	return actualBucket, actualPath
}

// Health only checks access. It does not create a bucket or sentinel.
func (m *MinioStorage) Health(ctx context.Context) bool {
	return readinessFor(ctx, m) == nil
}

func (m *MinioStorage) ensureBucket(ctx context.Context, bucket string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if m.client == nil {
		return fmt.Errorf("storage is not initialized")
	}
	if m.bucket != "" {
		return nil
	}
	exists, err := m.client.BucketExists(ctx, bucket)
	if err != nil || exists {
		return err
	}
	if err = ctx.Err(); err != nil {
		return err
	}
	err = m.client.MakeBucket(ctx, bucket, minio.MakeBucketOptions{})
	if err != nil && minio.ToErrorResponse(err).Code == "BucketAlreadyOwnedByYou" {
		return nil
	}
	return err
}

func (m *MinioStorage) Put(ctx context.Context, bucket, fnm string, binary []byte, tenantID ...string) error {
	bucket, fnm = m.resolveBucketAndPath(bucket, fnm)
	return retryStorage(ctx, 3, func() error {
		if err := m.ensureBucket(ctx, bucket); err != nil {
			return err
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		_, err := m.client.PutObject(ctx, bucket, fnm, bytes.NewReader(binary), int64(len(binary)), minio.PutObjectOptions{})
		return err
	})
}

func (m *MinioStorage) Remove(ctx context.Context, bucket, fnm string, tenantID ...string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if m.client == nil {
		return fmt.Errorf("storage is not initialized")
	}
	bucket, fnm = m.resolveBucketAndPath(bucket, fnm)
	return m.client.RemoveObject(ctx, bucket, fnm, minio.RemoveObjectOptions{})
}

func (m *MinioStorage) ObjExist(ctx context.Context, bucket, fnm string, tenantID ...string) bool {
	ok, _ := m.ObjectExists(ctx, bucket, fnm)
	return ok
}

func (m *MinioStorage) GetPresignedURL(ctx context.Context, bucket, fnm string, expires time.Duration, tenantID ...string) (string, error) {
	bucket, fnm = m.resolveBucketAndPath(bucket, fnm)
	var signed string
	err := retryStorage(ctx, 10, func() error {
		if m.client == nil {
			return fmt.Errorf("storage is not initialized")
		}
		u, err := m.client.PresignedGetObject(ctx, bucket, fnm, expires, nil)
		if err != nil {
			return err
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		signed = u.String()
		return nil
	})
	return signed, err
}

func (m *MinioStorage) BucketExists(ctx context.Context, bucket string) bool {
	ok, _ := m.BucketExistsWithError(ctx, bucket)
	return ok
}

func (m *MinioStorage) BucketExistsWithError(ctx context.Context, bucket string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	if m.client == nil {
		return false, fmt.Errorf("storage is not initialized")
	}
	actual, _ := m.resolveBucketAndPath(bucket, "")
	return m.client.BucketExists(ctx, actual)
}

func (m *MinioStorage) ListObjects(ctx context.Context, bucket string, tenantID ...string) ([]string, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if !validLogicalBucket(bucket) {
		return nil, fmt.Errorf("invalid logical bucket")
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	if m.client == nil {
		return nil, fmt.Errorf("storage is not initialized")
	}
	objects := []string{}
	actual, prefix := m.resolveBucketAndPath(bucket, "")
	for obj := range m.client.ListObjects(ctx, actual, minio.ListObjectsOptions{Prefix: prefix, Recursive: true}) {
		if obj.Err != nil {
			return nil, obj.Err
		}
		name, ok := strings.CutPrefix(obj.Key, prefix)
		if !ok {
			return nil, fmt.Errorf("object outside requested prefix")
		}
		if name != "" {
			objects = append(objects, name)
		}
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return objects, nil
}

// MinIO consumes object names in batches of at most 1000. A bounded, already
// closed input avoids a producer blocked on send if the SDK stops early.
func (m *MinioStorage) deleteBatch(ctx context.Context, bucket string, objects chan minio.ObjectInfo) error {
	close(objects)
	if err := ctx.Err(); err != nil {
		return err
	}
	var first error
	for response := range m.client.RemoveObjects(ctx, bucket, objects, minio.RemoveObjectsOptions{}) {
		if first == nil {
			first = response.Err
		}
	}
	if first != nil {
		return first
	}
	return ctx.Err()
}

func (m *MinioStorage) RemoveBucket(ctx context.Context, bucket string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if !validLogicalBucket(bucket) {
		return fmt.Errorf("invalid logical bucket")
	}
	exists, err := m.BucketExistsWithError(ctx, bucket)
	if err != nil || !exists {
		return err
	}
	actual, prefix := m.resolveBucketAndPath(bucket, "")
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	const batchSize = 1000
	batch := make(chan minio.ObjectInfo, batchSize)
	for obj := range m.client.ListObjects(ctx, actual, minio.ListObjectsOptions{Prefix: prefix, Recursive: true}) {
		if obj.Err != nil {
			return obj.Err
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if obj.Key == "" || !strings.HasPrefix(obj.Key, prefix) {
			return fmt.Errorf("object outside requested prefix")
		}
		batch <- minio.ObjectInfo{Key: obj.Key}
		if len(batch) == cap(batch) {
			if err := m.deleteBatch(ctx, actual, batch); err != nil {
				return err
			}
			batch = make(chan minio.ObjectInfo, batchSize)
		}
	}
	if len(batch) > 0 {
		if err := m.deleteBatch(ctx, actual, batch); err != nil {
			return err
		}
	}
	if m.bucket != "" || ctx.Err() != nil {
		return ctx.Err()
	}
	return m.client.RemoveBucket(ctx, actual)
}

func (m *MinioStorage) RemoveEmptyBucket(ctx context.Context, bucket string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if !validLogicalBucket(bucket) {
		return fmt.Errorf("invalid logical bucket")
	}
	exists, err := m.BucketExistsWithError(ctx, bucket)
	if err != nil || !exists {
		return err
	}
	if m.bucket == "" {
		return m.client.RemoveBucket(ctx, bucket)
	}
	actual, prefix := m.resolveBucketAndPath(bucket, "")
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	for obj := range m.client.ListObjects(ctx, actual, minio.ListObjectsOptions{Prefix: prefix, Recursive: true, MaxKeys: 1, WithVersions: true}) {
		if obj.Err != nil {
			return obj.Err
		}
		return fmt.Errorf("MinIO logical bucket %q is not empty", bucket)
	}
	return ctx.Err()
}

func (m *MinioStorage) Copy(ctx context.Context, srcBucket, srcPath, destBucket, destPath string) bool {
	srcBucket, srcPath = m.resolveBucketAndPath(srcBucket, srcPath)
	destBucket, destPath = m.resolveBucketAndPath(destBucket, destPath)
	if m.ensureBucket(ctx, destBucket) != nil {
		return false
	}
	if _, err := m.client.StatObject(ctx, srcBucket, srcPath, minio.StatObjectOptions{}); err != nil || ctx.Err() != nil {
		return false
	}
	src := minio.CopySrcOptions{Bucket: srcBucket, Object: srcPath}
	dest := minio.CopyDestOptions{Bucket: destBucket, Object: destPath}
	_, err := m.client.CopyObject(ctx, dest, src)
	return err == nil
}

func (m *MinioStorage) Move(ctx context.Context, srcBucket, srcPath, destBucket, destPath string) bool {
	if srcBucket == destBucket && srcPath == destPath {
		return m.ObjExist(ctx, srcBucket, srcPath)
	}
	return m.Copy(ctx, srcBucket, srcPath, destBucket, destPath) && m.Remove(ctx, srcBucket, srcPath) == nil
}

func (m *MinioStorage) Close() error { return nil }
