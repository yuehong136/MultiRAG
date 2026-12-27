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
	"math"
	"strconv"
	"strings"
)

// Parser implements a recursive descent parser for MultiRAG CLI commands.
// Command parsing is split by mode: admin-mode parse functions live in
// admin_parser.go, user-mode ones in user_parser.go, and helpers / shared
// leaf parsers stay here.
type Parser struct {
	lexer     *Lexer
	curToken  Token
	peekToken Token
}

// NewParser creates a new parser
func NewParser(input string) *Parser {
	l := NewLexer(input)
	p := &Parser{lexer: l}
	// Read two tokens to initialize curToken and peekToken
	p.nextToken()
	p.nextToken()
	return p
}

func (p *Parser) nextToken() {
	p.curToken = p.peekToken
	p.peekToken = p.lexer.NextToken()
}

// Parse parses the input and returns a Command. adminCommand selects the
// admin grammar (true) or the user grammar (false).
func (p *Parser) Parse(adminCommand bool) (*Command, error) {
	if strings.ContainsRune(p.lexer.input, 0) {
		return nil, fmt.Errorf("NUL is not allowed in commands")
	}
	if p.curToken.Type == TokenEOF {
		return nil, nil
	}

	// Check for meta commands (backslash commands)
	if p.curToken.Type == TokenIdentifier && strings.HasPrefix(p.curToken.Value, "\\") {
		return p.parseMetaCommand()
	}

	if looksLikeFilesystem(p.lexer.input) {
		return p.parseFileSystemCommands()
	}

	// Common local commands share one grammar in either mode.
	if cmd, handled, err := p.parseServerCommand(adminCommand); handled {
		return cmd, err
	}
	return p.parseSQLCommand(adminCommand)
}

func (p *Parser) parseFileSystemCommands() (*Command, error) {
	cmd := NewCommand("file_system_command")
	cmd.Params["command"] = p.lexer.input
	return cmd, nil
}

func (p *Parser) parseMetaCommand() (*Command, error) {
	cmd := NewCommand("meta")
	cmdName := strings.TrimPrefix(p.curToken.Value, "\\")
	cmd.Params["command"] = strings.ToLower(cmdName)

	// Parse arguments
	var args []string
	p.nextToken()
	for p.curToken.Type != TokenEOF {
		args = append(args, p.curToken.Value)
		p.nextToken()
	}
	cmd.Params["args"] = args

	return cmd, nil
}

func (p *Parser) parseSQLCommand(adminCommand bool) (*Command, error) {
	if p.curToken.Type != TokenIdentifier && !isKeyword(p.curToken.Type) {
		return nil, fmt.Errorf("expected command, got %s", p.curToken.Value)
	}

	if adminCommand {
		cmd, err := p.parseAdminCommand()
		if err == nil && (strings.HasPrefix(cmd.Type, "admin_") || cmd.Type == "show_role" || cmd.Type == "list_admin_ingestion_tasks") {
			if p.curToken.Type == TokenSemicolon {
				p.nextToken()
			}
			if p.curToken.Type != TokenEOF {
				return nil, fmt.Errorf("unexpected trailing input")
			}
		}
		return cmd, err
	}
	return p.parseUserCommand()
}

// parseAdminCommand dispatches admin-mode commands.
func (p *Parser) parseAdminCommand() (*Command, error) {
	switch p.curToken.Type {
	case TokenLogin:
		return p.parseAdminLoginUser()
	case TokenLogout:
		return p.parseAdminLogout()
	case TokenPing:
		return p.parseAdminPingServer()
	case TokenLive:
		return p.parseAdminLiveServer()
	case TokenHealth:
		return p.parseAdminHealthServer()
	case TokenList:
		return p.parseAdminListCommands()
	case TokenAdd:
		return p.parseAdminAddCommand()
	case TokenDelete:
		return p.parseAdminDeleteCommands()
	case TokenShow:
		return p.parseAdminShowCommands()
	case TokenStats:
		return p.parseAdminStatsCommands()
	case TokenCreate:
		return p.parseAdminCreateCommand()
	case TokenDrop:
		return p.parseAdminDropCommands()
	case TokenAlter:
		return p.parseAdminAlterCommands()
	case TokenStop:
		return p.parseAdminStopIngestionTasks()
	case TokenRemove:
		return p.parseAdminRemoveCommands()
	case TokenPurge:
		return p.parseAdminPurgeCommand()
	case TokenGrant:
		return p.parseAdminGrantCommands()
	case TokenRevoke:
		return p.parseAdminRevokeCommands()
	case TokenSet:
		return p.parseAdminSetCommand()
	case TokenReset:
		return p.parseAdminResetCommand()
	case TokenBenchmark:
		return p.parseBenchmarkCommand(true)
	case TokenStart:
		return p.parseAdminStartService()
	case TokenShutdown:
		return p.parseAdminShutdownCommands()
	case TokenRestart:
		return p.parseAdminRestart()
	case TokenCheck:
		return p.parseAdminCheck()
	case TokenEnable, TokenDisable:
		return p.parseAdminModelStatus()
	case TokenUse:
		return p.parseAdminUseCommand()
	case TokenMQ:
		return p.parseMessageQueueCommand()
	default:
		return nil, fmt.Errorf("unknown command: %s", p.curToken.Value)
	}
}

