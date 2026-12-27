package server

import (
	"errors"
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func TestServerExtensions(t *testing.T) {
	failure := errors.New("failed")
	for _, failAt := range []string{"", "core", "assets", "serve"} {
		var events []string
		start := func(name string) func() (func(), error) {
			return func() (func(), error) {
				events = append(events, name)
				if name == failAt {
					return nil, failure
				}
				return func() { events = append(events, "stop "+name) }, nil
			}
		}
		err := WithExtensions(func() error {
			events = append(events, "serve")
			if failAt == "serve" {
				return failure
			}
			return nil
		}, start("core"), start("assets"))
		want := []string{"core", "assets", "serve", "stop assets", "stop core"}
		switch failAt {
		case "core":
			want = []string{"core"}
		case "assets":
			want = []string{"core", "assets", "stop core"}
		}
		if !slices.Equal(events, want) || errors.Is(err, failure) != (failAt != "") {
			t.Fatalf("%s: %q: %v", failAt, events, err)
		}
	}
}

func TestOTelConfiguration(t *testing.T) {
	oldCfg, oldViper := globalConfig, globalViper
	t.Cleanup(func() { globalConfig, globalViper = oldCfg, oldViper })
	path := filepath.Join(t.TempDir(), "config.yaml")
	load := func(values string) error {
		if err := os.WriteFile(path, []byte("otel: {"+values+"}\n"), 0600); err != nil {
			t.Fatal(err)
		}
		return FromConfigFile(path)
	}
	if err := load(""); err != nil || GetConfig().OTel != (OTelConfig{Host: "localhost", Port: 4318, SampleRatio: 1}) {
		t.Fatalf("%+v %v", GetConfig().OTel, err)
	}
	if err := load("host: collector, port: 9142, secure: true, sample_ratio: 0, stdout: true"); err != nil || GetConfig().OTel != (OTelConfig{Host: "collector", Port: 9142, Secure: true, Stdout: true}) {
		t.Fatalf("%+v %v", GetConfig().OTel, err)
	}
	for _, invalid := range []string{"port: -1", "port: 65536", "host: ' '", "sample_ratio: 1.01", "sample_ratio: .nan", "sample_ratio: -1"} {
		if err := load(invalid); err == nil {
			t.Errorf("accepted %s", invalid)
		}
	}
}
