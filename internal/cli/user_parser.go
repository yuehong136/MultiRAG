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
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strconv"
	"strings"
)

func (p *Parser) parseAPILoginUser() (*Command, error) {
	cmd := NewCommand("api_login_user")

	p.nextToken() // consume LOGIN
	if p.curToken.Type != TokenUser {
		return nil, fmt.Errorf("expected USER after LOGIN")
	}

	p.nextToken()
	email, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	cmd.Params["email"] = email

	p.nextToken()
	// Optional: PASSWORD 'password'
	if p.curToken.Type == TokenPassword {
		p.nextToken()
		if p.curToken.Type != TokenQuotedString {
			return nil, fmt.Errorf("expected quoted password")
		}
		var password string
		password, err = p.parseQuotedString()
		if err != nil {
			return nil, err
		}
		cmd.Params["password"] = password
		p.nextToken()
	}
	return cmd, p.finishParseCommand()
}

func (p *Parser) parseAPILogout() (*Command, error) {
	cmd := NewCommand("api_logout")
	p.nextToken()
	return cmd, p.finishParseCommand()
}

func (p *Parser) parseAPIPingServer() (*Command, error) {
	cmd := NewCommand("api_ping_server")
	p.nextToken()
	return cmd, p.finishParseCommand()
}

// ==================== User REGISTER ====================

func (p *Parser) parseAPIRegisterCommand() (*Command, error) {
	cmd := NewCommand("api_register_user")

	if err := p.expectPeek(TokenUser); err != nil {
		return nil, err
	}
	p.nextToken()

	userName, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	cmd.Params["user_name"] = userName

	p.nextToken()
	if p.curToken.Type != TokenAs {
		return nil, fmt.Errorf("expected AS")
	}

	p.nextToken()
	nickname, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	cmd.Params["nickname"] = nickname

	p.nextToken()
	if p.curToken.Type != TokenPassword {
		return nil, fmt.Errorf("expected PASSWORD")
	}

	p.nextToken()
	password, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	cmd.Params["password"] = password

	p.nextToken()
	if err := p.expectSemicolon(); err != nil {
		return nil, err
	}

	return cmd, nil
}

// ==================== User LIST ====================

func (p *Parser) parseAPIListCommands() (*Command, error) {
	p.nextToken() // consume LIST

	switch p.curToken.Type {
	case TokenVars:
		return p.parseAPIListVariables()
	case TokenEnvs:
		return p.parseAPIListEnvironments()
	case TokenDatasets:
		return p.parseAPIListDatasets()
	case TokenAgents:
		return p.parseAPIListAgents()
	case TokenKeys:
		return p.parseAPIKeyCommand("api_list_api_keys", false)
	case TokenConfigs:
		return p.parseAPIListConfigs()
	case TokenModels:
		return p.parseAPIListAllModels()
	case TokenProvider:
		return p.parseAPIListProviderCommands()
	case TokenProviders:
		return p.parseAPIListProviders()
	case TokenDefault:
		return p.parseAPIListDefaultModels()
	case TokenAvailable:
		return p.parseAPIListAvailableProviders()
	case TokenChats:
		return p.parseAPIListChats()
	case TokenSearches:
		return p.parseAPIListSearches()
	case TokenDataset:
		return p.parseAPIListDatasetCommands()
	case TokenIngestion:
		return p.parseAPIListIngestionTasks()
	case TokenAPI:
		return p.parseAPIListAPIServers()
	default:
		return nil, fmt.Errorf("unknown LIST target: %s", p.curToken.Value)
	}
}

func (p *Parser) parseAPIListAvailableProviders() (*Command, error) {
	p.nextToken()
	if p.curToken.Type != TokenProviders {
		return nil, fmt.Errorf("expected PROVIDERS")
	}
	p.nextToken()
	return p.finishProviderCommand(NewCommand("api_list_available_providers"))
}
func (p *Parser) parseAPIListProviderCommands() (*Command, error) {
	return p.parseProviderList("api_")
}

func (p *Parser) parseAPIListDefaultModels() (*Command, error) {
	p.nextToken() // consume DEFAULT
	if p.curToken.Type != TokenModels {
		return nil, fmt.Errorf("expected MODELS")
	}
	p.nextToken()
	return NewCommand("api_list_default_models"), p.finishParseCommand()
}

func (p *Parser) parseAPIListIngestionTasks() (*Command, error) {
	p.nextToken()
	if p.curToken.Type != TokenTasks {
		return nil, fmt.Errorf("expected TASKS")
	}
	p.nextToken()
	cmd := NewCommand("api_list_ingestion_tasks")
	if p.curToken.Type == TokenFrom {
		p.nextToken()
		id, err := p.parseQuotedString()
		if err != nil || strings.TrimSpace(id) == "" {
			return nil, fmt.Errorf("dataset ID required")
		}
		cmd.Params["dataset_id"] = id
		p.nextToken()
	}
	return cmd, p.finishParseCommand()
}

// ==================== User SHOW ====================

func (p *Parser) parseAPIShowCommands() (*Command, error) {
	p.nextToken() // consume SHOW

	switch p.curToken.Type {
	case TokenKey:
		return p.parseAPIShowKey()
	case TokenVersion:
		return p.parseAPIShowVersion()
	case TokenCurrent:
		return p.parseAPIShowCurrent()
	case TokenVar:
		return p.parseAPIShowVariable()
	case TokenLog:
		return p.parseAPIShowLogCommands()
	case TokenProvider:
		return p.parseAPIShowProviderCommands()
	case TokenModel:
		return p.parseAPIShowModel()
	default:
		return nil, fmt.Errorf("unknown SHOW target: %s", p.curToken.Value)
	}
}

func (p *Parser) parseAPIShowCurrent() (*Command, error) {
	p.nextToken()
	if p.curToken.Type == TokenSemicolon || p.curToken.Type == TokenEOF {
		return NewCommand("api_show_current"), p.finishServerCommand()
	}
	if p.curToken.Type == TokenUser {
		p.nextToken()
		if err := p.expectSemicolon(); err != nil {
			return nil, err
		}
		return NewCommand("show_current_user"), nil
	} else if p.curToken.Type == TokenModel {
		p.nextToken()
		if err := p.expectSemicolon(); err != nil {
			return nil, err
		}
		return NewCommand("show_current_model"), nil
	} else {
		return nil, fmt.Errorf("expected USER or MODEL after CURRENT")
	}
}

func (p *Parser) parseAPIShowProviderCommands() (*Command, error) {
	cmd := NewCommand("api_show_provider")
	if err := p.providerArgument(cmd, TokenProvider, "provider_name"); err != nil {
		return nil, err
	}
	provider := cmd.Params["provider_name"].(string)
	switch p.curToken.Type {
	case TokenInstance:
		return p.parseAPIShowProviderInstance(provider)
	case TokenModel:
		return p.parseAPIShowProviderModel(provider)
	}
	return p.finishProviderCommand(cmd)
}

func (p *Parser) parseAPIShowProviderInstance(providerName string) (*Command, error) {
	cmd := NewCommand("api_show_provider_instance")
	cmd.Params["provider_name"] = providerName
	if err := p.providerArgument(cmd, TokenInstance, "instance_name"); err != nil {
		return nil, err
	}
	if p.curToken.Type == TokenTask {
		return p.parseAPIShowProviderInstanceTask(providerName, cmd.Params["instance_name"].(string))
	}
	if p.curToken.Type == TokenBalance {
		return p.parseAPIShowProviderInstanceBalance(providerName, cmd.Params["instance_name"].(string))
	}
	return p.finishProviderCommand(cmd)
}

func (p *Parser) parseAPIShowProviderInstanceBalance(providerName, instanceName string) (*Command, error) {
	p.nextToken()
	cmd := NewCommand("api_show_provider_instance_balance")
	cmd.Params["provider_name"], cmd.Params["instance_name"] = providerName, instanceName
	return p.finishProviderCommand(cmd)
}

func (p *Parser) parseAPIShowProviderModel(providerName string) (*Command, error) {
	cmd := NewCommand("api_show_provider_model")
	cmd.Params["provider_name"] = providerName
	if err := p.providerArgument(cmd, TokenModel, "model_name"); err != nil {
		return nil, err
	}
	return p.finishProviderCommand(cmd)
}

func (p *Parser) parseAPIListEnvironments() (*Command, error) {
	p.nextToken()
	return NewCommand("api_list_environments"), p.finishParseCommand()
}

func (p *Parser) parseAPIListVariables() (*Command, error) {
	p.nextToken()
	return NewCommand("api_list_variables"), p.finishParseCommand()
}