// parseUserCommand dispatches user-mode commands.
func (p *Parser) parseUserCommand() (*Command, error) {
	switch p.curToken.Type {
	case TokenStart:
		return p.parseUserStartIngestion()
	case TokenStop:
		return p.parseUserStopIngestion()
	case TokenChunk, TokenExplain:
		return p.parseDevChunk()
	case TokenLogin:
		return p.parseAPILoginUser()
	case TokenLogout:
		return p.parseAPILogout()
	case TokenPing:
		return p.parseAPIPingServer()
	case TokenRegister:
		return p.parseAPIRegister()
	case TokenList:
		return p.parseAPIListCommands()
	case TokenShow:
		return p.parseAPIShowCommands()
	case TokenCreate:
		return p.parseAPICreateCommands()
	case TokenDrop:
		return p.parseAPIDropCommands()
	case TokenAdd:
		return p.parseAPIAddCommands()
	case TokenDelete:
		return p.parseAPIDeleteCommands()
	case TokenAlter:
		return p.parseAPIAlterCommands()
	case TokenSet:
		return p.parseAPISetCommands()
	case TokenReset:
		return p.parseAPIResetCommands()
	case TokenImport:
		return p.parseAPIImport()
	case TokenInsert:
		return p.parseDevInsertCommand()
	case TokenSearch:
		return p.parseSearchCommand()
	case TokenParse:
		return p.parseParseCommands()
	case TokenBenchmark:
		return p.parseBenchmarkCommand(false)
	case TokenEnable:
		return p.parseAPIEnable()
	case TokenDisable:
		return p.parseAPIDisable()
	case TokenStream:
		return p.parseAPIStream()
	case TokenOpenaiChat:
		return p.parseOpenaiChat()
	case TokenChat:
		return p.parseAPIChat()
	case TokenThink:
		return p.parseAPIThink()
	case TokenEmbed:
		return p.parseInferenceCommand(false)
	case TokenReranker:
		return p.parseInferenceCommand(true)
	case TokenASR:
		return p.parseMediaCommand("asr")
	case TokenTTS:
		return p.parseMediaCommand("tts")
	case TokenOCR:
		return p.parseMediaCommand("ocr")
	case TokenUse:
		return p.parseAPIUseCommands()
	case TokenCheck:
		return p.parseAPICheck()
	case TokenGet:
		return p.parseDevGetCommand()
	case TokenUpdate:
		return p.parseDevUpdateCommand()
	case TokenRemove:
		return p.parseAPIRemove()
	default:
		return nil, fmt.Errorf("unknown command: %s", p.curToken.Value)
	}
}

func (p *Parser) expectPeek(tokenType int) error {
	if p.peekToken.Type != tokenType {
		return fmt.Errorf("expected %s, got %s", tokenTypeToString(tokenType), p.peekToken.Value)
	}
	p.nextToken()
	return nil
}

func (p *Parser) expectSemicolon() error {
	if p.curToken.Type == TokenSemicolon {
		return nil
	}
	if p.peekToken.Type == TokenSemicolon {
		p.nextToken()
		return nil
	}
	return fmt.Errorf("expected semicolon")
}

func isKeyword(tokenType int) bool {
	return tokenType >= TokenLogin && tokenType <= TokenExplain
}

// Helper functions for parsing
func (p *Parser) parseQuotedString() (string, error) {
	if p.curToken.Type != TokenQuotedString {
		return "", fmt.Errorf("expected quoted string, got %s", p.curToken.Value)
	}
	return p.curToken.Value, nil
}

func (p *Parser) parseIdentifier() (string, error) {
	if p.curToken.Type != TokenIdentifier {
		return "", fmt.Errorf("expected identifier, got %s", p.curToken.Value)
	}
	return p.curToken.Value, nil
}

