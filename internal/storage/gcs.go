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
	"context"
	"errors"
	"fmt"
	"net/url"
	"strings"
	"time"

	"cloud.google.com/go/storage"
	"google.golang.org/api/iterator"
	"google.golang.org/api/option"

	serverconfig "multirag/internal/server/config"
)

// GCSStorage maps each logical bucket to its own prefix in the configured
// physical bucket, matching the Python object layout.
type GCSStorage struct {
	client *storage.Client
	config serverconfig.GCSConfig
}

func NewGCSStorage(ctx context.Context, cfg serverconfig.GCSConfig) (*GCSStorage, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if strings.TrimSpace(cfg.Bucket) == "" || strings.Contains(cfg.Bucket, "/") {
		return nil, errors.New("gcs.bucket is required")
	}
	cfg.PrefixPath = strings.Trim(cfg.PrefixPath, "/")
	if cfg.PrefixPath != "" {
		cfg.PrefixPath += "/"
	}
	m := &GCSStorage{config: cfg}
	if err := m.connect(ctx); err != nil {
		return nil, err
	}
	return m, nil
}

func (*GCSStorage) Type() string { return "gcs" }

func (m *GCSStorage) connect(ctx context.Context) error {
	var opts []option.ClientOption
	if endpoint := m.config.EndpointURL; endpoint != "" {
		u, err := url.Parse(endpoint)
		if err != nil || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || (u.Scheme != "https" && u.Scheme != "http") || (u.Path != "" && u.Path != "/") {
			return errors.New("gcs.endpoint_url must be an HTTP(S) origin")
		}
		u.Path = "/storage/v1/"
		opts = append(opts, option.WithEndpoint(u.String()), storage.WithJSONReads())
		if u.Scheme == "http" {
			// Never send application-default credentials over cleartext HTTP.
			opts = append(opts, option.WithoutAuthentication())
		}
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	client, err := storage.NewClient(ctx, opts...)
	if err != nil {
		return fmt.Errorf("create GCS client: %w", err)
	}
	m.client = client
	return nil
}

func (m *GCSStorage) Health(ctx context.Context) bool { return m.BucketExists(ctx, m.config.Bucket) }

func (m *GCSStorage) object(bucket, key string) (*storage.ObjectHandle, error) {
	if m == nil || m.client == nil {
		return nil, errors.New("storage is not initialized")
	}
	if !validLogicalBucket(bucket) || key == "" {
		return nil, errors.New("GCS logical bucket and object key are required")
	}
	return m.client.Bucket(m.config.Bucket).Object(m.config.PrefixPath + bucket + "/" + key), nil
}

func (m *GCSStorage) Put(ctx context.Context, bucket, fnm string, binary []byte, tenantID ...string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	obj, err := m.object(bucket, fnm)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Minute)
	defer cancel()
	w := obj.NewWriter(ctx)
	w.ContentType = "application/octet-stream"
	if _, err = w.Write(binary); err != nil {
		cancel()
		return errors.Join(err, w.Close())
	}
	return w.Close()
}

func (m *GCSStorage) Get(ctx context.Context, bucket, fnm string, tenantID ...string) ([]byte, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	obj, err := m.object(bucket, fnm)
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	r, err := obj.NewReader(ctx)
	if errors.Is(err, storage.ErrObjectNotExist) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	return readObjectBody(ctx, r)
}

func (m *GCSStorage) Remove(ctx context.Context, bucket, fnm string, tenantID ...string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	obj, err := m.object(bucket, fnm)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	err = obj.Delete(ctx)
	if errors.Is(err, storage.ErrObjectNotExist) {
		return ErrNotFound
	}
	return err
}

func (m *GCSStorage) ObjExist(ctx context.Context, bucket, fnm string, tenantID ...string) bool {
	exists, _ := m.ObjectExists(ctx, bucket, fnm)
	return exists
}

