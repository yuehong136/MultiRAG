//go:build harness_nats_integration

package checkpoint_test

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"multirag/internal/harness/graph/channels"
	"multirag/internal/harness/graph/checkpoint"
	"multirag/internal/harness/graph/constants"
	"multirag/internal/harness/graph/graph"
	"multirag/internal/harness/graph/interrupt"
	"multirag/internal/harness/graph/pregel"
	"multirag/internal/harness/graph/types"
	"multirag/internal/harness/internal/harnesstest"
)

func TestNATSSaverJetStream(t *testing.T) {
	url := startNATS(t)
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()

	owner, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(owner.Close)
	js, err := jetstream.New(owner)
	if err != nil {
		t.Fatal(err)
	}
	cfg := &checkpoint.NATSConfig{Bucket: "harness_test", History: 2, MaxGraphIdle: -1}
	saver, err := checkpoint.NewNATSSaver(js, cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = saver.Close() })
	checkIntegerPrecision(t, saver)

	thread := map[string]interface{}{constants.ConfigKeyThreadID: "tenant a:graph/测试"}
	otherThread := map[string]interface{}{constants.ConfigKeyThreadID: "tenant ab:graph/测试"}
	for _, id := range []string{"evicted", "older", "latest"} {
		if err := saver.Put(ctx, thread, map[string]interface{}{"id": id}); err != nil {
			t.Fatal(err)
		}
	}
	if err := saver.Put(ctx, otherThread, map[string]interface{}{"id": "other"}); err != nil {
		t.Fatal(err)
	}
	history, err := saver.List(ctx, thread, 0)
	if err != nil || len(history) != 2 || history[0]["checkpoint_id"] != "latest" || history[1]["checkpoint_id"] != "older" {
		t.Fatalf("wrong retained history: %v (%v)", history, err)
	}

	builder := graph.NewStateGraph(map[string]interface{}{"message": ""})
	builder.AddChannel("message", channels.NewLastValue(""))
	node := builder.AddNode("append", func(_ context.Context, state interface{}) (interface{}, error) {
		data := state.(map[string]interface{})
		return map[string]interface{}{"message": data["message"].(string) + "!"}, nil
	})
	node.Triggers = []string{"message"}
	builder.AddEdge(constants.Start, "append")
	builder.AddEdge("append", constants.End)
	compiled, err := builder.Compile()
	if err != nil {
		t.Fatal(err)
	}
	runConfig := &types.RunnableConfig{ThreadID: "tenant a:engine"}
	engine := pregel.NewEngine(compiled.GetGraph(), pregel.WithCheckpointer(saver), pregel.WithConfig(runConfig))
	state, err := engine.RunSync(ctx, map[string]interface{}{"message": "saved"})
	if data, _ := state.(map[string]interface{}); err != nil || data["message"] != "saved!" {
		t.Fatalf("wrong initial state: %v (%v)", state, err)
	}

	review := graph.NewStateGraph(map[string]any{"id": nil})
	var writes int
	review.AddNode("commit", func(_ context.Context, state any) (any, error) {
		writes++
		return state, nil
	})
	review.AddEdge(constants.Start, "commit")
	review.AddEdge("commit", constants.End)
	approval := &types.RunnableConfig{ThreadID: "review:checkpoint", Durability: types.DurabilityAsync}
	compileReview := func(cp checkpoint.BaseCheckpointer) types.CompiledGraph {
		cg, err := review.Compile(graph.WithCheckpointer(cp), graph.WithInterrupts("commit"), graph.WithInterruptsAfter("commit"))
		if err != nil {
			t.Fatal(err)
		}
		return cg
	}
	number := json.Number("9007199254740993")
	if _, err := compileReview(saver).Invoke(ctx, map[string]any{"id": number}, approval); !interrupt.IsInterrupt(err) || writes != 0 {
		t.Fatalf("before: %v writes=%d", err, writes)
	}

	if err := saver.Close(); err != nil || owner.IsClosed() {
		t.Fatalf("saver close must leave its connection to the caller: %v", err)
	}
	owner.Close()
	reader, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(reader.Close)
	readerJS, err := jetstream.New(reader)
	if err != nil {
		t.Fatal(err)
	}
	reopened, err := checkpoint.NewNATSSaver(readerJS, cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = reopened.Close() })
	reviewed := compileReview(reopened)
	if _, err := reviewed.Invoke(ctx, nil, approval); !interrupt.IsInterrupt(err) || writes != 1 {
		t.Fatalf("after: %v writes=%d", err, writes)
	}
	final, err := reviewed.Invoke(ctx, nil, approval)
	if err != nil || writes != 1 || final.(map[string]any)["id"] != number {
		t.Fatalf("resume: %v %v writes=%d", final, err, writes)
	}
	t.Logf("JetStream approvals across clients, id=%s writes=%d", number, writes)
	latest, err := reopened.Get(ctx, thread)
	if err != nil || latest["id"] != "latest" {
		t.Fatalf("wrong durable checkpoint: %v (%v)", latest, err)
	}
	if _, err := reopened.Get(ctx, map[string]any{constants.ConfigKeyThreadID: thread[constants.ConfigKeyThreadID], constants.ConfigKeyCheckpointID: "absent"}); err == nil {
		t.Fatal("loaded latest in place of missing checkpoint")
	}
	resumed := pregel.NewEngine(compiled.GetGraph(), pregel.WithCheckpointer(reopened), pregel.WithConfig(runConfig))
	state, err = resumed.RunSync(ctx, nil)
	if data, _ := state.(map[string]interface{}); err != nil || data["message"] != "saved!!" {
		t.Fatalf("wrong resumed state: %v (%v)", state, err)
	}

	cancelled, stop := context.WithCancel(ctx)
	stop()
	if err := reopened.Put(cancelled, thread, map[string]interface{}{"id": "cancelled"}); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled put returned %v", err)
	}
	if _, err := reopened.Get(cancelled, thread); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled get returned %v", err)
	}
	if _, err := reopened.List(cancelled, thread, 1); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled list returned %v", err)
	}
	latest, err = reopened.Get(ctx, thread)
	if err != nil || latest["id"] != "latest" {
		t.Fatalf("cancelled write changed persisted state: %v (%v)", latest, err)
	}

	count, err := reopened.PurgeTenant(ctx, "tenant a")
	if err != nil || count != 2 {
		t.Fatalf("purge tenant removed %d checkpoints: %v", count, err)
	}
	if latest, err := reopened.Get(ctx, thread); err != nil || latest != nil {
		t.Fatalf("purged thread remains readable: %v (%v)", latest, err)
	}
	if history, err := reopened.List(ctx, thread, 0); err != nil || len(history) != 0 {
		t.Fatalf("purged history remains readable: %v (%v)", history, err)
	}
	if latest, err := reopened.Get(ctx, otherThread); err != nil || latest["id"] != "other" {
		t.Fatalf("purge affected another tenant: %v (%v)", latest, err)
	}
	if err := readerJS.DeleteKeyValue(ctx, cfg.Bucket); err != nil {
		t.Fatal(err)
	}
	if _, err := readerJS.KeyValue(ctx, cfg.Bucket); !errors.Is(err, jetstream.ErrBucketNotFound) {
		t.Fatalf("scratch bucket still present: %v", err)
	}
	harnesstest.Record(t, "released", "bucket", url+"/harness_test")
	t.Log("validated JetStream persistence, retained history, Pregel resume, cancellation, tenant isolation and bucket release")
}

