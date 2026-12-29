package channels

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"strings"
	"time"

	"gorm.io/gorm"
	"multirag/internal/channels/core"
	"multirag/internal/dao"
)

// A channel announces readiness only after the provider handshake. A failed
// transport must release its session before the runtime retries this binding.
type providerEvents struct {
	publish func(core.Snapshot)
	stopped chan struct{}
}

func (e *providerEvents) events() *providerEvents { return e }
func (e *providerEvents) status(state string) {
	if e.publish != nil {
		e.publish(core.Snapshot{Status: state})
	}
}
func (e *providerEvents) finished() {
	if e.stopped != nil {
		close(e.stopped)
	}
}

type provider interface {
	core.Channel
	events() *providerEvents
}

func buildChannel(b binding) (provider, error) {
	// Private config still cannot redirect provider credentials to another host.
	for _, key := range []string{"api_url", "gateway_url", "api_base_url", "base_url", "ws_url", "webhook_host"} {
		if _, set := b.Credential[key]; set {
			return nil, errCredentials
		}
	}
	switch b.Provider {
	case "line":
		return newLineChannelFromConfig(b.ChannelID, b.Credential)
	case "feishu":
		return newFeishuChannelFromConfig(b.ChannelID, b.Credential)
	case "qqbot":
		return newQQBotChannelFromConfig(b.ChannelID, b.Credential)
	case "wecom":
		return newWeComChannelFromConfig(b.ChannelID, b.Credential)
	case "telegram":
		return newTelegramChannelFromConfig(b.ChannelID, b.Credential)
	case "discord":
		return newDiscordChannelFromConfig(b.ChannelID, b.Credential)
	case "dingtalk":
		return newDingTalkChannelFromConfig(b.ChannelID, b.Credential)
	default:
		return nil, errCredentials
	}
}

func noRedirect(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }

func runBot(ctx context.Context, db *gorm.DB, a core.Account, ch provider, publish func(core.Snapshot), handle core.Handler) error {
	if ch.AccountID() != a.ChannelID || ch.ChannelID() != a.Provider {
		return errCredentials
	}
	events := ch.events()
	events.publish = publish
	events.stopped = make(chan struct{})
	ch.SetMessageHandler(func(ctx context.Context, in core.IncomingMessage) error {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		msg := core.Message{Kind: "message", Seq: 1, ID: in.MessageID, ChatID: in.ChatID, SenderID: in.SenderID, Text: in.Text}
		switch in.ChatType {
		case "1", "dm", "p2p", "private":
			msg.ChatType = "dm"
		case "2", "group", "channel", "thread":
			msg.ChatType = "group"
		}
		if in.AccountID != a.ChannelID || in.Channel != a.Provider || !msg.AcceptedBy(a) {
			return nil
		}
		turn, cancel := context.WithTimeout(ctx, 3*time.Minute)
		defer cancel()
		answer, err := handle(turn, a, msg)
		if err == nil && strings.TrimSpace(answer) != "" {
			// The binding may have changed while the model was running.
			if err = dao.CurrentChannelAccount(turn, db, a); err == nil && turn.Err() == nil {
				err = ch.Send(turn, core.OutgoingMessage{Text: answer, ChatID: msg.ChatID, ReplyToMessageID: msg.ID})
			}
		}
		if err != nil && ctx.Err() == nil {
			events.status("error")
		}
		return err
	})
	if err := ch.Start(ctx); err != nil {
		return err
	}
	select {
	case <-ctx.Done():
	case <-events.stopped:
	}
	shutdown, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
	defer cancel()
	if err := ch.Stop(shutdown); err != nil {
		return err
	}
	return errors.New("standalone transport stopped")
}

// Provider responses can carry one-use credentials. Never follow a redirect
// or forward them to an arbitrary endpoint from a message.
func trustedURL(raw, scheme, domain, base string) bool {
	u, e := url.Parse(raw)
	if e != nil || u.User != nil || u.Fragment != "" || u.Host == "" {
		return false
	}
	if u.Scheme == scheme && u.Port() == "" && (u.Hostname() == domain || strings.HasSuffix(u.Hostname(), "."+domain)) {
		return true
	}
	// Only an explicitly injected loopback provider in a controlled test can
	// return insecure URLs. Operator credentials cannot set the origin.
	test, err := url.Parse(base)
	return err == nil && test.Hostname() == "127.0.0.1" && test.Host == u.Host && u.Scheme == strings.TrimSuffix(scheme, "s")
}

func splitReply(text string, limit int, measure func(rune) int) []string {
	var result []string
	start, n := 0, 0
	for i, r := range text {
		size := measure(r)
		if n+size > limit {
			result = append(result, text[start:i])
			start, n = i, 0
		}
		n += size
	}
	if start < len(text) {
		result = append(result, text[start:])
	}
	return result
}
