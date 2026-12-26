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

package tool

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/cloudwego/eino/components/tool"
	"github.com/cloudwego/eino/schema"
	"net"
	"net/mail"
	"net/smtp"
	"strconv"
	"strings"
	"time"
)

const emailToolName = "email"

const emailToolDescription = "Send an email via SMTP. Returns success/failure status."

// EmailRequest is the validated envelope shared by the canvas node and the
// standalone tool. Canvas-only settings are never model arguments.
type EmailRequest struct {
	SenderName string   `json:"-"`
	CCAddrs    []string `json:"-"`
	SMTPHost   string   `json:"smtp_host"`
	SMTPPort   int      `json:"smtp_port"`
	Username   string   `json:"username"`
	Password   string   `json:"password"`
	FromAddr   string   `json:"from_addr"`
	ToAddrs    []string `json:"to_addrs"`
	Subject    string   `json:"subject"`
	Body       string   `json:"body"`
}

// emailEnvelope is what the model sees.
type emailEnvelope struct {
	OK    bool   `json:"ok"`
	Error string `json:"_ERROR,omitempty"`
}

// EmailTool is the SMTP email
// sender tool. It composes an
// RFC 822 message and submits it via the stdlib net/smtp client. All
// authentication modes supported by net/smtp.Auth are available
// (PLAIN, LOGIN, CRAM-MD5) by selecting the appropriate creds.
type EmailTool struct {
	resolve Resolver
	sender  *EmailRequest
}

// NewEmailTool returns an EmailTool. There is no shared HTTPHelper
// (SMTP is not HTTP), so the constructor is the simplest possible.
func NewEmailTool() *EmailTool {
	return &EmailTool{}
}

// Info returns the tool's metadata for the chat model.
func (e *EmailTool) Info(_ context.Context) (*schema.ToolInfo, error) {
	if e.sender != nil {
		return &schema.ToolInfo{Name: emailToolName, Desc: emailToolDescription, ParamsOneOf: schema.NewParamsOneOfByParams(map[string]*schema.ParameterInfo{
			"to_email": {Type: schema.String, Desc: "Recipients.", Required: true}, "cc_email": {Type: schema.String, Desc: "Copy recipients."},
			"subject": {Type: schema.String, Desc: "Subject."}, "content": {Type: schema.String, Desc: "Message body.", Required: true},
		})}, nil
	}
	return &schema.ToolInfo{
		Name: emailToolName,
		Desc: emailToolDescription,
		ParamsOneOf: schema.NewParamsOneOfByParams(map[string]*schema.ParameterInfo{
			"smtp_host": {
				Type:     schema.String,
				Desc:     "SMTP server hostname (e.g. smtp.gmail.com).",
				Required: true,
			},
			"smtp_port": {
				Type:     schema.Integer,
				Desc:     "SMTP server port (e.g. 587 for STARTTLS, 465 for implicit TLS).",
				Required: true,
			},
			"username": {
				Type:     schema.String,
				Desc:     "SMTP authentication username. Empty for unauthenticated relay.",
				Required: false,
			},
			"password": {
				Type:     schema.String,
				Desc:     "SMTP authentication password (or app password for Gmail/Yahoo).",
				Required: false,
			},
			"from_addr": {
				Type:     schema.String,
				Desc:     "Sender email address (RFC 5322).",
				Required: true,
			},
			"to_addrs": {
				Type:     schema.Array,
				Desc:     "Recipient email addresses.",
				Required: true,
			},
			"subject": {
				Type:     schema.String,
				Desc:     "Email subject line.",
				Required: true,
			},
			"body": {
				Type:     schema.String,
				Desc:     "Email body (plain text).",
				Required: true,
			},
		}),
	}, nil
}