func startNATS(t *testing.T) string {
	t.Helper()
	binary := os.Getenv("MULTIRAG_HARNESS_NATS_SERVER")
	if !filepath.IsAbs(binary) {
		t.Fatal("MULTIRAG_HARNESS_NATS_SERVER must point to a local nats-server executable")
	}
	dir := harnesstest.TempDir(t)
	logPath := filepath.Join(dir, "server.log")
	logFile, err := os.Create(logPath)
	if err != nil {
		t.Fatal(err)
	}
	defer logFile.Close()
	ln, addr := harnesstest.Loopback(t)
	_, port, err := net.SplitHostPort(addr)
	if err != nil {
		t.Fatal(err)
	}
	harnesstest.Record(t, "reserve", "nats", addr+" "+dir)
	harnesstest.Record(t, "reserve", "bucket", addr+"/harness_test")
	if err := ln.Close(); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(binary, "-a", "127.0.0.1", "-p", port, "-js", "-sd", dir, "--ports_file_dir", dir)
	cmd.Stdout, cmd.Stderr = logFile, logFile
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		_ = cmd.Process.Kill()
		_ = cmd.Wait()
		if t.Failed() {
			content, _ := os.ReadFile(logPath)
			t.Logf("NATS server log:\n%s", content)
		}
		harnesstest.Record(t, "reaped", "nats-pid", fmt.Sprint(cmd.Process.Pid))
		t.Logf("reaped loopback NATS server PID %d", cmd.Process.Pid)
	})
	harnesstest.Record(t, "started", "nats-pid", fmt.Sprint(cmd.Process.Pid))
	path := filepath.Join(dir, fmt.Sprintf("%s_%d.ports", filepath.Base(binary), cmd.Process.Pid))
	timeout := time.NewTimer(5 * time.Second)
	defer timeout.Stop()
	poll := time.NewTicker(10 * time.Millisecond)
	defer poll.Stop()
	for {
		select {
		case <-timeout.C:
			t.Fatal("NATS loopback listener did not start")
		case <-poll.C:
			var ports struct{ Nats []string }
			if data, err := os.ReadFile(path); err == nil && json.Unmarshal(data, &ports) == nil && len(ports.Nats) == 1 {
				if ports.Nats[0] != "nats://"+addr {
					t.Fatalf("unexpected NATS listener %q", ports.Nats[0])
				}
				t.Logf("owned NATS server PID %d at %s", cmd.Process.Pid, ports.Nats[0])
				return ports.Nats[0]
			}
		}
	}
}
