package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestMinerUTaskLifecycle(t *testing.T) {
	key, name := "controlled-key", "vlm"
	state := "pending"
	srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+key {
			t.Error("wrong authentication")
		}
		switch r.URL.Path {
		case "/api/v4/extract/task":
			if r.Method == http.MethodGet && r.ContentLength == 0 {
				w.WriteHeader(http.StatusNotFound)
				return
			}
			var body map[string]any
			if r.Method != http.MethodPost || json.NewDecoder(r.Body).Decode(&body) != nil || body["url"] != "https://files.invalid/document.pdf" || body["model_version"] != name {
				t.Error("incorrect URL submission", body)
			}
			fmt.Fprint(w, `{"code":0,"data":{"task_id":"job-1"}}`)
		case "/api/v4/extract/task/job-1":
			if r.Method != http.MethodGet || r.ContentLength != 0 {
				t.Error("task query must be bodyless GET")
			}
			fmt.Fprintf(w, `{"code":0,"data":{"task_id":"job-1","state":%q,"full_zip_url":"https://files.invalid/result.zip"}}`, state)
		default:
			t.Error("unexpected path", r.URL.Path)
			w.WriteHeader(404)
		}
	}))
	defer srv.Close()
	driver, err := NewModelFactory().CreateModelDriver("MinerU", map[string]string{"default": srv.URL}, URLSuffix{DocumentParse: "api/v4/extract/task"})
	if err != nil || driver.Name() != "mineru" {
		t.Fatal(driver, err)
	}
	m := driver.(*MinerUModel)
	empty := ""
	api := &APIConfig{APIKey: &key, Region: &empty}
	task, err := m.ParseFile(t.Context(), &name, nil, "https://files.invalid/document.pdf", api, nil)
	if err != nil || task.TaskID != "job-1" || task.Status != "pending" || len(task.Segments) != 0 {
		t.Fatal(task, err)
	}
	for _, next := range []struct{ state, status string }{{"pending", "pending"}, {"running", "running"}, {"converting", "processing"}, {"done", "success"}} {
		state = next.state
		task, err := m.ShowTask(t.Context(), "job-1", api)
		if err != nil || task.Status != next.status {
			t.Fatal(task, err)
		}
		if task.Status == "success" {
			if len(task.Segments) != 1 || task.Segments[0].Index != 0 || task.Segments[0].Content != "https://files.invalid/result.zip" {
				t.Fatal("artifact URL lost", task)
			}
		} else if len(task.Segments) != 0 {
			t.Fatal("unfinished task has parsed output", task)
		}
	}
	if _, err := m.ListTasks(t.Context(), api); !errors.Is(err, ErrUnsupportedCapability) {
		t.Fatal("task listing must be unsupported", err)
	}
	if err := m.CheckConnection(t.Context(), api); err != nil {
		t.Fatal("bodyless connection probe failed", err)
	}
}

func TestMinerURejectsMalformedTasks(t *testing.T) {
	key, name := "controlled-key", "vlm"
	for _, tc := range []struct {
		name, response string
		query          bool
	}{
		{"missing-code", `{"data":{"task_id":"job-1"}}`, false},
		{"null-code", `{"code":null,"data":{"task_id":"job-1"}}`, false},
		{"bad-code", `{"code":1,"msg":"private-provider-body"}`, false},
		{"missing-id", `{"code":0,"data":{}}`, false},
		{"unsafe-id", `{"code":0,"data":{"task_id":"../secret"}}`, false},
		{"error-envelope", `{"code":0,"error":"private-provider-body","data":{"task_id":"job-1"}}`, false},
		{"trailing-json", `{"code":0,"data":{"task_id":"job-1"}} {}`, false},
		{"query-missing-code", `{"data":{"task_id":"job-1","state":"pending"}}`, true},
		{"query-missing-id", `{"code":0,"data":{"state":"pending"}}`, true},
		{"query-wrong-id", `{"code":0,"data":{"task_id":"other","state":"pending"}}`, true},
		{"query-unknown-state", `{"code":0,"data":{"task_id":"job-1","state":"new"}}`, true},
		{"query-failed", `{"code":0,"data":{"task_id":"job-1","state":"failed","err_msg":"private-provider-body"}}`, true},
		{"query-empty-artifact", `{"code":0,"data":{"task_id":"job-1","state":"done"}}`, true},
		{"query-invalid-artifact", `{"code":0,"data":{"task_id":"job-1","state":"done","full_zip_url":"file:///private"}}`, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, tc.response) }))
			defer srv.Close()
			m := NewMinerUModel(map[string]string{"default": srv.URL}, URLSuffix{DocumentParse: "task"})
			var err error
			if tc.query {
				_, err = m.ShowTask(t.Context(), "job-1", &APIConfig{APIKey: &key})
			} else {
				_, err = m.ParseFile(t.Context(), &name, nil, "https://files.invalid/doc.pdf", &APIConfig{APIKey: &key}, nil)
			}
			if err == nil || strings.Contains(err.Error(), "private-provider-body") {
				t.Fatal("invalid task accepted or provider body leaked", err)
			}
		})
	}
}

