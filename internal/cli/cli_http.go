//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package cli

import "fmt"

// ExecuteCommand dispatches parsed filesystem, configuration and server commands.
func (c *CLI) ExecuteCommand(cmd *Command) (ResponseIf, error) {
	if cmd.Type == "file_system_command" {
		return c.ExecuteFilesystemCommand(cmd)
	}
	if result, handled, err := c.executeCommon(cmd); handled {
		return result, err
	}
	return c.client.ExecuteCommand(cmd)
}

func (c *MultiRAGClient) ExecuteAdminCommand(cmd *Command) (ResponseIf, error) {
	switch cmd.Type {
	case "login_user":
		return nil, c.LoginUser(cmd)
	case "logout":
		return c.Logout()
	case "ping_server":
		return c.PingServer(cmd)
	case "show_version":
		return c.ShowAdminVersion(cmd)
	case "benchmark":
		return c.RunBenchmark(cmd)
	case "show_current_user":
		return c.ShowCurrentUser(cmd)
	case "list_admin_tasks":
		return c.ListAdminTasks(cmd)
	case "list_variables":
		return c.ListVariables(cmd)
	case "show_variable":
		return c.ShowVariable(cmd)
	case "set_variable":
		return c.SetVariable(cmd)
	case "list_datasets":
		return c.ListDatasets(cmd)
	case "grant_admin":
		return c.GrantAdmin(cmd)
	case "revoke_admin":
		return c.RevokeAdmin(cmd)
	case "create_user":
		return c.CreateUser(cmd)
	case "activate_user":
		return c.ActivateUser(cmd)
	case "alter_user":
		return c.AlterUserPassword(cmd)
	case "drop_user":
		return c.DropUser(cmd)
	case "generate_token":
		return c.GenerateAdminToken(cmd)
	case "list_tokens":
		return c.ListAdminTokens(cmd)
	case "drop_token":
		return c.DropAdminToken(cmd)
	case "list_available_providers":
		return c.ListAvailableProviders(cmd)
	case "show_provider":
		return c.ShowProvider(cmd)
	case "list_all_models":
		return c.ListAllModels(cmd)
	case "show_catalog_model":
		return c.ShowCatalogModel(cmd)
	case "list_provider_models":
		return c.ListModels(cmd)
	case "list_supported_models":
		return c.ListSupportedModels(cmd)
	case "list_instance_models":
		return c.ListInstanceModels(cmd)
	case "show_model":
		return c.ShowModel(cmd)
	case "admin_show_user_info_command":
		return c.AdminShowUserInfoCommand(cmd)
	case "admin_show_user_activity_command":
		return c.AdminShowUserActivityCommand(cmd)
	case "admin_show_user_summary_command":
		return c.AdminShowUserSummaryCommand(cmd)
	case "admin_show_user_dataset_command":
		return c.AdminShowUserDatasetCommand(cmd)
	case "admin_show_user_storage_command":
		return c.AdminShowUserStorageCommand(cmd)
	case "admin_show_user_quota_command":
		return c.AdminShowUserQuotaCommand(cmd)
	case "admin_show_user_index_command":
		return c.AdminShowUserIndexCommand(cmd)
	case "admin_show_user_permission_command":
		return c.AdminShowUserPermissionCommand(cmd)
	case "admin_show_users_summary_command":
		return c.AdminShowUsersSummaryCommand(cmd)
	case "admin_show_users_activity_command":
		return c.AdminShowUsersActivityCommand(cmd)
	case "admin_list_users_command":
		return c.AdminListUsersCommand(cmd)
	case "admin_list_users_condition_command":
		return c.AdminListUsersConditionCommand(cmd)
	case "admin_show_data_summary_command":
		return c.AdminShowDataSummaryCommand(cmd)
	case "admin_show_data_orphan_command":
		return c.AdminShowDataOrphanCommand(cmd)
	case "admin_show_data_storage_command":
		return c.AdminShowDataStorageCommand(cmd)
	case "admin_show_data_index_command":
		return c.AdminShowDataIndexCommand(cmd)
	case "admin_show_quota_summary_command":
		return c.AdminShowQuotaSummaryCommand(cmd)
	case "admin_purge_orphan_command":
		return c.AdminPurgeOrphanCommand(cmd)
	case "admin_purge_user_command":
		return c.AdminPurgeUserCommand(cmd)
	case "admin_purge_users_command":
		return c.AdminPurgeUsersCommand(cmd)
	case "list_roles":
		return c.ListRoles(cmd)
	case "show_role":
		return c.ShowRole(cmd)
	case "create_role":
		return c.CreateRole(cmd)
	case "drop_role":
		return c.DropRole(cmd)
	case "alter_role":
		return c.AlterRole(cmd)
	case "grant_permission":
		return c.GrantPermission(cmd)
	case "revoke_permission":
		return c.RevokePermission(cmd)
	case "alter_user_role":
		return c.AlterUserRole(cmd)
	case "admin_show_tasks_summary_command":
		return c.AdminShowTasksSummaryCommand(cmd)
	case "list_admin_ingestion_tasks":
		return c.ListAdminIngestionTasks(cmd)
	case "admin_stop_ingestion_tasks":
		return c.AdminStopIngestionCommand(cmd)
	case "admin_remove_ingestion_tasks":
		return c.AdminRemoveIngestionCommand(cmd)
	case "admin_list_user_ingestion_tasks_command":
		return c.AdminListUserIngestionTasksCommand(cmd)
	case "admin_stop_user_ingestion_tasks_command":
		return c.AdminStopUserIngestionTasksCommand(cmd)
	case "admin_remove_user_ingestion_tasks_command":
		return c.AdminRemoveUserIngestionTasksCommand(cmd)
	// TODO: Implement other admin commands
	default:
		return nil, fmt.Errorf("command '%s' would be executed with API", cmd.Type)
	}
}
