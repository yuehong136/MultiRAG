package cli

import "testing"

func TestAdminStatisticsGrammar(t *testing.T) {
	for text, kind := range map[string]string{
		"SHOW USER 'a@b.invalid';":                         "admin_show_user_info_command",
		"SHOW USER 'a@b.invalid' DATASET 'kb' TREE;":       "admin_show_user_dataset_command",
		"SHOW USER 'a@b.invalid' PERMISSION;":              "admin_show_user_permission_command",
		"SHOW USERS ACTIVITY DAYS 4 WINDOW 2;":             "admin_show_users_activity_command",
		"LIST USERS;":                                      "admin_list_users_command",
		"LIST USERS STORAGE TOP 3;":                        "admin_list_users_condition_command",
		"PURGE PREVIEW USERS INACTIVE PLAN 'test' DAYS 4;": "admin_purge_users_command",
	} {
		cmd, err := NewParser(text).Parse(true)
		if err != nil || cmd.Type != kind {
			t.Errorf("%s: %v %v", text, cmd, err)
		}
		if _, err = NewParser(text).Parse(false); err == nil {
			t.Errorf("user mode accepted %s", text)
		}
	}
	for _, text := range []string{"SHOW USER PERMISSION 'a@b.invalid';", "LIST USERS bad;", "PURGE PREVIEW USER 'a@b.invalid' trailing;", "SHOW USERS SUMMARY; LIST USERS;"} {
		if _, err := NewParser(text).Parse(true); err == nil {
			t.Errorf("accepted %s", text)
		}
	}
}

func TestAdminTaskSummaryGrammar(t *testing.T) {
	for _, q := range []string{"SHOW TASKS SUMMARY", "show tasks summary;"} {
		cmd, err := NewParser(q).Parse(true)
		if err != nil || cmd.Type != "admin_show_tasks_summary_command" {
			t.Fatal(q, cmd, err)
		}
		if _, err = NewParser(q).Parse(false); err == nil {
			t.Fatal("user mode accepted " + q)
		}
	}
	for _, q := range []string{"SHOW TASKS", "SHOW TASKS SUMMARY extra;"} {
		if _, err := NewParser(q).Parse(true); err == nil {
			t.Fatal(q)
		}
	}
}
