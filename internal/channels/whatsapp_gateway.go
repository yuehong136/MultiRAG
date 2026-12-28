package channels

import (
	"bufio"
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/gorilla/websocket"
)

var errGateway = errors.New("WhatsApp gateway unavailable")

type gateway struct {
	done   <-chan struct{}
	addr   string
	token  string
	client *http.Client
}

// The managed node entry point accepts an ephemeral port. Read its readiness
// line instead of probing a fixed port which may belong to another supervisor.
func launchGateway(ctx context.Context, entry, dir string) (*gateway, func(), error) {
	if !filepath.IsAbs(dir) || !filepath.IsAbs(entry) {
		return nil, nil, errGateway
	}
	key := make([]byte, 32)
	rand.Read(key)
	g := &gateway{token: hex.EncodeToString(key), client: &http.Client{
		Timeout: 10 * time.Second, Transport: &http.Transport{MaxIdleConnsPerHost: 8},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}}
	cmd := exec.Command("node", entry)
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "WHATSAPP_GATEWAY_HOST=127.0.0.1", "WHATSAPP_GATEWAY_PORT=0", "WHATSAPP_GATEWAY_DATA_DIR=" + dir, "WHATSAPP_GATEWAY_TOKEN=" + g.token}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, nil, errGateway
	}
	if err = cmd.Start(); err != nil {
		return nil, nil, errGateway
	}
	done := make(chan struct{})
	ready := make(chan string, 1)
	go func() {
		defer close(done)
		in := bufio.NewReader(stdout)
		line, _, _ := in.ReadLine()
		const banner = "WhatsApp gateway listening on port "
		if s, ok := strings.CutPrefix(string(line), banner); ok {
			if port, err := strconv.ParseUint(s, 10, 16); err == nil && port != 0 {
				ready <- "127.0.0.1:" + strconv.Itoa(int(port))
			}
		}
		_, _ = io.Copy(io.Discard, in)
		_ = cmd.Wait()
	}()
	stop := func() {
		g.client.CloseIdleConnections()
		_ = cmd.Process.Signal(os.Interrupt)
		select {
		case <-done:
		case <-time.After(10 * time.Second):
			_ = cmd.Process.Kill()
			<-done
		}
	}
	select {
	case <-ctx.Done():
	case <-done:
	case <-time.After(20 * time.Second):
	case g.addr = <-ready:
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://"+g.addr+"/health", nil)
		if err == nil {
			if resp, e := g.client.Do(req); e == nil {
				var health struct {
					OK bool `json:"ok"`
				}
				e = json.NewDecoder(io.LimitReader(resp.Body, 1024)).Decode(&health)
				resp.Body.Close()
				if e == nil && resp.StatusCode == http.StatusOK && health.OK {
					g.done = done
					return g, stop, nil
				}
			}
		}
	}
	stop()
	return nil, nil, errGateway
}

func (g *gateway) headers(key string) http.Header {
	mac := hmac.New(sha256.New, []byte(g.token))
	mac.Write([]byte(key))
	return http.Header{"Authorization": {"Bearer " + hex.EncodeToString(mac.Sum(nil))}, "Content-Type": {"application/json"}}
}

func (g *gateway) post(ctx context.Context, key, action string, body any, result any) error {
	data, err := json.Marshal(body)
	if err != nil || len(data) > 64<<10 {
		return errGateway
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://"+g.addr+"/whatsapp/"+key+"/"+action, bytes.NewReader(data))
	if err != nil {
		return errGateway
	}
	req.Header = g.headers(key)
	resp, err := g.client.Do(req)
	if err != nil {
		return errGateway
	}
	defer resp.Body.Close()
	var r struct {
		Code *int            `json:"code"`
		Data json.RawMessage `json:"data"`
	}
	if resp.StatusCode != http.StatusOK || json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(&r) != nil || r.Code == nil || *r.Code != 0 || len(r.Data) == 0 {
		return errGateway
	}
	if result != nil {
		if json.Unmarshal(r.Data, result) != nil {
			return errGateway
		}
	} else if string(r.Data) != "true" {
		return errGateway
	}
	return nil
}

func (g *gateway) connect(ctx context.Context, key string, cursor int64) (*websocket.Conn, error) {
	url := "ws://" + g.addr + "/whatsapp/" + key + "/events/ws?after=" + strconv.FormatInt(cursor, 10)
	dialer := websocket.Dialer{HandshakeTimeout: 10 * time.Second}
	conn, resp, err := dialer.DialContext(ctx, url, g.headers(key))
	if err != nil {
		if resp != nil {
			resp.Body.Close()
		}
		return nil, errGateway
	}
	conn.SetReadLimit(1 << 20)
	return conn, nil
}
