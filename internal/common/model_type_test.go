package common

import (
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"
)

func TestModelUsageFinishDoesNotRetainRawErrors(t *testing.T) {
	var noReceiver *ModelUsage
	noReceiver.Finish(errors.New("ignored"))
	u := ModelUsage{
		StartAt: time.Now().Add(-time.Second), Reported: true,
		InputTokens: 2, OutputTokens: 3, TotalTokens: 5,
	}
	u.Finish(errors.New("provider returned fixture-secret"))
	if u.ResponseTimeMS < 1000 || u.ErrorMessage != "model request failed" || u.Reported || u.TotalTokens != 0 || u.InputTokens != 0 || u.OutputTokens != 0 {
		t.Fatal("failed request retained a partial result")
	}
	raw, err := json.Marshal(&u)
	if err != nil {
		t.Fatal(err)
	}
	for _, s := range []string{string(raw), fmt.Sprintf("%+v", u)} {
		if strings.Contains(s, "fixture-secret") || strings.Contains(s, "api_key") || strings.Contains(s, "APIKey") {
			t.Fatal("usage contains credential material")
		}
	}
}
