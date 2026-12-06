package cli

import (
	"fmt"
	"strings"
)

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

// DROP MODEL 'name' FROM 'provider' 'instance'; also accepts explicit keywords.
func (p *Parser) parseDropInstanceModel() (*Command, error) {
	p.nextToken()
	model, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	names, err := parseModelNames(model)
	if err != nil {
		return nil, err
	}
	p.nextToken()
	if p.curToken.Type != TokenFrom {
		return nil, fmt.Errorf("expected FROM")
	}
	p.nextToken()
	if p.curToken.Type == TokenProvider {
		p.nextToken()
	}
	provider, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	p.nextToken()
	if p.curToken.Type == TokenInstance {
		p.nextToken()
	}
	instance, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	p.nextToken()
	if p.curToken.Type == TokenSemicolon {
		p.nextToken()
	}
	if p.curToken.Type != TokenEOF {
		return nil, fmt.Errorf("unexpected trailing DROP MODEL input")
	}
	cmd := NewCommand("drop_instance_model")
	cmd.Params["model_names"], cmd.Params["provider_name"], cmd.Params["instance_name"] = names, provider, instance
	return cmd, nil
}
