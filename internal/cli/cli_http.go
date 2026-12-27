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
		return c.ExecuteUserCommand(cmd)
	default:
		return nil, fmt.Errorf("invalid server type: %s", c.client.ServerType)
	}
}

func (c *CLI) ExecuteUserCommand(cmd *Command) (ResponseIf, error) {
	switch cmd.Type {
	case "api_reset_default_model":
		return c.APIResetDefaultModelCommand(cmd)
	case "api_set_variable":
		return c.APISetVariableCommand(cmd)
	case "api_show_variable":
		return c.APIShowVariableCommand(cmd)
	case "api_list_variables":
		return c.APIListVariablesCommand(cmd)
	case "api_list_environments":
		return c.APIListEnvironmentsCommand(cmd)
	case "api_set_log_level":
		return c.APISetLogLevelCommand(cmd)
	case "api_show_log_level":
		return c.APIShowLogLevelCommand(cmd)
	case "api_list_all_models":
		return c.CommonListAllModels(cmd)
	case "api_show_model":
		return c.CommonShowModelCommand(cmd)
	case "api_show_provider_model":
		return c.CommonShowProviderModelCommand(cmd)
	case "chat completions":
		return c.ChatCompletions(cmd)
	case "chat completions help":
		printChatCompletionsHelp()
		return nil, nil
	case "api_openai_chat":
		return c.APIOpenaiChatCommand(cmd)
	case "openai_chat_help":
		printOpenaiChatHelp()
		return nil, nil
	case "api_list_api_servers":
		return c.CommonListAPIServersCommand(cmd)
	case "api_use_api_server":
		return c.CommonUseAPIServerCommand(cmd)
	case "api_use_admin_server":
		return c.CommonUseAdminServerCommand(cmd)
	case "api_show_current":
		return c.CommonShowCurrentCommand(cmd)
	case "benchmark":
		return c.RunBenchmark(cmd)
	default:
		return c.client.ExecuteUserCommand(cmd)
	}
}