func (m *GCSStorage) ObjectExists(ctx context.Context, bucket, fnm string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	obj, err := m.object(bucket, fnm)
	if err != nil {
		return false, err
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	_, err = obj.Attrs(ctx)
	if errors.Is(err, storage.ErrObjectNotExist) {
		return false, nil
	}
	return err == nil, err
}

func (m *GCSStorage) ListObjects(ctx context.Context, bucket string, tenantID ...string) ([]string, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if m == nil || m.client == nil {
		return nil, errors.New("storage is not initialized")
	}
	if !validLogicalBucket(bucket) {
		return nil, errors.New("invalid logical bucket")
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	prefix := m.config.PrefixPath + bucket + "/"
	it := m.client.Bucket(m.config.Bucket).Objects(ctx, &storage.Query{Prefix: prefix})
	names := []string{}
	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		attrs, err := it.Next()
		if errors.Is(err, iterator.Done) {
			return names, nil
		}
		if err != nil {
			return nil, err
		}
		name, ok := strings.CutPrefix(attrs.Name, prefix)
		if !ok {
			return nil, errors.New("GCS returned an object outside the requested bucket")
		}
		if name != "" {
			names = append(names, name)
		}
	}
}

func (m *GCSStorage) GetPresignedURL(ctx context.Context, bucket, fnm string, expires time.Duration, tenantID ...string) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	obj, err := m.object(bucket, fnm)
	if err != nil {
		return "", err
	}
	if expires <= 0 {
		return "", errors.New("positive expiry is required")
	}
	opts := &storage.SignedURLOptions{Method: "GET", Scheme: storage.SigningSchemeV4, Expires: time.Now().Add(expires)}
	if m.config.EndpointURL != "" {
		u, _ := url.Parse(m.config.EndpointURL)
		opts.Hostname = u.Host
		opts.Insecure = u.Scheme == "http"
	}
	signed, err := m.client.Bucket(m.config.Bucket).SignedURL(obj.ObjectName(), opts)
	if ctx.Err() != nil {
		return "", ctx.Err()
	}
	return signed, err
}

func (m *GCSStorage) BucketExists(ctx context.Context, bucket string) bool {
	exists, _ := m.BucketExistsWithError(ctx, bucket)
	return exists
}

func (m *GCSStorage) BucketExistsWithError(ctx context.Context, bucket string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	if m == nil || m.client == nil {
		return false, errors.New("storage is not initialized")
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	_, err := m.client.Bucket(m.config.Bucket).Attrs(ctx)
	if errors.Is(err, storage.ErrBucketNotExist) {
		return false, nil
	}
	return err == nil, err
}

func (m *GCSStorage) RemoveEmptyBucket(ctx context.Context, bucket string) error {
	// The GCS driver uses one physical bucket with separate logical prefixes.
	objects, err := m.ListObjects(ctx, bucket)
	if err != nil {
		return err
	}
	if len(objects) > 0 {
		return errors.New("GCS logical bucket is not empty")
	}
	return nil
}

func (m *GCSStorage) RemoveBucket(ctx context.Context, bucket string) error {
	names, err := m.ListObjects(ctx, bucket)
	if err != nil {
		return err
	}
	for _, name := range names {
		if err = m.Remove(ctx, bucket, name); err != nil && !errors.Is(err, ErrNotFound) {
			return err
		}
	}
	return nil
}

func (m *GCSStorage) Copy(ctx context.Context, srcBucket, srcObject, destBucket, destObject string) bool {
	if err := ctx.Err(); err != nil {
		return false
	}
	src, err := m.object(srcBucket, srcObject)
	if err != nil {
		return false
	}
	dst, err := m.object(destBucket, destObject)
	if err != nil {
		return false
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Minute)
	defer cancel()
	_, err = dst.CopierFrom(src).Run(ctx)
	return err == nil
}

func (m *GCSStorage) Move(ctx context.Context, srcBucket, srcPath, destBucket, destPath string) bool {
	if srcBucket == destBucket && srcPath == destPath {
		return m.ObjExist(ctx, srcBucket, srcPath)
	}
	return m.Copy(ctx, srcBucket, srcPath, destBucket, destPath) && m.Remove(ctx, srcBucket, srcPath) == nil
}

func (m *GCSStorage) Close() error { return m.client.Close() }
