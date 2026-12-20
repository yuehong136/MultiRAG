package component

import (
	"encoding/json"
	"fmt"
	"path"
	"strings"
	"unicode"

	"github.com/cloudwego/eino/flow/agent/react"
	"github.com/cloudwego/eino/schema"
)

func collectArtifacts(messages *react.Iterator[*schema.Message]) ([]map[string]any, error) {
	seen := map[string]bool{}
	out := []map[string]any{}
	for {
		msg, ok, err := messages.Next()
		if err != nil || !ok {
			return out, err
		}
		if msg == nil || msg.Role != schema.Tool {
			continue
		}
		for _, artifact := range toolArtifacts(msg) {
			url := artifact["url"].(string)
			if !seen[url] {
				seen[url] = true
				out = append(out, artifact)
			}
		}
	}
}

func toolArtifacts(msg *schema.Message) []map[string]any {
	content := msg.Content
	if content == "" {
		for _, part := range msg.UserInputMultiContent {
			if part.Type == schema.ChatMessagePartTypeText && part.Text != "" {
				content = part.Text
				break
			}
		}
	}
	var envelope struct {
		Artifacts []json.RawMessage `json:"_ARTIFACTS"`
	}
	if json.Unmarshal([]byte(content), &envelope) != nil {
		return nil
	}
	var out []map[string]any
	for _, raw := range envelope.Artifacts {
		var entry struct {
			Name     string
			URL      string
			MIMEType string `json:"mime_type"`
		}
		if json.Unmarshal(raw, &entry) != nil || strings.TrimSpace(entry.Name) == "" {
			continue
		}
		// Only relative file references produced by this service are embedded.
		if !strings.HasPrefix(entry.URL, "/") || strings.HasPrefix(entry.URL, "//") || strings.ContainsAny(entry.URL, "\\()<>") || strings.IndexFunc(entry.URL, unicode.IsSpace) >= 0 {
			continue
		}
		item := map[string]any{"name": entry.Name, "url": entry.URL}
		if entry.MIMEType != "" {
			item["mime_type"] = entry.MIMEType
		}
		out = append(out, item)
	}
	return out
}

func artifactMarkdown(artifacts []map[string]any, existing string) string {
	var out strings.Builder
	escape := strings.NewReplacer("\\", "\\\\", "[", "\\[", "]", "\\]", "\n", " ", "\r", " ")
	for _, file := range artifacts {
		url := file["url"].(string)
		if strings.Contains(existing, url) {
			continue
		}
		name := escape.Replace(file["name"].(string))
		mime, _ := file["mime_type"].(string)
		image := strings.HasPrefix(mime, "image/")
		if mime == "" {
			filename, _, _ := strings.Cut(url, "?")
			switch strings.ToLower(path.Ext(filename)) {
			case ".png", ".jpg", ".jpeg", ".gif", ".webp":
				image = true
			}
		}
		if image {
			fmt.Fprintf(&out, "\n\n![%s](%s)", name, url)
		} else {
			fmt.Fprintf(&out, "\n\n[Download %s](%s)", name, url)
		}
	}
	return out.String()
}
