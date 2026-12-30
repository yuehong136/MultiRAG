package cli

import (
	"fmt"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
)

func TestServiceCommandsRequireQuotedNames(t *testing.T) {
	for _, op := range []struct{ verb, method string }{{"SHOW", "GET"}, {"START", "POST"}, {"SHUTDOWN", "DELETE"}, {"RESTART", "PUT"}} {
		t.Run(op.verb, func(t *testing.T) {
			var count atomic.Int32
			server := skillTestClient(t, func(w http.ResponseWriter, r *http.Request) {
				count.Add(1)
				if r.URL.RequestURI() != "/api/v1/admin/services/worker-2.example" || r.Header.Get("Authorization") != "admin-session" || r.Method != op.method {
					t.Error(r.Method, r.URL.Path)
				}
				w.Header().Set("Content-Type", "application/json")
				if op.method != "GET" {
					w.WriteHeader(http.StatusNotImplemented)
					fmt.Fprint(w, `{"code":501,"message":"Service control is not implemented"}`)
					return
				}
				fmt.Fprint(w, `{"code":0,"data":{"type":"ingestor","name":"worker-2.example","host":"localhost","port":0,"elapsed":"4","message":"","status":"alive"}}`)
			})
			server.LoginToken = "admin-session"
			app := &CLI{client: &MultiRAGClient{ServerType: "admin"}, AdminServerClient: server}
			prefix := op.verb + " SERVICE "
			for _, arg := range []string{"0;", "123;", "worker;", "'11';", "'';", "'a/b';", "'..';", "'a%2Fb';", "'a?x';", "'a'; SHOW CURRENT;", "'nats' extra;", "'a';;"} {
				if _, err := NewParser(prefix + arg).Parse(true); err == nil {
					t.Fatal("accepted invalid argument", arg)
				}
			}
			cmd, err := NewParser(prefix + "'worker-2.example';").Parse(true)
			if err != nil || len(cmd.Params) != 1 || cmd.Params["service_name"] != "worker-2.example" {
				t.Fatalf("%v %v", cmd, err)
			}
			if _, err = app.ExecuteCommand(cmd); (err == nil) != (op.method == "GET") {
				t.Fatal("wrong success on service request", err)
			}
			cmd.Params["service_name"] = "../nats"
			if _, err = app.ExecuteCommand(cmd); err == nil || count.Load() != 1 {
				t.Fatal("invalid request was sent")
			}
		})
	}
	if _, err := NewParser("LIST SERVICES; SHOW CURRENT;").Parse(true); err == nil {
		t.Fatal("trailing input")
	}
}

func TestServiceCommandsRejectLegacyOrPrivateDetails(t *testing.T) {
	for _, row := range []string{
		`{"service_name":"old","id":0,"extra":{"password":"secret"}}`,
		`{"type":"cache","name":"redis","host":"local","port":"6379","elapsed":"4","message":"","status":"alive"}`,
		`{"type":"cache","name":"redis","host":"local","port":6379,"elapsed":"4","message":"","status":"alive","token":"secret"}`,
	} {
		for _, name := range []string{"", "redis"} {
			data := row
			if name == "" {
				data = "[" + row + "]"
			}
			resp := &Response{StatusCode: 200, Body: []byte(`{"code":0,"data":` + data + "}")}
			if result, err := decodeServiceStatus("service", resp, name); err == nil || result != nil || strings.Contains(err.Error(), "secret") {
				t.Fatal("invalid service data accepted")
			}
		}
	}
}
