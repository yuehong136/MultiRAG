package storage

import (
	"context"
	"time"
)

// ForRuntimeUploads keeps the authenticated owner in the key of a shared
// OSS bucket. Other drivers already include the logical bucket in their keys.
func ForRuntimeUploads(store Storage) Storage {
	if oss, ok := store.(*OSSStorage); ok && oss != nil && oss.bucket != "" {
		return &runtimeUploadStorage{Storage: store}
	}
	return store
}

type runtimeUploadStorage struct {
	Storage
}

func (s *runtimeUploadStorage) Put(ctx context.Context, bucket, key string, content []byte, tenantID ...string) error {
	return s.Storage.Put(ctx, bucket, bucket+"/"+key, content, tenantID...)
}

func (s *runtimeUploadStorage) Get(ctx context.Context, bucket, key string, tenantID ...string) ([]byte, error) {
	return s.Storage.Get(ctx, bucket, bucket+"/"+key, tenantID...)
}

func (s *runtimeUploadStorage) Remove(ctx context.Context, bucket, key string, tenantID ...string) error {
	return s.Storage.Remove(ctx, bucket, bucket+"/"+key, tenantID...)
}

func (s *runtimeUploadStorage) ObjectExists(ctx context.Context, bucket, key string) (bool, error) {
	return s.Storage.ObjectExists(ctx, bucket, bucket+"/"+key)
}

func (s *runtimeUploadStorage) ObjExist(ctx context.Context, bucket, key string, tenantID ...string) bool {
	exists, _ := s.ObjectExists(ctx, bucket, key)
	return exists
}

func (s *runtimeUploadStorage) GetPresignedURL(ctx context.Context, bucket, key string, expires time.Duration, tenantID ...string) (string, error) {
	return s.Storage.GetPresignedURL(ctx, bucket, bucket+"/"+key, expires, tenantID...)
}

func (s *runtimeUploadStorage) Copy(ctx context.Context, srcBucket, srcPath, destBucket, destPath string) bool {
	return s.Storage.Copy(ctx, srcBucket, srcBucket+"/"+srcPath, destBucket, destBucket+"/"+destPath)
}

func (s *runtimeUploadStorage) Move(ctx context.Context, srcBucket, srcPath, destBucket, destPath string) bool {
	return s.Storage.Move(ctx, srcBucket, srcBucket+"/"+srcPath, destBucket, destBucket+"/"+destPath)
}
