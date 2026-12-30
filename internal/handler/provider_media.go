package handler

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"net/http"
	"slices"
)

type mediaIdentity struct {
	ModelID      modelSelectionID `json:"model_id"`
	ProviderName string           `json:"provider_name"`
	InstanceName string           `json:"instance_name"`
	ModelName    string           `json:"model_name"`
}
type TranscribeAudioRequest struct {
	mediaIdentity
	ASRConfig *models.ASRConfig `json:"asr_config,omitempty"`
	File      string            `json:"file" binding:"required"`
	Language  []string          `json:"language,omitempty"`
	Prompt    string            `json:"prompt,omitempty"`
	Format    string            `json:"format,omitempty"`
	Stream    bool              `json:"stream"`
}
type AudioSpeechRequest struct {
	mediaIdentity
	TTSConfig *models.TTSConfig `json:"tts_config,omitempty"`
	Text      string            `json:"text" binding:"required"`
	Voice     string            `json:"voice,omitempty"`
	Format    string            `json:"format,omitempty"`
	Stream    bool              `json:"stream"`
}
type OCRFileRequest struct {
	mediaIdentity
	Content  *string  `json:"content"`
	URL      *string  `json:"url"`
	Language []string `json:"language,omitempty"`
}

func bindMedia(c *gin.Context, req any) (string, bool) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return "", false
	}
	// JSON byte fields are base64; enforce the encoded bound before binding/allocating.
	c.Request.Body = http.MaxBytesReader(c.Writer, c.Request.Body, int64(base64.StdEncoding.EncodedLen(models.MaxMediaBytes)+64*1024))
	if err := c.ShouldBindJSON(req); err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "invalid media request")
		return "", false
	}
	return user.ID, true
}
func writeMediaEvent(c *gin.Context, event string, data any) error {
	if err := c.Request.Context().Err(); err != nil {
		return err
	}
	var payload []byte
	var err error
	if marker, ok := data.(string); ok && marker == "[DONE]" {
		payload = []byte(marker)
	} else {
		payload, err = json.Marshal(data)
	}
	if err != nil {
		return err
	}
	if _, err = fmt.Fprintf(c.Writer, "event: %s\ndata: %s\n\n", event, payload); err != nil {
		return err
	}
	c.Writer.Flush()
	return nil
}
func mediaStream(c *gin.Context, run func(func(any) error) (common.ErrorCode, error)) {
	disableWriteDeadlineForSSE(c)
	c.Header("Content-Type", "text/event-stream")
	c.Header("X-Accel-Buffering", "no")
	c.Header("Cache-Control", "no-cache")
	c.Writer.WriteHeader(http.StatusOK)
	code, err := run(func(data any) error { return writeMediaEvent(c, "message", data) })
	if err != nil || code != common.CodeSuccess {
		message := "media inference failed"
		if err != nil {
			message = err.Error()
		}
		if code == common.CodeSuccess {
			code = common.CodeServerError
		}
		_ = writeMediaEvent(c, "error", gin.H{"code": code, "message": message})
		return
	}
	_ = writeMediaEvent(c, "done", "[DONE]")
}
func (h *ProviderHandler) TranscribeAudio(c *gin.Context) {
	var req TranscribeAudioRequest
	user, ok := bindMedia(c, &req)
	if !ok {
		return
	}
	if err := req.ModelID.validate(req.ProviderName, req.InstanceName, req.ModelName); err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, err.Error())
		return
	}
	audio, err := models.DecodeMediaData(req.File)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, err.Error())
		return
	}
	api := &models.APIConfig{Context: c.Request.Context(), ModelID: req.ModelID.binding, RegisteredModelID: req.ModelID.registered}
	config := &models.ASRConfig{}
	if req.ASRConfig != nil {
		*config = *req.ASRConfig
	}
	if req.Format != "" {
		if config.Format != "" && config.Format != req.Format {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "conflicting ASR formats")
			return
		}
		config.Format = req.Format
	}
	if req.Prompt != "" {
		if config.Prompt != "" && config.Prompt != req.Prompt {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "conflicting ASR prompts")
			return
		}
		config.Prompt = req.Prompt
	}
	if len(req.Language) > 0 {
		if len(config.Language) > 0 && !slices.Equal(config.Language, req.Language) {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "conflicting ASR languages")
			return
		}
		config.Language = req.Language
	}
	if req.Stream {
		if code, err := h.modelProviderService.ValidateUserInferenceSelection(c.Request.Context(), req.ProviderName, req.InstanceName, req.ModelName, user, entity.ModelTypeSpeech2Text, api); err != nil {
			common.ResponseWithCodeData(c, code, nil, "media model unavailable")
			return
		}
		mediaStream(c, func(send func(any) error) (common.ErrorCode, error) {
			return h.modelProviderService.TranscribeAudioStream(c.Request.Context(), req.ProviderName, req.InstanceName, req.ModelName, user, audio, api, config, func(r *models.ASRResponse) error { return send(r) })
		})
		return
	}
	data, code, err := h.modelProviderService.TranscribeAudio(c.Request.Context(), req.ProviderName, req.InstanceName, req.ModelName, user, audio, api, config)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, data, "success")
}
func (h *ProviderHandler) AudioSpeech(c *gin.Context) {
	var req AudioSpeechRequest
	user, ok := bindMedia(c, &req)
	if !ok {
		return
	}
	if err := req.ModelID.validate(req.ProviderName, req.InstanceName, req.ModelName); err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, err.Error())
		return
	}
	api := &models.APIConfig{Context: c.Request.Context(), ModelID: req.ModelID.binding, RegisteredModelID: req.ModelID.registered}
	config := &models.TTSConfig{}
	if req.TTSConfig != nil {
		*config = *req.TTSConfig
	}
	if req.Format != "" {
		if config.Format != "" && config.Format != req.Format {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "conflicting speech formats")
			return
		}
		config.Format = req.Format
	}
	if req.Voice != "" {
		if config.Voice != "" && config.Voice != req.Voice {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "conflicting speech voices")
			return
		}
		config.Voice = req.Voice
	}
	if req.Stream {
		if code, err := h.modelProviderService.ValidateUserInferenceSelection(c.Request.Context(), req.ProviderName, req.InstanceName, req.ModelName, user, entity.ModelTypeTTS, api); err != nil {
			common.ResponseWithCodeData(c, code, nil, "media model unavailable")
			return
		}
		mediaStream(c, func(send func(any) error) (common.ErrorCode, error) {
			return h.modelProviderService.AudioSpeechStream(c.Request.Context(), req.ProviderName, req.InstanceName, req.ModelName, user, req.Text, api, config, func(r *models.TTSResponse) error { return send(r) })
		})
		return
	}
	data, code, err := h.modelProviderService.AudioSpeech(c.Request.Context(), req.ProviderName, req.InstanceName, req.ModelName, user, req.Text, api, config)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, data, "success")
}
func (h *ProviderHandler) OCRFile(c *gin.Context) {
	var req OCRFileRequest
	user, ok := bindMedia(c, &req)
	if !ok {
		return
	}
	if err := req.ModelID.validate(req.ProviderName, req.InstanceName, req.ModelName); err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, err.Error())
		return
	}
	if (req.Content == nil) == (req.URL == nil) {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "provide content or URL, exclusively")
		return
	}
	var data *models.OCRResponse
	var code common.ErrorCode
	var err error
	api := &models.APIConfig{Context: c.Request.Context(), ModelID: req.ModelID.binding, RegisteredModelID: req.ModelID.registered}
	config := &models.OCRConfig{Language: req.Language}
	if req.URL != nil {
		data, code, err = h.modelProviderService.OCRURL(c.Request.Context(), req.ProviderName, req.InstanceName, req.ModelName, user, *req.URL, api, config)
	} else {
		var content []byte
		content, err = models.DecodeMediaData(*req.Content)
		if err != nil {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, err.Error())
			return
		}
		data, code, err = h.modelProviderService.OCRFile(c.Request.Context(), req.ProviderName, req.InstanceName, req.ModelName, user, content, api, config)
	}
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, data, "success")
}
