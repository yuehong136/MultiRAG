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

package audio

import (
	"context"
	"fmt"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"multirag/internal/agent/runtime"
	"multirag/internal/engine/redis"
	serverconfig "multirag/internal/server/config"
)

func TestBuildTTSCacheKey(t *testing.T) {
	t.Run("stable for same input", func(t *testing.T) {
		a := buildTTSCacheKey("tenant-1", SynthesizeRequest{
			Engine: "speech@instance@provider", Text: "hello world", Voice: "alloy", Lang: "en",
		})
		b := buildTTSCacheKey("tenant-1", SynthesizeRequest{
			Engine: "speech@instance@provider", Text: "hello world", Voice: "alloy", Lang: "en",
		})
		if a != b {
			t.Fatalf("expected stable key, got %q vs %q", a, b)
		}
		if !strings.HasPrefix(a, "agent:tts:v2:") {
			t.Fatalf("unexpected prefix: %q", a)
		}
		if len(a) != len("agent:tts:v2:")+64 {
			t.Fatalf("expected sha256 hex digest, got key length %d", len(a))
		}
	})
	t.Run("different voice gives different key", func(t *testing.T) {
		a := buildTTSCacheKey("t", SynthesizeRequest{Engine: EngineCustom, Text: "hi", Voice: "alloy"})
		b := buildTTSCacheKey("t", SynthesizeRequest{Engine: EngineCustom, Text: "hi", Voice: "echo"})
		if a == b {
			t.Fatal("expected different keys for different voices")
		}
	})
	t.Run("different tenant gives different key", func(t *testing.T) {
		a := buildTTSCacheKey("t1", SynthesizeRequest{Engine: EngineCustom, Text: "hi"})
		b := buildTTSCacheKey("t2", SynthesizeRequest{Engine: EngineCustom, Text: "hi"})
		if a == b {
			t.Fatal("expected different keys for different tenants")
		}
	})
	t.Run("empty tenant returns empty key", func(t *testing.T) {
		if k := buildTTSCacheKey("", SynthesizeRequest{Engine: EngineCustom, Text: "hi"}); k != "" {
			t.Fatalf("expected empty key for empty tenant, got %q", k)
		}
	})
	t.Run("empty text returns empty key", func(t *testing.T) {
		if k := buildTTSCacheKey("t", SynthesizeRequest{}); k != "" {
			t.Fatalf("expected empty key for empty text, got %q", k)
		}
	})
}

// TestTTSCacheTTL pins the default + env override. Python default
// is 7 * 24 * 60 * 60 = 604800 seconds; Go side mirrors.
func TestTTSCacheTTL(t *testing.T) {
	// Default: 7 days.
	t.Setenv("MULTIRAG_TTS_CACHE_TTL_SECONDS", "")
	if got := ttsCacheTTL(); got != 7*24*time.Hour {
		t.Fatalf("default TTL: got %v, want 7d", got)
	}
	// Env override.
	t.Setenv("MULTIRAG_TTS_CACHE_TTL_SECONDS", "3600")
	if got := ttsCacheTTL(); got != time.Hour {
		t.Fatalf("override TTL: got %v, want 1h", got)
	}
	// Invalid env falls back to default.
	t.Setenv("MULTIRAG_TTS_CACHE_TTL_SECONDS", "not-a-number")
	if got := ttsCacheTTL(); got != 7*24*time.Hour {
		t.Fatalf("invalid env: got %v, want default 7d", got)
	}
	// Zero / negative falls back to default.
	t.Setenv("MULTIRAG_TTS_CACHE_TTL_SECONDS", "0")
	if got := ttsCacheTTL(); got != 7*24*time.Hour {
		t.Fatalf("zero env: got %v, want default 7d", got)
	}
}

// TestSetModelProviderSynthesizer_NilRevertsToStub ensures the
// nil-arg path reverts to the default stub (which returns
// ErrTTSEngineNotConfigured for empty engine).
func TestSetModelProviderSynthesizer_NilRevertsToStub(t *testing.T) {
	SetModelProviderSynthesizer(nil)
	defer SetSynthesizer(stubSynthesizer{})
	synth := GetSynthesizer()
	if _, ok := synth.(stubSynthesizer); !ok {
		t.Fatalf("expected stubSynthesizer, got %T", synth)
	}
}

func TestModelProviderSynthesizerPartitionsCacheAndPreservesFormat(t *testing.T) {
	store := miniredis.RunT(t)
	port, err := strconv.Atoi(store.Port())
	if err != nil {
		t.Fatal(err)
	}
	if err := redis.InitWithConfig(t.Context(), serverconfig.RedisConfig{Host: store.Host(), Port: port}); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := redis.Close(); err != nil {
			t.Error(err)
		}
	})
	calls := 0
	SetModelProviderSynthesizer(func(_ context.Context, req ModelProviderRequest) (*SynthesizeResponse, error) {
		calls++
		return &SynthesizeResponse{Audio: []byte(fmt.Sprintf("%s/%s", req.TenantID, req.ModelName)), MediaType: "audio/wav"}, nil
	})
	t.Cleanup(func() { SetModelProviderSynthesizer(nil) })
	ctxFor := func(actor string) context.Context {
		state := runtime.NewCanvasState("test", "test")
		state.SetSys("user_id", actor)
		return runtime.WithState(context.Background(), state)
	}
	for _, tc := range []struct {
		actor string
		model Engine
		total int
	}{
		{"a", "12", 1}, {"a", "12", 1}, {"a", "34", 2}, {"b", "12", 3}, {"a", EngineGTTS, 4}, {"a", EngineGTTS, 5},
	} {
		got, err := GetSynthesizer().Synthesize(ctxFor(tc.actor), SynthesizeRequest{Engine: tc.model, Text: "hello"})
		if err != nil || got == nil || got.MediaType != "audio/wav" || string(got.Audio) != fmt.Sprintf("%s/%s", tc.actor, tc.model) || calls != tc.total {
			t.Fatalf("actor %q model %q = %#v, %v, calls %d", tc.actor, tc.model, got, err, calls)
		}
	}
}
