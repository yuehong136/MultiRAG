package models

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"sort"
	"strings"
	"time"
)

const nvidiaCatalogPageSize = 500

type nvidiaEndpoint struct {
	Name        string `json:"name"`
	DisplayName string `json:"displayName"`
	Labels      []struct {
		Key        string   `json:"key"`
		Values     []string `json:"values"`
		Unresolved []string `json:"unresolvedValues"`
	} `json:"labels"`
	Attributes []struct {
		Key   string          `json:"key"`
		Value json.RawMessage `json:"value"`
	} `json:"attributes"`
}

func nvidiaPublisher(value string) string {
	return strings.ReplaceAll(strings.ToLower(strings.TrimSpace(value)), "_", "-")
}

func (e nvidiaEndpoint) activeName(now time.Time) string {
	free, publisher := false, ""
	for _, label := range e.Labels {
		switch label.Key {
		case "nimType":
			for _, v := range label.Values {
				if v == "Free Endpoint" {
					free = true
				}
			}
		case "publisher":
			if len(label.Unresolved) > 0 {
				publisher = nvidiaPublisher(label.Unresolved[0])
			}
		}
	}
	name := e.DisplayName
	if name == "" {
		name = e.Name
	}
	if !free || publisher == "" || name == "" {
		return ""
	}
	for _, attr := range e.Attributes {
		if attr.Key != "DEPRECATION" {
			continue
		}
		var raw string
		if json.Unmarshal(attr.Value, &raw) != nil {
			return ""
		}
		cutoff, err := time.Parse("01/02/2006", raw)
		if err != nil || !cutoff.After(now) {
			return ""
		}
	}
	return publisher + "/" + name
}

func (n *NVIDIAModel) endpointPage(ctx context.Context, page int) ([]json.RawMessage, int, error) {
	query := url.Values{"q": {fmt.Sprintf(`{"page":%d,"pageSize":%d}`, page, nvidiaCatalogPageSize)}, "group-labels-by-labelset": {"true"}}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "https://api.ngc.nvidia.com/v2/search/catalog/resources/ENDPOINT?"+query.Encode(), nil)
	if err != nil {
		return nil, 0, err
	}
	req.Header.Set("Accept", "application/json")
	// No credential, cookie jar or redirects on the public NGC request.
	client := http.Client{Transport: n.httpClient.Transport, CheckRedirect: rejectModelRedirect, Timeout: n.httpClient.Timeout}
	resp, err := client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, 0, ctx.Err()
		}
		return nil, 0, errors.New("NVIDIA endpoint catalog unavailable")
	}
	defer resp.Body.Close()
	var groups struct {
		Results []struct {
			Group     string            `json:"groupValue"`
			Total     *int              `json:"totalCount"`
			Resources []json.RawMessage `json:"resources"`
		} `json:"results"`
	}
	invalid := errors.New("invalid NVIDIA endpoint catalog")
	if resp.StatusCode != http.StatusOK || decodeBoundedModelJSON(resp.Body, &groups) != nil {
		if ctx.Err() != nil {
			return nil, 0, ctx.Err()
		}
		return nil, 0, invalid
	}
	var resources []json.RawMessage
	var total int
	for _, g := range groups.Results {
		if g.Group != "ENDPOINT" {
			continue
		}
		if total != 0 || g.Total == nil || *g.Total < 1 || *g.Total > 2000 || len(g.Resources) == 0 {
			return nil, 0, invalid
		}
		resources, total = g.Resources, *g.Total
	}
	if total == 0 {
		return nil, 0, invalid
	}
	return resources, total, nil
}

func (n *NVIDIAModel) activeEndpoints(ctx context.Context) (map[string]bool, error) {
	active := make(map[string]bool)
	now := time.Now().UTC()
	seen := make(map[[sha256.Size]byte]bool)
	total := 0
	for offset := 0; total == 0 || offset < total; offset += nvidiaCatalogPageSize {
		rows, count, err := n.endpointPage(ctx, offset/nvidiaCatalogPageSize)
		if err != nil {
			return nil, err
		}
		if (total != 0 && total != count) || len(rows) != min(nvidiaCatalogPageSize, count-offset) {
			return nil, errors.New("incomplete NVIDIA endpoint catalog")
		}
		total = count
		raw, _ := json.Marshal(rows)
		hash := sha256.Sum256(raw)
		if seen[hash] {
			return nil, errors.New("repeated NVIDIA endpoint page")
		}
		seen[hash] = true
		for _, resource := range rows {
			var endpoint nvidiaEndpoint
			if json.Unmarshal(resource, &endpoint) == nil {
				if key := endpoint.activeName(now); key != "" {
					active[key] = true
				}
			}
		}
	}
	return active, ctx.Err()
}

// ListModels only enriches IDs returned by this connection. A static entry
// neither grants entitlement nor adds another provider's model to the result.
func (n *NVIDIAModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelOperationConfig(ctx, api, 30*time.Second)
	defer cancel()
	base, err := resolveModelBaseURL(n.BaseURL, local.Region)
	if err != nil {
		return nil, err
	}
	origin, err := url.Parse(base)
	if err != nil || origin.User != nil || origin.RawQuery != "" || origin.Fragment != "" || origin.Hostname() == "" {
		return nil, errors.New("invalid NVIDIA model endpoint")
	}
	hosted := strings.EqualFold(origin.Hostname(), "integrate.api.nvidia.com")
	if hosted && (origin.Scheme != "https" || local.APIKey == nil || strings.TrimSpace(*local.APIKey) == "") {
		return nil, errors.New("NVIDIA requires HTTPS and an API key")
	}
	resp, err := n.request(http.MethodGet, n.URLSuffix.Models, local, nil)
	if err != nil {
		if local.Context.Err() != nil {
			return nil, local.Context.Err()
		}
		return nil, errors.New("NVIDIA model inventory unavailable")
	}
	inventory, err := readCompatibleRows(local.Context, resp.Body, true)
	resp.Body.Close()
	if local.Context.Err() != nil {
		return nil, local.Context.Err()
	}
	if err != nil {
		return nil, err
	}
	var active map[string]bool
	if hosted {
		active, err = n.activeEndpoints(local.Context)
		if err != nil {
			return nil, err
		}
	}
	rows := inventory[:0]
	for _, entry := range inventory {
		if hosted {
			publisher, name, found := strings.Cut(entry.Name, "/")
			if !found || !active[nvidiaPublisher(publisher)+"/"+name] {
				continue
			}
		}
		if local.Catalog != nil {
			if info, err := local.Catalog.GetModelByName("NVIDIA", entry.Name); err == nil {
				preset := cloneCatalogModel(info)
				entry.ModelTypes = preset.ModelTypes
				entry.MaxTokens = &preset.MaxTokens
				if preset.MaxOutput != nil {
					entry.MaxOutput = preset.MaxOutput
				}
				entry.Tools, entry.Thinking = preset.Tools, preset.Thinking
				entry.MaxDimension, entry.Dimensions = preset.MaxDimension, preset.Dimensions
			}
		}
		if len(entry.ModelTypes) > 0 && (entry.ModelTypes[0] == "tts" || entry.ModelTypes[0] == "speech2text") {
			continue
		}
		rows = append(rows, entry)
	}
	if len(rows) == 0 && (hosted || len(inventory) != 0) {
		return nil, errors.New("NVIDIA returned no available models")
	}
	sort.Slice(rows, func(i, j int) bool { return rows[i].Name < rows[j].Name })
	return rows, local.Context.Err()
}

func (n *NVIDIAModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	_, err := n.ListModels(ctx, api)
	return err
}
