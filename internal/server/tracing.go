package server

import (
	"context"
	"errors"
	"io"
	"mime"
	"net"
	"net/http"
	"strconv"
	"strings"
	"sync"

	"github.com/gin-gonic/gin"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/trace"
	collector "go.opentelemetry.io/proto/otlp/collector/trace/v1"
	"go.uber.org/zap"
	"google.golang.org/protobuf/proto"

	"multirag/internal/common"
	serverconfig "multirag/internal/server/config"
)

// Only the HTTP servers use this provider. Installing a global provider would
// also export spans from unrelated libraries with their own attribute policies.
var (
	traceMu        sync.Mutex
	tracerProvider *sdktrace.TracerProvider
)

func tracesURL(cfg serverconfig.OTelConfig) string {
	scheme := "http"
	if cfg.Secure {
		scheme = "https"
	}
	return scheme + "://" + net.JoinHostPort(cfg.Host, strconv.Itoa(cfg.Port)) + "/v1/traces"
}

func collectorClient() *http.Client {
	return &http.Client{
		Timeout:       DefaultConnectTimeout,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
}

// StartServer starts the optional OTLP exporter after config and logging are ready.
func StartServer(ctx context.Context, serverName string) error {
	traceMu.Lock()
	defer traceMu.Unlock()
	if tracerProvider != nil {
		return errors.New("server tracing already started")
	}
	cfg := GetConfig()
	if cfg == nil || !cfg.OTel().Enabled {
		return nil
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if strings.TrimSpace(serverName) == "" {
		return errors.New("empty tracing service name")
	}
	exporter, err := otlptracehttp.New(ctx,
		otlptracehttp.WithEndpointURL(tracesURL(cfg.OTel())),
		otlptracehttp.WithHTTPClient(collectorClient()),
		otlptracehttp.WithTimeout(DefaultConnectTimeout),
		otlptracehttp.WithRetry(otlptracehttp.RetryConfig{Enabled: false}),
	)
	if err != nil {
		return err
	}
	tracerProvider = sdktrace.NewTracerProvider(
		sdktrace.WithBatcher(exporter, sdktrace.WithExportTimeout(DefaultConnectTimeout)),
		sdktrace.WithSampler(sdktrace.ParentBased(sdktrace.TraceIDRatioBased(cfg.OTel().SampleRatio))),
		sdktrace.WithResource(resource.NewSchemaless(attribute.String("service.name", serverName))),
	)
	return nil
}

// ShutdownServer drains the exporter once. Call with a fresh deadline after HTTP drains.
func ShutdownServer(ctx context.Context) error {
	traceMu.Lock()
	defer traceMu.Unlock()
	if tracerProvider == nil {
		return nil
	}
	provider := tracerProvider
	tracerProvider = nil
	return provider.Shutdown(ctx)
}

// TraceRequests records route templates only. Do not forward URL parameters,
// request bodies, baggage or tracestate to an external collector.
func TraceRequests(engine *gin.Engine) {
	traceMu.Lock()
	defer traceMu.Unlock()
	if tracerProvider == nil {
		return
	}
	tracer := tracerProvider.Tracer("multirag/http")
	stdout := GetConfig().OTel().Stdout
	engine.Use(func(c *gin.Context) {
		route := c.FullPath()
		if route == "" {
			route = "unmatched"
		}
		method := c.Request.Method
		switch method {
		case "GET", "POST", "HEAD", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT", "TRACE":
		default:
			method = "_OTHER"
		}
		parent := propagation.TraceContext{}.Extract(c.Request.Context(), propagation.MapCarrier{"traceparent": c.GetHeader("traceparent")})
		ctx, span := tracer.Start(parent, method+" "+route, trace.WithSpanKind(trace.SpanKindServer), trace.WithAttributes(
			attribute.String("http.request.method", method), attribute.String("http.route", route),
		))
		defer span.End()
		c.Request = c.Request.WithContext(ctx)
		c.Next()
		status := c.Writer.Status()
		span.SetAttributes(attribute.Int("http.response.status_code", status))
		if status >= 500 {
			span.SetStatus(codes.Error, "")
		}
		if stdout && span.IsRecording() {
			common.Info("HTTP trace", zap.String("trace_id", span.SpanContext().TraceID().String()), zap.String("route", route), zap.Int("status", status))
		}
	})
}

// TracingAlive asks the real OTLP endpoint to accept an empty protobuf batch.
// A web UI, a redirect or a listening TCP socket alone cannot confirm readiness.
func TracingAlive(ctx context.Context, cfg serverconfig.OTelConfig) bool {
	if !cfg.Enabled {
		return false
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, tracesURL(cfg), nil)
	if err != nil {
		return false
	}
	req.Header.Set("Content-Type", "application/x-protobuf")
	res, err := collectorClient().Do(req)
	if err != nil {
		return false
	}
	defer res.Body.Close()
	mediaType, _, err := mime.ParseMediaType(res.Header.Get("Content-Type"))
	if err != nil || res.StatusCode != http.StatusOK || mediaType != "application/x-protobuf" {
		return false
	}
	data, err := io.ReadAll(io.LimitReader(res.Body, 65537))
	if err != nil || len(data) > 65536 {
		return false
	}
	var response collector.ExportTraceServiceResponse
	return proto.Unmarshal(data, &response) == nil && response.GetPartialSuccess().GetRejectedSpans() == 0
}
