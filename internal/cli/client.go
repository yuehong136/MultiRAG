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

import (
	"fmt"

	ce "multirag/internal/cli/contextengine"
)

// PasswordPromptFunc is a function type for password input
type PasswordPromptFunc func(prompt string) (string, error)

// CurrentModel holds the current model configuration
type CurrentModel struct {
	ModelID  int64
	Provider string
	Instance string
	Model    string
}

func (m CurrentModel) String() string {
	if m.ModelID > 0 {
		return fmt.Sprint(m.ModelID)
	}
	return m.Model + "@" + m.Instance + "@" + m.Provider
}

// httpClientAdapter adapts *HTTPClient to ce.HTTPClientInterface so the Context
// Engine providers can issue requests through the CLI's HTTP client.
type httpClientAdapter struct {
	client *HTTPClient
}

// Request resolves the "auto" auth kind against the client's available
// credentials (API key vs. login session token) and forwards the call.
func (a *httpClientAdapter) Request(method, path string, authKind string, headers map[string]string, jsonBody map[string]interface{}) (*ce.HTTPResponse, error) {
	if a == nil || a.client == nil {
		return nil, fmt.Errorf("server client is not configured")
	}
	if authKind == "auto" || authKind == "" {
		if a.client.APIKey != "" {
			authKind = "api"
		} else {
			authKind = "web"
		}
	}
	resp, err := a.client.Request(method, path, authKind, headers, jsonBody)
	if err != nil {
		return nil, err
	}
	return &ce.HTTPResponse{
		StatusCode: resp.StatusCode,
		Body:       resp.Body,
		Headers:    resp.Headers,
	}, nil
}

// MultiRAGClient handles API interactions with the MultiRAG server
type MultiRAGClient struct {
	HTTPClient     *HTTPClient
	ServerType     string             // "admin" or "user"
	PasswordPrompt PasswordPromptFunc // Function for password input
	OutputFormat   OutputFormat       // Output format used when rendering CE results
	CurrentModel   *CurrentModel      // Current model configuration
	PublicKeyFile  string             // Optional RSA public key for this connection
}

// NewMultiRAGClient creates a new MultiRAG client
func NewMultiRAGClient(serverType string) *MultiRAGClient {
	httpClient := NewHTTPClient()
	// Set port from configuration file based on server type
	if serverType == "admin" {
		httpClient.Port = 9381
	} else {
		httpClient.Port = 9380
	}

	client := &MultiRAGClient{
		HTTPClient: httpClient,
		ServerType: serverType,
	}
	return client
}