// buildEmailMessage composes the RFC 822 wire format: headers + blank
// line + body. Extracted so tests can verify subject / recipient
// inclusion without opening a real socket.
func buildEmailMessage(p EmailRequest) []byte {
	from := p.FromAddr
	if p.SenderName != "" {
		from = (&mail.Address{Name: p.SenderName, Address: p.FromAddr}).String()
	}
	var b strings.Builder
	b.WriteString("From: " + from + "\r\n")
	b.WriteString("To: " + strings.Join(p.ToAddrs, ", ") + "\r\n")
	if len(p.CCAddrs) > 0 {
		b.WriteString("Cc: " + strings.Join(p.CCAddrs, ", ") + "\r\n")
	}
	b.WriteString("Subject: " + p.Subject + "\r\n")
	b.WriteString("MIME-Version: 1.0\r\n")
	b.WriteString("Content-Type: text/plain; charset=UTF-8\r\n")
	b.WriteString("\r\n")
	b.WriteString(p.Body)
	b.WriteString("\r\n")
	return []byte(b.String())
}

// InvokableRun validates envelope headers, resolves and pins the SMTP host,
// and sends through a context-owned connection with explicit TLS policy.
func (e *EmailTool) InvokableRun(ctx context.Context, argsJSON string, _ ...tool.Option) (string, error) {
	var p EmailRequest
	if e.sender != nil {
		var fields map[string]string
		if err := json.Unmarshal([]byte(argsJSON), &fields); err != nil {
			return emailErrJSON(fmt.Errorf("invalid email fields")), err
		}
		p = *e.sender
		p.ToAddrs = splitEmailAddresses(fields["to_email"])
		p.CCAddrs = splitEmailAddresses(fields["cc_email"])
		p.Subject = strings.NewReplacer("\r", "", "\n", "").Replace(fields["subject"])
		if p.Subject == "" {
			p.Subject = "No Subject"
		}
		p.Body = fields["content"]
	} else if err := json.Unmarshal([]byte(argsJSON), &p); err != nil {
		return emailErrJSON(fmt.Errorf("email: parse arguments: %w", err)),
			fmt.Errorf("email: parse arguments: %w", err)
	}
	if err := e.Send(ctx, p); err != nil {
		if e.sender != nil {
			err = fmt.Errorf("SMTP delivery could not be confirmed")
		}
		return emailErrJSON(err), err
	}
	return emailJSON(emailEnvelope{OK: true}), nil
}

// Send delivers one message using the same transport policy on both paths.
func (e *EmailTool) Send(ctx context.Context, p EmailRequest) error {
	if err := validateEmailParams(&p); err != nil {
		return err
	}

	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	rawURL := "http://" + net.JoinHostPort(p.SMTPHost, strconv.Itoa(p.SMTPPort))
	var ip net.IP
	var resolveErr error
	if e.resolve != nil {
		_, ip, resolveErr = e.resolve(rawURL)
	} else {
		_, ip, resolveErr = ResolveAndValidateContext(ctx, rawURL)
	}
	if resolveErr != nil {
		return resolveErr
	}
	if err := sendSMTP(ctx, p, net.JoinHostPort(ip.String(), strconv.Itoa(p.SMTPPort))); err != nil {
		if ctx.Err() != nil {
			err = ctx.Err()
		} else if deadline, ok := ctx.Deadline(); ok && !time.Now().Before(deadline) {
			// The socket deadline and context timer share the deadline but
			// their notifications can race. Preserve the context contract
			// when the network timeout reaches that exact deadline first.
			var networkError net.Error
			if errors.As(err, &networkError) && networkError.Timeout() {
				err = context.DeadlineExceeded
			}
		}
		return fmt.Errorf("email: send: %w", err)
	}

	return nil
}

// validateEmailParams guards against obviously broken inputs. The
// upstream SMTP server will give a better error for malformed
// addresses, but the common case (empty / missing) is caught here.
func validateEmailParams(p *EmailRequest) error {
	switch {
	case p.SMTPHost == "":
		return fmt.Errorf("email: smtp_host is required")
	case p.SMTPPort <= 0 || p.SMTPPort > 65535:
		return fmt.Errorf("email: smtp_port must be in [1, 65535]")
	case p.FromAddr == "":
		return fmt.Errorf("email: from_addr is required")
	case len(p.ToAddrs) == 0:
		return fmt.Errorf("email: to_addrs is required and must be non-empty")
	case p.Subject == "":
		return fmt.Errorf("email: subject is required")
	}
	recipients := append(append([]string{p.FromAddr}, p.ToAddrs...), p.CCAddrs...)
	for _, header := range append(recipients, p.Subject, p.SenderName) {
		if strings.ContainsAny(header, "\r\n") {
			return fmt.Errorf("email: header contains newline")
		}
	}
	for _, address := range recipients {
		parsed, err := mail.ParseAddress(address)
		if err != nil || parsed.Address != address {
			return fmt.Errorf("email: invalid envelope address")
		}
	}
	if len(p.Body) > maxToolResponseBytes {
		return fmt.Errorf("email: body exceeds limit")
	}

	return nil
}

