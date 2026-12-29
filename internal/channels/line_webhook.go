package channels

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"multirag/internal/channels/core"
)

type lineWebhookServer struct {
	server   *http.Server
	channels map[string]*lineChannel
}

var lineServers = struct {
	sync.Mutex
	byPort map[int]*lineWebhookServer
}{byPort: make(map[int]*lineWebhookServer)}

func acquireLineWebhookServer(c *lineChannel) (*lineWebhookServer, error) {
	lineServers.Lock()
	defer lineServers.Unlock()
	port := c.config.WebhookPort
	if s := lineServers.byPort[port]; s != nil {
		if s.channels[c.accountID] != nil {
			return nil, errors.New("duplicate LINE account")
		}
		s.channels[c.accountID] = c
		return s, nil
	}
	ln, err := net.Listen("tcp4", net.JoinHostPort("127.0.0.1", strconv.Itoa(port)))
	if err != nil {
		return nil, err
	}
	s := &lineWebhookServer{channels: map[string]*lineChannel{c.accountID: c}}
	s.server = &http.Server{Handler: s, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second, WriteTimeout: 15 * time.Second, IdleTimeout: 30 * time.Second, MaxHeaderBytes: 16 << 10}
	lineServers.byPort[port] = s
	go func() {
		if err := s.server.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			lineServers.Lock()
			defer lineServers.Unlock()
			if lineServers.byPort[port] == s {
				delete(lineServers.byPort, port)
				for _, channel := range s.channels {
					channel.status("error")
					channel.finished()
				}
			}
		}
	}()
	return s, nil
}

func (s *lineWebhookServer) unregister(ctx context.Context, c *lineChannel) error {
	lineServers.Lock()
	delete(s.channels, c.accountID)
	if len(s.channels) > 0 {
		lineServers.Unlock()
		return nil
	}
	if lineServers.byPort[c.config.WebhookPort] == s {
		delete(lineServers.byPort, c.config.WebhookPort)
	}
	lineServers.Unlock()
	if err := s.server.Shutdown(ctx); err != nil {
		_ = s.server.Close()
		return err
	}
	return nil
}

const lineBodyLimit = 1 << 20

func (s *lineWebhookServer) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	parts := strings.Split(r.URL.EscapedPath(), "/")
	if len(parts) != 4 || parts[1] != "line" || parts[3] != "webhook" {
		http.NotFound(w, r)
		return
	}
	lineServers.Lock()
	c := s.channels[parts[2]]
	lineServers.Unlock()
	if c == nil {
		http.NotFound(w, r)
		return
	}
	if r.Method != http.MethodPost {
		w.Header().Set("Allow", http.MethodPost)
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}
	body, err := io.ReadAll(io.LimitReader(r.Body, lineBodyLimit+1))
	if err != nil {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	if len(body) > lineBodyLimit {
		w.WriteHeader(http.StatusRequestEntityTooLarge)
		return
	}
	mac := hmac.New(sha256.New, []byte(c.config.ChannelSecret))
	mac.Write(body)
	sig := r.Header.Values("X-Line-Signature")
	if len(sig) != 1 || !hmac.Equal([]byte(sig[0]), []byte(base64.StdEncoding.EncodeToString(mac.Sum(nil)))) {
		w.WriteHeader(http.StatusForbidden)
		return
	}
	var batch struct {
		Events []lineEvent `json:"events"`
	}
	if json.Unmarshal(body, &batch) != nil || batch.Events == nil || len(batch.Events) > 100 {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	for _, event := range batch.Events {
		m, ok := c.normalizeEvent(event)
		if ok && !c.enqueue(s, m, event.ReplyToken) {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
	}
	w.WriteHeader(http.StatusOK)
}

type lineEvent struct {
	Type       string `json:"type"`
	ReplyToken string `json:"replyToken"`
	Source     struct {
		Type    string `json:"type"`
		UserID  string `json:"userId"`
		GroupID string `json:"groupId"`
		RoomID  string `json:"roomId"`
	} `json:"source"`
	Message struct {
		Type string `json:"type"`
		ID   string `json:"id"`
		Text string `json:"text"`
	} `json:"message"`
}

func (c *lineChannel) normalizeEvent(e lineEvent) (core.IncomingMessage, bool) {
	if e.Type != "message" || e.Message.Type != "text" || len(c.allowed) > 0 && !c.allowed[e.Source.UserID] {
		return core.IncomingMessage{}, false
	}
	msg := core.Message{Kind: "message", Seq: 1, ChatType: "group", SenderID: e.Source.UserID, ID: e.Message.ID, Text: e.Message.Text}
	switch e.Source.Type {
	case "user":
		msg.ChatType, msg.ChatID = "dm", e.Source.UserID
	case "group":
		msg.ChatID = e.Source.GroupID
	case "room":
		msg.ChatID = e.Source.RoomID
	default:
		return core.IncomingMessage{}, false
	}
	if !msg.AcceptedBy(core.Account{Provider: c.ChannelID()}) {
		return core.IncomingMessage{}, false
	}
	return core.IncomingMessage{Channel: c.ChannelID(), AccountID: c.accountID, ChatID: msg.ChatID, ChatType: msg.ChatType, SenderID: msg.SenderID, MessageID: msg.ID, Text: msg.Text}, true
}
