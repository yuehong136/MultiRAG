package models

import (
	"fmt"
	"strings"
)

// GetPreconfiguredDriver resolves a catalog provider for standalone calls.
// The shared driver is read-only. Instance endpoints must not change it.
func (pm *ProviderManager) GetPreconfiguredDriver(name, baseURLOverride string) (ModelDriver, error) {
	name = strings.TrimSpace(name)
	if name == "" {
		return nil, fmt.Errorf("provider name is required")
	}
	var urls map[string]string
	if endpoint := strings.TrimSpace(baseURLOverride); endpoint != "" {
		endpoint = strings.TrimRight(endpoint, "/")
		if endpoint == "" {
			return nil, fmt.Errorf("invalid provider base URL")
		}
		urls = map[string]string{"default": endpoint}
	}
	if strings.EqualFold(name, "dummy") {
		return NewDummyModel(urls, URLSuffix{Chat: "chat/completions"}), nil
	}
	if pm == nil {
		return nil, fmt.Errorf("provider manager not initialized")
	}
	provider := pm.FindProvider(name)
	if provider == nil || provider.ModelDriver == nil {
		return nil, fmt.Errorf("provider %q is not configured", name)
	}
	driver := provider.ModelDriver
	if urls != nil {
		if prototype, ok := driver.(interface {
			NewInstance(map[string]string) ModelDriver
		}); ok {
			driver = prototype.NewInstance(urls)
		} else {
			// Like tenant model binding, use the catalog suffixes for drivers
			// whose concrete types have no instance constructor.
			var err error
			driver, err = NewModelFactory().CreateModelDriver(provider.Name, urls, provider.URLSuffix)
			if err != nil {
				return nil, err
			}
		}
	}
	if _, dummy := driver.(*DummyModel); driver == nil || dummy {
		return nil, fmt.Errorf("no driver for provider %q", name)
	}
	return driver, nil
}