func emailJSON(env emailEnvelope) string {
	b, err := json.Marshal(env)
	if err != nil {
		return fmt.Sprintf(`{"_ERROR":"email: marshal result: %s"}`, err)
	}
	return string(b)
}

func emailErrJSON(err error) string {
	return emailJSON(emailEnvelope{Error: err.Error()})
}

// sendSMTP owns one connection and closes it when context cancellation interrupts
// a greeting, TLS handshake, authentication, or DATA write.
func sendSMTP(ctx context.Context, p EmailRequest, addr string) error {
	conn, err := (&net.Dialer{Timeout: 10 * time.Second}).DialContext(ctx, "tcp", addr)
	if err != nil {
		return err
	}
	defer conn.Close()
	rawConn := conn
	stop := context.AfterFunc(ctx, func() { _ = rawConn.Close() })
	defer stop()
	if deadline, ok := ctx.Deadline(); ok {
		_ = conn.SetDeadline(deadline)
	}
	if p.SMTPPort == 465 {
		secure := tls.Client(conn, &tls.Config{ServerName: p.SMTPHost, MinVersion: tls.VersionTLS12})
		if err = secure.HandshakeContext(ctx); err != nil {
			return err
		}
		conn = secure
	}
	client, err := smtp.NewClient(conn, p.SMTPHost)
	if err != nil {
		return err
	}
	defer client.Close()
	if p.SMTPPort != 465 {
		if ok, _ := client.Extension("STARTTLS"); ok {
			if err = client.StartTLS(&tls.Config{ServerName: p.SMTPHost, MinVersion: tls.VersionTLS12}); err != nil {
				return err
			}
		}
	}
	if p.Username != "" {
		if _, ok := client.TLSConnectionState(); !ok {
			return fmt.Errorf("SMTP authentication requires TLS")
		}
		if err = client.Auth(smtp.PlainAuth("", p.Username, p.Password, p.SMTPHost)); err != nil {
			return err
		}
	}
	if err = client.Mail(p.FromAddr); err != nil {
		return err
	}
	for _, to := range append(append([]string(nil), p.ToAddrs...), p.CCAddrs...) {
		if err = client.Rcpt(to); err != nil {
			return err
		}
	}
	writer, err := client.Data()
	if err != nil {
		return err
	}
	if _, err = writer.Write(buildEmailMessage(p)); err != nil {
		_ = writer.Close()
		return err
	}
	if err = writer.Close(); err != nil {
		return err
	}
	// The server accepted DATA. A disconnect during QUIT must not turn
	// this into a retryable delivery failure.
	_ = client.Quit()
	return nil
}

// WithResolver enables an explicitly trusted SMTP deployment configured by the
// operator. The default rejects private networks and pins the resolved address.
func (e *EmailTool) WithResolver(resolve Resolver) *EmailTool { e.resolve = resolve; return e }

func (e *EmailTool) ComponentSpec() ComponentSpec {
	return ComponentSpec{
		Inputs: map[string]string{
			"to_email": "Recipient email address list.",
			"cc_email": "Optional CC recipient list.",
			"content":  "Email body.",
			"subject":  "Email subject.",
		},
		Outputs: map[string]string{
			"success": "Whether the email was sent successfully.",
		},
		InputForm: map[string]any{
			"to_email": map[string]any{"name": "To", "type": "line"},
			"subject":  map[string]any{"name": "Subject", "type": "line", "optional": true},
			"cc_email": map[string]any{"name": "CC To", "type": "line", "optional": true},
		},
	}
}

func (e *EmailTool) BuildComponentOutputs(envelope map[string]any) map[string]any {
	ok, _ := envelope["ok"].(bool)
	return map[string]any{"success": ok}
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