func TestMinerURejectsInputBeforeHTTP(t *testing.T) {
	var calls atomic.Int64
	srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { calls.Add(1) }))
	defer srv.Close()
	m := NewMinerUModel(map[string]string{"default": srv.URL}, URLSuffix{DocumentParse: "task"})
	key, name, blank := "key", "vlm", " "
	api := &APIConfig{APIKey: &key}
	for _, input := range []struct {
		name    *string
		content []byte
		url     string
		api     *APIConfig
	}{
		{nil, nil, "https://files.invalid/doc.pdf", api},
		{&blank, nil, "https://files.invalid/doc.pdf", api},
		{&name, []byte("local file"), "", api},
		{&name, []byte("local file"), "https://files.invalid/doc.pdf", api},
		{&name, nil, "file:///private", api},
		{&name, nil, "https://files.invalid/doc.pdf", nil},
		{&name, nil, "https://files.invalid/doc.pdf", &APIConfig{APIKey: &blank}},
	} {
		if _, err := m.ParseFile(t.Context(), input.name, input.content, input.url, input.api, nil); err == nil {
			t.Fatal("invalid submission accepted")
		}
	}
	if _, err := m.ShowTask(t.Context(), "../secret", api); err == nil {
		t.Fatal("unsafe task ID accepted")
	}
	if calls.Load() != 0 {
		t.Fatal("invalid request reached provider")
	}
}

func TestMinerUCancellationAndHTTPFailure(t *testing.T) {
	key, name := "private-key", "vlm"
	srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/wait/job-1" {
			<-r.Context().Done()
			return
		}
		w.WriteHeader(502)
		fmt.Fprint(w, "private-provider-body-"+key)
	}))
	defer srv.Close()
	m := NewMinerUModel(map[string]string{"default": srv.URL}, URLSuffix{DocumentParse: "fail"})
	if _, err := m.ParseFile(t.Context(), &name, nil, "https://files.invalid/doc.pdf", &APIConfig{APIKey: &key}, nil); err == nil || strings.Contains(err.Error(), key) || strings.Contains(err.Error(), "private-provider-body") {
		t.Fatal("HTTP failure lost or leaked", err)
	}
	m.URLSuffix.DocumentParse = "wait"
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Millisecond)
	defer cancel()
	if _, err := m.ShowTask(ctx, "job-1", &APIConfig{APIKey: &key, Context: ctx}); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal("deadline lost", err)
	}
}

func TestMinerUConnectionProbe(t *testing.T) {
	key := " private-mineru-key "
	var calls atomic.Int32
	var status atomic.Int32
	srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Method != http.MethodGet || r.RequestURI != "/tenant/api/v4/extract/task" || r.ContentLength != 0 || r.Header.Get("Authorization") != "Bearer private-mineru-key" {
			t.Error("unexpected MinerU connection request")
		}
		if status.Load() == 307 {
			w.Header().Set("Location", "/unexpected")
		}
		w.WriteHeader(int(status.Load()))
		fmt.Fprint(w, strings.Repeat("private response", 8192))
	}))
	defer srv.Close()
	m := NewMinerUModel(map[string]string{"default": srv.URL + "/tenant/"}, URLSuffix{DocumentParse: "api/v4/extract/task"})
	api := &APIConfig{APIKey: &key}
	for i, code := range []int32{200, 204, 404, 400, 401, 403, 429, 500, 307} {
		status.Store(code)
		err := m.CheckConnection(t.Context(), api)
		if (err == nil) != (code == 200 || code == 204 || code == 404) || calls.Load() != int32(i+1) || err != nil && (strings.Contains(err.Error(), "private") || strings.Contains(err.Error(), srv.URL)) {
			t.Fatalf("probe code=%d returned %v calls=%d", code, err, calls.Load())
		}
	}
	before := calls.Load()
	empty := " "
	for _, invalid := range []*APIConfig{nil, {}, {APIKey: &empty}} {
		if err := m.CheckConnection(t.Context(), invalid); err == nil {
			t.Fatal("missing key accepted")
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if err := m.CheckConnection(ctx, api); !errors.Is(err, context.Canceled) || calls.Load() != before {
		t.Fatal("cancelled or invalid request sent", err)
	}
}