func (p *Parser) parseAPIShowVariable() (*Command, error) {
	cmd := NewCommand("api_show_variable")
	if err := p.providerArgument(cmd, TokenVar, "var_name"); err != nil {
		return nil, err
	}
	return cmd, p.finishParseCommand()
}

func (p *Parser) parseAPIShowLogCommands() (*Command, error) {
	p.nextToken()
	if p.curToken.Type != TokenLevel {
		return nil, fmt.Errorf("expected LEVEL")
	}
	return p.parseShowLogLevel()
}

func (p *Parser) parseShowLogLevel() (*Command, error) {
	p.nextToken()
	return NewCommand("api_show_log_level"), p.finishParseCommand()
}

func (p *Parser) parseAPIListAllModels() (*Command, error) {
	p.nextToken() // consume MODELS
	return p.finishProviderCommand(NewCommand("api_list_all_models"))
}

func (p *Parser) parseAPIShowModel() (*Command, error) {
	cmd := NewCommand("api_show_model")
	if err := p.providerArgument(cmd, TokenModel, "model_name"); err != nil {
		return nil, err
	}
	return p.finishProviderCommand(cmd)
}

// ==================== User CREATE ====================

func (p *Parser) parseAPICreateCommands() (*Command, error) {
	p.nextToken() // consume CREATE

	switch p.curToken.Type {
	case TokenDataset:
		return p.parseAPICreateDataset()
	case TokenChat, TokenAgent, TokenMemory, TokenSearch:
		resource := strings.ToLower(p.curToken.Value)
		p.nextToken()
		name, err := p.parseQuotedString()
		if err != nil || strings.TrimSpace(name) == "" {
			return nil, fmt.Errorf("expected resource name")
		}
		p.nextToken()
		cmd := NewCommand("api_create_" + resource)
		cmd.Params[resource+"_name"] = strings.TrimSpace(name)
		return cmd, p.finishServerCommand()
	case TokenProvider:
		p.nextToken()
		name, err := p.parseQuotedString()
		if err != nil || strings.TrimSpace(name) == "" {
			return nil, fmt.Errorf("expected provider name")
		}
		p.nextToken()
		if p.curToken.Type != TokenInstance {
			return nil, fmt.Errorf("expected INSTANCE")
		}
		return p.parseAPICreateProviderInstance(name, true)
	case TokenKey:
		return p.parseAPIKeyCommand("api_create_api_key", false)
	case TokenChunkStore:
		return p.parseCreateChunkStore()
	case TokenMetadata:
		return p.parseCreateMetadataStore()
	default:
		return nil, fmt.Errorf("unknown CREATE target: %s", p.curToken.Value)
	}
}

func (p *Parser) parseAddCommand() (*Command, error) {
	p.nextToken() // consume ADD
	switch p.curToken.Type {
	case TokenProvider:
		return p.parseAPIAddProvider()
	case TokenModel:
		return p.parseAPIAddModel()
	default:
		return nil, fmt.Errorf("unknown ADD target: %s", p.curToken.Value)
	}
}

func (p *Parser) parseAPICreateDataset() (*Command, error) {
	p.nextToken() // consume DATASET
	datasetName, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}

	p.nextToken()
	if p.curToken.Type != TokenWith {
		return nil, fmt.Errorf("expected WITH")
	}
	p.nextToken()
	if p.curToken.Type != TokenEmbedding {
		return nil, fmt.Errorf("expected EMBEDDING")
	}
	p.nextToken()

	embedding, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}

	p.nextToken()
	cmd := NewCommand("api_create_dataset")
	cmd.Params["dataset_name"] = datasetName
	cmd.Params["embedding"] = embedding

	if p.curToken.Type == TokenParser {
		p.nextToken()
		parserType, err := p.parseQuotedString()
		if err != nil {
			return nil, err
		}
		cmd.Params["parser_type"] = parserType
		p.nextToken()
	} else if p.curToken.Type == TokenPipeline {
		p.nextToken()
		pipeline, err := p.parseQuotedString()
		if err != nil {
			return nil, err
		}
		cmd.Params["pipeline"] = pipeline
		p.nextToken()
	} else {
		return nil, fmt.Errorf("expected PARSER or PIPELINE")
	}

	for _, field := range cmd.Params {
		if strings.TrimSpace(field.(string)) == "" {
			return nil, fmt.Errorf("missing dataset argument")
		}
	}
	return cmd, p.finishServerCommand()
}

// parseCreateChunkStore parses: CREATE CHUNK STORE FOR DATASET 'name' VECTOR SIZE N;
func (p *Parser) parseCreateChunkStore() (*Command, error) {
	p.nextToken() // consume CHUNK STORE
	for _, expected := range []int{TokenFor, TokenDataset} {
		if p.curToken.Type != expected {
			return nil, fmt.Errorf("expected FOR DATASET after CHUNK STORE")
		}
		p.nextToken()
	}

	datasetName, err := p.parseQuotedString()
	if err != nil || strings.TrimSpace(datasetName) == "" {
		return nil, fmt.Errorf("expected dataset name, got %s", p.curToken.Value)
	}

	p.nextToken()
	if p.curToken.Type != TokenVector {
		return nil, fmt.Errorf("expected VECTOR after dataset name, got %s", p.curToken.Value)
	}
	p.nextToken()
	if p.curToken.Type != TokenSize {
		return nil, fmt.Errorf("expected SIZE after VECTOR, got %s", p.curToken.Value)
	}
	p.nextToken()

	if p.curToken.Type != TokenNumber {
		return nil, fmt.Errorf("expected vector size number, got %s", p.curToken.Value)
	}
	vectorSize, err := strconv.Atoi(p.curToken.Value)
	if err != nil || vectorSize <= 0 {
		return nil, fmt.Errorf("invalid vector size: %s", p.curToken.Value)
	}

	p.nextToken()
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}

	cmd := NewCommand("create_chunk_store")
	cmd.Params["dataset_name"] = datasetName
	cmd.Params["vector_size"] = vectorSize
	return cmd, nil
}

// Internal CLI for GO
// parseCreateMetadataStore parses: CREATE METADATA STORE;
func (p *Parser) parseCreateMetadataStore() (*Command, error) {
	p.nextToken() // consume METADATA

	if p.curToken.Type != TokenStore {
		return nil, fmt.Errorf("expected STORE after METADATA, got %s", p.curToken.Value)
	}
	p.nextToken()

	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}

	return NewCommand("create_metadata_store"), nil
}

// ==================== User DROP ====================

func (p *Parser) parseDropCommand() (*Command, error) {
	p.nextToken() // consume DROP

	switch p.curToken.Type {
	case TokenKey:
		return p.parseAPIKeyCommand("api_delete_api_key", true)
	case TokenDataset:
		return p.parseDropDataset()
	case TokenChat:
		return p.parseDropChat()
	case TokenChunkStore:
		return p.parseDropChunkStore()
	case TokenMetadata:
		return p.parseDropMetadataStore()
	default:
		return nil, fmt.Errorf("unknown DROP target: %s", p.curToken.Value)
	}
}

func (p *Parser) parseDeleteCommand() (*Command, error) {
	p.nextToken() // consume DELETE

	switch p.curToken.Type {
	case TokenProvider:
		return p.parseAPIDeleteProvider()
	case TokenMetadata:
		return p.parseDeleteMeta()
	default:
		return nil, fmt.Errorf("unknown DELETE target: %s", p.curToken.Value)
	}
}

// Internal CLI for GO
// parseDropChunkStore parses: DROP CHUNK STORE FOR DATASET 'name';
func (p *Parser) parseDropChunkStore() (*Command, error) {
	p.nextToken() // consume CHUNK STORE
	for _, expected := range []int{TokenFor, TokenDataset} {
		if p.curToken.Type != expected {
			return nil, fmt.Errorf("expected FOR DATASET after CHUNK STORE")
		}
		p.nextToken()
	}

	datasetName, err := p.parseQuotedString()
	if err != nil || strings.TrimSpace(datasetName) == "" {
		return nil, fmt.Errorf("expected dataset name, got %s", p.curToken.Value)
	}

	p.nextToken()
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}

	cmd := NewCommand("drop_chunk_store")
	cmd.Params["dataset_name"] = datasetName
	return cmd, nil
}

// Internal CLI for GO
// parseDropMetadataStore parses: DROP METADATA STORE;
func (p *Parser) parseDropMetadataStore() (*Command, error) {
	p.nextToken() // consume METADATA

	if p.curToken.Type != TokenStore {
		return nil, fmt.Errorf("expected STORE after METADATA, got %s", p.curToken.Value)
	}
	p.nextToken()

	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}

	return NewCommand("drop_metadata_store"), nil
}

