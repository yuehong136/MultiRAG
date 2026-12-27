//
// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.
//

package parser

import (
	"slices"
	"strings"
	"testing"
)

func TestEmailParser_EmlJSON(t *testing.T) {
	raw := strings.Join([]string{
		"From: sender@example.com",
		"To: recipient@example.com",
		"Cc: cc@example.com",
		"Date: Mon, 07 Jul 2025 10:00:00 +0000",
		"Subject: Test Email",
		"Content-Type: text/plain; charset=utf-8",
		"X-Custom-Header: custom-value",
		"",
		"This is the body of the test email.",
	}, "\r\n")

	p := NewEmailParser()
	p.ConfigureFromSetup(map[string]any{
		"output_format": "json",
		"fields":        []string{"from", "to", "cc", "date", "subject", "body", "metadata"},
	})

	result := p.ParseWithResult(t.Context(), "test.eml", []byte(raw))
	if result.Err != nil {
		t.Fatalf("unexpected error: %v", result.Err)
	}
	if result.OutputFormat != "json" {
		t.Fatalf("expected output_format json, got %q", result.OutputFormat)
	}
	if len(result.JSON) != 1 {
		t.Fatalf("expected 1 JSON item, got %d", len(result.JSON))
	}
	item := result.JSON[0]

	if v, ok := item["from"].(string); !ok || v != "sender@example.com" {
		t.Errorf("from: got %q", v)
	}
	if v, ok := item["to"].(string); !ok || v != "recipient@example.com" {
		t.Errorf("to: got %q", v)
	}
	if v, ok := item["subject"].(string); !ok || v != "Test Email" {
		t.Errorf("subject: got %q", v)
	}
	if v, ok := item["text"].(string); !ok || !strings.Contains(v, "body of the test email") {
		t.Errorf("text: got %q", v)
	}
	if meta, ok := item["metadata"].(map[string]any); ok {
		if v, ok := meta["x-custom-header"].(string); !ok || v != "custom-value" {
			t.Errorf("metadata x-custom-header: got %q", v)
		}
	} else {
		t.Error("metadata missing or wrong type")
	}
	if v, ok := item["doc_type_kwd"].(string); !ok || v != "text" {
		t.Errorf("doc_type_kwd: got %q", v)
	}
}

func TestEmailParser_EmlText(t *testing.T) {
	raw := strings.Join([]string{
		"From: sender@test.com",
		"To: recipient@test.com",
		"Subject: Hello",
		"Content-Type: text/plain; charset=utf-8",
		"",
		"Hello, world!",
	}, "\r\n")

	p := NewEmailParser()
	p.ConfigureFromSetup(map[string]any{
		"output_format": "text",
		"fields":        []string{"from", "to", "subject", "body"},
	})

	result := p.ParseWithResult(t.Context(), "test.eml", []byte(raw))
	if result.Err != nil {
		t.Fatalf("unexpected error: %v", result.Err)
	}
	if result.OutputFormat != "text" {
		t.Fatalf("expected output_format text, got %q", result.OutputFormat)
	}
	if !strings.Contains(result.Text, "Hello, world!") {
		t.Errorf("text missing body: %q", result.Text)
	}
	if !strings.Contains(result.Text, "sender@test.com") {
		t.Errorf("text missing from: %q", result.Text)
	}
}

func TestEmailParser_MsgNotSupported(t *testing.T) {
	p := NewEmailParser()
	result := p.ParseWithResult(t.Context(), "test.msg", []byte{})
	if result.Err == nil {
		t.Fatal("expected error for .msg file")
	}
	if !strings.Contains(result.Err.Error(), ".msg") {
		t.Errorf("error should mention .msg: %v", result.Err)
	}
}

