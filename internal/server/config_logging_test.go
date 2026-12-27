package server

import (
	"os"
	"strings"
	"testing"

	"multirag/internal/common"
)

func TestLogConfigAndSafePrint(t *testing.T) {
	t.Chdir(t.TempDir())
	previous, v, logger := globalConfig, globalViper, zapLogger
	level := common.GetLogLevel()
	t.Cleanup(func() {
		globalConfig, globalViper, zapLogger = previous, v, logger
		if err := common.Init(level, common.FileOutput{}, ""); err != nil {
			t.Fatal(err)
		}
	})
	SetLogger(common.Logger)
	if err := common.Init("info", common.FileOutput{Path: "config.log"}, ""); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		config string
		want   bool
	}{{"", true}, {"  compress: false\n", false}, {"  compress: true\n", true}} {
		config := "server:\n  secret_key: hidden-value\nprovider:\n  endpoint: https://hidden-url\nlog:\n  path: custom.log\n  max_size: 2\n  max_age: 4\n  max_backups: 3\n" + tc.config
		if err := os.WriteFile("test.yaml", []byte(config), 0600); err != nil {
			t.Fatal(err)
		}
		if err := FromConfigFile("test.yaml"); err != nil {
			t.Fatal(err)
		}
		log := GetConfig().Log
		if log.Path != "custom.log" || log.MaxSize != 2 || log.MaxAge != 4 || log.MaxBackups != 3 || common.ResolveCompress(log.Compress) != tc.want || (log.Compress == nil) != (tc.config == "") {
			t.Fatal("incorrect log settings", log)
		}
		PrintAll()
	}
	raw, err := os.ReadFile("logs/config.log")
	if err != nil || strings.Contains(string(raw), "hidden-") || strings.Count(string(raw), "Configuration loaded") != 3 {
		t.Fatal("unexpected configuration log", err)
	}
}

func TestServiceConfigDefaultsAndOverrides(t *testing.T) {
	t.Chdir(t.TempDir())
	previous, v := globalConfig, globalViper
	t.Cleanup(func() { globalConfig, globalViper = previous, v })
	for _, tc := range []struct {
		name, source, host, mode, key string
		port                          int
	}{
		{"missing", "{}", "", "release", "", 9384},
		{"shared", "multirag:\n  host: localhost\n  http_port: 8123\n  secret_key: shared\n", "localhost", "release", "shared", 8127},
		{"general", "general:\n  mode: debug\n  secret_key: configured\nmultirag:\n  host: localhost\n", "localhost", "debug", "configured", 9384},
		{"direct", "server:\n  port: 9244\n  host: private\n  mode: release\n  secret_key: local\ngeneral:\n  mode: debug\n  secret_key: general\nmultirag:\n  host: localhost\n  http_port: 8123\n", "private", "release", "local", 9244},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if err := os.WriteFile("test.yaml", []byte(tc.source), 0600); err != nil {
				t.Fatal(err)
			}
			if err := FromConfigFile("test.yaml"); err != nil {
				t.Fatal(err)
			}
			got := GetConfig().Server
			if got.Port != tc.port || got.Host != tc.host || got.Mode != tc.mode || got.SecretKey != tc.key {
				t.Errorf("wrong service configuration, port=%d mode=%s", got.Port, got.Mode)
			}
		})
	}
}
