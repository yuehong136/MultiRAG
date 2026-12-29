package milvus

import (
	"context"
	"fmt"
	"github.com/milvus-io/milvus/client/v2/entity"
	"github.com/milvus-io/milvus/client/v2/milvusclient"
	"io"
	"strconv"
)

// Generic dataset writes remain unavailable. Skills use their independent,
// implemented alias/replace/recovery contract in engine.SkillMilvus.
func (e *milvusEngine) CreateChunkStore(context.Context, string, string, int, string) error {
	return fmt.Errorf("milvus chunk stores are not implemented")
}
func (e *milvusEngine) InsertChunks(context.Context, []map[string]interface{}, string, string) ([]string, error) {
	return nil, fmt.Errorf("milvus chunk inserts are not implemented")
}
func (e *milvusEngine) DocumentChunkCount(ctx context.Context, base, dataset, doc string) (int64, error) {
	if base == "" || dataset == "" || doc == "" {
		return 0, fmt.Errorf("missing document scope")
	}
	exists, err := e.client.HasCollection(ctx, milvusclient.NewHasCollectionOption(base))
	if err != nil || !exists {
		return 0, err
	}
	rows, err := e.client.Query(ctx, milvusclient.NewQueryOption(base).WithFilter(documentFilter(dataset, doc)).WithConsistencyLevel(entity.ClStrong).WithOutputFields("count(*)"))
	if err != nil {
		return 0, err
	}
	count := rows.GetColumn("count(*)")
	if count == nil || count.Len() != 1 {
		return 0, fmt.Errorf("missing document count")
	}
	return count.GetAsInt64(0)
}

func documentFilter(dataset, doc string) string {
	return "kb_id == " + strconv.Quote(dataset) + " && doc_id == " + strconv.Quote(doc)
}

// Only availability is mutable here. Partial upserts preserve all unrelated
// source columns and vectors, including dynamically added fields.
func (e *milvusEngine) UpdateChunks(ctx context.Context, condition, values map[string]any, base, dataset string) error {
	doc, _ := condition["doc_id"].(string)
	status, ok := values["available_int"].(int)
	if !ok || status < 0 || status > 1 || len(condition) != 1 || len(values) != 1 || doc == "" || dataset == "" || base == "" {
		return fmt.Errorf("expected a document-scoped availability update")
	}
	iter, err := e.client.QueryIterator(ctx, milvusclient.NewQueryIteratorOption(base).WithFilter(documentFilter(dataset, doc)).WithConsistencyLevel(entity.ClStrong).WithOutputFields("pk", "mom_id").WithBatchSize(1000))
	if err != nil {
		return err
	}
	var keys []string
	parents := map[string]bool{}
	for {
		rows, err := iter.Next(ctx)
		if err == io.EOF {
			break
		}
		if err != nil {
			return err
		}
		pk, mom := rows.GetColumn("pk"), rows.GetColumn("mom_id")
		if pk == nil || mom == nil || pk.Len() != mom.Len() {
			return fmt.Errorf("incomplete availability relationships")
		}
		for i := 0; i < pk.Len(); i++ {
			key, err := pk.GetAsString(i)
			if err != nil || key == "" {
				return fmt.Errorf("invalid chunk identity")
			}
			keys = append(keys, key)
			empty, err := mom.IsNull(i)
			if err != nil {
				return err
			}
			if !empty {
				parent, err := mom.GetAsString(i)
				if err != nil {
					return err
				}
				if parent != "" {
					parents[parent] = true
				}
			}
		}
	}
	count, err := e.DocumentChunkCount(ctx, base, dataset, doc)
	if err != nil {
		return err
	}
	if count == 0 || count != int64(len(keys)) {
		return fmt.Errorf("incomplete availability snapshot")
	}
	for len(keys) > 0 {
		n := min(len(keys), 1000)
		flags := make([]int64, n)
		for i, key := range keys[:n] {
			if !parents[key] {
				flags[i] = int64(status)
			}
		}
		result, err := e.client.Upsert(ctx, milvusclient.NewColumnBasedInsertOption(base).WithVarcharColumn("pk", keys[:n]).WithInt64Column("available_int", flags).WithPartialUpdate(true))
		if err != nil {
			return err
		}
		if result.UpsertCount != int64(n) {
			return fmt.Errorf("incomplete availability update")
		}
		keys = keys[n:]
	}
	return nil
}
func (e *milvusEngine) DeleteChunks(context.Context, map[string]interface{}, string, string) (int64, error) {
	return 0, fmt.Errorf("milvus chunk deletion is not implemented")
}
func (e *milvusEngine) DropChunkStore(context.Context, string, string) error {
	return fmt.Errorf("milvus chunk store deletion is not implemented")
}
func (e *milvusEngine) ChunkStoreExists(ctx context.Context, base, dataset string) (bool, error) {
	if base == "" || dataset == "" {
		return false, fmt.Errorf("base name and dataset are required")
	}
	return e.client.HasCollection(ctx, milvusclient.NewHasCollectionOption(base+"_"+dataset))
}
func (e *milvusEngine) CreateMetadataStore(context.Context, string) error {
	return fmt.Errorf("milvus metadata stores are not implemented")
}
func (e *milvusEngine) InsertMetadata(context.Context, []map[string]interface{}, string) ([]string, error) {
	return nil, fmt.Errorf("milvus metadata inserts are not implemented")
}
func (e *milvusEngine) UpdateMetadata(context.Context, string, string, map[string]interface{}, string) error {
	return fmt.Errorf("milvus metadata updates are not implemented")
}
func (e *milvusEngine) PatchMetadata(context.Context, string, string, map[string]any, []string, string) error {
	return fmt.Errorf("milvus metadata patches are not implemented")
}
func (e *milvusEngine) DeleteMetadata(context.Context, map[string]interface{}, string) (int64, error) {
	return 0, fmt.Errorf("milvus metadata deletion is not implemented")
}
func (e *milvusEngine) DeleteMetadataKeys(context.Context, string, string, []string, string) error {
	return fmt.Errorf("milvus metadata key deletion is not implemented")
}
func (e *milvusEngine) DropMetadataStore(context.Context, string) error {
	return fmt.Errorf("milvus metadata store deletion is not implemented")
}
func (e *milvusEngine) MetadataStoreExists(context.Context, string) (bool, error) {
	return false, fmt.Errorf("milvus metadata stores are not implemented")
}
