package cli

import (
	"fmt"
	"strings"
)

// parseServerCommand handles local registry commands before either SQL grammar.
// It does not accept partial commands or silently discard trailing statements.
func (p *Parser) parseServerCommand() (*Command, bool, error) {
	verb := p.curToken.Type
	next := p.peekToken.Type
	if verb == TokenUse && (next == TokenAPI || next == TokenAdmin) {
		p.nextToken()
		p.nextToken()
		cmd := NewCommand("use_admin_server")
		if next == TokenAPI {
			name, err := p.parseQuotedString()
			if err != nil {
				return nil, true, err
			}
			if strings.TrimSpace(name) == "" {
				return nil, true, fmt.Errorf("server name required")
			}
			cmd.Type = "use_api_server"
			cmd.Params["name"] = name
			p.nextToken()
		}
		return cmd, true, p.finishServerCommand()
	}
	if verb == TokenLogin && next == TokenAdmin {
		p.nextToken()
		p.nextToken()
		email, err := p.parseQuotedString()
		if err != nil {
			return nil, true, err
		}
		p.nextToken()
		cmd := NewCommand("login_admin")
		cmd.Params["email"] = email
		if p.curToken.Type == TokenWith {
			p.nextToken()
			if p.curToken.Type != TokenPassword {
				return nil, true, fmt.Errorf("expected PASSWORD")
			}
			p.nextToken()
			password, err := p.parseQuotedString()
			if err != nil {
				return nil, true, err
			}
			cmd.Params["password"] = password
			p.nextToken()
		}
		return cmd, true, p.finishServerCommand()
	}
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
		cmd := NewCommand("save_config")
		cmd.Params["path"] = path
		return cmd, true, p.finishServerCommand()
	}
	if (verb != TokenAdd && verb != TokenDelete && verb != TokenShow && verb != TokenList) || (next != TokenAPI && next != TokenAdmin) {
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
			cmd, err = p.parseDeleteAPIServer()
		default:
			cmd, err = p.parseDeleteAdminServer()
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
	if verb == TokenList && kind != "api" {
		return nil, true, fmt.Errorf("LIST requires API SERVER")
	}
	action := map[int]string{TokenShow: "show", TokenList: "list"}[verb]
	cmd := NewCommand(action + "_" + kind + "_server")
	if kind == "api" && verb != TokenList {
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
