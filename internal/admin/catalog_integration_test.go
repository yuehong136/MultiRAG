//go:build integration

package admin

import (
	"fmt"
	"multirag/internal/cli"
	"strings"
	"testing"
)

func TestCatalogAdminUserPaths(t *testing.T) {
	f := newAdminFixture(t)
	const email = "用户aa?aa>@example.invalid"
	const path = "/users/55So5oi3YWE%2FYWE+QGV4YW1wbGUuaW52YWxpZA=="
	if result := f.db.Exec("UPDATE t_ai_users SET email=? WHERE id='member'", email); result.Error != nil || result.RowsAffected != 1 {
		t.Fatal("seed member")
	}
	snapshot := func() string {
		var rows string
		if err := f.reader.QueryRow("SELECT json_agg(u ORDER BY id)::text FROM t_ai_users u").Scan(&rows); err != nil {
			t.Fatal(err)
		}
		return rows
	}
	before := snapshot()
	admin := f.client.AdminServerClient.LoginToken
	result, err := f.command(t, fmt.Sprintf("SHOW USER '%s';", email))
	if err != nil || result.(*cli.CommonDataResponse).Data["id"] != "member" {
		t.Fatalf("wrong user: %v", err)
	}
	permission := path + "/permission"
	f.request(t, "GET", permission, "", "", 401)
	f.request(t, "GET", permission, "", f.userToken, 403)
	f.request(t, "PUT", path+"/admin", "", f.userToken, 403)
	row := f.request(t, "GET", permission, "", admin, 200)["data"].(map[string]any)
	if row["email"] != email || row["nickname"] != "member" || !strings.Contains(fmt.Sprint(row["error"]), "enterprise edition") {
		t.Fatal("permission path resolved to a different user or fabricated permissions")
	}
	if _, err = f.command(t, fmt.Sprintf("SHOW USER '%s' PERMISSION;", email)); err == nil || !strings.Contains(err.Error(), "enterprise edition") {
		t.Fatalf("permission stub became successful: %v", err)
	}
	for _, invalid := range []string{"!!", "YR==", "YQ==%0A", "%2Fw==", "AA==", "IA==", "YWE%252FYWE+"} {
		f.request(t, "GET", "/users/"+invalid+"/permission", "", admin, 400)
		f.request(t, "PUT", "/users/"+invalid+"/admin", "", admin, 400)
	}
	if snapshot() != before {
		t.Fatal("user or permission requests changed the database")
	}
}
