package service

import "testing"

func TestDatasetUpdateExtensionPrecedence(t *testing.T) {
	zero := float64(0)
	got, err := normalizeDatasetUpdateExt(UpdateDatasetRequest{VectorSimilarityWeight: &zero, Ext: map[string]any{"vector_similarity_weight": 0.7, "similarity_threshold": 0.2}})
	if err != nil || got.VectorSimilarityWeight == nil || *got.VectorSimilarityWeight != 0 || got.SimilarityThreshold == nil || *got.SimilarityThreshold != 0.2 {
		t.Fatal(got, err)
	}
}
func TestDatasetUpdateParentChildConfig(t *testing.T) {
	config := normalizeDatasetUpdateParserConfig(map[string]any{"parent_child": map[string]any{"use_parent_child": true}, "ext": map[string]any{"delimiter": "abc"}})
	if config["children_delimiter"] != "\n" || config["enable_children"] != true || config["delimiter"] != "abc" || config["ext"] != nil {
		t.Fatal(config)
	}
	disabled := normalizeDatasetUpdateParserConfig(map[string]any{"parent_child": map[string]any{"use_parent_child": false}})
	if disabled["enable_children"] != false || disabled["children_delimiter"] != "" || len(disabled["parent_child"].(map[string]any)) != 0 {
		t.Fatal(disabled)
	}
}