func (p *Parser) parseDropDataset() (*Command, error) {
	p.nextToken() // consume DATASET
	datasetName, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}

	cmd := NewCommand("drop_user_dataset")
	cmd.Params["dataset_name"] = datasetName

	p.nextToken()
	if err := p.expectSemicolon(); err != nil {
		return nil, err
	}
	return cmd, nil
}

func (p *Parser) parseDropChat() (*Command, error) {
	p.nextToken() // consume CHAT
	chatName, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}

	cmd := NewCommand("drop_user_chat")
	cmd.Params["chat_name"] = chatName

	p.nextToken()
	if err := p.expectSemicolon(); err != nil {
		return nil, err
	}
	return cmd, nil
}

// ==================== User PROVIDER ====================

// parseAPIListProviders parses: LIST PROVIDERS;
func (p *Parser) parseAPIListProviders() (*Command, error) {
	p.nextToken()
	return p.finishProviderCommand(NewCommand("api_list_providers"))
}

func (p *Parser) parseAPIAddProvider() (*Command, error) {
	p.nextToken()
	provider, err := p.parseQuotedString()
	if err != nil || strings.TrimSpace(provider) == "" {
		return nil, fmt.Errorf("expected provider name")
	}
	p.nextToken()
	if p.curToken.Type == TokenInstance {
		return p.parseAPICreateProviderInstance(provider, false)
	}
	cmd := NewCommand("api_add_provider")
	cmd.Params["provider_name"] = provider
	if p.curToken.Type == TokenEOF {
		return cmd, nil
	}
	return cmd, p.finishServerCommand()
}
func (p *Parser) parseAPIDeleteProvider() (*Command, error) {
	p.nextToken()
	provider, err := p.parseQuotedString()
	if err != nil || strings.TrimSpace(provider) == "" {
		return nil, fmt.Errorf("expected provider name")
	}
	p.nextToken()
	if p.curToken.Type == TokenInstance {
		return p.parseAPIDeleteProviderInstance(provider)
	}
	cmd := NewCommand("api_delete_provider")
	cmd.Params["provider_name"] = provider
	if p.curToken.Type == TokenEOF {
		return cmd, nil
	}
	return cmd, p.finishServerCommand()
}
func (p *Parser) parseAPIDeleteProviderInstance(provider string) (*Command, error) {
	p.nextToken()
	instance, err := p.parseQuotedString()
	if err != nil || strings.TrimSpace(instance) == "" {
		return nil, fmt.Errorf("expected instance name")
	}
	p.nextToken()
	if p.curToken.Type == TokenModels {
		return p.parseAPIDeleteProviderInstanceModels(provider, instance)
	}
	cmd := NewCommand("api_delete_provider_instance")
	cmd.Params["provider_name"], cmd.Params["instance_name"] = provider, instance
	if p.curToken.Type == TokenEOF {
		return cmd, nil
	}
	return cmd, p.finishServerCommand()
}
func (p *Parser) parseAPIDeleteProviderInstanceModels(provider, instance string) (*Command, error) {
	p.nextToken()
	raw, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	names, err := parseModelNames(raw)
	if err != nil {
		return nil, err
	}
	p.nextToken()
	cmd := NewCommand("api_delete_provider_instance_model")
	cmd.Params["provider_name"], cmd.Params["instance_name"], cmd.Params["model_names"] = provider, instance, names
	if p.curToken.Type == TokenEOF {
		return cmd, nil
	}
	return cmd, p.finishServerCommand()
}

// parseUserAlterCommand dispatches user-mode ALTER commands.
func (p *Parser) parseUserAlterCommand() (*Command, error) {
	p.nextToken() // consume ALTER

	switch p.curToken.Type {
	case TokenProvider:
		return p.parseProviderAlter("api_")
	default:
		return nil, fmt.Errorf("unknown ALTER target: %s", p.curToken.Value)
	}
}

// ==================== User SET / RESET (default models) ====================

func (p *Parser) parseAPISetCommands() (*Command, error) {
	p.nextToken() // consume SET
	if p.curToken.Type == TokenVar {
		return p.parseAPISetVariable()
	}
	if p.curToken.Type == TokenKey {
		return p.parseAPISetAPIKey()
	}
	if p.curToken.Type == TokenDefault {
		return p.parseSetDefault()
	}
	if p.curToken.Type == TokenMetadata {
		return p.parseSetMeta()
	}
	if p.curToken.Type == TokenLog {
		return p.parseAPISetLog()
	}

	return nil, fmt.Errorf("unknown SET target: %s", p.curToken.Value)
}

func (p *Parser) parseAPISetVariable() (*Command, error) {
	cmd := NewCommand("api_set_variable")
	if err := p.providerArgument(cmd, TokenVar, "var_name"); err != nil {
		return nil, err
	}
	value, err := p.parseVariableValue()
	if err != nil {
		return nil, fmt.Errorf("invalid variable value")
	}
	cmd.Params["var_value"] = value
	p.nextToken()
	return cmd, p.finishParseCommand()
}

// parseAPISetLog parses: SET LOG LEVEL <debug|info|warn|error|fatal|panic>;
func (p *Parser) parseAPISetLog() (*Command, error) {
	p.nextToken() // consume LOG

	switch p.curToken.Type {
	case TokenLevel:
		return p.parseAPISetLogLevel()
	default:
		return nil, fmt.Errorf("unknown LOG target: %s", p.curToken.Value)
	}
}

// parseAPISetLogLevel parses: SET LOG LEVEL <level>;
func (p *Parser) parseAPISetLogLevel() (*Command, error) {
	p.nextToken() // consume LEVEL

	cmd := NewCommand("api_set_log_level")
	switch p.curToken.Type {
	case TokenDebug:
		cmd.Params["level"] = "debug"
	case TokenInfo:
		cmd.Params["level"] = "info"
	case TokenWarn:
		cmd.Params["level"] = "warn"
	case TokenError:
		cmd.Params["level"] = "error"
	case TokenFatal:
		cmd.Params["level"] = "fatal"
	case TokenPanic:
		cmd.Params["level"] = "panic"
	default:
		return nil, fmt.Errorf("unknown log level: %s", p.curToken.Value)
	}
	p.nextToken() // consume level token

	if err := p.finishParseCommand(); err != nil {
		return nil, err
	}
	return cmd, nil
}

// parseSetMeta parses: SET METADATA OF DOCUMENT 'doc_id' TO '{"key": "value"}'
func (p *Parser) parseSetMeta() (*Command, error) {
	p.nextToken() // consume METADATA

	// Expect OF
	if p.curToken.Type != TokenOf {
		return nil, fmt.Errorf("expected OF after SET METADATA")
	}
	p.nextToken()

	// Expect DOCUMENT
	if p.curToken.Type != TokenDocument {
		return nil, fmt.Errorf("expected DOCUMENT after SET METADATA OF")
	}
	p.nextToken()

	// Parse doc_id
	docID, err := p.parseQuotedString()
	if err != nil {
		return nil, fmt.Errorf("expected doc_id: %w", err)
	}
	cmd := NewCommand("set_meta")
	cmd.Params["doc_id"] = docID

	p.nextToken()
	// Expect TO
	if p.curToken.Type != TokenTo {
		return nil, fmt.Errorf("expected TO after doc_id")
	}
	p.nextToken()

	// Parse meta JSON
	meta, err := p.parseQuotedString()
	if err != nil {
		return nil, fmt.Errorf("expected meta JSON: %w", err)
	}
	cmd.Params["meta"] = meta

	p.nextToken()
	// Semicolon is optional
	if p.curToken.Type == TokenSemicolon {
		p.nextToken()
	}

	return cmd, nil
}

func (p *Parser) parseSetDefault() (*Command, error) {
	p.nextToken() // consume DEFAULT

	var modelType string

	switch p.curToken.Type {
	case TokenLLM:
		modelType = "chat"
	case TokenVLM:
		modelType = "image2text"
	case TokenEmbedding:
		modelType = "embedding"
	case TokenReranker:
		modelType = "rerank"
	case TokenASR:
		modelType = "asr"
	case TokenTTS:
		modelType = "tts"
	default:
		return nil, fmt.Errorf("unknown model type: %s", p.curToken.Value)
	}

	p.nextToken()
	modelProvider, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	p.nextToken()
	if p.curToken.Type == TokenSemicolon || p.curToken.Type == TokenEOF {
		if _, err := modelSelectionPayload(modelProvider); err != nil {
			return nil, err
		}
		cmd := NewCommand("set_default_model")
		cmd.Params["model_type"], cmd.Params["model_selector"] = modelType, modelProvider
		if err := p.expectSemicolon(); err != nil {
			return nil, err
		}
		return cmd, nil
	}
	modelInstance, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	p.nextToken()
	modelName, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}

	cmd := NewCommand("set_default_model")
	cmd.Params["model_type"] = modelType
	cmd.Params["model_provider"] = modelProvider
	cmd.Params["model_instance"] = modelInstance
	cmd.Params["model_name"] = modelName

	p.nextToken()
	if err := p.expectSemicolon(); err != nil {
		return nil, err
	}
	return cmd, nil
}

