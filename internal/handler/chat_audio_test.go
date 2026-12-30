package handler_test

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/handler"
	"multirag/internal/router"
	"multirag/internal/server"
	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/utility"
)

type audioSelection struct {
	driver models.ModelDriver
	calls  int
}

func (s *audioSelection) DefaultAudioModel(ctx context.Context, user string, typ entity.ModelType) (models.ModelDriver, string, *models.APIConfig, error) {
	s.calls++
	if user != "owner" || typ != entity.ModelTypeSpeech2Text && typ != entity.ModelTypeTTS {
		return nil, "", nil, fmt.Errorf("denied")
	}
	return s.driver, "voice", &models.APIConfig{Context: ctx}, nil
}

type singleShotAudio struct {
	*models.DummyModel
}

func (s *singleShotAudio) TranscribeAudio(ctx context.Context, _ *string, data []byte, _ *models.APIConfig, cfg *models.ASRConfig, _ *common.ModelUsage) (*models.ASRResponse, error) {
	if err := models.ValidateASRConfig(cfg); err != nil {
		return nil, err
	}
	text := cfg.Format + ":" + string(data)
	return &models.ASRResponse{Text: &text}, nil
}

func audioRequest(t *testing.T, url string, field string, name string, data string) *http.Request {
	t.Helper()
	var body bytes.Buffer
	form := multipart.NewWriter(&body)
	if field != "" {
		if err := form.WriteField("stream", field); err != nil {
			t.Fatal(err)
		}
	}
	if name != "" {
		file, err := form.CreateFormFile("file", name)
		if err != nil {
			t.Fatal(err)
		}
		if _, err = io.WriteString(file, data); err != nil {
			t.Fatal(err)
		}
	}
	if err := form.Close(); err != nil {
		t.Fatal(err)
	}
	req, err := http.NewRequest("POST", url, &body)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", form.FormDataContentType())
	return req
}

func TestChatAudioPreflightAndFallback(t *testing.T) {
	h := handler.NewChatHandler(nil, nil)
	sel := &audioSelection{driver: &singleShotAudio{}}
	h.SetAudioModels(sel)
	r := gin.New()
	r.Use(func(c *gin.Context) {
		if id := c.GetHeader("X-Fixture"); id != "" {
			c.Set("user", &entity.User{ID: id})
		}
	})
	const path = "/chat/audio/transcription"
	r.POST(path, h.ChatAudioTranscription)
	r.POST("/chat/audio/speech", h.ChatAudioSpeech)
	for _, item := range []struct {
		req  *http.Request
		user string
		code common.ErrorCode
	}{
		{audioRequest(t, path, "", "denied.webm", "data"), "", common.CodeUnauthorized},
		{audioRequest(t, path, "", "", ""), "owner", common.CodeBadRequest},
		{audioRequest(t, path, "", "empty.opus", ""), "owner", common.CodeBadRequest},
		{audioRequest(t, path, "", "bad.exe", "data"), "owner", common.CodeBadRequest},
		{audioRequest(t, path+"?stream=false", "true", "valid.mp3", "data"), "owner", common.CodeBadRequest},
		{audioRequest(t, path, "", "too-big.wav", strings.Repeat("x", models.MaxMediaBytes+1)), "owner", common.CodeBadRequest},
		{httptest.NewRequest("POST", "/chat/audio/speech", strings.NewReader(`{"text":" "}`)), "owner", common.CodeBadRequest},
		{httptest.NewRequest("POST", "/chat/audio/speech", strings.NewReader(`{"text":"ok"}{}`)), "owner", common.CodeBadRequest},
		{httptest.NewRequest("POST", "/chat/audio/speech", strings.NewReader(`{"text":"`+strings.Repeat("x", 1<<20)+`"}`)), "owner", common.CodeBadRequest},
	} {
		item.req.Header.Set("X-Fixture", item.user)
		w := httptest.NewRecorder()
		r.ServeHTTP(w, item.req)
		var result map[string]any
		if json.Unmarshal(w.Body.Bytes(), &result) != nil || result["code"] != float64(item.code) || sel.calls != 0 {
			t.Fatal("preflight called model or returned wrong code", result, sel.calls)
		}
	}
	for _, ext := range []string{"wav", "mp3", "m4a", "webm", "aac", "flac", "ogg", "opus", "wma"} {
		req := audioRequest(t, path, "true", "recording."+strings.ToUpper(ext), "recording")
		req.Header.Set("X-Fixture", "owner")
		w := httptest.NewRecorder()
		r.ServeHTTP(w, req)
		body := w.Body.String()
		if !strings.Contains(body, ext+":recording") || strings.Count(body, `"event":"done"`) != 1 || strings.Count(body, "data: ") != 2 {
			t.Fatal("single shot ASR fallback lost format or terminal", body)
		}
	}
	if models.ValidateASRConfig(&models.ASRConfig{Format: "webm"}) == nil {
		t.Fatal("explicit ASR options must retain their contract")
	}
}

