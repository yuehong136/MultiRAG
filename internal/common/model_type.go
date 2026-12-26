package common

import "time"

// ModelUsage belongs to one authorized model request. Never attach credentials,
// prompts or raw provider errors. Reported distinguishes a real zero from no data.
type ModelUsage struct {
	UserID         string    `json:"user_id"`
	TenantID       string    `json:"tenant_id"`
	ProviderName   string    `json:"provider_name"`
	InstanceID     string    `json:"instance_id"`
	ModelName      string    `json:"model_name"`
	Type           string    `json:"type"`
	RequestID      string    `json:"request_id,omitempty"`
	StartAt        time.Time `json:"start_at"`
	ResponseTimeMS int64     `json:"response_time_ms"`
	ErrorMessage   string    `json:"error_message,omitempty"`
	Reported       bool      `json:"reported"`
	InputTokens    int       `json:"input_tokens"`
	OutputTokens   int       `json:"output_tokens"`
	TotalTokens    int       `json:"total_tokens"`
}

// Finish records only a fixed error category. Provider errors may contain
// credentials or prompt fragments and must stay out of usage snapshots.
func (u *ModelUsage) Finish(err error) {
	if u == nil {
		return
	}
	if !u.StartAt.IsZero() {
		u.ResponseTimeMS = time.Since(u.StartAt).Milliseconds()
	}
	if err != nil {
		u.ErrorMessage = "model request failed"
		u.Reported = false
		u.InputTokens, u.OutputTokens, u.TotalTokens = 0, 0, 0
	}
}