func (p *Parser) parseAPIResetCommands() (*Command, error) {
	p.nextToken()
	switch p.curToken.Type {
	case TokenKey:
		return p.parseAPIResetKey()
	case TokenDefault:
		return p.parseAPIResetDefaultModel()
	default:
		return nil, fmt.Errorf("expected KEY or DEFAULT")
	}
}

func (p *Parser) parseAPIResetDefaultModel() (*Command, error) {
	p.nextToken()
	modelType := map[int]string{TokenChat: "chat", TokenVLM: "image2text", TokenEmbedding: "embedding", TokenReranker: "rerank", TokenASR: "speech2text", TokenTTS: "tts", TokenOCR: "ocr"}[p.curToken.Type]
	if modelType == "" {
		return nil, fmt.Errorf("expected a supported model type")
	}
	p.nextToken()
	if p.curToken.Type != TokenModel {
		return nil, fmt.Errorf("expected MODEL")
	}
	p.nextToken()
	cmd := NewCommand("api_reset_default_model")
	cmd.Params["model_type"] = modelType
	return cmd, p.finishParseCommand()
}

func (p *Parser) parseAPIResetKey() (*Command, error) {
	return p.parseAPIKeyCommand("api_unset_api_key", false)
}

// ==================== User IMPORT / SEARCH / PARSE ====================

func (p *Parser) parseImportCommand() (*Command, error) {
	p.nextToken() // consume IMPORT
	documentPaths, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}

	p.nextToken()
	if p.curToken.Type != TokenInto {
		return nil, fmt.Errorf("expected INTO")
	}
	p.nextToken()
	if p.curToken.Type != TokenDataset {
		return nil, fmt.Errorf("expected DATASET")
	}
	p.nextToken()

	datasetName, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}

	cmd := NewCommand("import_docs_into_dataset")
	cmd.Params["document_paths"] = documentPaths
	cmd.Params["dataset_name"] = datasetName

	p.nextToken()
	if err := p.expectSemicolon(); err != nil {
		return nil, err
	}
	return cmd, nil
}

func (p *Parser) parseParseCommand() (*Command, error) {
	p.nextToken() // consume PARSE
	if p.curToken.Type == TokenWith || p.curToken.Type == TokenFile || p.curToken.Type == TokenURL {
		return p.parseFileCommand()
	}

	if p.curToken.Type == TokenDataset {
		return p.parseParseDataset()
	}

	return p.parseParseDocs()
}

func (p *Parser) parseParseDataset() (*Command, error) {
	p.nextToken() // consume DATASET
	datasetName, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}

	p.nextToken()
	var method string
	if p.curToken.Type == TokenSync {
		method = "sync"
	} else if p.curToken.Type == TokenAsync {
		method = "async"
	} else {
		return nil, fmt.Errorf("expected SYNC or ASYNC")
	}

	cmd := NewCommand("parse_dataset")
	cmd.Params["dataset_name"] = datasetName
	cmd.Params["method"] = method

	p.nextToken()
	if err := p.expectSemicolon(); err != nil {
		return nil, err
	}
	return cmd, nil
}

func (p *Parser) parseParseDocs() (*Command, error) {
	documentNames, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}

	p.nextToken()
	if p.curToken.Type != TokenOf {
		return nil, fmt.Errorf("expected OF")
	}
	p.nextToken()
	if p.curToken.Type != TokenDataset {
		return nil, fmt.Errorf("expected DATASET")
	}
	p.nextToken()

	datasetName, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}

	cmd := NewCommand("parse_dataset_docs")
	cmd.Params["document_names"] = documentNames
	cmd.Params["dataset_name"] = datasetName

	p.nextToken()
	if err := p.expectSemicolon(); err != nil {
		return nil, err
	}
	return cmd, nil
}

// ==================== Internal CLI for GO ====================

// parseInsertCommand parses INSERT command and dispatches to specific handler
func (p *Parser) parseInsertCommand() (*Command, error) {
	p.nextToken() // consume INSERT

	// Expect CHUNKS or METADATA
	if p.curToken.Type == TokenChunks {
		return p.parseInsertChunksFromFile()
	}
	if p.curToken.Type == TokenMetadata {
		return p.parseInsertMetadataFromFile()
	}
	return nil, fmt.Errorf("expected CHUNKS or METADATA after INSERT, got %s", p.curToken.Value)
}

// parseInsertChunksFromFile parses: INSERT CHUNKS FROM FILE "file_path"
func (p *Parser) parseInsertChunksFromFile() (*Command, error) {
	p.nextToken() // consume CHUNKS

	// Expect FROM
	if p.curToken.Type != TokenFrom {
		return nil, fmt.Errorf("expected FROM, got %s", p.curToken.Value)
	}
	p.nextToken()

	// Expect FILE
	if p.curToken.Type != TokenFile {
		return nil, fmt.Errorf("expected FILE, got %s", p.curToken.Value)
	}
	p.nextToken()

	// Get file path (quoted string)
	filePath, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}

	cmd := NewCommand("insert_chunks_from_file")
	cmd.Params["file_path"] = filePath

	p.nextToken()
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}
	return cmd, nil
}

// parseInsertMetadataFromFile parses: INSERT METADATA FROM FILE "file_path"
func (p *Parser) parseInsertMetadataFromFile() (*Command, error) {
	p.nextToken() // consume METADATA

	// Expect FROM
	if p.curToken.Type != TokenFrom {
		return nil, fmt.Errorf("expected FROM, got %s", p.curToken.Value)
	}
	p.nextToken()

	// Expect FILE
	if p.curToken.Type != TokenFile {
		return nil, fmt.Errorf("expected FILE, got %s", p.curToken.Value)
	}
	p.nextToken()

	// Get file path (quoted string)
	filePath, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}

	cmd := NewCommand("insert_metadata_from_file")
	cmd.Params["file_path"] = filePath

	p.nextToken()
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}
	return cmd, nil
}

func (p *Parser) parseAPICreateProviderInstance(providerName string, create bool) (*Command, error) {
	p.nextToken()
	instanceName, err := p.parseQuotedString()
	if err != nil {
		return nil, fmt.Errorf("expected instance name: %w", err)
	}

	p.nextToken()
	if strings.TrimSpace(instanceName) == "" {
		return nil, fmt.Errorf("expected instance name")
	}
	apiKey := ""
	if p.curToken.Type == TokenKey {
		p.nextToken()
		apiKey, err = p.parseQuotedString()
		if err != nil || create && strings.TrimSpace(apiKey) == "" {
			return nil, fmt.Errorf("invalid API key")
		}
		p.nextToken()
	} else if !create {
		return nil, fmt.Errorf("expected KEY")
	}
	cmd := NewCommand("api_add_provider_instance")
	if create {
		cmd.Type = "api_create_provider_instance"
	}
	cmd.Params["provider_name"], cmd.Params["instance_name"], cmd.Params["api_key"] = providerName, instanceName, apiKey
	seen := make(map[int]bool)
	for p.curToken.Type == TokenURL || p.curToken.Type == TokenRegion {
		option := p.curToken.Type
		if seen[option] {
			return nil, fmt.Errorf("duplicate instance option")
		}
		seen[option] = true
		p.nextToken()
		value, err := p.parseQuotedString()
		if err != nil {
			return nil, err
		}
		p.nextToken()
		if option == TokenURL {
			cmd.Params["base_url"] = value
		} else {
			cmd.Params["region"] = value
		}
	}
	if create && providerName == "New API" && p.curToken.Type == TokenModel {
		p.nextToken()
		raw, err := p.parseQuotedString()
		if err != nil {
			return nil, err
		}
		names, err := parseModelNames(raw)
		if err != nil {
			return nil, err
		}
		p.nextToken()
		if p.curToken.Type != TokenWith {
			return nil, fmt.Errorf("expected WITH")
		}
		p.nextToken()
		return p.parseModelDeclarations(cmd, names)
	}
	if p.curToken.Type == TokenEOF {
		return cmd, nil
	}
	if p.curToken.Type != TokenSemicolon {
		return nil, fmt.Errorf("expected semicolon after options")
	}
	if err := p.expectSemicolon(); err != nil {
		return nil, err
	}
	p.nextToken()
	if p.curToken.Type != TokenEOF {
		return nil, fmt.Errorf("unexpected trailing instance option")
	}
	return cmd, nil
}