// ExecuteUserCommand executes a command in user mode.
func (c *MultiRAGClient) ExecuteUserCommand(cmd *Command) (ResponseIf, error) {
	switch cmd.Type {
	case "api_register_user":
		return c.RegisterUser(cmd)
	case "api_login_user":
		return c.LoginUserByCommand(cmd)
	case "api_logout":
		return c.Logout()
	case "api_ping_server":
		return c.PingServer(cmd)
	case "api_show_version":
		return c.APIShowVersionCommand(cmd)
	// Configuration commands
	case "api_list_configs":
		return c.ListConfigs(cmd)
	case "show_current_user":
		return c.ShowCurrentUser(cmd)
	case "api_list_datasets":
		return c.APIListDatasetsCommand(cmd)
	case "api_list_agents":
		return c.APIListAgentsCommand(cmd)
	case "api_list_chats":
		return c.APIListChatsCommand(cmd)
	case "api_list_searches":
		return c.APIListSearchesCommand(cmd)
	case "search_on_datasets":
		return c.SearchOnDatasets(cmd)
	case "search_help":
		printSearchHelp()
		return nil, nil
	case "api_set_api_key":
		return c.APISetAPIKeyCommand(cmd)
	case "api_unset_api_key":
		return c.APIUnsetAPIKeyCommand(cmd)
	case "api_show_api_key":
		return c.APIShowAPIKeyCommand(cmd)
	case "api_list_memories":
		return c.APIListMemoriesCommand(cmd)
	case "api_drop_dataset", "api_drop_chat", "api_drop_agent", "api_drop_memory", "api_drop_search":
		return c.APIDropResourceCommand(cmd)
	case "api_create_chat":
		return c.APICreateChatCommand(cmd)
	case "api_create_agent":
		return c.APICreateAgentCommand(cmd)
	case "api_create_memory":
		return c.APICreateMemoryCommand(cmd)
	case "api_create_search":
		return c.APICreateSearchCommand(cmd)
	case "api_create_dataset":
		return c.APICreateDatasetCommand(cmd)
	case "api_create_api_key":
		return c.APICreateAPIKeyCommand(cmd)
	case "api_list_api_keys":
		return c.APIListAPIKeysCommand(cmd)
	case "api_delete_api_key":
		return c.APIDeleteAPIKeyCommand(cmd)
	case "api_list_available_providers":
		return c.CommonAvailableProvidersCommand(cmd)
	case "api_show_provider":
		return c.CommonShowProviderCommand(cmd)
	case "api_list_provider_models":
		return c.CommonListModelsCommand(cmd)
	case "api_list_provider_instance_models_sync":
		return c.CommonListInstanceModelsSyncCommand(cmd)
	case "api_list_provider_instance_models":
		return c.CommonListInstanceModelsCommand(cmd)
	// Provider commands
	case "api_add_provider":
		return c.APIAddProviderCommand(cmd)
	case "api_list_providers":
		return c.APIListProvidersCommand(cmd)
	case "api_delete_provider":
		return c.APIDeleteProviderCommand(cmd)
	// Provider instance commands
	case "api_create_provider_instance", "api_add_provider_instance":
		return c.APICreateProviderInstanceCommand(cmd)
	case "api_list_provider_instances":
		return c.CommonListProviderInstancesCommand(cmd)
	case "api_show_provider_instance":
		return c.CommonShowProviderInstanceCommand(cmd)
	case "api_show_provider_instance_balance":
		return c.CommonShowProviderInstanceBalanceCommand(cmd)
	case "check_provider_connection":
		return c.CommonCheckProviderConnectionCommand(cmd)
	case "check_provider_with_key":
		return c.CommonCheckProviderWithKeyCommand(cmd)
	case "api_alter_provider_instance":
		return c.CommonAlterProviderInstanceCommand(cmd)
	case "api_delete_provider_instance_model":
		return c.APIDeleteProviderInstanceModelCommand(cmd)
	case "api_delete_provider_instance":
		return c.APIDeleteProviderInstanceCommand(cmd)
	case "enable_model":
		return c.CommonEnableOrDisableModelCommand(cmd, "active")
	case "disable_model":
		return c.CommonEnableOrDisableModelCommand(cmd, "inactive")
	case "api_add_custom_model":
		return c.APIAddCustomModelCommand(cmd)
	case "api_embed_user_text":
		return c.ModelInference(cmd, false)
	case "api_rerank_user_document":
		return c.ModelInference(cmd, true)
	case "asr_user_command":
		return c.MediaCommand(cmd, "asr")
	case "tts_user_command":
		return c.MediaCommand(cmd, "tts")
	case "ocr_user_command":
		return c.MediaCommand(cmd, "ocr")
	case "api_list_dataset_files":
		return c.APIListDatasetFilesCommand(cmd)
	case "api_remove_task":
		return c.APIRemoveTaskCommand(cmd)
	case "api_parse_documents":
		return c.APIParseDocumentsCommand(cmd)
	case "api_start_ingestion":
		return c.APIStartIngestionCommand(cmd)
	case "api_stop_ingestion":
		return c.APIStopIngestionCommand(cmd)
	case "api_list_ingestion_tasks":
		return c.APIListIngestionTasks(cmd)
	case "api_list_dataset_documents":
		return c.APIListDatasetDocumentsCommand(cmd)
	case "dev_chunk", "dev_explain_chunk":
		return c.DevChunkCommand(cmd)
	case "user_parse_local_file_command":
		return c.APIParseLocalFileCommand(cmd)
	case "api_model_parse_file":
		return c.APIModelParseFileCommand(cmd)
	case "api_list_provider_instance_tasks":
		return c.APIListModelInstanceTasksCommand(cmd)
	case "api_show_provider_instance_task":
		return c.APIShowProviderInstanceTaskCommand(cmd)
	case "api_chat_to_model":
		return c.APIChatToModelCommand(cmd)
	case "api_use_model":
		return c.APIUseModelCommand(cmd)
	case "show_current_model":
		return c.ShowCurrentModel(cmd)
	case "api_set_default_model":
		return c.APISetDefaultModelCommand(cmd)
	case "api_list_default_models":
		return c.APIListDefaultModelsCommand(cmd)
	// Dataset, metadata commands
	case "dev_create_chunk_store":
		return c.DevCreateChunkStoreCommand(cmd)
	case "dev_drop_chunk_store":
		return c.DevDropChunkStoreCommand(cmd)
	case "dev_create_metadata_store":
		return c.DevCreateMetadataStoreCommand(cmd)
	case "dev_drop_metadata_store":
		return c.DevDropMetadataStoreCommand(cmd)
	case "dev_insert_chunks_from_file":
		return c.DevInsertChunksFromFileCommand(cmd)
	case "dev_insert_metadata_from_file":
		return c.DevInsertMetadataFromFileCommand(cmd)
	case "dev_get_chunk":
		return c.DevGetChunkCommand(cmd)
	case "dev_get_metadata":
		return c.DevGetMetadataCommand(cmd)
	case "dev_update_chunk":
		return c.DevUpdateChunkCommand(cmd)
	case "dev_delete_meta":
		return c.DevDeleteMetaCommand(cmd)
	case "dev_set_meta":
		return c.DevSetMetaCommand(cmd)
	case "dev_rm_tags":
		return c.DevRmTagsCommand(cmd)
	case "dev_remove_chunks":
		return c.DevRemoveChunksCommand(cmd)
	// TODO: Implement other user commands
	default:
		return nil, fmt.Errorf("command '%s' would be executed with API", cmd.Type)
	}
}
