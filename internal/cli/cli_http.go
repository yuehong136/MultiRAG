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
	switch c.client.ServerType {
	case "admin":
		return c.ExecuteAdminCommand(cmd)
	case "user":
		switch cmd.Type {
		case "openai_chat":
			return c.OpenaiChat(cmd)
		case "openai_chat_help":
			printOpenaiChatHelp()
			return nil, nil
		}
		if cmd.Type == "show_current" {
			return c.CommonShowCurrent(cmd)
		}
		if cmd.Type == "benchmark" {
			return c.RunBenchmark(cmd)
		}
		return c.client.ExecuteUserCommand(cmd)
	default:
		return nil, fmt.Errorf("invalid server type: %s", c.client.ServerType)
	}
}

func (c *CLI) ExecuteAdminCommand(cmd *Command) (ResponseIf, error) {
	switch cmd.Type {
	case "login_user":
		return nil, c.client.LoginUser(cmd)
	case "logout":
		return c.client.Logout()
	case "ping_server":
		return c.client.PingServer(cmd)
	case "admin_show_version_command":
		return c.AdminShowVersionCommand(cmd)
	case "show_current":
		return c.CommonShowCurrent(cmd)
	case "benchmark":
		return c.RunBenchmark(cmd)
	case "show_current_user":
		return c.client.ShowCurrentUser(cmd)
	case "list_admin_tasks":
		return c.client.ListAdminTasks(cmd)
	case "list_variables":
		return c.client.ListVariables(cmd)
	case "show_variable":
		return c.client.ShowVariable(cmd)
	case "set_variable":
		return c.client.SetVariable(cmd)
	case "grant_admin":
		return c.client.GrantAdmin(cmd)
	case "revoke_admin":
		return c.client.RevokeAdmin(cmd)
	case "admin_create_user_command":
		return c.client.AdminCreateUserCommand(cmd)
	case "activate_user":
		return c.client.ActivateUser(cmd)
	case "alter_user":
		return c.client.AlterUserPassword(cmd)
	case "admin_drop_user_command":
		return c.client.AdminDropUserCommand(cmd)
	case "generate_token":
		return c.client.GenerateAdminToken(cmd)
	case "list_tokens":
		return c.client.ListAdminTokens(cmd)
	case "drop_token":
		return c.client.DropAdminToken(cmd)
	case "list_available_providers":
		return c.client.ListAvailableProviders(cmd)
	case "admin_show_provider":
		return c.client.CommonShowProviderCommand(cmd)
	case "admin_list_all_models":
		return c.client.ListAllModels(cmd)
	case "admin_show_model":
		return c.client.CommonShowModel(cmd)
	case "admin_list_provider_models":
		return c.client.CommonListModelsCommand(cmd)
	case "list_supported_models":
		return c.client.ListSupportedModels(cmd)
	case "list_instance_models":
		return c.client.ListInstanceModels(cmd)
	case "admin_show_provider_model":
		return c.client.CommonShowProviderModelCommand(cmd)
	case "admin_show_user_info_command":
		return c.AdminShowUserCommand(cmd)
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
	case "admin_list_roles_command":
		return c.AdminListRolesCommand(cmd)
	case "admin_show_role":
		return c.AdminShowRoleCommand(cmd)
	case "admin_create_role_command":
		return c.AdminCreateRoleCommand(cmd)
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
	case "admin_list_user_datasets_command":
		return c.AdminListUserDatasetsCommand(cmd)
	case "admin_list_user_agents_command":
		return c.AdminListUserAgentsCommand(cmd)
	case "admin_list_user_chats_command":
		return c.AdminListUserChatsCommand(cmd)
	case "admin_list_user_searches_command":
		return c.AdminListUserSearchesCommand(cmd)
	case "admin_list_user_models_command":
		return c.AdminListUserModelsCommand(cmd)
	case "admin_list_user_files_command":
		return c.AdminListUserFilesCommand(cmd)
	case "admin_list_resources_command":
		return c.AdminListResourcesCommand(cmd)
	case "admin_create_user_api_key_command":
		return c.AdminCreateUserAPIKeyCommand(cmd)
	case "admin_drop_user_api_key_command":
		return c.AdminDropUserAPIKeyCommand(cmd)
	case "admin_check_license_command":
		return c.AdminCheckLicenseCommand(cmd)
	case "admin_show_fingerprint_command":
		return c.AdminShowFingerprintCommand(cmd)
	case "admin_show_license_command":
		return c.AdminShowLicenseCommand(cmd)
	case "admin_list_user_keys_command":
		return c.AdminListUserKeysCommand(cmd)
	case "admin_set_license_config_command":
		return c.AdminSetLicenseConfigCommand(cmd)
	case "admin_set_license_command":
		return c.AdminSetLicenseCommand(cmd)
	case "user_list_message_queue_command":
		return c.UserListMessageQueueCommand(cmd)
	case "user_publish_message_command":
		return c.UserPublishMessageCommand(cmd)
	case "user_pull_message_command":
		return c.UserPullMessageCommand(cmd)
	case "user_show_message_queue_command":
		return c.UserShowMessageQueueCommand(cmd)
	case "admin_list_ingestors":
		return c.ListAdminIngestors(cmd)
	case "admin_list_services":
		return c.AdminListServicesCommand(cmd)
	case "admin_show_service":
		return c.AdminShowService(cmd)
	default:
		return nil, fmt.Errorf("command '%s' would be executed with API", cmd.Type)
	}
}