func (p *Parser) parseEnableCommand() (*Command, error) {
	p.nextToken() // consume ENABLE

	if p.curToken.Type != TokenModel {
		return nil, fmt.Errorf("expected MODEL")
	}
	p.nextToken()

	modelName, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	p.nextToken()

	if p.curToken.Type != TokenFrom {
		return nil, fmt.Errorf("expected FROM")
	}
	p.nextToken()

	modelProvider, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	p.nextToken()

	modelInstance, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	p.nextToken()
	cmd := NewCommand("enable_model")
	cmd.Params["model_name"] = modelName
	cmd.Params["instance_name"] = modelInstance
	cmd.Params["provider_name"] = modelProvider
	return p.finishProviderCommand(cmd)
}

func (p *Parser) parseDisableCommand() (*Command, error) {
	p.nextToken() // consume DISABLE

	if p.curToken.Type != TokenModel {
		return nil, fmt.Errorf("expected MODEL")
	}
	p.nextToken()

	modelName, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	p.nextToken()

	if p.curToken.Type != TokenFrom {
		return nil, fmt.Errorf("expected FROM")
	}
	p.nextToken()

	modelProvider, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	p.nextToken()

	modelInstance, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	p.nextToken()
	cmd := NewCommand("disable_model")
	cmd.Params["model_name"] = modelName
	cmd.Params["instance_name"] = modelInstance
	cmd.Params["provider_name"] = modelProvider
	return p.finishProviderCommand(cmd)
}

func (p *Parser) parseChatCommand() (*Command, error) {
	p.nextToken()
	cmd := NewCommand("chat_to_model")
	cmd.Params["thinking"], cmd.Params["stream"] = false, false
	cmd.Params["effort"], cmd.Params["verbosity"] = "default", "low"
	var inputs []chatInput
	// Retain positional model/message and unquoted single-message syntax.
	if p.curToken.Type == TokenQuotedString || p.curToken.Type == TokenIdentifier {
		first := p.curToken.Value
		p.nextToken()
		if strings.Count(first, "@") == 2 {
			cmd.Params["model_name"] = first
			if p.curToken.Type != TokenQuotedString {
				return nil, fmt.Errorf("expected message after model name")
			}
			first = p.curToken.Value
			p.nextToken()
		}
		cmd.Params["message"] = first
	}
	for p.curToken.Type != TokenEOF && p.curToken.Type != TokenSemicolon {
		switch p.curToken.Type {
		case TokenWith:
			p.nextToken()
			if p.curToken.Type == TokenQuotedString {
				if _, set := cmd.Params["model_name"]; set {
					return nil, fmt.Errorf("model already set")
				}
				cmd.Params["model_name"] = p.curToken.Value
				p.nextToken()
			} else if p.curToken.Type != TokenEffort && p.curToken.Type != TokenVerbosity {
				return nil, fmt.Errorf("expected model, EFFORT or VERBOSITY after WITH")
			}
		case TokenMessage, TokenImage, TokenVideo, TokenFile, TokenAudio:
			kind := map[int]string{TokenMessage: "text", TokenImage: "image_url", TokenVideo: "video_url", TokenFile: "file_url", TokenAudio: "input_audio"}[p.curToken.Type]
			p.nextToken()
			if p.curToken.Type != TokenQuotedString {
				return nil, fmt.Errorf("%s requires a quoted value", kind)
			}
			for p.curToken.Type == TokenQuotedString {
				inputs = append(inputs, chatInput{Kind: kind, Value: p.curToken.Value})
				p.nextToken()
			}
		case TokenEffort, TokenVerbosity:
			option := p.curToken.Type
			p.nextToken()
			levels := map[int]string{TokenNone: "none", TokenMinimal: "minimal", TokenLow: "low", TokenMedium: "medium", TokenHigh: "high", TokenMax: "max"}
			level, ok := levels[p.curToken.Type]
			if !ok || (option == TokenVerbosity && level != "low" && level != "medium" && level != "high") {
				return nil, fmt.Errorf("invalid chat generation option")
			}
			key := "effort"
			if option == TokenVerbosity {
				key = "verbosity"
			}
			cmd.Params[key] = level
			p.nextToken()
		default:
			return nil, fmt.Errorf("unexpected chat argument %q", p.curToken.Value)
		}
	}
	if p.curToken.Type == TokenSemicolon {
		p.nextToken()
	}
	if selector, ok := cmd.Params["model_name"].(string); ok {
		if _, err := modelSelectionPayload(selector); err != nil {
			return nil, err
		}
	}
	if len(inputs) > 0 {
		cmd.Params["content_inputs"] = inputs
	}
	if _, ok := cmd.Params["message"]; !ok && len(inputs) == 0 {
		return nil, fmt.Errorf("chat content is required")
	}
	return cmd, nil
}

func (p *Parser) parseThinkCommand() (*Command, error) {
	p.nextToken() // consume THINK
	if p.curToken.Type != TokenChat {
		return nil, fmt.Errorf("expected CHAT after THINK")
	}
	command, err := p.parseChatCommand()
	if err != nil {
		return nil, err
	}
	command.Params["thinking"] = true
	return command, nil
}

func (p *Parser) parseStreamCommand() (*Command, error) {
	p.nextToken() // consume STREAM
	var (
		command *Command
		err     error
	)
	switch p.curToken.Type {
	case TokenChat:
		command, err = p.parseChatCommand()
	case TokenThink:
		command, err = p.parseThinkCommand()
	case TokenASR:
		command, err = p.parseMediaCommand("asr")
	case TokenTTS:
		command, err = p.parseMediaCommand("tts")
	default:
		return nil, fmt.Errorf("expected CHAT, THINK CHAT, ASR or TTS after STREAM")
	}
	if err != nil {
		return nil, err
	}
	command.Params["stream"] = true
	return command, nil
}

func (p *Parser) parseAPIUseCommands() (*Command, error) {
	p.nextToken() // consume USE

	switch p.curToken.Type {
	case TokenAPI:
		cmd := NewCommand("api_use_api_server")
		if err := p.providerArgument(cmd, TokenAPI, "server_name"); err != nil {
			return nil, err
		}
		return cmd, p.finishServerCommand()
	case TokenAdmin:
		p.nextToken()
		return NewCommand("api_use_admin_server"), p.finishServerCommand()
	case TokenModel:
	default:
		return nil, fmt.Errorf("expected MODEL, API or ADMIN after USE")
	}
	p.nextToken() // consume MODEL

	modelIdentifier, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	if _, err := modelSelectionPayload(modelIdentifier); err != nil {
		return nil, err
	}
	p.nextToken()
	if p.curToken.Type == TokenSemicolon {
		p.nextToken()
	}
	if p.curToken.Type != TokenEOF {
		return nil, fmt.Errorf("unexpected argument after model")
	}
	cmd := NewCommand("api_use_model")
	cmd.Params["model_identifier"] = modelIdentifier
	return cmd, nil
}

func (p *Parser) parseCheckCommand() (*Command, error) {
	p.nextToken() // consume CHECK
	if p.curToken.Type == TokenProvider {
		return p.parseProviderCheck(false)
	}
	if p.curToken.Type != TokenInstance {
		return nil, fmt.Errorf("expected INSTANCE after CHECK")
	}
	p.nextToken()
	instanceName, err := p.parseQuotedString()
	if err != nil {
		return nil, fmt.Errorf("expected instance name after INSTANCE: %w", err)
	}
	p.nextToken()
	if p.curToken.Type != TokenFrom {
		return nil, fmt.Errorf("expected FROM after instance name")
	}
	p.nextToken()
	providerName, err := p.parseQuotedString()
	if err != nil {
		return nil, fmt.Errorf("expected provider name after FROM: %w", err)
	}
	p.nextToken()

	cmd := NewCommand("check_provider_connection")
	cmd.Params["provider_name"] = providerName
	cmd.Params["instance_name"] = instanceName
	return p.finishProviderCommand(cmd)
}

// parseUpdateCommand shares the dataset/document/chunk identity with GET.
func (p *Parser) parseUpdateCommand() (*Command, error) {
	p.nextToken()
	if p.curToken.Type != TokenChunk {
		return nil, fmt.Errorf("expected CHUNK after UPDATE")
	}
	cmd, err := p.parseChunkIdentity("update_chunk")
	if err != nil {
		return nil, err
	}
	if p.curToken.Type != TokenSet {
		return nil, fmt.Errorf("expected SET after document ID")
	}
	p.nextToken()
	body, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	cmd.Params["json_body"] = body
	p.nextToken()
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}
	return cmd, nil
}

// parseRemoveCommand dispatches REMOVE commands
func (p *Parser) parseRemoveCommand() (*Command, error) {
	p.nextToken() // consume REMOVE

	switch p.curToken.Type {
	case TokenTag:
		return p.parseRemoveTags()
	case TokenChunks, TokenAll:
		return p.parseRemoveChunk()
	default:
		return nil, fmt.Errorf("unknown REMOVE target: %s", p.curToken.Value)
	}
}

