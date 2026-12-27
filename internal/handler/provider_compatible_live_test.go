package handler_test

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"multirag/internal/testsupport"
)

// Exercise the production router and JWT middleware on the same database as
// the stored-inventory checks. A draft may neither read nor mutate saved keys.
func exerciseCompatibleProvider(t *testing.T, j *testsupport.CaseJournal, api string, tokens map[string]string, snapshot func() string) {
	t.Helper()
	before := snapshot()
	var calls, inventories atomic.Int32
	upstream := discoveryMetadataServer(t, j, "compatible-local", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Header.Get("Authorization") != "Bearer secret-fixture" || r.URL.RawQuery != "" {
			t.Error("unexpected discovery authentication")
		}
		switch r.URL.Path {
		case "/gateway/v1/models":
			inventories.Add(1)
			if r.Method != http.MethodGet {
				t.Error("inventory must use GET")
			}
			fmt.Fprint(w, `{"data":[{"id":"whisper"},{"id":"vision-vl","max_tokens":0},{"id":"tts-CosyVoice"},{"id":"bge-reranker"},{"id":"ocr"}]}`)
		case "/gateway/v1/audio/transcriptions":
			f, h, err := r.FormFile("file")
			if err != nil {
				t.Error(err)
				return
			}
			defer f.Close()
			recording, _ := io.ReadAll(f)
			if h.Filename != "audio.wav" || !bytes.HasPrefix(recording, []byte("RIFF")) || r.FormValue("model") != "whisper" {
				t.Error("invalid ASR probe")
			}
			fmt.Fprint(w, `{"text":"ok"}`)
		case "/gateway/v1/audio/speech":
			var input map[string]any
			if json.NewDecoder(r.Body).Decode(&input) != nil || input["model"] != "tts-CosyVoice" || input["voice"] != "tts-CosyVoice:anna" || input["stream"] != false {
				t.Error("invalid TTS probe")
			}
			w.Header().Set("Content-Type", "audio/mpeg")
			fmt.Fprint(w, "ID3sample")
		case "/gateway/v1/chat/completions":
			var input map[string]any
			if json.NewDecoder(r.Body).Decode(&input) != nil || input["model"] != "whisper" {
				t.Error("explicit chat selection lost")
			}
			fmt.Fprint(w, `{"choices":[{"message":{"content":"ok"}}]}`)
		case "/failed/v1/models":
			http.Error(w, "sensitive-provider-detail", http.StatusBadGateway)
		default:
			t.Error("unexpected API", r.URL.Path)
			w.WriteHeader(404)
		}
	}))
	request := func(user, path string, body any, pass bool) map[string]any {
		t.Helper()
		raw, _ := json.Marshal(body)
		req, err := http.NewRequestWithContext(t.Context(), http.MethodPost, api+"/api/v1/providers/OpenAI-API-Compatible"+path, bytes.NewReader(raw))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		if user != "" {
			req.Header.Set("Authorization", "Bearer "+tokens[user])
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		result, err := io.ReadAll(resp.Body)
		var data struct {
			Code int            `json:"code"`
			Data map[string]any `json:"data"`
		}
		if err != nil || bytes.Contains(result, []byte("secret-fixture")) || bytes.Contains(result, []byte("sensitive-provider-detail")) {
			t.Fatal("discovery exposed credentials or provider reply")
		}
		if user == "" {
			if resp.StatusCode != http.StatusUnauthorized {
				t.Fatalf("anonymous HTTP status %d", resp.StatusCode)
			}
		} else {
			if json.Unmarshal(result, &data) != nil || (data.Code == 0) != pass {
				t.Fatalf("%s status=%d code=%d", path, resp.StatusCode, data.Code)
			}
			if strings.HasPrefix(path, "/models/discovery") && resp.Header.Get("Cache-Control") != "no-store" {
				t.Error("cacheable discovery response")
			}
		}
		if snapshot() != before {
			t.Fatal("draft discovery or verification mutated SQL")
		}
		return data.Data
	}
	const list = "/models/discovery"
	base := upstream.URL + "/gateway"
	draft := map[string]any{"api_key": "secret-fixture", "base_url": base}
	for _, user := range []string{"", "member"} {
		request(user, list, draft, false)
	}
	for _, bad := range []string{"?page=0", "?page_size=101", "?page=2&page=1", "?api_key=forbidden"} {
		request("owner", list+bad, draft, false)
	}
	for _, bad := range []map[string]any{
		{"api_key": false, "base_url": base}, {"region": "alternate", "base_url": base}, {"unexpected": true, "base_url": base}, {"base_url": base, "api_key": nil}, {"base_url": base + "?api_key=secret-fixture"}, {"base_url": base + "/../other"}, {"base_url": "http://service.invalid", "api_key": "secret-fixture"}, {"base_url": base, "api_key": `{"api_key":"key","extra":"unknown"}`},
	} {
		request("owner", list, bad, false)
	}
	if calls.Load() != 0 {
		t.Fatal("invalid requests reached provider")
	}
	page := request("owner", list+"?page=2&page_size=2", map[string]any{"api_key": `{"api_key":"secret-fixture","is_tools":false}`, "base_url": base + "/v1/"}, true)
	rows := page["items"].([]any)
	if len(rows) != 2 || page["total"] != float64(4) || page["page"] != float64(2) || page["page_size"] != float64(2) {
		t.Fatal("pagination", page)
	}
	row := rows[0].(map[string]any)
	if row["model_name"] != "vision-vl" || row["display_name"] != "vision-vl" || row["max_tokens"] != float64(0) || row["source"] != "remote" || row["is_tools"] != false || len(row["features"].([]any)) != 0 || fmt.Sprint(row["model_types"]) != "[chat image2text]" {
		t.Fatal("projection", row)
	}
	if result := request("owner", list, draft, true); result["page_size"] != float64(100) || len(result["items"].([]any)) != 4 {
		t.Fatal("implicit page")
	}
	request("owner", list, map[string]any{"api_key": "secret-fixture", "base_url": upstream.URL + "/failed"}, false)
	request("owner", "/connection?connection_only=true", draft, true)
	if inventories.Load() != 3 || calls.Load() != 4 {
		t.Fatal("connection-only invoked a billed model")
	}
	draft["model_info"] = []map[string]any{{"model_name": "whisper"}, {"model_name": "tts-CosyVoice"}}
	probe := request("owner", "/connection", draft, true)
	if len(probe["results"].([]any)) != 2 {
		t.Fatal("missing verification result")
	}
	for _, row := range probe["results"].([]any) {
		if row.(map[string]any)["verified"] != true {
			t.Fatal(row)
		}
	}
	delete(draft, "model_info")
	draft["custom_model"] = map[string]any{"model_name": "whisper", "model_types": []string{"chat"}, "max_tokens": 0, "is_tools": false}
	request("owner", "/connection", draft, true)
	if inventories.Load() != 3 || calls.Load() != 7 {
		t.Fatal("verification must use only the selected models")
	}
	j.Event("compatible-declarations", map[string]any{"calls": calls.Load(), "inventory": inventories.Load(), "sqlUnchanged": snapshot() == before})
}