func (p *Parser) parseVariableValue() (string, error) {
	sign := ""
	if p.curToken.Type == TokenIllegal && (p.curToken.Value == "-" || p.curToken.Value == "+") {
		sign = p.curToken.Value
		p.nextToken()
		if p.curToken.Type != TokenNumber && p.curToken.Type != TokenFloat {
			return "", fmt.Errorf("expected numeric variable value")
		}
	}
	switch p.curToken.Type {
	case TokenIdentifier, TokenQuotedString:
		return p.curToken.Value, nil
	case TokenNumber, TokenFloat:
		value := sign + p.curToken.Value
		return value, nil
	default:
		return "", fmt.Errorf("expected variable value")
	}
}

func (p *Parser) parseNumber() (int, error) {
	if p.curToken.Type != TokenNumber {
		return 0, fmt.Errorf("expected number, got %s", p.curToken.Value)
	}
	return strconv.Atoi(p.curToken.Value)
}

func (p *Parser) parseFloat() (float64, error) {
	if p.curToken.Type != TokenNumber && p.curToken.Type != TokenFloat {
		return 0, fmt.Errorf("expected number, got %s", p.curToken.Value)
	}
	value, err := strconv.ParseFloat(p.curToken.Value, 64)
	if err != nil || math.IsNaN(value) || math.IsInf(value, 0) {
		return 0, fmt.Errorf("finite number required")
	}
	return value, nil
}

func (p *Parser) parseIdentifierList() ([]string, error) {
	var list []string

	ident, err := p.parseIdentifier()
	if err != nil {
		return nil, err
	}
	list = append(list, ident)
	p.nextToken()

	for p.curToken.Type == TokenComma {
		p.nextToken()
		ident, err := p.parseIdentifier()
		if err != nil {
			return nil, err
		}
		list = append(list, ident)
		p.nextToken()
	}

	return list, nil
}

func tokenTypeToString(t int) string {
	// Simplified for error messages
	return fmt.Sprintf("token(%d)", t)
}

// ==================== Shared leaf parsers (both modes) ====================

func (p *Parser) parseBenchmarkCommand(admin bool) (*Command, error) {
	cmd := NewCommand("benchmark")

	p.nextToken() // consume BENCHMARK
	concurrency, err := p.parseNumber()
	if err != nil {
		return nil, err
	}
	cmd.Params["concurrency"] = concurrency

	p.nextToken()
	iterations, err := p.parseNumber()
	if err != nil {
		return nil, err
	}
	cmd.Params["iterations"] = iterations

	p.nextToken()
	// Parse user_statement
	var nestedCmd *Command
	if admin {
		if p.curToken.Type != TokenPing {
			return nil, fmt.Errorf("admin benchmarks require PING")
		}
		nestedCmd, err = p.parseAdminPingServer()
		if err == nil && nestedCmd.Type != "admin_ping_server" {
			return nil, fmt.Errorf("admin benchmarks require server PING")
		}
	} else {
		nestedCmd, err = p.parseUserStatement()
	}
	if err != nil {
		return nil, err
	}
	cmd.Params["command"] = nestedCmd

	return cmd, nil
}

func (p *Parser) parseUserStatement() (*Command, error) {
	switch p.curToken.Type {
	case TokenDelete:
		return p.parseAPIDeleteCommands()
	case TokenGet:
		return p.parseDevGetCommand()
	case TokenPing:
		return p.parseAPIPingServer()
	case TokenShow:
		return p.parseAPIShowCommands()
	case TokenCreate:
		return p.parseAPICreateCommands()
	case TokenDrop:
		return p.parseAPIDropCommands()
	case TokenAlter:
		return p.parseAPIAlterCommands()
	case TokenList:
		return p.parseAPIListCommands()
	case TokenParse:
		return p.parseParseCommands()
	case TokenImport:
		return p.parseAPIImport()
	case TokenInsert:
		return p.parseDevInsertCommand()
	case TokenSearch:
		return p.parseSearchCommand()
	case TokenUpdate:
		return p.parseDevUpdateCommand()
	case TokenRemove:
		return p.parseAPIRemove()
	default:
		return nil, fmt.Errorf("invalid user statement: %s", p.curToken.Value)
	}
}

// The outer admin parser checks EOF and accepts an optional semicolon.
func (p *Parser) finishProviderCommand(cmd *Command) (*Command, error) {
	if strings.ContainsRune(p.lexer.input, 0) {
		return nil, fmt.Errorf("invalid provider input")
	}
	if strings.HasPrefix(cmd.Type, "admin_") {
		return cmd, nil
	}
	if p.curToken.Type != TokenSemicolon {
		return nil, fmt.Errorf("expected semicolon")
	}
	p.nextToken()
	if p.curToken.Type != TokenEOF {
		return nil, fmt.Errorf("unexpected provider option")
	}
	return cmd, nil
}

