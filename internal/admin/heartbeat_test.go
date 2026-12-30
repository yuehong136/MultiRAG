package admin

import (
	"sync"
	"testing"
	"time"

	"multirag/internal/common"
	serverconfig "multirag/internal/server/config"
)

const heartbeatTimeout = 5 * serverconfig.DefaultHeartbeatInterval

func TestHeartbeatServiceStatusBoundary(t *testing.T) {
	now := time.Now()
	for _, tc := range []struct {
		name string
		last time.Time
		want string
	}{
		{"zero", time.Time{}, "timeout"},
		{"future", now.Add(time.Nanosecond), "timeout"},
		{"fresh", now, "alive"},
		{"before deadline", now.Add(-heartbeatTimeout + time.Nanosecond), "alive"},
		{"at deadline", now.Add(-heartbeatTimeout), "timeout"},
		{"after deadline", now.Add(-heartbeatTimeout - time.Nanosecond), "timeout"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := heartbeatServiceStatus(tc.last, now, serverconfig.DefaultHeartbeatInterval); got != tc.want {
				t.Fatalf("status=%s, want %s", got, tc.want)
			}
		})
	}
}

func TestHeartbeatReceiptTimeAndRecovery(t *testing.T) {
	previous := GlobalServerStore
	store := &ServerStore{servers: make(map[string]*common.BaseMessage)}
	GlobalServerStore = store
	t.Cleanup(func() { GlobalServerStore = previous })
	svc := &Service{}
	for _, timestamp := range []time.Time{{}, time.Now().Add(24 * time.Hour), time.Now().Add(-24 * time.Hour)} {
		before := time.Now()
		message := &common.BaseMessage{ServerName: "worker", ServerType: common.ServerTypeWorker, Host: "localhost", Port: 99, Timestamp: timestamp}
		if code, _ := svc.HandleHeartbeat(message); code != common.CodeLicenseValid {
			t.Fatal(code)
		}
		status, ok := store.GetServerInfo("worker")
		if !ok || status.Timestamp.Before(before) || status.Timestamp.After(time.Now()) || message.Timestamp != timestamp {
			t.Fatalf("receipt time or caller message changed: %+v, %+v", status, message)
		}
		// Readers and the original sender cannot change the stored snapshot.
		message.ServerName = "changed"
		status.Timestamp = time.Time{}
		store.ListInfos()[0].ServerName = "changed"
		store.ListInfosByType(common.ServerTypeWorker)[0].Host = "changed"
		assertHeartbeatList(t, "alive")

		store.mu.Lock()
		store.servers["worker"].Timestamp = time.Now().Add(-heartbeatTimeout)
		store.mu.Unlock()
		assertHeartbeatList(t, "timeout")
		// The timed-out entry stays visible and a new heartbeat revives it.
		svc.HandleHeartbeat(&common.BaseMessage{ServerName: "worker", ServerType: common.ServerTypeWorker, Host: "localhost", Port: 99})
		assertHeartbeatList(t, "alive")
	}
}

func assertHeartbeatList(t *testing.T, want string) {
	t.Helper()
	services := heartbeatServices(time.Now(), serverconfig.DefaultHeartbeatInterval)
	for _, item := range services {
		if item.Name == "worker" {
			if item.Status != want || item.Host != "localhost" || item.Port != 99 || item.Type != string(common.ServerTypeWorker) {
				t.Fatalf("unexpected heartbeat service: %v", item)
			}
			return
		}
	}
	t.Fatal("heartbeat service disappeared")
}

func TestHeartbeatConcurrentReportsAndReads(t *testing.T) {
	previous := GlobalServerStore
	store := &ServerStore{servers: make(map[string]*common.BaseMessage)}
	GlobalServerStore = store
	t.Cleanup(func() { GlobalServerStore = previous })
	svc := &Service{}
	var workers sync.WaitGroup
	for range 8 {
		workers.Go(func() {
			for range 100 {
				svc.HandleHeartbeat(&common.BaseMessage{ServerName: "worker", ServerType: common.ServerTypeWorker})
				store.GetServerInfo("worker")
				store.ListInfos()
				store.ListInfosByType(common.ServerTypeWorker)
				heartbeatServices(time.Now(), serverconfig.DefaultHeartbeatInterval)
			}
		})
	}
	workers.Wait()
	store.CleanupStaleStatuses(time.Hour)
	if _, ok := store.GetServerInfo("worker"); !ok {
		t.Fatal("fresh heartbeat was cleaned up")
	}
	store.RemoveStatus("worker")
	if _, ok := store.GetServerInfo("worker"); ok {
		t.Fatal("removed heartbeat remained")
	}
}

func TestSyncerHeartbeatIsDistinctFromIngestion(t *testing.T) {
	store := &ServerStore{servers: make(map[string]*common.BaseMessage)}
	store.UpdateServerInfo("poller", &common.BaseMessage{ServerName: "poller", ServerType: common.ServerTypeFileSyncer})
	if len(store.ListInfosByType(common.ServerTypeFileSyncer)) != 1 || len(store.ListInfosByType(common.ServerTypeWorker)) != 0 {
		t.Fatal("unexpected syncer registration")
	}
}

func TestHeartbeatUsesConfiguredWindow(t *testing.T) {
	now := time.Now()
	for _, interval := range []time.Duration{time.Millisecond, time.Second, 2 * time.Minute} {
		age := 5 * interval
		if heartbeatServiceStatus(now.Add(-age+time.Nanosecond), now, interval) != "alive" || heartbeatServiceStatus(now.Add(-age), now, interval) != "timeout" {
			t.Fatal("unexpected heartbeat deadline", interval)
		}
	}
	if heartbeatServiceStatus(now.Add(-time.Hour), now, time.Duration(1<<63-1)) != "alive" {
		t.Fatal("heartbeat deadline overflow")
	}
}
