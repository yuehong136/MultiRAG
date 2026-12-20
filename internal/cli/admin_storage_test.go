package cli

import "testing"

func TestAdminStorageGrammar(t *testing.T) {
	for _, q := range []string{"PING STORE;", "ping engine;", "PING CACHE;", "PING MQ;", "LIST BUCKET 'abc' OBJECTS;"} {
		if _, err := NewParser(q).Parse(true); err != nil {
			t.Error(q, err)
		}
		if _, err := NewParser(q).Parse(false); err == nil {
			t.Error("user mode accepted", q)
		}
	}
	for _, q := range []string{"PING typo;", "PING CACHE;PING;", "PING STORE foo;", "LIST BUCKET '../a' OBJECTS;", "LIST BUCKET 'a' OBJECTS;X", "LIST BUCKET 'a';"} {
		if _, err := NewParser(q).Parse(true); err == nil {
			t.Error("invalid", q)
		}
	}
	for _, body := range []string{`{"code":0}`, `{"data":"SUCCESS"}`, `{"code":1,"data":"SUCCESS"}`, `{"code":0,"data":false}`} {
		if _, err := HandleSimpleResponse(&Response{StatusCode: 200, Body: []byte(body)}, "admin_ping_store"); err == nil {
			t.Error("false success", body)
		}
	}
}