func (c *CLI) ExecuteAdminCommand(cmd *Command) (ResponseIf, error) {
	switch cmd.Type {
	case "admin_login_user":
		return c.client.LoginUserByCommand(cmd)
	case "admin_logout":
		return c.client.Logout()
	case "admin_ping_store":
		return c.AdminPingStoreCommand(cmd)
	case "admin_ping_engine":
		return c.AdminPingEngineCommand(cmd)
	case "admin_ping_cache":
		return c.AdminPingCacheCommand(cmd)
	case "admin_ping_mq":
		return c.AdminPingMQCommand(cmd)
	case "admin_list_bucket_objects":
		return c.AdminListBucketObjects(cmd)
	case "admin_live_server":
		return c.AdminLiveServerCommand(cmd)
	case "admin_health_server":
		return c.AdminHealthServerCommand(cmd)
	case "admin_ping_server":
		return c.client.PingServer(cmd)
	case "admin_show_version_command":
		return c.AdminShowVersionCommand(cmd)
	case "admin_list_api_servers":
		return c.CommonListAPIServersCommand(cmd)
	case "admin_use_api_server":
		return c.CommonUseAPIServerCommand(cmd)
	case "admin_use_admin_server":
		return c.CommonUseAdminServerCommand(cmd)
	case "admin_show_current":
		return c.CommonShowCurrentCommand(cmd)
	case "benchmark":
		return c.RunBenchmark(cmd)
	case "show_current_user":
		return c.client.ShowCurrentUser(cmd)
	case "list_admin_tasks":
		return c.client.ListAdminTasks(cmd)
	case "admin_list_variables":
		return c.AdminListVariablesCommand(cmd)
	case "admin_show_variable":
		return c.AdminShowVariable(cmd)
	case "admin_set_variable":
		return c.AdminSetVariableCommand(cmd)
	case "admin_set_log_level":
		return c.AdminSetLogLevelCommand(cmd)
	case "admin_show_log_level":
		return c.AdminShowLogLevelCommand(cmd)
	case "admin_grant_user_admin":
		return c.client.AdminGrantUserAdminCommand(cmd)
	case "admin_revoke_user_admin":
		return c.client.AdminRevokeUserAdminCommand(cmd)
	case "admin_create_user":
		return c.client.AdminCreateUserCommand(cmd)
	case "admin_activate_user":
		return c.client.AdminActivateUser(cmd)
	case "admin_alter_user":
		return c.client.AdminAlterUserPassword(cmd)
	case "admin_drop_user":
		return c.client.AdminDropUserCommand(cmd)
	case "admin_list_available_providers":
		return c.client.CommonAvailableProvidersCommand(cmd)
	case "admin_show_provider":
		return c.client.CommonShowProviderCommand(cmd)
	case "admin_list_all_models":
		return c.CommonListAllModels(cmd)
	case "admin_show_model":
		return c.CommonShowModelCommand(cmd)
	case "admin_list_provider_models":
		return c.client.CommonListModelsCommand(cmd)
	case "admin_list_provider_instance_models":
		return c.client.CommonListInstanceModelsCommand(cmd)
	case "admin_list_provider_instances":
		return c.client.CommonListProviderInstancesCommand(cmd)
	case "admin_show_provider_instance":
		return c.client.CommonShowProviderInstanceCommand(cmd)
	case "admin_show_provider_instance_balance":
		return c.client.CommonShowProviderInstanceBalanceCommand(cmd)
	case "admin_check_provider_instance":
		return c.client.CommonCheckProviderConnectionCommand(cmd)
	case "admin_check_provider_with_key":
		return c.client.CommonCheckProviderWithKeyCommand(cmd)
	case "admin_alter_provider_instance":
		return c.client.CommonAlterProviderInstanceCommand(cmd)
	case "admin_enable_model":
		return c.client.CommonEnableOrDisableModelCommand(cmd, "active")
	case "admin_disable_model":
		return c.client.CommonEnableOrDisableModelCommand(cmd, "inactive")
	case "admin_show_provider_model":
		return c.CommonShowProviderModelCommand(cmd)
	case "admin_show_user":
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
	case "admin_show_users_plan_quota":
		return c.AdminShowUsersPlanQuotaCommand(cmd)
	case "admin_stats_user":
		return c.AdminStatsUserCommand(cmd)
	case "admin_stats_users":
		return c.AdminStatsUsersCommand(cmd)
	case "admin_stats_summary":
		return c.AdminStatsSummaryCommand(cmd)
	case "admin_show_users_plan_summary":
		return c.AdminShowUsersPlanSummaryCommand(cmd)
	case "admin_show_users_summary_command":
		return c.AdminShowUsersSummaryCommand(cmd)
	case "admin_show_users_activity_command":
		return c.AdminShowUsersActivityCommand(cmd)
	case "admin_list_users_command":
		return c.AdminListUsersCommand(cmd)
	case "admin_list_users_condition_command":
		return c.AdminListUsersConditionCommand(cmd)
	case "admin_show_data_summary":
		return c.AdminShowDataSummaryCommand(cmd)
	case "admin_show_data_orphan":
		return c.AdminShowDataOrphanCommand(cmd)
	case "admin_show_data_storage":
		return c.AdminShowDataStorageCommand(cmd)
	case "admin_show_data_index":
		return c.AdminShowDataIndexCommand(cmd)
	case "admin_show_quota_summary":
		return c.AdminShowQuotaSummaryCommand(cmd)
	case "admin_purge_orphan_command":
		return c.AdminPurgeOrphanCommand(cmd)
	case "admin_purge_user_command":
		return c.AdminPurgeUserCommand(cmd)
	case "admin_purge_users_command":
		return c.AdminPurgeUsersCommand(cmd)
	case "admin_list_roles_command":
		return c.AdminListRolesCommand(cmd)
	case "admin_show_role_default_models":
		return c.AdminShowRoleDefaultModelsCommand(cmd)
	case "admin_set_role_default_model":
		return c.AdminSetRoleDefaultModelsCommand(cmd)
	case "admin_reset_role_default_model":
		return c.AdminResetRoleDefaultModelsCommand(cmd)
	case "admin_list_providers":
		return c.AdminListProvidersCommand(cmd)
	case "admin_add_provider":
		return c.AdminAddProviderCommand(cmd)
	case "admin_add_model_instance":
		return c.AdminAddModelInstanceCommand(cmd)
	case "admin_add_models":
		return c.AdminAddModelsCommand(cmd)
	case "admin_delete_model_providers":
		return c.AdminDeleteProvidersCommand(cmd)
	case "admin_delete_model_instance":
		return c.AdminDeleteInstancesCommand(cmd)
	case "admin_delete_model":
		return c.AdminDeleteModelsCommand(cmd)
	case "admin_show_role":
		return c.AdminShowRoleCommand(cmd)
	case "admin_create_role":
		return c.AdminCreateRoleCommand(cmd)
	case "admin_drop_role":
		return c.AdminDropRoleCommand(cmd)
	case "admin_alter_role":
		return c.AdminAlterRole(cmd)
	case "admin_grant_role_permission":
		return c.AdminGrantRolePermissionCommand(cmd)
	case "admin_revoke_role_permission":
		return c.AdminRevokeRolePermissionCommand(cmd)
	case "admin_show_tasks_summary":
		return c.AdminShowTasksSummaryCommand(cmd)
	case "list_admin_ingestion_tasks":
		return c.ListAdminIngestionTasks(cmd)
	case "admin_stop_ingestion_tasks":
		return c.AdminStopIngestionCommand(cmd)
	case "admin_remove_ingestion_tasks":
		return c.AdminRemoveIngestionCommand(cmd)
	case "admin_list_user_ingestion_tasks":
		return c.AdminListUserIngestionTasksCommand(cmd)
	case "admin_stop_user_ingestion_tasks_command":
		return c.AdminStopUserIngestionTasksCommand(cmd)
	case "admin_remove_user_ingestion_tasks_command":
		return c.AdminRemoveUserIngestionTasksCommand(cmd)
	// TODO: Implement other admin commands
	case "admin_list_user_datasets":
		return c.AdminListUserDatasetsCommand(cmd)
	case "admin_list_user_agents":
		return c.AdminListUserAgentsCommand(cmd)
	case "admin_list_user_chats":
		return c.AdminListUserChatsCommand(cmd)
	case "admin_list_user_searches":
		return c.AdminListUserSearchesCommand(cmd)
	case "admin_list_user_models":
		return c.AdminListUserModelsCommand(cmd)
	case "admin_list_user_operation_logs":
		return c.AdminListUserLogsCommand(cmd)
	case "admin_list_user_files":
		return c.AdminListUserFilesCommand(cmd)
	case "admin_list_resources_command":
		return c.AdminListResourcesCommand(cmd)
	case "admin_create_user_api_key":
		return c.AdminCreateUserAPIKeyCommand(cmd)
	case "admin_drop_user_api_key":
		return c.AdminDropUserAPIKeyCommand(cmd)
	case "admin_check_license":
		return c.AdminCheckLicenseCommand(cmd)
	case "admin_show_fingerprint":
		return c.AdminShowFingerprintCommand(cmd)
	case "admin_show_license":
		return c.AdminShowLicenseCommand(cmd)
	case "admin_list_user_keys":
		return c.AdminListUserKeysCommand(cmd)
	case "admin_set_license_config":
		return c.AdminSetLicenseConfigCommand(cmd)
	case "admin_set_license":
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
	case "admin_list_user_providers":
		return c.AdminListUserProvidersCommand(cmd)
	case "admin_list_user_provider_instances":
		return c.AdminListUserProviderInstancesCommand(cmd)
	case "admin_list_user_provider_instance_models":
		return c.AdminListUserProviderInstanceModelsCommand(cmd)
	case "admin_list_user_default_models":
		return c.AdminListUserDefaultModelsCommand(cmd)
	case "admin_list_configs":
		return c.AdminListConfigsCommand(cmd)
	case "admin_list_environments":
		return c.AdminListEnvironmentsCommand(cmd)
	case "admin_start_service":
		return c.AdminStartServiceCommand(cmd)
	case "admin_restart_service":
		return c.AdminRestartServiceCommand(cmd)
	case "admin_shutdown_service":
		return c.AdminShutdownServiceCommand(cmd)
	case "admin_show_role_permission":
		return c.AdminShowRolePermissionCommand(cmd)
	case "admin_shutdown_ingestor_command":
		return c.AdminShutdownIngestor(cmd)
	default:
		return nil, fmt.Errorf("command '%s' would be executed with API", cmd.Type)
	}
}
