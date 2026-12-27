package models

import "testing"

type noInstanceDriver struct{ ModelDriver }

func (*noInstanceDriver) NewInstance(map[string]string) ModelDriver { return nil }

func TestPreconfiguredDriver(t *testing.T) {
	suffix := URLSuffix{Chat: "v2/custom"}
	prototype := NewOpenAIModel(map[string]string{"default": "https://catalog.invalid", "region": "https://region.invalid"}, suffix)
	native := NewXiaomiModel(map[string]string{"default": "https://catalog.invalid"}, suffix)
	pm := &ProviderManager{Providers: []Provider{
		{Name: "OpenAI", ModelDriver: prototype, URLSuffix: suffix},
		{Name: "Xiaomi", ModelDriver: native, URLSuffix: suffix},
		{Name: "empty"},
		{Name: "unsupported", ModelDriver: &noInstanceDriver{}},
		{Name: "placeholder", ModelDriver: NewDummyModel(nil, URLSuffix{})},
	}}
	got, err := pm.GetPreconfiguredDriver(" openAI ", "  ")
	if err != nil || got != prototype {
		t.Fatalf("catalog: %v, %v", got, err)
	}
	for _, name := range []string{"OPENAI", "xiaomi"} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			for _, url := range []string{"https://first.invalid", "https://second.invalid"} {
				instance, err := pm.GetPreconfiguredDriver(name, " "+url+"/// ")
				if err != nil || instance == prototype || instance == native {
					t.Fatalf("instance: %v", err)
				}
				var driver *openAIChatDriver
				switch v := instance.(type) {
				case *OpenAIModel:
					driver = v.openAIChatDriver
				case *XiaomiModel:
					driver = v.openAIChatDriver
				default:
					t.Fatalf("unexpected driver %T", instance)
				}
				if driver.URLSuffix.Chat != suffix.Chat || driver.BaseURL["default"] != url || len(driver.BaseURL) != 1 {
					t.Fatalf("override lost endpoint or suffix: %v %v", driver.BaseURL, driver.URLSuffix)
				}
			}
			if prototype.BaseURL["default"] != "https://catalog.invalid" || prototype.BaseURL["region"] != "https://region.invalid" || native.BaseURL["default"] != "https://catalog.invalid" {
				t.Fatal("catalog mutated")
			}
		})
	}
	for _, tc := range []struct {
		pm        *ProviderManager
		name, url string
	}{
		{nil, "OpenAI", ""}, {pm, "", ""}, {pm, "unknown", ""}, {pm, "empty", ""}, {pm, "unsupported", "https://local.invalid"},
		{pm, "placeholder", ""}, {pm, "OpenAI", "///"},
	} {
		if driver, err := tc.pm.GetPreconfiguredDriver(tc.name, tc.url); err == nil || driver != nil {
			t.Fatalf("unexpected %T for %q", driver, tc.name)
		}
	}
	explicit, err := (*ProviderManager)(nil).GetPreconfiguredDriver("DUMMY", "https://local.invalid/")
	if dummy, ok := explicit.(*DummyModel); err != nil || !ok || dummy.BaseURL["default"] != "https://local.invalid" || dummy.URLSuffix.Chat != "chat/completions" {
		t.Fatalf("explicit dummy: %T, %v", explicit, err)
	}
}