// parseRemoveTags parses: REMOVE TAGS 'tag1', 'tag2' FROM DATASET 'dataset_name';
func (p *Parser) parseRemoveTags() (*Command, error) {
	p.nextToken() // consume TAGS

	// Parse first tag
	tag, err := p.parseQuotedString()
	if err != nil {
		return nil, fmt.Errorf("expected tag: %w", err)
	}
	tags := []string{tag}

	// Parse additional tags separated by commas
	for {
		p.nextToken()
		if p.curToken.Type == TokenComma {
			p.nextToken()
			tag, err := p.parseQuotedString()
			if err != nil {
				return nil, fmt.Errorf("expected tag after comma: %w", err)
			}
			tags = append(tags, tag)
		} else {
			break
		}
	}
	cmd := NewCommand("rm_tags")
	cmd.Params["tags"] = tags

	// Expect FROM
	if p.curToken.Type != TokenFrom {
		return nil, fmt.Errorf("expected FROM after tags")
	}
	p.nextToken()

	// Expect DATASET
	if p.curToken.Type != TokenDataset {
		return nil, fmt.Errorf("expected DATASET after FROM")
	}
	p.nextToken()

	// Parse dataset_name
	datasetName, err := p.parseQuotedString()
	if err != nil {
		return nil, fmt.Errorf("expected dataset_name: %w", err)
	}
	cmd.Params["dataset_name"] = datasetName

	p.nextToken()
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}

	return cmd, nil
}

// parseRemoveChunk parses:
//   - REMOVE CHUNKS 'chunk_id1' 'chunk_id2' FROM DOCUMENT 'doc_id';
//   - REMOVE ALL CHUNKS FROM DOCUMENT 'doc_id';
func (p *Parser) parseRemoveChunk() (*Command, error) {
	cmd := NewCommand("remove_chunks")

	// Check if ALL CHUNKS - if we came here from TokenAll case, curToken is already ALL
	if p.curToken.Type == TokenAll {
		p.nextToken() // consume ALL
		if p.curToken.Type != TokenChunks {
			return nil, fmt.Errorf("expected CHUNKS after ALL")
		}
		p.nextToken() // consume CHUNKS
		cmd.Params["delete_all"] = true
	} else {
		// curToken is TokenChunks, consume it first
		p.nextToken()
		// Multiple quoted IDs separated by spaces.
		// Parse first chunk ID
		chunkID, err := p.parseQuotedString()
		if err != nil || strings.TrimSpace(chunkID) == "" {
			return nil, fmt.Errorf("non-empty chunk ID required")
		}
		chunkIDs := []string{chunkID}

		p.nextToken()
		for p.curToken.Type == TokenQuotedString {
			id, err := p.parseQuotedString()
			if err != nil || strings.TrimSpace(id) == "" {
				return nil, fmt.Errorf("non-empty chunk ID required")
			}
			for _, existing := range chunkIDs {
				if existing == id {
					return nil, fmt.Errorf("duplicate chunk ID")
				}
			}
			chunkIDs = append(chunkIDs, id)
			p.nextToken()
		}
		cmd.Params["chunk_ids"] = chunkIDs
	}

	// Expect FROM
	if p.curToken.Type != TokenFrom {
		return nil, fmt.Errorf("expected FROM after chunk(s)")
	}
	p.nextToken()

	// Expect DOCUMENT
	if p.curToken.Type != TokenDocument {
		return nil, fmt.Errorf("expected DOCUMENT after FROM")
	}
	p.nextToken()

	// Parse doc_id
	docID, err := p.parseQuotedString()
	if err != nil || strings.TrimSpace(docID) == "" {
		return nil, fmt.Errorf("non-empty document ID required")
	}
	cmd.Params["doc_id"] = docID
	p.nextToken()
	for _, expected := range []int{TokenIn, TokenDataset} {
		if p.curToken.Type != expected {
			return nil, fmt.Errorf("expected IN DATASET after document")
		}
		p.nextToken()
	}
	dataset, err := p.parseQuotedString()
	if err != nil || strings.TrimSpace(dataset) == "" {
		return nil, fmt.Errorf("non-empty dataset required")
	}
	cmd.Params["dataset_name"] = dataset
	p.nextToken()

	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}

	return cmd, nil
}

var errDuplicateModelTokenLimit = errors.New("duplicate token limit")

type customModelDeclaration struct {
	Name         string   `json:"model_name"`
	Types        []string `json:"model_types"`
	MaxTokens    int      `json:"max_tokens"`
	MaxDimension *int     `json:"max_dimension,omitempty"`
	Dimensions   *[]int   `json:"dimensions,omitempty"`
	Thinking     *bool    `json:"thinking,omitempty"`
}

// parseAddModel parses a custom model declaration using the established capability names.
func (p *Parser) parseAPIAddModel() (*Command, error) {
	p.nextToken()
	rawModelNames, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	modelNames, err := parseModelNames(rawModelNames)
	if err != nil {
		return nil, err
	}
	p.nextToken()
	if p.curToken.Type != TokenTo {
		return nil, fmt.Errorf("expected TO")
	}
	p.nextToken()
	if p.curToken.Type != TokenProvider {
		return nil, fmt.Errorf("expected PROVIDER")
	}
	p.nextToken()
	providerName, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	p.nextToken()
	if p.curToken.Type != TokenInstance {
		return nil, fmt.Errorf("expected INSTANCE")
	}
	p.nextToken()
	instanceName, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	p.nextToken()
	if p.curToken.Type != TokenWith {
		return nil, fmt.Errorf("expected WITH")
	}
	p.nextToken()
	cmd := NewCommand("api_add_custom_model")
	cmd.Params["provider_name"], cmd.Params["instance_name"] = providerName, instanceName
	return p.parseModelDeclarations(cmd, modelNames)
}

func (p *Parser) parseModelDeclarations(cmd *Command, modelNames []string) (*Command, error) {
	models := make([]customModelDeclaration, 0, len(modelNames))
	for modelIndex, currentModelName := range modelNames {
		var types []string
		tokens := 0
		tokenLimitSet := false
		thinking := false
		var maxDimension *int
		var dimensions *[]int
		for p.curToken.Type != TokenComma && p.curToken.Type != TokenSemicolon && p.curToken.Type != TokenEOF {
			selected := ""
			switch p.curToken.Type {
			case TokenChat:
				selected = "chat"
			case TokenVLM:
				selected = "image2text"
			case TokenEmbedding:
				selected = "embedding"
				if p.peekToken.Type == TokenNumber {
					p.nextToken()
					max, err := p.parseNumber()
					if err != nil {
						return nil, err
					}
					maxDimension = &max
					values := make([]int, 0)
					for p.peekToken.Type == TokenNumber {
						p.nextToken()
						dim, err := p.parseNumber()
						if err != nil {
							return nil, err
						}
						values = append(values, dim)
					}
					dimensions = &values
				}
			case TokenReranker:
				selected = "rerank"
			case TokenASR:
				selected = "speech2text"
			case TokenTTS:
				selected = "tts"
			case TokenOCR:
				selected = "ocr"
			case TokenDocParse:
				selected = "doc_parse"
			case TokenToken, TokenTokens:
				if tokenLimitSet {
					return nil, fmt.Errorf("%w for model %s", errDuplicateModelTokenLimit, currentModelName)
				}
				p.nextToken()
				value, err := p.parseNumber()
				if err != nil || value < 0 {
					return nil, fmt.Errorf("nonnegative integer token limit required")
				}
				tokens = value
				tokenLimitSet = true
			case TokenThink:
				if thinking {
					return nil, fmt.Errorf("duplicate THINK for model %s", currentModelName)
				}
				thinking = true
			default:
				return nil, fmt.Errorf("unknown model option: %s", p.curToken.Value)
			}
			if selected != "" {
				if slices.Contains(types, selected) {
					return nil, fmt.Errorf("duplicate model capability %s for model %s", selected, currentModelName)
				}
				types = append(types, selected)
			}
			p.nextToken()
		}
		if len(types) == 0 {
			return nil, fmt.Errorf("model type required for %s", currentModelName)
		}
		if thinking && !slices.Contains(types, "chat") && !slices.Contains(types, "image2text") {
			return nil, fmt.Errorf("THINK requires chat or vision")
		}
		model := customModelDeclaration{Name: currentModelName, Types: types, MaxTokens: tokens, MaxDimension: maxDimension, Dimensions: dimensions}
		if thinking {
			value := true
			model.Thinking = &value
		}
		if cmd.Type == "api_create_provider_instance" && (model.Thinking != nil || model.MaxDimension != nil || slices.Contains(types, "ocr") || slices.Contains(types, "doc_parse")) {
			return nil, fmt.Errorf("unsupported New API model option")
		}
		models = append(models, model)
		if p.curToken.Type != TokenComma {
			break
		}
		if modelIndex == len(modelNames)-1 {
			return nil, fmt.Errorf("too many model configs")
		}
		p.nextToken()
	}
	if len(models) != len(modelNames) {
		return nil, fmt.Errorf("model config count must match model name count")
	}
	if p.curToken.Type != TokenSemicolon {
		return nil, fmt.Errorf("expected semicolon after options")
	}
	if err := p.expectSemicolon(); err != nil {
		return nil, err
	}
	p.nextToken()
	if p.curToken.Type != TokenEOF {
		return nil, fmt.Errorf("unexpected trailing model option")
	}
	cmd.Params["models"] = models
	return cmd, nil
}