// Never include a token value in a parse error, even for malformed credentials.
func (p *Parser) providerArgument(cmd *Command, token int, field string) error {
	if p.curToken.Type != token {
		return fmt.Errorf("expected %s", field)
	}
	p.nextToken()
	if p.curToken.Type != TokenQuotedString {
		return fmt.Errorf("expected quoted %s", field)
	}
	switch field {
	case "api_key", "new_api_key", "region", "base_url":
	default:
		if strings.TrimSpace(p.curToken.Value) == "" {
			return fmt.Errorf("empty %s", field)
		}
	}
	if _, exists := cmd.Params[field]; exists {
		return fmt.Errorf("duplicate %s", field)
	}
	cmd.Params[field] = p.curToken.Value
	p.nextToken()
	return nil
}

func (p *Parser) parseProviderList(prefix string) (*Command, error) {
	cmd := NewCommand(prefix + "list_provider_models")
	if err := p.providerArgument(cmd, TokenProvider, "provider_name"); err != nil {
		return nil, err
	}
	switch p.curToken.Type {
	case TokenModels:
		p.nextToken()
	case TokenInstances:
		cmd.Type = prefix + "list_provider_instances"
		p.nextToken()
	case TokenInstance:
		if prefix == "api_" {
			return p.parseListProviderInstanceCommands(cmd)
		}
		if err := p.providerArgument(cmd, TokenInstance, "instance_name"); err != nil {
			return nil, err
		}
		if p.curToken.Type != TokenModels {
			return nil, fmt.Errorf("expected MODELS")
		}
		p.nextToken()
		cmd.Type = prefix + "list_provider_instance_models"
	default:
		return nil, fmt.Errorf("expected MODELS, INSTANCE or INSTANCES")
	}
	return p.finishProviderCommand(cmd)
}

func (p *Parser) parseProviderShow(prefix string) (*Command, error) {
	cmd := NewCommand(prefix + "show_provider")
	if err := p.providerArgument(cmd, TokenProvider, "provider_name"); err != nil {
		return nil, err
	}
	switch p.curToken.Type {
	case TokenModel:
		cmd.Type += "_model"
		if err := p.providerArgument(cmd, TokenModel, "model_name"); err != nil {
			return nil, err
		}
	case TokenInstance:
		cmd.Type += "_instance"
		if err := p.providerArgument(cmd, TokenInstance, "instance_name"); err != nil {
			return nil, err
		}
		if p.curToken.Type == TokenBalance {
			p.nextToken()
			cmd.Type += "_balance"
		}
	}
	return p.finishProviderCommand(cmd)
}
func (p *Parser) parseProviderAlter(prefix string) (*Command, error) {
	cmd := NewCommand(prefix + "alter_provider_instance")
	if err := p.providerArgument(cmd, TokenProvider, "provider_name"); err != nil {
		return nil, err
	}
	if err := p.providerArgument(cmd, TokenInstance, "instance_name"); err != nil {
		return nil, err
	}
	if p.curToken.Type != TokenName && p.curToken.Type != TokenKey {
		return nil, fmt.Errorf("expected NAME or KEY")
	}
	for p.curToken.Type == TokenName || p.curToken.Type == TokenKey {
		field := "new_instance_name"
		if p.curToken.Type == TokenKey {
			field = "new_api_key"
		}
		if err := p.providerArgument(cmd, p.curToken.Type, field); err != nil {
			return nil, err
		}
	}
	return p.finishProviderCommand(cmd)
}

func (p *Parser) parseProviderCheck(admin bool) (*Command, error) {
	cmd := NewCommand("check_provider_with_key")
	if err := p.providerArgument(cmd, TokenProvider, "provider_name"); err != nil {
		return nil, err
	}
	if admin && p.curToken.Type == TokenInstance {
		cmd.Type = "admin_check_provider_instance"
		if err := p.providerArgument(cmd, TokenInstance, "instance_name"); err != nil {
			return nil, err
		}
		return p.finishProviderCommand(cmd)
	}
	if admin {
		cmd.Type = "admin_check_provider_with_key"
	}
	if err := p.providerArgument(cmd, TokenRegion, "region"); err != nil {
		return nil, err
	}
	if err := p.providerArgument(cmd, TokenKey, "api_key"); err != nil {
		return nil, err
	}
	if p.curToken.Type == TokenURL {
		if err := p.providerArgument(cmd, TokenURL, "base_url"); err != nil {
			return nil, err
		}
	}
	return p.finishProviderCommand(cmd)
}
