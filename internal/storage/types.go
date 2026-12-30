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
	"strings"
	"time"
)

var (
	// ErrNotFound is returned when an object is not found
	ErrNotFound = errors.New("object not found")
	// ErrBucketNotFound is returned when a bucket is not found
	ErrBucketNotFound = errors.New("bucket not found")
)

// Storage defines the interface for storage operations
type Storage interface {
	Type() string
	// Health checks the storage service availability
	Health(ctx context.Context) bool

	// Put uploads an object to storage
	// bucket: the bucket/container name
	// fnm: the file/object name (key)
	// binary: the data to upload
	// tenantID: optional tenant identifier
	Put(ctx context.Context, bucket, fnm string, binary []byte, tenantID ...string) error

	// Get retrieves an object from storage
	// Returns the bytes, including valid empty objects, or an explicit error
	Get(ctx context.Context, bucket, fnm string, tenantID ...string) ([]byte, error)

	// Remove removes an object from storage
	Remove(ctx context.Context, bucket, fnm string, tenantID ...string) error

	// ObjExist checks if an object exists
	ObjExist(ctx context.Context, bucket, fnm string, tenantID ...string) bool

	// ObjectExists distinguishes a missing object from an unavailable store.
	ObjectExists(ctx context.Context, bucket, key string) (bool, error)

	// ListObjects list all objects of the bucket
	ListObjects(ctx context.Context, bucket string, tenantID ...string) ([]string, error)

	// GetPresignedURL generates a presigned URL for accessing an object
	// expires: duration until the URL expires
	GetPresignedURL(ctx context.Context, bucket, fnm string, expires time.Duration, tenantID ...string) (string, error)

	// BucketExists checks if a bucket exists
	BucketExists(ctx context.Context, bucket string) bool

	// BucketExistsWithError preserves authorization and transport failures.
	BucketExistsWithError(ctx context.Context, bucket string) (bool, error)

	// RemoveEmptyBucket never deletes objects or a shared physical bucket.
	RemoveEmptyBucket(ctx context.Context, bucket string) error

	// RemoveBucket removes a bucket and all its objects
	RemoveBucket(ctx context.Context, bucket string) error

	// Copy copies an object from source to destination
	Copy(ctx context.Context, srcBucket, srcPath, destBucket, destPath string) bool

	// Move moves an object from source to destination
	Move(ctx context.Context, srcBucket, srcPath, destBucket, destPath string) bool

	// Close closes the storage connection
	Close() error
}

func validLogicalBucket(bucket string) bool {
	return strings.TrimSpace(bucket) != "" && bucket != "." && bucket != ".." && !strings.ContainsAny(bucket, "/\\\x00")
}
