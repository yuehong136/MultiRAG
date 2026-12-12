//go:build integration

package admin

import (
	"fmt"
	"multirag/internal/common"
	"net/url"
	"strings"
	"testing"
)

func TestAdminUserResourceRoutes(t *testing.T) {
	f := newAdminFixture(t)
	admin := f.client.AdminServerClient.LoginToken
	email := "member@example.invalid"
	for _, resource := range []string{"datasets", "agents", "chats", "searches", "models", "files"} {
		path := "/users/" + url.PathEscape(common.EncodeToBase64(email)) + "/" + resource
		f.request(t, "GET", path, "", "", 401)
		f.request(t, "GET", path, "", f.userToken, 403)
		f.request(t, "GET", "/users/"+common.EncodeToBase64("missing@example.invalid")+"/"+resource, "", admin, 404)
		result := f.request(t, "GET", path, "", admin, 200)
		row := result["data"].([]any)[0].(map[string]any)
		if row["email"] != email || row["command"] != "list_user_"+resource || !strings.Contains(fmt.Sprint(row["error"]), "enterprise edition") {
			t.Fatal(resource, row)
		}
		_, err := f.command(t, fmt.Sprintf("LIST USER '%s' %s;", email, resource))
		if err == nil || !strings.Contains(err.Error(), "enterprise edition") {
			t.Fatal(resource, err)
		}
	}
	var count int
	if err := f.reader.QueryRow("select count(*) from t_ai_users").Scan(&count); err != nil || count != 2 {
		t.Fatal(count, err)
	}
}