// parseOpenaiChatCommand parses:
//
//	OPENAI_CHAT <chat_id> <message>
//	              [model <string>] [system <string>]
//	              [history <string>] [history_delimiter <string>]
//	              [temperature <float>] [max_tokens <int>] [stream <bool>]
//	              [top_p <float>] [frequency_penalty <float>] [presence_penalty <float>]
//	              [extra_body <json>]
//	              ;
//
// Named options can appear in any order. The chat_id and message are
// required positional args; everything else is optional with a default.
//
// `history` is captured as a single string in cmd.Params["history_raw"]
// and is split into turns by cmd.Params["history_delimiter"] (default
// ";") later in buildOpenaiChatRequestBody — this two-step split lets
// `history_delimiter` and `history` appear in either order on the
// command line. The chosen delimiter must not appear inside any
// message body.
//
// `extra_body` is well-formed JSON. The accepted keys are:
//
//			reference          bool
//			reference_metadata { include?: bool, fields?: string[] }
//			metadata_condition { logic?: "and"|"or", conditions?: [{key, operator, value}] }
//	 (See user_command.go:allowedExtraBodyKeys for the authoritative set)
func (p *Parser) parseOpenaiChatCommand() (*Command, error) {
	p.nextToken() // consume OPENAI_CHAT

	if p.curToken.Type == TokenIllegal && p.curToken.Value == "-" {
		dashCount := 0
		for p.curToken.Type == TokenIllegal && p.curToken.Value == "-" {
			dashCount++
			p.nextToken()
		}
		if dashCount <= 2 {
			switch strings.ToLower(p.curToken.Value) {
			case "h", "help":
				p.nextToken()
				if p.curToken.Type == TokenEOF {
					return NewCommand("openai_chat_help"), nil
				}
				return NewCommand("openai_chat_help"), p.finishServerCommand()
			}
		}
		return nil, fmt.Errorf("OPENAI_CHAT: only -h/--help takes no args; otherwise expected chat_id and message")
	}

	cmd := NewCommand("openai_chat")

	// Defaults — match the OpenAI spec / RAGFlow server behavior.
	cmd.Params["model"] = "model" // placeholder; server resolves to dialog.llm_id
	cmd.Params["temperature"] = 0.0
	cmd.Params["max_tokens"] = 0
	cmd.Params["stream"] = false

	// Required positional: <chat_id> <message>
	chatID, err := p.parseQuotedString()
	if err != nil {
		return nil, fmt.Errorf("OPENAI_CHAT: expected chat_id as first argument: %w", err)
	}
	cmd.Params["chat_id"] = chatID
	p.nextToken()

	message, err := p.parseQuotedString()
	if err != nil {
		return nil, fmt.Errorf("OPENAI_CHAT: expected message as second argument: %w", err)
	}
	cmd.Params["message"] = message
	p.nextToken()

	// Optional
	handleOption := func(name string) error {
		switch name {
		case "model", "system":
			v, err := p.parseQuotedString()
			if err != nil {
				return fmt.Errorf("OPENAI_CHAT %s: expected quoted string, got %s", name, p.curToken.Value)
			}
			cmd.Params[name] = v
			p.nextToken()
		case "temperature", "top_p", "frequency_penalty", "presence_penalty":
			negative := p.curToken.Value == "-" && p.curToken.Type == TokenIllegal
			if negative {
				p.nextToken()
			}
			v, err := p.parseFloat()
			if negative {
				v = -v
			}
			if err != nil {
				return fmt.Errorf("OPENAI_CHAT %s: expected number, got %s", name, p.curToken.Value)
			}
			cmd.Params[name] = v
			p.nextToken()
		case "max_tokens":
			v, err := p.parseNumber()
			if err != nil {
				return fmt.Errorf("OPENAI_CHAT max_tokens: expected integer, got %s", p.curToken.Value)
			}
			cmd.Params["max_tokens"] = v
			p.nextToken()
		case "stream":
			v, err := p.parseBool()
			if err != nil {
				return fmt.Errorf("OPENAI_CHAT %s: expected true|false, got %s", name, p.curToken.Value)
			}
			cmd.Params[name] = v
			// parseBool already advances the cursor.
		case "extra_body":
			raw, err := p.parseJSONLiteral()
			if err != nil {
				return fmt.Errorf("OPENAI_CHAT %s: %w", name, err)
			}
			cmd.Params[name] = raw
			p.nextToken()
		case "history":
			raw, err := p.parseQuotedString()
			if err != nil {
				return fmt.Errorf("OPENAI_CHAT history: expected quoted string, got %s", p.curToken.Value)
			}
			cmd.Params["history_raw"] = raw
			p.nextToken()
		case "history_delimiter":
			v, err := p.parseQuotedString()
			if err != nil {
				return fmt.Errorf("OPENAI_CHAT history_delimiter: expected quoted string, got %s", p.curToken.Value)
			}
			cmd.Params["history_delimiter"] = v
			p.nextToken()
		default:
			return fmt.Errorf("OPENAI_CHAT: unknown option %q (valid: model, system, history, history_delimiter, temperature, max_tokens, stream, top_p, frequency_penalty, presence_penalty, extra_body)", name)
		}
		return nil
	}

	// Named options, any order, until ';'.
optionsLoop:
	for {
		switch p.curToken.Type {
		case TokenSemicolon:
			if err := p.finishServerCommand(); err != nil {
				return nil, err
			}
			break optionsLoop
		case TokenEOF:
			break optionsLoop

		case TokenIdentifier, TokenQuotedString:
			name := p.curToken.Value
			if p.curToken.Type == TokenQuotedString {
				name = strings.Trim(name, "'\"")
			}
			p.nextToken()
			if err := handleOption(strings.ToLower(name)); err != nil {
				return nil, err
			}

		default:
			if !isKeyword(p.curToken.Type) {
				return nil, fmt.Errorf("OPENAI_CHAT: unexpected token %q in option list (valid options: model, system, history, history_delimiter, temperature, max_tokens, stream, top_p, frequency_penalty, presence_penalty, extra_body)", p.curToken.Value)
			}
			name := p.curToken.Value
			p.nextToken()
			if err := handleOption(strings.ToLower(name)); err != nil {
				return nil, err
			}
		}
	}

	return cmd, nil
}

// parseJSONLiteral consumes a TokenQuotedString whose payload is a JSON
// value (object, array, string, number, or boolean) and returns it as
// the original raw string (NOT decoded — the caller decides whether to
// embed it into a larger JSON object or pass it through as-is).
func (p *Parser) parseJSONLiteral() (string, error) {
	if p.curToken.Type != TokenQuotedString {
		return "", fmt.Errorf("expected JSON literal in single/double quotes, got %s", p.curToken.Value)
	}
	raw := p.curToken.Value
	// Validate it actually parses as JSON so we fail fast on
	// typos like `'{}' extra comma'` or `'not json'`.
	var probe interface{}
	if err := json.Unmarshal([]byte(raw), &probe); err != nil {
		return "", fmt.Errorf("invalid JSON literal %q: %w", raw, err)
	}
	return raw, nil
}

// parseBool accepts a TokenIdentifier "true"/"false"
func (p *Parser) parseBool() (bool, error) {
	switch strings.ToLower(p.curToken.Value) {
	case "true":
		p.nextToken()
		return true, nil
	case "false":
		p.nextToken()
		return false, nil
	}
	return false, fmt.Errorf("expected true or false, got %q", p.curToken.Value)
}

// historyRoleRegex matches the role prefix on a turn. The captured
// alternation is the role; the colon is required so we don't
// accidentally split on a word like "user:foo" appearing inside
// other content.
var historyRoleRegex = regexp.MustCompile(`(?i)^(user|assistant):`)

// defaultHistoryDelimiter is the turn separator used when the
// caller does not pass the `history_delimiter` option.
const defaultHistoryDelimiter = ";"

