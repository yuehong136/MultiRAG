package task

import (
	"bytes"
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"os"
	"strconv"
	"strings"
	"time"

	"multirag/internal/storage"

	"golang.org/x/sync/semaphore"
)

func imageUploadConcurrency() int64 {
	n, err := strconv.ParseInt(os.Getenv("MAX_CONCURRENT_MINIO"), 10, 64)
	if err != nil || n <= 0 {
		return 10
	}
	return n
}

var imageUploads = semaphore.NewWeighted(imageUploadConcurrency())

// Hold the source payload until the task is locked and authorized. Never
// retain a second, decoded copy of every image while embedding the document.
type chunkImage struct {
	encoded    string
	binary     []byte
	referenced bool
}

type chunkImages map[string]chunkImage

func (image chunkImage) decode() ([]byte, error) {
	if image.encoded != "" {
		return base64.StdEncoding.DecodeString(image.encoded)
	}
	return image.binary, nil
}

func (images chunkImages) collect(chunk map[string]any, kbID string) error {
	id, _ := chunk["id"].(string)
	if id == "" || kbID == "" {
		return errors.New("missing chunk image identity")
	}
	previous, seen := images[id]
	raw := chunk["image"]
	delete(chunk, "image")
	if ref := chunk["img_id"]; ref != nil && ref != "" {
		if ref != kbID+"-"+id {
			return errors.New("image outside task document")
		}
		// Only accept the exact derived key. Confirm it exists at write time.
		previous.referenced = true
		images[id] = previous
		return nil
	}
	chunk["img_id"] = ""
	var image chunkImage
	switch v := raw.(type) {
	case nil:
		return nil
	case []byte:
		if len(v) == 0 {
			return nil
		}
		image.binary = v
	case string:
		if v == "" {
			return nil
		}
		if strings.HasPrefix(v, "data:image/") {
			_, v, _ = strings.Cut(v, ",")
		}
		image.encoded = v
	default:
		return errors.New("invalid chunk image type")
	}
	data, err := image.decode()
	if err != nil || len(data) == 0 {
		return errors.New("invalid chunk image data")
	}
	if seen {
		old, err := previous.decode()
		if err != nil || len(old) > 0 && !bytes.Equal(old, data) {
			return errors.New("conflicting chunk images")
		}
		image.referenced = previous.referenced
	}
	images[id] = image
	return nil
}

// The caller holds the document lock. Track only newly written keys, including
// an observed successful write whose acknowledgement was lost.
func (image chunkImage) store(ctx context.Context, store storage.Storage, kbID, id string) (bool, error) {
	if err := imageUploads.Acquire(ctx, 1); err != nil {
		return false, err
	}
	defer imageUploads.Release(1)
	exists, err := store.ObjectExists(ctx, kbID, id)
	if err != nil {
		return false, err
	}
	if image.referenced && !exists {
		return false, fmt.Errorf("chunk %s image reference missing", id)
	}
	data, err := image.decode()
	if err != nil {
		return false, err
	}
	if exists {
		if len(data) == 0 {
			return false, nil
		}
		old, err := store.Get(ctx, kbID, id)
		if err != nil {
			return false, err
		}
		if !bytes.Equal(old, data) {
			return false, fmt.Errorf("chunk %s image already exists", id)
		}
		return false, nil
	}
	if err := ctx.Err(); err != nil {
		return false, err
	}
	writeErr := store.Put(ctx, kbID, id, data)
	// A canceled write may have reached the server before the acknowledgement.
	verify := ctx
	if writeErr != nil || ctx.Err() != nil {
		var cancel context.CancelFunc
		verify, cancel = context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
		defer cancel()
	}
	saved, readErr := store.Get(verify, kbID, id)
	if readErr != nil || !bytes.Equal(saved, data) {
		return writeErr == nil, errors.Join(writeErr, readErr, fmt.Errorf("chunk %s image write not verified", id))
	}
	return true, errors.Join(writeErr, ctx.Err())
}

func (images chunkImages) upload(ctx context.Context, store storage.Storage, kbID string, chunks []map[string]any, index func() error) (err error) {
	if len(images) == 0 {
		return index()
	}
	if store == nil {
		return errors.New("image storage unavailable")
	}
	var created []string
	defer func() {
		if err != nil && len(created) > 0 {
			cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
			defer cancel()
			for _, id := range created {
				err = errors.Join(err, store.Remove(cleanup, kbID, id))
			}
		}
	}()
	for _, chunk := range chunks {
		id, _ := chunk["id"].(string)
		image, ok := images[id]
		if !ok {
			continue
		}
		written, writeErr := image.store(ctx, store, kbID, id)
		if written {
			created = append(created, id)
		}
		if writeErr != nil {
			return writeErr
		}
		chunk["img_id"] = kbID + "-" + id
		delete(images, id)
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	return index()
}
