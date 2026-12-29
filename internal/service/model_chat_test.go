package service

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"testing"

	"multirag/internal/entity/models"
)

func TestChatStreamWithContext(t *testing.T) {
	name := "fixture"
	messages := []models.Message{{Role: "user", Content: "hello"}}
	interrupted := errors.New("interrupted")
	for _, tc := range []struct {
		name               string
		failSend, cancel   bool
		transport, wantErr error
		want               int
	}{
		{name: "terminal is control only", want: 3},
		{name: "wrapped cancellation", transport: fmt.Errorf("model: %w", context.Canceled), wantErr: context.Canceled, want: 3},
		{name: "wrapped deadline", transport: fmt.Errorf("model: %w", context.DeadlineExceeded), wantErr: context.DeadlineExceeded, want: 3},
		{name: "transport", transport: interrupted, wantErr: interrupted, want: 3},
		{name: "sender", failSend: true, wantErr: interrupted, want: 1},
		{name: "cancel", cancel: true, wantErr: context.Canceled, want: 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			driver := &answerTestDriver{deltas: []answerTestDelta{{"hello", "reason"}, {" embedded [DONE]", ""}, {"[DONE] ", ""}}, failure: tc.transport}
			model := models.NewChatModel(driver, &name, &models.APIConfig{})
			var got []answerTestDelta
			err := chatStreamWithContext(ctx, model, messages, nil, func(text, thought *string) error {
				if text == nil || thought == nil {
					t.Fatalf("unexpected frame %v %v", text, thought)
				}
				got = append(got, answerTestDelta{*text, *thought})
				if tc.failSend {
					return interrupted
				}
				if tc.cancel {
					cancel()
				}
				return nil
			})
			if !errors.Is(err, tc.wantErr) || !slices.Equal(got, driver.deltas[:tc.want]) || model.APIConfig.Context != nil {
				t.Fatalf("got %v, error %v, leaked request context %v", got, err, model.APIConfig.Context)
			}
		})
	}
	if chatStreamWithContext(context.Background(), models.NewChatModel(&answerTestDriver{}, &name, &models.APIConfig{}), messages, nil, nil) == nil {
		t.Fatal("accepted nil sender")
	}
}
