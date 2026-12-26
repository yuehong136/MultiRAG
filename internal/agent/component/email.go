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

package component

import (
	"context"
	"errors"
	"strings"

	"multirag/internal/agent/runtime"
	agenttool "multirag/internal/agent/tool"
)

func init() { Register("Email", newEmailComponent) }

type emailComponent struct {
	transport *agenttool.EmailTool
	sender    agenttool.EmailRequest
	fields    map[string]string
}

func newEmailComponent(params map[string]any) (Component, error) {
	port := 465
	if value := params["smtp_port"]; value != nil && value != "" {
		var err error
		_, flag := value.(bool)
		if port, err = toInt(value); flag || err != nil || port < 1 || port > 65535 {
			return nil, errors.New("email: invalid SMTP port")
		}
	}
	sender := agenttool.EmailRequest{
		SMTPHost: stringParam(params["smtp_server"]), SMTPPort: port,
		Username: stringParam(params["smtp_username"]), Password: stringParam(params["password"]),
		FromAddr: stringParam(params["email"]), SenderName: stringParam(params["sender_name"]),
	}
	if sender.Username == "" && sender.Password != "" {
		sender.Username = sender.FromAddr
	}
	fields := make(map[string]string)
	for _, key := range []string{"to_email", "cc_email", "subject", "content"} {
		fields[key] = stringParam(params[key])
	}
	return &emailComponent{transport: agenttool.NewEmailTool(), sender: sender, fields: fields}, nil
}

func (*emailComponent) Name() string { return "Email" }
func (*emailComponent) GetInputForm() map[string]any {
	return map[string]any{
		"to_email": map[string]any{"name": "To", "type": "line"},
		"cc_email": map[string]any{"name": "CC To", "type": "line", "optional": true},
		"subject":  map[string]any{"name": "Subject", "type": "line", "optional": true},
	}
}
func (*emailComponent) Inputs() map[string]string {
	return map[string]string{"to_email": "Recipient addresses", "cc_email": "Copy recipients", "subject": "Subject", "content": "Message body"}
}
func (*emailComponent) Outputs() map[string]string {
	return map[string]string{"success": "Whether SMTP accepted the message", "_ERROR": "Delivery error"}
}

func splitEmailAddresses(value string) []string {
	var addresses []string
	for _, part := range strings.FieldsFunc(value, func(r rune) bool { return strings.ContainsRune(",;\r\n", r) }) {
		if address := strings.TrimSpace(part); address != "" {
			addresses = append(addresses, address)
		}
	}
	return addresses
}

func (c *emailComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	state, _, _ := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
	_, forwarded := inputs["__cpn_id__"]
	resolve := func(key string) string {
		template := c.fields[key]
		if override, ok := inputs[key].(string); ok && !forwarded {
			template = override
		}
		return runtime.ResolveTemplateForDisplay(template, state)
	}
	req := c.sender
	req.ToAddrs = splitEmailAddresses(resolve("to_email"))
	req.CCAddrs = splitEmailAddresses(resolve("cc_email"))
	req.Subject = strings.NewReplacer("\r", "", "\n", "").Replace(resolve("subject"))
	if req.Subject == "" {
		req.Subject = "No Subject"
	}
	req.Body = resolve("content")
	if err := c.transport.Send(ctx, req); err != nil {
		// SMTP diagnostics may include private envelope data.
		message := "SMTP delivery could not be confirmed"
		if ctx.Err() != nil {
			message = ctx.Err().Error()
		}
		return map[string]any{"success": false, "_ERROR": message}, nil
	}
	return map[string]any{"success": true}, nil
}

func (c *emailComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	result, err := c.Invoke(ctx, inputs)
	if err != nil {
		return nil, err
	}
	out := make(chan map[string]any, 1)
	out <- result
	close(out)
	return out, nil
}
