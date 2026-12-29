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

package common

import (
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gin-gonic/gin"

	"go.uber.org/zap"
	"go.uber.org/zap/buffer"
	"go.uber.org/zap/zapcore"
	"gopkg.in/natefinch/lumberjack.v2"
)

var (
	err5xxNoError = errors.New("5xx response with no handler error attached")
	logService    atomic.Pointer[string]
	atomicLevel   = zap.NewAtomicLevelAt(zapcore.InfoLevel)
	output        = &logOutput{WriteSyncer: zapcore.AddSync(os.Stdout)}
	// Callers capture Logger, Sugar and With(...) children before config loads.
	// Keep their core and level stable across Init calls.
	Logger = newLogger(output, atomicLevel)
	Sugar  = Logger.Sugar()
)

// FileOutput enables rotation under ./logs when Path is non-empty.
// Use ResolveCompress on the optional YAML flag before calling Init.
type FileOutput struct {
	Path       string
	MaxSize    int
	MaxBackups int
	MaxAge     int
	Compress   bool
}

const (
	defaultMaxSizeMB  = 100
	defaultMaxBackups = 10
	defaultMaxAgeDays = 30
)

func parseZapLevel(level string) (zapcore.Level, error) {
	switch strings.ToLower(strings.TrimSpace(level)) {
	case "debug":
		return zapcore.DebugLevel, nil
	case "info":
		return zapcore.InfoLevel, nil
	case "warn", "warning":
		return zapcore.WarnLevel, nil
	case "error":
		return zapcore.ErrorLevel, nil
	case "fatal":
		return zapcore.FatalLevel, nil
	case "panic":
		return zapcore.PanicLevel, nil
	default:
		return zapcore.InfoLevel, fmt.Errorf("unknown log level: %s", level)
	}
}

// The lock covers both writes and closing the old file during reconfiguration.
type logOutput struct {
	sync.Mutex
	zapcore.WriteSyncer
	file *lumberjack.Logger
}

func (out *logOutput) Write(p []byte) (int, error) {
	out.Lock()
	defer out.Unlock()
	return out.WriteSyncer.Write(p)
}

func (out *logOutput) Sync() error {
	out.Lock()
	defer out.Unlock()
	return out.WriteSyncer.Sync()
}

// Existing Logger.With and Sugar children retain their cores across configuration
// changes. Resolve the service at encode time so those children get the same name.
type serviceEncoder struct{ zapcore.Encoder }

func (e serviceEncoder) Clone() zapcore.Encoder {
	return serviceEncoder{e.Encoder.Clone()}
}

func (e serviceEncoder) EncodeEntry(entry zapcore.Entry, fields []zapcore.Field) (*buffer.Buffer, error) {
	if service := logService.Load(); service != nil && *service != "" {
		if entry.LoggerName == "" {
			entry.LoggerName = *service
		} else {
			entry.LoggerName = *service + "." + entry.LoggerName
		}
	}
	return e.Encoder.EncodeEntry(entry, fields)
}

func newLogger(output zapcore.WriteSyncer, level zap.AtomicLevel) *zap.Logger {
	encoder := zapcore.EncoderConfig{
		TimeKey: "timestamp", LevelKey: "level", NameKey: "service", MessageKey: "msg",
		CallerKey: "caller", EncodeCaller: zapcore.ShortCallerEncoder,
		StacktraceKey: "stacktrace", LineEnding: zapcore.DefaultLineEnding,
		EncodeLevel:    zapcore.LowercaseLevelEncoder,
		EncodeTime:     zapcore.TimeEncoderOfLayout("2006-01-02 15:04:05.000-07:00"),
		EncodeName:     zapcore.FullNameEncoder,
		EncodeDuration: zapcore.SecondsDurationEncoder,
	}
	return zap.New(zapcore.NewCore(serviceEncoder{zapcore.NewConsoleEncoder(encoder)}, output, level), zap.AddCaller())
}