// The provider runs on loopback. The router, JWT, model resolution and both
// OpenAI audio drivers use production code against an isolated database.
func TestChatAudioLiveHTTPAndSQL(t *testing.T) {
	config := os.Getenv("MULTIRAG_CHAT_AUDIO_CONFIG")
	if config == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned chat audio database required")
		}
		t.Skip("requires private chat audio database")
	}
	recordOwnedOptInTestBinary(t)
	t.Chdir(filepath.Join("..", ".."))
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	if server.Init(config) != nil || !strings.HasPrefix(server.GetConfig().Database().Database, "multirag_chat_audio_") || server.GetConfig().Database().Host != "127.0.0.1" {
		t.Fatal("invalid private chat audio config")
	}
	if err := dao.InitDB(t.Context(), true); err != nil {
		t.Fatal(err)
	}
	pool, err := dao.DB.DB()
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	dsn, err := dao.PostgresDSN(server.GetConfig().Database())
	if err != nil {
		t.Fatal(err)
	}
	readback, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal("open readback")
	}
	defer readback.Close()
	if err := server.InitVariables(t.Context(), nil); err != nil {
		t.Fatal(err)
	}
	local.InitAdminStatus(0, "owned chat audio acceptance")
	sample, err := base64.StdEncoding.DecodeString("UklGRi4AAABXQVZFZm10IBAAAAABAAEAwF0AAIC7AAACABAAZGF0YQoAAAAAAAAAAAAAAAAA")
	if err != nil {
		t.Fatal(err)
	}
	var calls atomic.Int32
	provider := newOwnedOptInHTTPServer(t, "chat-audio-provider", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.URL.Path == "/audio.wav" {
			if r.Method != "GET" || r.Header.Get("Authorization") != "" {
				t.Error("unexpected download identity")
			}
			w.Header().Set("Content-Type", "audio/wav")
			w.Write(sample)
			return
		}
		if r.Header.Get("Authorization") != "Bearer fixture-audio" || r.Method != "POST" {
			t.Error("incorrect provider credentials")
		}
		switch r.URL.Path {
		case "/office/api/v1/services/aigc/multimodal-generation/generation":
			var payload struct {
				Model string
				Input map[string]string
			}
			if json.NewDecoder(r.Body).Decode(&payload) != nil || payload.Model != "qwen3-tts-flash" || payload.Input["voice"] != "Cherry" || payload.Input["language_type"] != "English" || payload.Input["text"] != "Welcome" {
				t.Error("native settings lost")
			}
			fmt.Fprintf(w, `{"output":{"audio":{"url":"http://%s/audio.wav"}}}`, r.Host)
		case "/v1/audio/speech":
			var p map[string]any
			if json.NewDecoder(r.Body).Decode(&p) != nil || p["model"] != "tts-1" || p["response_format"] != "mp3" || p["voice"] != "alloy" {
				t.Error("invalid speech request", p)
			}
			if p["input"] == "bad" {
				http.Error(w, "private provider failure", 502)
				return
			}
			w.Header().Set("Content-Type", "audio/mpeg")
			fmt.Fprintf(w, "mp3:%s|", p["input"])
		case "/v1/audio/transcriptions":
			f, header, err := r.FormFile("file")
			if err != nil {
				t.Error("missing forwarded file")
				w.WriteHeader(400)
				return
			}
			defer f.Close()
			audio, err := io.ReadAll(f)
			if err != nil || header.Filename != "audio.webm" || r.FormValue("model") != "whisper-1" {
				t.Error("incorrect audio or model")
			}
			if r.FormValue("stream") != "true" {
				if string(audio) != "recording" {
					t.Error("incorrect forwarded bytes")
				}
				fmt.Fprint(w, `{"text":"语音文字"}`)
				return
			}
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprint(w, "data: {\"type\":\"transcript.text.delta\",\"delta\":\"语音\"}\n\n")
			if string(audio) == "failed" {
				fmt.Fprint(w, "data: {\"type\":\"error\",\"error\":\"private failure\"}\n\n")
				return
			}
			fmt.Fprint(w, "data: {\"type\":\"transcript.text.delta\",\"delta\":\"文字\"}\n\ndata: [DONE]\n\n")
		default:
			t.Error("unexpected provider path", r.URL.Path)
			w.WriteHeader(404)
		}
	}))
	active := "1"
	asrID, ttsID := strings.Repeat("a", 32), strings.Repeat("b", 32)
	tokens := make(map[string]string)
	create := func(row any) {
		t.Helper()
		if err := dao.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, user := range []string{"owner", "other"} {
		tenantID := user + "-audio"
		create(&entity.User{ID: user, Email: user + "@audio.invalid", Nickname: user, Status: &active})
		// The other tenant references the same IDs. It must not inherit the credentials.
		create(&entity.Tenant{ID: tenantID, Status: &active, TenantASRID: &asrID, TenantTTSID: &ttsID})
		create(&entity.UserTenant{ID: user, UserID: user, TenantID: tenantID, InvitedBy: user, Role: "owner", Status: &active})
		tokens[user], err = utility.SignUserJWT(user, server.GetSecretKey())
		if err != nil {
			t.Fatal(err)
		}
	}
	create(&entity.TenantModelProvider{ID: "audio-provider", TenantID: "owner-audio", ProviderName: "OpenAI"})
	extra, _ := json.Marshal(map[string]string{"base_url": provider.URL + "/v1", "region": "default"})
	create(&entity.TenantModelInstance{ID: "audio-instance", ProviderID: "audio-provider", InstanceName: "private", APIKey: "fixture-audio", Extra: string(extra), Status: "active"})
	for _, row := range []struct {
		id, model, typ string
	}{
		{asrID, "whisper-1", "speech2text"},
		{ttsID, "tts-1", "tts"},
	} {
		info, _ := json.Marshal(map[string]any{"max_tokens": 0, "model_types": []string{row.typ}})
		create(&entity.TenantModel{ID: row.id, ProviderID: "audio-provider", InstanceID: "audio-instance", ModelName: row.model, ModelType: int(entity.ModelTypeFromString(row.typ)), Status: "active", Extra: string(info)})
	}
	gin.SetMode(gin.ReleaseMode)
	m := handler.NewChatHandler(nil, nil)
	modelsService := service.NewModelProviderService()
	for typ, expected := range map[entity.ModelType]string{entity.ModelTypeTTS: ttsID, entity.ModelTypeSpeech2Text: asrID} {
		_, _, binding, err := modelsService.DefaultAudioModel(t.Context(), "owner", typ)
		if err != nil || binding == nil || binding.RegisteredModelID != expected {
			t.Fatalf("registered %s default unresolved: %v", typ, err)
		}
	}
	m.SetAudioModels(modelsService)
	app := gin.New()
	r := router.NewRouter(handler.NewAuthHandler(), nil, nil, nil, nil, handler.NewSystemHandler(service.NewSystemService()), nil, nil, nil, m, nil, nil, nil, nil, nil, nil, nil, handler.NewProviderHandler(nil, modelsService), nil, nil, nil, nil)
	r.Setup(app)
	api := newOwnedOptInHTTPServer(t, "chat-audio-api", app)
	path := api.URL + "/api/v1/chat/audio/"
	call := func(req *http.Request, user string, want string) string {
		t.Helper()
		if user != "" {
			req.Header.Set("Authorization", "Bearer "+tokens[user])
		}
		resp, err := api.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		body, err := io.ReadAll(resp.Body)
		if err != nil || bytes.Contains(body, []byte("private")) || bytes.Contains(body, []byte("fixture-audio")) {
			t.Fatal("read failed or sensitive details exposed")
		}
		if want == "denied" {
			var result map[string]any
			if resp.StatusCode == 200 && (json.Unmarshal(body, &result) != nil || result["code"] == nil || result["code"] == float64(0)) || resp.StatusCode != 200 && resp.StatusCode != 401 && resp.StatusCode != 403 {
				t.Fatalf("expected rejection, got %d %s", resp.StatusCode, body)
			}
			return string(body)
		}
		if resp.StatusCode != 200 || !strings.HasPrefix(resp.Header.Get("Content-Type"), want) {
			t.Fatalf("expected %s, got status %d content-type %s body %s", want, resp.StatusCode, resp.Header.Get("Content-Type"), body)
		}
		if want != "application/json" && (resp.Header.Get("X-Accel-Buffering") != "no" || resp.Header.Get("Cache-Control") != "no-cache") {
			t.Error("stream buffering enabled")
		}
		return string(body)
	}
	speak := func(text string) *http.Request {
		t.Helper()
		payload, _ := json.Marshal(map[string]string{"text": text, "model": "untrusted"})
		req, err := http.NewRequest("POST", path+"speech", bytes.NewReader(payload))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		return req
	}
	transcribe := func(query, field, data string) *http.Request {
		return audioRequest(t, path+"transcription"+query, field, "voice.WEBM", data)
	}
	for _, id := range []string{"", "other"} {
		call(speak("denied"), id, "denied")
		call(transcribe("", "", "denied"), id, "denied")
	}
	if calls.Load() != 0 {
		t.Fatal("unauthorized request reached model")
	}
	if result := call(speak("bad。第一句！bad；第二句。bad"), "owner", "audio/mpeg"); result != "mp3:第一句|mp3:第二句|" {
		t.Fatal(result)
	}
	if result := call(speak("bad；bad"), "owner", "denied"); !strings.Contains(result, "produced no audio") {
		t.Fatal(result)
	}
	if result := call(transcribe("", "", "recording"), "owner", "application/json"); !strings.Contains(result, `"text":"语音文字"`) || !strings.Contains(result, `"code":0`) {
		t.Fatal(result)
	}
	for _, tc := range []struct {
		query, field, audio, terminal string
		count                         int
	}{
		{"", "true", "recording", `{"event":"done","text":"[DONE]"}`, 3},
		{"?stream=true", "", "recording", `{"event":"final","text":"语音文字"}`, 3},
		{"", "true", "failed", `{"event":"error","text":"Speech recognition failed"}`, 2},
	} {
		got := call(transcribe(tc.query, tc.field, tc.audio), "owner", "text/event-stream")
		if strings.Count(got, "data: ") != tc.count || !strings.Contains(got, `{"event":"partial","text":"语音"}`) || !strings.HasSuffix(got, tc.terminal+"\n\n") {
			t.Fatal("unexpected transcript events", got)
		}
	}
	before := calls.Load()
	if before != 11 {
		t.Fatalf("unexpected model calls: %d", before)
	}
	if _, err = readback.Exec("UPDATE tenant_model_instance SET status='disabled' WHERE id='audio-instance'"); err != nil {
		t.Fatal(err)
	}
	call(transcribe("", "", "recording"), "owner", "denied")
	call(speak("must not reach model"), "owner", "denied")
	var rows int
	if err = readback.QueryRow("SELECT count(*) FROM t_ai_tenants WHERE tenant_asr_id=$1 AND tenant_tts_id=$2", asrID, ttsID).Scan(&rows); err != nil || rows != 2 || calls.Load() != before {
		t.Fatal("binding changed or disabled model called", err, rows, calls.Load())
	}
	t.Log("11 authenticated provider calls, no tenant binding rewrites or unauthorized provider access")
	// The native provider endpoint can return WAV. The separate chat player
	// requests MP3 explicitly and must never send a WAV with an MP3 label.
	nativeID := strings.Repeat("c", 32)
	create(&entity.TenantModelProvider{ID: "native-provider", TenantID: "owner-audio", ProviderName: "Tongyi-Qianwen"})
	nativeExtra, _ := json.Marshal(map[string]string{"base_url": provider.URL + "/office/compatible-mode/v1", "region": "default"})
	create(&entity.TenantModelInstance{ID: "native-instance", ProviderID: "native-provider", InstanceName: "native", APIKey: "fixture-audio", Extra: string(nativeExtra), Status: "active"})
	create(&entity.TenantModel{ID: nativeID, ProviderID: "native-provider", InstanceID: "native-instance", ModelName: "qwen3-tts-flash", ModelType: int(entity.ModelTypeTTS), Status: "active", Extra: `{"max_tokens":0,"model_types":["tts"]}`})
	nativeSpeech := func(stream bool) *http.Request {
		raw, _ := json.Marshal(map[string]any{"model_id": nativeID, "text": "Welcome", "stream": stream, "tts_config": map[string]any{"params": map[string]string{"language_type": "English"}}})
		req, err := http.NewRequestWithContext(t.Context(), http.MethodPost, api.URL+"/api/v1/audio/speech", bytes.NewReader(raw))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		return req
	}
	call(nativeSpeech(false), "other", "denied")
	if calls.Load() != before {
		t.Fatal("another tenant reached native synthesis")
	}
	encoded := base64.StdEncoding.EncodeToString(sample)
	for _, stream := range []bool{false, true} {
		want := "application/json"
		if stream {
			want = "text/event-stream"
		}
		result := call(nativeSpeech(stream), "owner", want)
		if strings.Count(result, encoded) != 1 || !strings.Contains(result, `"format":"wav"`) || stream && (!strings.Contains(result, "event: done") || strings.Count(result, "event: message") != 1) {
			t.Fatalf("native speech: %s", result)
		}
	}
	if _, err = readback.Exec("UPDATE t_ai_tenants SET tenant_tts_id=$1 WHERE id='owner-audio'", nativeID); err != nil {
		t.Fatal(err)
	}
	driver, name, binding, err := modelsService.DefaultAudioModel(t.Context(), "owner", entity.ModelTypeTTS)
	if _, ok := driver.(*models.AliyunModel); err != nil || !ok || name != "qwen3-tts-flash" || binding.RegisteredModelID != nativeID {
		t.Fatalf("native model not selected: %T %q %v", driver, name, err)
	}
	call(speak("unsupported format"), "owner", "denied")
	if calls.Load() != before+4 {
		t.Fatal("expected only two native synthesis calls and two audio downloads", calls.Load())
	}
	if err = readback.QueryRow("SELECT count(*) FROM t_ai_tenants WHERE tenant_tts_id=$1", nativeID).Scan(&rows); err != nil || rows != 1 {
		t.Fatal("speech binding changed")
	}
}
