package checkpoint_test

import (
	"encoding/json"
	"math"
	"testing"

	"multirag/internal/harness/graph/channels"
	"multirag/internal/harness/graph/checkpoint"
)

func TestMemorySaverPreservesLargeInteger(t *testing.T) {
	checkIntegerPrecision(t, checkpoint.NewMemorySaver())
}

func checkIntegerPrecision(t *testing.T, saver checkpoint.BaseCheckpointer) {
	t.Helper()
	config := map[string]interface{}{"thread_id": "precision:counter"}
	for _, want := range []interface{}{int64(9007199254740993), int64(-9007199254740993), int64(1000000000000000100), int64(math.MaxInt64), uint64(math.MaxUint64)} {
		if err := saver.Put(t.Context(), config, map[string]interface{}{
			"counter": want, "small": 42, "ratio": 0.25, "large_float": float64(1 << 54),
		}); err != nil {
			t.Fatal(err)
		}
		saved, err := saver.Get(t.Context(), config)
		if err != nil {
			t.Fatal(err)
		}
		if saved["small"] != float64(42) || saved["ratio"] != 0.25 || saved["large_float"] != float64(1<<54) {
			t.Fatalf("ordinary numeric values changed: %#v", saved)
		}
		if _, ok := saved["counter"].(json.Number); !ok {
			t.Fatalf("expected exact JSON number, got %T", saved["counter"])
		}
		original, err := json.Marshal(want)
		if err != nil {
			t.Fatal(err)
		}
		encoded, err := json.Marshal(saved["counter"])
		if err != nil || string(encoded) != string(original) {
			t.Fatalf("saved counter = %s, want %s (%v)", encoded, original, err)
		}
		registry := channels.NewRegistry()
		registry.Register("counter", channels.NewBinaryOperatorAggregate(want, nil))
		if err := registry.RestoreFromCheckpoint(map[string]interface{}{"counter": saved["counter"]}); err != nil {
			t.Fatal(err)
		}
		values, err := registry.GetValues()
		if err != nil || values["counter"] != want {
			t.Fatalf("restored counter = %v (%T), want %v (%T): %v", values["counter"], values["counter"], want, want, err)
		}
	}
}
