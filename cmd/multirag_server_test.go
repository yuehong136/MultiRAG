package main

import (
	"errors"
	"flag"
	"github.com/google/uuid"
	"io"
	"strings"
	"testing"
)

func TestParseServiceModes(t *testing.T) {
	for _, mode := range []string{"api", "admin", "syncer", "ingestor"} {
		a, err := parseArgs([]string{"--" + mode, "-f", "test.yaml", "--name", "local", "--debug"}, io.Discard)
		if err != nil || a.mode != mode || !a.debug || a.name != "local" || a.configPath != "test.yaml" {
			t.Fatal(a, err)
		}
	}
	for _, argv := range [][]string{{"--api", "--admin"}, {"--api", "-p", "0"}, {"--ingestor", "--init-superuser"}, {"--api", "--admin-host", "localhost:70000"}, {"--syncer", "--port", "4"}, {"--config"}, {"--api", "unknown"}} {
		if _, err := parseArgs(argv, io.Discard); err == nil {
			t.Fatal(argv)
		}
	}
	if _, err := parseArgs(nil, io.Discard); !errors.Is(err, flag.ErrHelp) {
		t.Fatal(err)
	}
	a, err := parseArgs([]string{"--api", "--admin-host", "[::1]:9001", "--port", "8123"}, io.Discard)
	if err != nil || a.adminHost != "::1" || a.adminPort != 9001 || a.port != 8123 {
		t.Fatal(a, err)
	}
}

func TestWorkerNameDefaults(t *testing.T) {
	for _, mode := range []string{"ingestor", "syncer"} {
		a, err := parseArgs([]string{"--" + mode}, io.Discard)
		b, secondErr := parseArgs([]string{"--" + mode}, io.Discard)
		prefix := mode + "_server_"
		if err != nil || secondErr != nil || a.name == b.name || !strings.HasPrefix(a.name, prefix) || uuid.Validate(strings.TrimPrefix(a.name, prefix)) != nil {
			t.Fatalf("bad worker identity %s %s", a.name, b.name)
		}
	}
}

func TestMigrationFlag(t *testing.T) {
	for _, mode := range []string{"--api", "--admin", "--ingestor"} {
		args, err := parseArgs([]string{mode}, io.Discard)
		if err != nil || args.migrateDB {
			t.Fatalf("%s unexpectedly migrates by default: %+v %v", mode, args, err)
		}
		args, err = parseArgs([]string{"--migrate", mode}, io.Discard)
		if err != nil || !args.migrateDB {
			t.Fatalf("%s rejected explicit migration: %+v %v", mode, args, err)
		}
	}
	for _, argv := range [][]string{{"--syncer", "--migrate"}, {"--migrate"}} {
		if _, err := parseArgs(argv, io.Discard); err == nil {
			t.Fatalf("invalid migration request accepted: %q", argv)
		}
	}
}