func TestEmailParser_Multipart(t *testing.T) {
	boundary := "boundary123"
	raw := strings.Join([]string{
		"From: multipart@test.com",
		"To: receiver@test.com",
		"Subject: Multipart Test",
		"Content-Type: multipart/alternative; boundary=" + boundary,
		"",
		"--" + boundary,
		"Content-Type: text/plain; charset=utf-8",
		"",
		"Plain text body.",
		"--" + boundary,
		"Content-Type: text/html; charset=utf-8",
		"",
		"<p>HTML body.</p>",
		"--" + boundary + "--",
	}, "\r\n")

	p := NewEmailParser()
	p.ConfigureFromSetup(map[string]any{
		"output_format": "json",
		"fields":        []string{"from", "body"},
	})

	result := p.ParseWithResult(t.Context(), "test.eml", []byte(raw))
	if result.Err != nil {
		t.Fatalf("unexpected error: %v", result.Err)
	}
	item := result.JSON[0]
	if v, ok := item["text"].(string); !ok || !strings.Contains(v, "Plain text body") {
		t.Errorf("text: got %q", v)
	}
	if v, ok := item["text_html"].(string); !ok || !strings.Contains(v, "HTML body") {
		t.Errorf("text_html: got %q", v)
	}
}

func TestEmailTransferEncoding(t *testing.T) {
	raw := strings.Join([]string{
		"Content-Type: multipart/mixed; boundary=outer", "",
		"--outer", "Content-Type: multipart/alternative; boundary=inner", "",
		"--inner", "Content-Type: text/plain; charset=utf-8", "Content-Transfer-Encoding: Base64", "",
		"6YKu", "5Lu2",
		"--inner", "Content-Type: text/html; charset=iso-8859-1", "Content-Transfer-Encoding: quoted-printable", "",
		"<p>caf=E9=", "=3D41</p>", "--inner--",
		"--outer", "Content-Type: text/plain", "Content-Transfer-Encoding: base64",
		"Content-Disposition: attachment; filename=note.txt", "", "bm90ZQ==",
		"--outer", "Content-Type: text/plain; charset=gb2312", "Content-Transfer-Encoding: quoted-printable",
		"Content-Disposition: attachment; filename=zh.txt", "", "=D6=D0=CE=C4",
		"--outer", "Content-Type: application/octet-stream", "Content-Transfer-Encoding: base64",
		"Content-Disposition: attachment; filename=empty.bin", "", "",
		"--outer--",
	}, "\r\n")

	for _, fields := range [][]string{{"body", "attachments"}, {"body"}, {"attachments"}} {
		p := NewEmailParser()
		p.ConfigureFromSetup(map[string]any{"fields": fields, "output_format": "json"})
		result := p.ParseWithResult(t.Context(), "test.EML", []byte(raw))
		if result.Err != nil || len(result.JSON) != 1 {
			t.Fatalf("%v: %v", fields, result.Err)
		}
		row := result.JSON[0]
		if slices.Contains(fields, "body") {
			if row["text"] != "邮件" || row["text_html"] != "<p>café=41</p>" {
				t.Fatalf("wrong body for %v: %#v", fields, row)
			}
		} else if row["text"] != nil || row["text_html"] != nil {
			t.Fatal("body returned despite field selection")
		}
		if slices.Contains(fields, "attachments") {
			attachments, ok := row["attachments"].([]map[string]any)
			if !ok || len(attachments) != 3 || attachments[0]["filename"] != "note.txt" || attachments[0]["payload"] != "note" || attachments[1]["payload"] != "中文" || attachments[2]["payload"] != "" {
				t.Fatalf("wrong attachments for %v: %#v", fields, row["attachments"])
			}
		} else if row["attachments"] != nil {
			t.Fatal("attachments returned despite field selection")
		}
	}
}

func TestEmailSinglePartTransferEncoding(t *testing.T) {
	p := NewEmailParser()
	p.ConfigureFromSetup(map[string]any{"fields": []string{"body"}, "output_format": "text"})
	for _, tc := range []struct{ encoding, body, want string }{
		{"base64", "6YKu\r\n5Lu2", "邮件"},
		{"base64", "6YK u\t5Lu2", "邮件"},
		{"quoted-printable", "A=20B=3D41", "A B=41"},
		{"8bit", "邮件", "邮件"},
		{"base64", "bm90ZQ==!", "bm90ZQ==!"},
	} {
		raw := "Content-Type: text/plain; charset=utf-8\r\nContent-Transfer-Encoding: " + tc.encoding + "\r\n\r\n" + tc.body
		result := p.ParseWithResult(t.Context(), "body.eml", []byte(raw))
		if result.Err != nil || result.Text != "text:"+tc.want+"\n" {
			t.Errorf("%s: got %q, err %v", tc.encoding, result.Text, result.Err)
		}
	}
}
