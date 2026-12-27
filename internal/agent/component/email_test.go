package component

import (
	"bufio"
	"encoding/json"
	"fmt"
	"multirag/internal/agent/canvas"
	"multirag/internal/agent/runtime"
	agenttool "multirag/internal/agent/tool"
	"net"
	"net/textproto"
	"strings"
	"testing"
	"time"
)

func fixtureMailServer(t *testing.T, reject bool) (int, <-chan string) {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = listener.Close() })
	received := make(chan string, 1)
	go func() {
		defer close(received)
		conn, err := listener.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		_ = conn.SetDeadline(time.Now().Add(5 * time.Second))
		reader := textproto.NewReader(bufio.NewReader(conn))
		fmt.Fprint(conn, "220 local fixture\r\n")
		var data strings.Builder
		for {
			line, err := reader.ReadLine()
			if err != nil {
				return
			}
			switch {
			case strings.HasPrefix(line, "RCPT TO:"):
				if reject {
					fmt.Fprint(conn, "550 private fixture diagnostics\r\n")
					return
				}
				data.WriteString(line + "\n")
			case line == "DATA":
				fmt.Fprint(conn, "354 continue\r\n")
				body, err := reader.ReadDotBytes()
				if err != nil {
					return
				}
				data.Write(body)
				received <- data.String()
				// Force a QUIT disconnect after accepting the message.
				fmt.Fprint(conn, "250 accepted\r\n")
				return
			}
			fmt.Fprint(conn, "250 ok\r\n")
		}
	}()
	return listener.Addr().(*net.TCPAddr).Port, received
}

func TestEmailComponentCanvas(t *testing.T) {
	for _, reject := range []bool{false, true} {
		t.Run(fmt.Sprintf("reject=%t", reject), func(t *testing.T) {
			port, received := fixtureMailServer(t, reject)
			params := map[string]any{"smtp_server": "smtp.invalid", "smtp_port": json.Number(fmt.Sprint(port)),
				"email": "sender@example.test", "sender_name": "Example", "to_email": "{sys.query};other@example.test",
				"cc_email": "copy@example.test\nthird@example.test", "subject": "Today {{ sys.date }}\r\ncompletion", "content": "Message from {sys.query}"}
			factory := func(name string, values map[string]any) (runtime.Component, error) {
				comp, err := New(name, values)
				if email, ok := comp.(*ToolBackedComponent); ok && email.name == "Email" {
					email.tool.(*agenttool.EmailTool).WithResolver(func(string) (string, net.IP, error) { return "smtp.invalid", net.ParseIP("127.0.0.1"), nil })
				}
				return comp, err
			}
			graph := &canvas.Canvas{Components: map[string]canvas.CanvasComponent{
				"begin": {Obj: canvas.CanvasComponentObj{ComponentName: "Begin"}, Downstream: []string{"mail"}},
				"mail":  {Obj: canvas.CanvasComponentObj{ComponentName: "Email", Params: params}, Upstream: []string{"begin"}, Downstream: []string{"done"}},
				"done":  {Obj: canvas.CanvasComponentObj{ComponentName: "Message", Params: map[string]any{"text": "accepted"}}, Upstream: []string{"mail"}},
			}}
			ctx := canvas.WithComponentFactory(t.Context(), factory)
			compiled, err := canvas.Compile(ctx, graph)
			if err != nil {
				t.Fatal(err)
			}
			state := runtime.NewCanvasState("run", "task")
			state.SetSys("date", "2026-07-14 03:04:05")
			ctx = runtime.WithState(ctx, state)
			_, err = compiled.Workflow.Invoke(ctx, map[string]any{"query": "to@example.test", "smtp_server": "ignored", "content": "ignored"})
			if reject {
				if err == nil || !strings.Contains(err.Error(), "SMTP") || strings.Contains(err.Error(), "private") || state.Snapshot()["done"] != nil {
					t.Fatalf("rejected mail: %v", err)
				}
				if msg := <-received; msg != "" {
					t.Fatal("sent DATA after RCPT rejection")
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if state.Snapshot()["mail"]["success"] != true {
				t.Fatal(state.Snapshot())
			}
			data := <-received
			for _, want := range []string{"From: \"Example\" <sender@example.test>", "To: to@example.test, other@example.test", "Cc: copy@example.test, third@example.test", "RCPT TO:<third@example.test>", "Subject: Today 2026-07-14 03:04:05completion", "Message from to@example.test"} {
				if !strings.Contains(data, want) {
					t.Errorf("missing %q in %q", want, data)
				}
			}
		})
	}
}
func TestEmailComponentDebugAndConfig(t *testing.T) {
	for _, port := range []any{true, 0, 65536, 1.5, json.Number("2.7"), "invalid"} {
		if _, err := New("Email", map[string]any{"smtp_port": port}); err == nil {
			t.Errorf("accepted port %v", port)
		}
	}
	node, err := New("Email", map[string]any{"email": "sender@example.test", "password": "configured"})
	if err != nil {
		t.Fatal(err)
	}
	if params := node.(*ToolBackedComponent).params; params["smtp_server"] != nil || params["password"] != nil {
		t.Fatal("sender config in invocation fields")
	}
	stream, err := node.Stream(t.Context(), nil, map[string]any{"smtp_server": "ignored", "to_email": "invalid"})
	if err != nil {
		t.Fatal(err)
	}
	result := <-stream
	if result["success"] != false || result["_ERROR"] == nil || strings.Contains(fmt.Sprint(result), "configured") {
		t.Fatal(result)
	}
	if _, more := <-stream; more {
		t.Fatal("unexpected extra response")
	}
}
