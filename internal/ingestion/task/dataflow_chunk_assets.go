package task

import (
	"bytes"
	"context"
	"errors"
	"fmt"

	"multirag/internal/storage"
)

// Keep binary data outside the index. Object keys are derived from the
// authorized document and chunk, never from an object name in the DSL.
type chunkImages map[string][]byte

func (images chunkImages) collect(chunk map[string]any, kbID string) error {
	id := chunk["id"].(string)
	if ref := chunk["img_id"]; ref != nil && ref != "" && ref != kbID+"-"+id {
		return errors.New("image outside task document")
	}
	if chunk["image"] == nil || chunk["image"] == "" {
		return nil
	}
	raw, ok := chunk["image"].(string)
	if !ok {
		return errors.New("invalid chunk image type")
	}
	data, err := decodeChunkImagePayload(raw)
	if err != nil || len(data) == 0 {
		return errors.New("invalid chunk image data")
	}
	if previous, exists := images[id]; exists && !bytes.Equal(previous, data) {
		return errors.New("conflicting chunk images")
	}
	images[id] = data
	return nil
}

// upload reuses identical objects and unwinds only confirmed new writes if
// indexing fails. A storage outage must not be mistaken for an absent key.
func (images chunkImages) upload(ctx context.Context, store storage.Storage, kbID string, chunks []map[string]any, index func() error) (err error) {
	if len(images) == 0 {
		return index()
	}
	if store == nil {
		return errors.New("image storage unavailable")
	}
	var created []string
	defer func() {
		if err != nil {
			for _, id := range created {
				err = errors.Join(err, store.Remove(kbID, id))
			}
		}
	}()
	for _, chunk := range chunks {
		id := chunk["id"].(string)
		data, hasImage := images[id]
		if !hasImage {
			continue
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		var exists bool
		switch backend := store.(type) {
		case interface {
			ObjectExistsContext(context.Context, string, string) (bool, error)
		}:
			exists, err = backend.ObjectExistsContext(ctx, kbID, id)
			if err != nil {
				return err
			}
		case *storage.MemoryStorage:
			exists = backend.ObjExist(kbID, id)
		default:
			return errors.New("object existence check unavailable")
		}
		if exists {
			old, err := store.Get(kbID, id)
			if err != nil {
				return err
			}
			if !bytes.Equal(old, data) {
				return fmt.Errorf("chunk %s image already exists", id)
			}
		} else {
			if err := store.Put(kbID, id, data); err != nil {
				return err
			}
			created = append(created, id)
		}
		chunk["img_id"] = kbID + "-" + id
	}
	return index()
}
