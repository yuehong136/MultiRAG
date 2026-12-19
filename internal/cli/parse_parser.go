package cli

import (
	"fmt"
	"multirag/internal/entity/models"
	"strings"
)

func (p *Parser) finishParseCommand() error {
	if p.curToken.Type != TokenSemicolon {
		return fmt.Errorf("expected semicolon")
	}
	p.nextToken()
	if p.curToken.Type != TokenEOF {
		return fmt.Errorf("unexpected trailing input")
	}
	return nil
}

func (p *Parser) parseFileCommand() (*Command, error) {
	if p.curToken.Type == TokenFile {
		return p.parseParseLocalFileCommand()
	}
	cmd := NewCommand("parse_file_user_command")
	if p.curToken.Type == TokenWith {
		p.nextToken()
		name, err := p.parseQuotedString()
		if err != nil {
			return nil, err
		}
		if _, err := modelSelectionPayload(name); err != nil {
			return nil, err
		}
		cmd.Params["composite_model_name"] = name
		p.nextToken()
	}
	key := "file"
	if p.curToken.Type == TokenURL {
		key = "url"
	} else if p.curToken.Type != TokenFile {
		return nil, fmt.Errorf("expected FILE or URL")
	}
	p.nextToken()
	value, err := p.parseQuotedString()
	if err != nil || strings.TrimSpace(value) == "" {
		return nil, fmt.Errorf("file input required")
	}
	if key == "url" {
		if err := models.ValidateOCRURL(value); err != nil {
			return nil, err
		}
	}
	cmd.Params[key] = value
	p.nextToken()
	if err := p.finishParseCommand(); err != nil {
		return nil, err
	}
	return cmd, nil
}

func (p *Parser) parseAPIShowProviderInstanceTask(provider, instance string) (*Command, error) {
	cmd := NewCommand("api_show_provider_instance_task")
	if p.curToken.Type != TokenTask {
		return nil, fmt.Errorf("expected TASK")
	}
	p.nextToken()
	id, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	if err := models.ValidateTaskID(id); err != nil {
		return nil, err
	}
	cmd.Params["task_id"] = id
	p.nextToken()
	cmd.Params["provider_name"], cmd.Params["instance_name"] = provider, instance
	if err := p.finishParseCommand(); err != nil {
		return nil, err
	}
	return cmd, nil
}