// parseHistory splits the history literal into a slice of
// {"role": ..., "content": ...} maps. Format:
//
//	"user:question one;assistant:answer one;user:question two"
//
// Turns are separated by `history_delimiter` (default `;`). Each
// segment must start with the role prefix `user:` or `assistant:`
// (case-insensitive).
func parseHistory(literal, delimiter string) ([]map[string]string, error) {
	if delimiter == "" {
		delimiter = defaultHistoryDelimiter
	}

	// Trim a single pair of surrounding quotes if present.
	s := strings.TrimSpace(literal)
	if len(s) >= 2 {
		first, last := s[0], s[len(s)-1]
		if (first == '"' && last == '"') || (first == '\'' && last == '\'') {
			s = s[1 : len(s)-1]
		}
	}

	raw := strings.Split(s, delimiter)
	turns := make([]map[string]string, 0, len(raw))
	for _, segment := range raw {
		segment = strings.TrimSpace(segment)
		if segment == "" {
			continue
		}
		m := historyRoleRegex.FindStringSubmatch(segment)
		if m == nil {
			return nil, fmt.Errorf("history segment %q must start with 'user:' or 'assistant:'", segment)
		}
		role := strings.ToLower(m[1])
		// Drop the "<role>:" prefix (m[0] is the whole match, e.g.
		// "user:"; we want the content AFTER the colon).
		content := strings.TrimPrefix(segment, m[0])
		turns = append(turns, map[string]string{
			"role":    role,
			"content": content,
		})
	}
	if len(turns) == 0 {
		return nil, fmt.Errorf("history is empty or unparseable: %q", literal)
	}
	return turns, nil
}

func parseModelNames(raw string) ([]string, error) {
	names := strings.Fields(raw)
	if len(names) == 0 || len(names) > 100 {
		return nil, fmt.Errorf("between 1 and 100 model names required")
	}
	seen := make(map[string]bool, len(names))
	for _, name := range names {
		if seen[name] {
			return nil, fmt.Errorf("duplicate model name: %s", name)
		}
		seen[name] = true
	}
	return names, nil
}

func (p *Parser) parseAPISetAPIKey() (*Command, error) {
	return p.parseAPIKeyCommand("api_set_api_key", true)
}
func (p *Parser) parseAPIKeyCommand(kind string, withValue bool) (*Command, error) {
	p.nextToken()
	cmd := NewCommand(kind)
	if withValue {
		if p.curToken.Type != TokenQuotedString || strings.TrimSpace(p.curToken.Value) == "" {
			return nil, fmt.Errorf("expected a quoted API key")
		}
		cmd.Params["api_key"] = p.curToken.Value
		p.nextToken()
	}
	if p.curToken.Type == TokenSemicolon {
		p.nextToken()
	}
	if p.curToken.Type != TokenEOF || strings.ContainsRune(p.lexer.input, 0) {
		return nil, fmt.Errorf("unexpected input after key")
	}
	return cmd, nil
}

func (p *Parser) parseAddAPIServer() (*Command, error) {
	p.nextToken() // consume API

	serverName, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	if strings.TrimSpace(serverName) == "" {
		return nil, fmt.Errorf("server name required")
	}
	p.nextToken() // consume server name

	if p.curToken.Type != TokenHost {
		return nil, fmt.Errorf("expected HOST")
	}
	p.nextToken()

	host, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	p.nextToken()

	_, _, err = validatedServerAddress(host)
	if err != nil {
		return nil, err
	}

	cmd := NewCommand("add_api_server")
	cmd.Params["server_name"] = serverName
	cmd.Params["host"] = host
	return cmd, p.finishServerCommand()
}

func (p *Parser) parseAddAdminServer() (*Command, error) {
	p.nextToken() // consume ADMIN

	if p.curToken.Type != TokenHost {
		return nil, fmt.Errorf("expected HOST")
	}
	p.nextToken()

	host, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	p.nextToken()

	_, _, err = validatedServerAddress(host)
	if err != nil {
		return nil, err
	}

	cmd := NewCommand("add_admin_server")
	cmd.Params["host"] = host
	return cmd, p.finishServerCommand()
}

func (p *Parser) parseDeleteAPIServer() (*Command, error) {
	p.nextToken() // consume API

	serverName, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	if strings.TrimSpace(serverName) == "" {
		return nil, fmt.Errorf("server name required")
	}
	p.nextToken() // consume server name

	cmd := NewCommand("delete_api_server")
	cmd.Params["server_name"] = serverName
	return cmd, p.finishServerCommand()
}

func (p *Parser) parseDeleteAdminServer() (*Command, error) {
	p.nextToken() // consume ADMIN

	cmd := NewCommand("delete_admin_server")
	return cmd, p.finishServerCommand()
}

func (p *Parser) parseAPIListAgents() (*Command, error) {
	p.nextToken()
	return NewCommand("api_list_agents"), p.finishParseCommand()
}

func (p *Parser) parseAPIListChats() (*Command, error) {
	p.nextToken()
	return NewCommand("api_list_chats"), p.finishParseCommand()
}

func (p *Parser) parseAPIListSearches() (*Command, error) {
	p.nextToken()
	return NewCommand("api_list_searches"), p.finishParseCommand()
}

func (p *Parser) parseAPIListDatasets() (*Command, error) {
	p.nextToken()
	return NewCommand("api_list_datasets"), p.finishParseCommand()
}

func (p *Parser) parseAPIListConfigs() (*Command, error) {
	p.nextToken()
	return NewCommand("api_list_configs"), p.finishParseCommand()
}

func (p *Parser) parseAPIListDatasetCommands() (*Command, error) {
	p.nextToken()
	reference, err := p.parseQuotedString()
	if err != nil || strings.TrimSpace(reference) == "" {
		return nil, fmt.Errorf("dataset ID or name required")
	}
	p.nextToken()
	switch p.curToken.Type {
	case TokenDocuments:
		return p.parseAPIListDatasetDocuments(reference)
	case TokenFiles:
		return p.parseAPIListDatasetFiles(reference)
	case TokenIngestion:
		return p.parseAPIListDatasetIngestionTasks(reference)
	default:
		return nil, fmt.Errorf("expected DOCUMENTS, FILES or INGESTION TASKS")
	}
}

func (p *Parser) parseAPIListDatasetDocuments(datasetID string) (*Command, error) {
	p.nextToken()
	cmd := NewCommand("api_list_dataset_documents")
	cmd.Params["dataset_id"] = datasetID
	return cmd, p.finishParseCommand()
}

func (p *Parser) parseAPIListDatasetFiles(name string) (*Command, error) {
	p.nextToken()
	cmd := NewCommand("api_list_dataset_files")
	cmd.Params["dataset_name"] = name
	return cmd, p.finishParseCommand()
}
func (p *Parser) parseAPIListDatasetIngestionTasks(name string) (*Command, error) {
	p.nextToken()
	if p.curToken.Type != TokenTasks {
		return nil, fmt.Errorf("expected TASKS")
	}
	p.nextToken()
	cmd := NewCommand("api_list_ingestion_tasks")
	cmd.Params["dataset_name"] = name
	return cmd, p.finishParseCommand()
}

func (p *Parser) parseAPIListAPIServers() (*Command, error) {
	p.nextToken()
	if p.curToken.Type != TokenServer {
		return nil, fmt.Errorf("expected SERVER after API")
	}
	p.nextToken()
	return NewCommand("api_list_api_servers"), p.finishServerCommand()
}

func (p *Parser) parseListProviderInstanceCommands(cmd *Command) (*Command, error) {
	if err := p.providerArgument(cmd, TokenInstance, "instance_name"); err != nil {
		return nil, err
	}
	switch p.curToken.Type {
	case TokenModels:
		return p.parseListProviderInstanceModels(cmd)
	case TokenTasks:
		return p.parseListProviderInstanceTasks(cmd)
	default:
		return nil, fmt.Errorf("expected MODELS or TASKS")
	}
}

func (p *Parser) parseListProviderInstanceModels(cmd *Command) (*Command, error) {
	p.nextToken()
	cmd.Type = "api_list_provider_instance_models"
	if p.curToken.Type == TokenSync {
		cmd.Type += "_sync"
		p.nextToken()
	}
	return p.finishProviderCommand(cmd)
}

func (p *Parser) parseListProviderInstanceTasks(cmd *Command) (*Command, error) {
	p.nextToken()
	cmd.Type = "api_list_provider_instance_tasks"
	return p.finishProviderCommand(cmd)
}

func (p *Parser) parseAPIShowVersion() (*Command, error) {
	p.nextToken()
	return NewCommand("api_show_version"), p.finishServerCommand()
}

func (p *Parser) parseAPIShowKey() (*Command, error) {
	return p.parseAPIKeyCommand("api_show_api_key", false)
}