// Init labels the process on stdout and rotated files. Invalid settings leave the old logger live.
func InitLogger(level string, file FileOutput, service string) error {
	if strings.ContainsAny(service, "\r\n\t") {
		return errors.New("invalid log service name")
	}
	parsed, err := parseZapLevel(level)
	if err != nil {
		return err
	}
	output.Lock()
	defer output.Unlock()
	sink := zapcore.AddSync(os.Stdout)
	var next *lumberjack.Logger
	if file.Path != "" {
		if !filepath.IsLocal(file.Path) || filepath.Clean(file.Path) == "." {
			return errors.New("log.path must name a file under logs")
		}
		if file.MaxSize <= 0 {
			file.MaxSize = defaultMaxSizeMB
		}
		if file.MaxBackups <= 0 {
			file.MaxBackups = defaultMaxBackups
		}
		if file.MaxAge <= 0 {
			file.MaxAge = defaultMaxAgeDays
		}
		path := filepath.Join("logs", file.Path)
		// lumberjack may try to rename a directory or device on open failure.
		if info, err := os.Lstat(path); err == nil && !info.Mode().IsRegular() {
			return errors.New("log.path must be a regular file")
		} else if err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
		next = &lumberjack.Logger{
			Filename: path, MaxSize: file.MaxSize, MaxBackups: file.MaxBackups,
			MaxAge: file.MaxAge, Compress: file.Compress, LocalTime: true,
		}
		// Open the actual sink now, even when the configured level suppresses startup messages.
		if _, err := next.Write(nil); err != nil {
			return errors.Join(fmt.Errorf("open log file: %w", err), next.Close())
		}
		sink = zap.CombineWriteSyncers(sink, zapcore.AddSync(next))
	}
	if prev := output.file; prev != nil {
		if err := prev.Close(); err != nil {
			if next != nil {
				return errors.Join(err, next.Close())
			}
			return err
		}
	}
	output.WriteSyncer, output.file = sink, next
	logService.Store(&service)
	atomicLevel.SetLevel(parsed)
	return nil
}

// SyncLog flushes the output. Console descriptors may not support fsync.
func SyncLog() { _ = Logger.Sync() }

// Fatal records the caller and flushes through zap before exiting with status 1.
func Fatal(msg string, fields ...zap.Field) {
	Logger.WithOptions(zap.AddCallerSkip(1)).Fatal(msg, fields...)
}

func Info(msg string, fields ...zap.Field) {
	Logger.WithOptions(zap.AddCallerSkip(1)).Info(msg, fields...)
}
func Error(msg string, err error, fields ...zap.Field) {
	if err != nil {
		if IsDebugEnabled() {
			fields = append(fields, zap.String("error", fmt.Sprintf("%+v", err)))
		} else {
			fields = append(fields, zap.String("error", err.Error()))
		}
	}
	Logger.WithOptions(zap.AddCallerSkip(1)).Error(msg, fields...)
}
func Debug(msg string, fields ...zap.Field) {
	Logger.WithOptions(zap.AddCallerSkip(1)).Debug(msg, fields...)
}
func Warn(msg string, fields ...zap.Field) {
	Logger.WithOptions(zap.AddCallerSkip(1)).Warn(msg, fields...)
}
func IsDebugEnabled() bool { return atomicLevel.Enabled(zapcore.DebugLevel) }
func GetLogLevel() string  { return atomicLevel.String() }

// SetLogLevel is safe concurrently with logging and other level updates.
func SetLogLevel(level string) error {
	zapLevel, err := parseZapLevel(level)
	if err != nil {
		return err
	}
	atomicLevel.SetLevel(zapLevel)
	return nil
}

// ResolveCompress defaults to gzip unless explicitly disabled.
func ResolveCompress(c *bool) bool {
	if c == nil {
		return true
	}
	return *c
}

// GinLogger runs outside recovery. Log only the matched template: credentials
// may be path parameters, and unmatched paths and handler errors are untrusted.
func GinLogger() gin.HandlerFunc {
	return func(c *gin.Context) {
		start := time.Now()
		queryLen := len(c.Request.URL.RawQuery)
		c.Next()
		status := c.Writer.Status()
		path := c.FullPath()
		if path == "" {
			path = "<unmatched>"
		}
		ip := net.ParseIP(c.ClientIP())
		fields := []zap.Field{
			zap.Int("status", status),
			zap.String("method", c.Request.Method),
			zap.String("path", path),
			zap.Duration("latency", time.Since(start)),
			zap.String("client_ip", ip.String()),
			zap.Int("size", c.Writer.Size()),
			zap.Bool("has_query", queryLen != 0),
			zap.Int("query_len", queryLen),
		}
		var ginErr error
		if last := c.Errors.Last(); last != nil {
			ginErr = fmt.Errorf("handler error (%T)", last.Err)
			if status < 500 {
				fields = append(fields, zap.Error(ginErr))
			}
		}
		switch {
		case status >= 500:
			if ginErr == nil {
				ginErr = err5xxNoError
			}
			Error("HTTP request", ginErr, fields...)
		case status >= 400:
			Warn("HTTP request", fields...)
		default:
			Info("HTTP request", fields...)
		}
	}
}
