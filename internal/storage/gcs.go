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
	"io"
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

func (m *GCSStorage) Health() bool { return m.BucketExists(m.config.Bucket) }

func (m *GCSStorage) object(bucket, key string) (*storage.ObjectHandle, error) {
	if !validLogicalBucket(bucket) || key == "" {
		return nil, errors.New("GCS logical bucket and object key are required")
	}
	return m.client.Bucket(m.config.Bucket).Object(m.config.PrefixPath + bucket + "/" + key), nil
}

func (m *GCSStorage) Put(bucket, fnm string, binary []byte, tenantID ...string) error {
	obj, err := m.object(bucket, fnm)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
	defer cancel()
	w := obj.NewWriter(ctx)
	w.ContentType = "application/octet-stream"
	if _, err = w.Write(binary); err != nil {
		cancel()
		_ = w.Close()
		return err
	}
	return w.Close()
}

func (m *GCSStorage) Get(bucket, fnm string, tenantID ...string) ([]byte, error) {
	return m.GetContext(context.Background(), bucket, fnm, tenantID...)
}

func (m *GCSStorage) GetContext(ctx context.Context, bucket, fnm string, tenantID ...string) ([]byte, error) {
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
	defer r.Close()
	return io.ReadAll(r)
}

func (m *GCSStorage) Remove(bucket, fnm string, tenantID ...string) error {
	return m.RemoveContext(context.Background(), bucket, fnm, tenantID...)
}

func (m *GCSStorage) RemoveContext(ctx context.Context, bucket, fnm string, tenantID ...string) error {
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

func (m *GCSStorage) ObjExist(bucket, fnm string, tenantID ...string) bool {
	exists, _ := m.ObjectExistsContext(context.Background(), bucket, fnm)
	return exists
}

func (m *GCSStorage) ObjectExistsContext(ctx context.Context, bucket, fnm string) (bool, error) {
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

func (m *GCSStorage) ListObjects(bucket string, tenantID ...string) ([]string, error) {
	if !validLogicalBucket(bucket) {
		return nil, errors.New("invalid logical bucket")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	prefix := m.config.PrefixPath + bucket + "/"
	it := m.client.Bucket(m.config.Bucket).Objects(ctx, &storage.Query{Prefix: prefix})
	names := []string{}
	for {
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

func (m *GCSStorage) GetPresignedURL(bucket, fnm string, expires time.Duration, tenantID ...string) (string, error) {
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
	return m.client.Bucket(m.config.Bucket).SignedURL(obj.ObjectName(), opts)
}

func (m *GCSStorage) BucketExists(bucket string) bool {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_, err := m.client.Bucket(m.config.Bucket).Attrs(ctx)
	return err == nil
}

func (m *GCSStorage) RemoveBucket(bucket string) error {
	names, err := m.ListObjects(bucket)
	if err != nil {
		return err
	}
	for _, name := range names {
		if err = m.Remove(bucket, name); err != nil && !errors.Is(err, ErrNotFound) {
			return err
		}
	}
	return nil
}

func (m *GCSStorage) Copy(srcBucket, srcObject, destBucket, destObject string) bool {
	src, err := m.object(srcBucket, srcObject)
	if err != nil {
		return false
	}
	dst, err := m.object(destBucket, destObject)
	if err != nil {
		return false
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
	defer cancel()
	_, err = dst.CopierFrom(src).Run(ctx)
	return err == nil
}

func (m *GCSStorage) Move(srcBucket, srcPath, destBucket, destPath string) bool {
	if srcBucket == destBucket && srcPath == destPath {
		return m.ObjExist(srcBucket, srcPath)
	}
	return m.Copy(srcBucket, srcPath, destBucket, destPath) && m.Remove(srcBucket, srcPath) == nil
}

func (m *GCSStorage) Close() error { return m.client.Close() }
