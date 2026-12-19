package cli

import (
	"fmt"
	"strings"
)

// parseServerCommand handles local registry commands before either SQL grammar.
// It does not accept partial commands or silently discard trailing statements.
func (p *Parser) parseServerCommand(admin bool) (*Command, bool, error) {
	prefix := "api_"
	if admin {
		prefix = "admin_"
	}
	verb := p.curToken.Type
	next := p.peekToken.Type
	if verb == TokenRetrieve {
		cmd, err := p.parseSearchCommand()
		return cmd, true, err
	}
	if verb == TokenSave && next == TokenConfig {
		p.nextToken()
		p.nextToken()
		if p.curToken.Type != TokenAs {
			return nil, true, fmt.Errorf("expected AS after CONFIG")
		}
		p.nextToken()
		path, err := p.parseQuotedString()
		if err != nil {
			return nil, true, err
		}
		p.nextToken()
		cmd := NewCommand(prefix + "save_config_command")
		cmd.Params["path"] = path
		return cmd, true, p.finishServerCommand()
	}
	if (verb != TokenAdd && verb != TokenDelete && verb != TokenShow) || (next != TokenAPI && next != TokenAdmin) {
		return nil, false, nil
	}
	if verb == TokenAdd || verb == TokenDelete {
		p.nextToken()
		var cmd *Command
		var err error
		switch {
		case verb == TokenAdd && next == TokenAPI:
			cmd, err = p.parseAddAPIServer()
		case verb == TokenAdd:
			cmd, err = p.parseAddAdminServer()
		case next == TokenAPI:
			cmd, err = p.parseAPIDeleteAPIServer()
		default:
			cmd, err = p.parseAPIDeleteAdminServer()
		}
		if err == nil {
			cmd.Type = prefix + strings.TrimPrefix(cmd.Type, "api_")
		}
		return cmd, true, err
	}
	kind := "api"
	if next == TokenAdmin {
		kind = "admin"
	}
	p.nextToken()
	p.nextToken()

	if p.curToken.Type != TokenServer {
		return nil, true, fmt.Errorf("expected SERVER")
	}
	p.nextToken()
	cmd := NewCommand(prefix + "show_" + kind + "_server")
	if kind == "api" {
		name, err := p.parseQuotedString()
		if err != nil {
			return nil, true, err
		}
		p.nextToken()
		if strings.TrimSpace(name) == "" {
			return nil, true, fmt.Errorf("server name required")
		}
		cmd.Params["name"] = name
	}
	return cmd, true, p.finishServerCommand()
}

func (p *Parser) finishServerCommand() error {
	if p.curToken.Type != TokenSemicolon {
		return fmt.Errorf("expected semicolon")
	}
	p.nextToken()
	if p.curToken.Type != TokenEOF {
		return fmt.Errorf("unexpected input after command")
	}
	return nil
}
