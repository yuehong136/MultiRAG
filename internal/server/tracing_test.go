package server

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/trace"
	collector "go.opentelemetry.io/proto/otlp/collector/trace/v1"
	tracepb "go.opentelemetry.io/proto/otlp/trace/v1"
	"google.golang.org/protobuf/proto"

	serverconfig "multirag/internal/server/config"
)

func TestServerTraceLifecycle(t *testing.T) {
	preserveConfig(t)
	processProvider := otel.GetTracerProvider()
	t.Cleanup(func() {
		if err := ShutdownServer(context.Background()); err != nil {
			t.Error(err)
		}
	})
	for _, key := range []string{"OTEL_EXPORTER_OTLP_COMPRESSION", "OTEL_EXPORTER_OTLP_TRACES_COMPRESSION", "OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS"} {
		t.Setenv(key, "")
	}
	batches := make(chan []byte, 4)
	receiver := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" || r.URL.RequestURI() != "/v1/traces" || r.Header.Get("Content-Type") != "application/x-protobuf" {
			t.Error("invalid OTLP export")
		}
		buf, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
		}
		batches <- buf
		w.Header().Set("Content-Type", "application/x-protobuf")
		w.WriteHeader(http.StatusOK)
	}))
	defer receiver.Close()
	path := filepath.Join(t.TempDir(), "trace.yaml")
	if err := os.WriteFile(path, []byte("{}"), 0600); err != nil {
		t.Fatal(err)
	}
	traceConfig := serverconfig.OTelConfig{Host: "127.0.0.1", Port: receiver.Listener.Addr().(*net.TCPAddr).Port, SampleRatio: 1}
	load := func() {
		t.Helper()
		if err := Init(path, func(v *serverconfig.Settings) { v.OTel = traceConfig }); err != nil {
			t.Fatal(err)
		}
	}
	load()
	if err := StartServer(t.Context(), "api"); err != nil || tracerProvider != nil {
		t.Fatalf("inactive tracing: %v", err)
	}
	if TracingAlive(t.Context(), GetConfig().OTel()) {
		t.Fatal("disabled probe reported alive")
	}
	traceConfig.Enabled = true
	load()
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if err := StartServer(ctx, "api"); !errors.Is(err, context.Canceled) || tracerProvider != nil {
		t.Fatalf("canceled startup: %v", err)
	}
	if err := StartServer(t.Context(), " "); err == nil {
		t.Fatal("accepted empty service name")
	}
	if err := StartServer(t.Context(), "multirag-api"); err != nil {
		t.Fatal(err)
	}
	if err := StartServer(t.Context(), "duplicate"); err == nil {
		t.Fatal("accepted second exporter")
	}
	if otel.GetTracerProvider() != processProvider {
		t.Fatal("replaced process-global provider")
	}
	engine := gin.New()
	TraceRequests(engine)
	engine.POST("/agents/:id", func(c *gin.Context) {
		if !trace.SpanFromContext(c.Request.Context()).IsRecording() {
			t.Error("no span in request context")
		}
		c.Status(503)
	})
	req := httptest.NewRequest("POST", "/agents/private-id?token=private-key", bytes.NewBufferString("private-body"))
	req.Header.Set("Traceparent", "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01")
	req.Header.Set("Tracestate", "tenant=private-trace")
	req.Header.Set("Baggage", "customer=private-tenant")
	req.Header.Set("Authorization", "Bearer private-token")
	engine.ServeHTTP(httptest.NewRecorder(), req)
	engine.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest("GET", "/private-path", nil))
	for range 2 {
		ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
		err := ShutdownServer(ctx)
		cancel()
		if err != nil {
			t.Fatal(err)
		}
	}
	var spans []*tracepb.Span
	for len(batches) > 0 {
		data := <-batches
		if bytes.Contains(data, []byte("private-")) {
			t.Fatal("raw request data exported")
		}
		var batch collector.ExportTraceServiceRequest
		if err := proto.Unmarshal(data, &batch); err != nil {
			t.Fatal(err)
		}
		for _, service := range batch.ResourceSpans {
			attrs := service.Resource.GetAttributes()
			if len(attrs) != 1 || attrs[0].Key != "service.name" || attrs[0].Value.GetStringValue() != "multirag-api" {
				t.Fatal("wrong service identity")
			}
			for _, scope := range service.ScopeSpans {
				spans = append(spans, scope.Spans...)
			}
		}
	}
	if len(spans) != 2 || spans[0].Name != "POST /agents/:id" || spans[0].Status.GetCode() != tracepb.Status_STATUS_CODE_ERROR || len(spans[0].ParentSpanId) != 8 || spans[1].Name != "GET unmatched" {
		t.Fatalf("unexpected exported spans %v", spans)
	}
	traceConfig.SampleRatio = 0
	load()
	if err := StartServer(t.Context(), "multirag-admin"); err != nil {
		t.Fatal(err)
	}
	engine = gin.New()
	TraceRequests(engine)
	engine.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest("GET", "/no-sample", nil))
	if err := ShutdownServer(t.Context()); err != nil || len(batches) != 0 {
		t.Fatalf("zero sampling: %v", err)
	}
}

func TestTracingReadinessRequiresOTLP(t *testing.T) {
	for _, tc := range []struct {
		status      int
		ctype, body string
		alive       bool
	}{
		{200, "application/x-protobuf", "", true},
		{200, "application/x-protobuf", "bad", false},
		{200, "text/html", "ok", false},
		{307, "application/x-protobuf", "", false},
		{503, "application/x-protobuf", "", false},
	} {
		receiver := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != "/v1/traces" || r.Method != "POST" || r.ContentLength != 0 {
				t.Error("probe sent nonempty request")
			}
			w.Header().Set("Content-Type", tc.ctype)
			w.WriteHeader(tc.status)
			_, _ = io.WriteString(w, tc.body)
		}))
		cfg := serverconfig.OTelConfig{Enabled: true, Host: "127.0.0.1", Port: receiver.Listener.Addr().(*net.TCPAddr).Port}
		alive := TracingAlive(t.Context(), cfg)
		receiver.Close()
		if alive != tc.alive {
			t.Fatalf("status %d type %s: %t", tc.status, tc.ctype, alive)
		}
	}
}
