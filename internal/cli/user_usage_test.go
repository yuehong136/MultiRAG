package cli

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"testing"

	"multirag/internal/common"
)

func renderUsage(t *testing.T, result ResponseIf, format OutputFormat) string {
	t.Helper()
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	previous := os.Stdout
	os.Stdout = w
	defer func() { os.Stdout = previous }()
	result.SetOutputFormat(format)
	result.PrintOut()
	w.Close()
	data, err := io.ReadAll(r)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func TestUserUsageCommands(t *testing.T) {
	cases := []struct{ name, body, columns, first string }{
		{"index", `{"capacity":9007199254740993,"used":0,"indices":[{"index":"例子","health":"green","status":"open","docs.count":"0","store.size":"0b","dataset.size":"0b"}]}`, "dataset.size docs.count health index status store.size", "capacity"},
		{"storage", `{"used":0,"capacity":9007199254740993,"files":[{"name":"文档.pdf","size":0}]}`, "name size", "capacity"},
		{"quota", `{"rows":[{"Metric":"用量","Used":0,"Limit":9007199254740993}]}`, "limit metric used", ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			email := "user@example.invalid"
			api := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "GET" || r.URL.Path != "/api/v1/admin/users/"+common.EncodeToBase64(email)+"/"+tc.name || r.Header.Get("Authorization") != "session" || r.ContentLength > 0 {
					t.Error("incorrect admin usage request")
				}
				fmt.Fprintf(w, `{"code":0,"data":%s}`, tc.body)
			}))
			u, _ := url.Parse(api.URL)
			client := NewMultiRAGClient("admin")
			client.HTTPClient.Host = u.Hostname()
			client.HTTPClient.Port, _ = strconv.Atoi(u.Port())
			app := newTestCLIWithClient(t, client)
			text := "SHOW USER '" + email + "' " + strings.ToUpper(tc.name) + ";"
			cmd, err := NewParser(text).Parse(true)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := NewParser(text).Parse(false); err == nil {
				t.Fatal("user accepted admin usage")
			}
			if _, err := app.ExecuteCommand(cmd); err == nil {
				t.Fatal("request without admin login")
			}
			client.HTTPClient.LoginToken = "session"
			result, err := app.ExecuteCommand(cmd)
			if err != nil || result.Type() != "user_"+tc.name || result.TimeCost() <= 0 {
				t.Fatal(err)
			}
			for _, format := range []OutputFormat{OutputFormatPlain, OutputFormatTable, OutputFormatJSON} {
				out := renderUsage(t, result, format)
				if !strings.Contains(out, "9007199254740993") || strings.Contains(out, "_order") {
					t.Fatal(out)
				}
				if tc.name == "storage" && strings.Count(out, "文档.pdf") != 1 {
					t.Fatalf("files missing from detail or repeated in summary: %s", out)
				}
				if format == OutputFormatJSON {
					if !json.Valid([]byte(out)) {
						t.Fatal(out)
					}
					if tc.name == "quota" {
						if !strings.HasPrefix(out, "[") || !strings.Contains(out, `"Used": 0`) {
							t.Fatal(out)
						}
					} else {
						var data struct {
							Summary []struct {
								Metric string
								Value  json.Number
							}
							Files, Indices []map[string]any
						}
						if json.Unmarshal([]byte(out), &data) != nil || len(data.Summary) != 2 || data.Summary[0].Metric != tc.first || len(data.Files)+len(data.Indices) != 1 {
							t.Fatal(out)
						}
					}
				} else {
					normalized := strings.Join(strings.Fields(strings.ToLower(strings.ReplaceAll(out, "|", " "))), " ")
					if !strings.Contains(normalized, tc.columns) {
						t.Fatal(out)
					}
					if format == OutputFormatTable {
						width := 0
						for _, line := range strings.Split(out, "\n") {
							if strings.HasPrefix(line, "+") {
								width = getStringWidth(line)
							}
							if strings.HasPrefix(line, "|") && getStringWidth(line) != width {
								t.Fatalf("misaligned output %s", out)
							}
						}
					}
				}
			}
		})
	}
}
func TestUserUsageRejectsMalformedOrEnterpriseResults(t *testing.T) {
	cmd := NewCommand("admin_show_user_quota_command")
	for _, body := range []string{`{"code":0,"data":{"error":"private-diagnostic"}}`, `{"data":{"rows":[]}}`, `{"code":3,"message":"private-diagnostic"}`, `{"code":0,"data":{"rows":null}}`, `{"code":0,"data":{"rows":[{}]}}`, `{"code":0,"data":{}}`} {
		_, err := decodeUserUsage(cmd, &Response{StatusCode: 200, Body: []byte(body)}, nil, "rows")
		if err == nil || strings.Contains(err.Error(), "private-diagnostic") {
			t.Fatal("malformed response was accepted or exposed")
		}
	}
	for _, tc := range []struct {
		result ResponseIf
		want   string
	}{
		{&UserQuotaResponse{CommonDataResponse{Data: map[string]any{"rows": []any{}}}}, "(empty)"},
		{&UserIndexResponse{CommonDataResponse{Data: map[string]any{"indices": []any{}}}}, "No indices found"},
		{&UserStorageResponse{CommonDataResponse{Data: map[string]any{"files": []any{}}}}, "No files found"},
	} {
		if out := renderUsage(t, tc.result, OutputFormatPlain); !strings.Contains(out, tc.want) {
			t.Fatal(out)
		}
	}
}
