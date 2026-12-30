package models

import (
	"bufio"
	"fmt"
	"io"
	"strings"
)

// nextOpenAIStreamData preserves legacy line framing for existing providers.
// Event-framed providers join data fields according to the SSE protocol.
func nextOpenAIStreamData(scanner *bufio.Scanner, events bool) (string, bool, error) {
	var fields []string
	size := 0
	for scanner.Scan() {
		line := scanner.Text()
		if events && line == "" && len(fields) > 0 {
			return strings.Join(fields, "\n"), true, nil
		}
		if !strings.HasPrefix(line, "data:") {
			continue
		}
		value := strings.TrimPrefix(line, "data:")
		if !events {
			value = strings.TrimSpace(value)
			if value != "" {
				return value, true, nil
			}
			continue
		}
		value = strings.TrimPrefix(value, " ")
		size += len(value) + 1
		if size > 4*1024*1024 {
			return "", false, fmt.Errorf("model SSE event exceeds size limit")
		}
		fields = append(fields, value)
	}
	if err := scanner.Err(); err != nil {
		return "", false, err
	}
	if len(fields) > 0 {
		return "", false, fmt.Errorf("incomplete model SSE event: %w", io.ErrUnexpectedEOF)
	}
	return "", false, nil
}

// Jina-VLM can return either SSE or native newline-delimited JSON. Select
// framing once per request. Only its native protocol permits a clean EOF.
type chatEventReader struct {
	*bufio.Scanner
	native bool
	events bool
}

func newChatEventReader(body io.Reader, driver *openAIChatDriver, events bool) *chatEventReader {
	native := false
	if driver != nil && driver.provider == "jina" {
		reader := bufio.NewReader(body)
		for {
			prefix, err := reader.Peek(1)
			if err != nil {
				break
			}
			if !strings.ContainsAny(string(prefix), " \r\n\t") {
				native = prefix[0] == '{'
				break
			}
			_, _ = reader.Discard(1)
		}
		body = reader
		events = true
	}
	scanner := bufio.NewScanner(body)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	return &chatEventReader{Scanner: scanner, native: native, events: events}
}

func (r *chatEventReader) next() (string, bool, error) {
	if !r.native {
		return nextOpenAIStreamData(r.Scanner, r.events)
	}
	for r.Scan() {
		if data := strings.TrimSpace(r.Text()); data != "" {
			return data, true, nil
		}
	}
	if err := r.Err(); err != nil {
		return "", false, err
	}
	return "[DONE]", true, nil
}
