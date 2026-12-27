package handler

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

type chatAudioModels interface {
	DefaultAudioModel(context.Context, string, entity.ModelType) (models.ModelDriver, string, *models.APIConfig, error)
}

func (h *ChatHandler) SetAudioModels(audio chatAudioModels) {
	h.audio = audio
}

var speechBreak = regexp.MustCompile("[，。/《》？；：！\n\r:;]+")

func chatAudioHeaders(c *gin.Context, mediaType string) {
	c.Header("Content-Type", mediaType)
	c.Header("Cache-Control", "no-cache")
	c.Header("X-Accel-Buffering", "no")
}

func (h *ChatHandler) ChatAudioSpeech(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ErrorWithCode(c, code, message)
		return
	}

	var req struct {
		Text string `json:"text"`
	}
	body := json.NewDecoder(http.MaxBytesReader(c.Writer, c.Request.Body, 1<<20))
	if body.Decode(&req) != nil || body.Decode(new(any)) != io.EOF || strings.TrimSpace(req.Text) == "" {
		common.ErrorWithCode(c, common.CodeBadRequest, "Expected a nonempty text in a JSON body up to 1 MiB")
		return
	}
	if h.audio == nil {
		common.ErrorWithCode(c, common.CodeServerError, "Speech synthesis is unavailable")
		return
	}
	ctx, cancel := context.WithTimeout(c.Request.Context(), 120*time.Second)
	defer cancel()
	driver, name, api, err := h.audio.DefaultAudioModel(ctx, user.ID, entity.ModelTypeTTS)
	tts, ok := driver.(models.TTSDriver)
	if err != nil || !ok {
		common.ErrorWithCode(c, common.CodeServerError, "Speech synthesis is unavailable")
		return
	}
	config := models.TTSConfig{Format: "mp3"}
	// OpenAI requires a voice even when the request only contains text.
	// Match the production speech default without overriding other providers.
	if _, openAI := driver.(*models.OpenAIModel); openAI {
		config.Voice = "alloy"
	}
	sent := false
	for _, part := range speechBreak.Split(req.Text, -1) {
		if ctx.Err() != nil {
			break
		}
		if strings.TrimSpace(part) == "" {
			continue
		}
		audio, err := tts.AudioSpeech(c.Request.Context(), &name, part, api, &config, nil)
		if err != nil || models.ValidateTTSResponse(audio) != nil || audio.Format != "mp3" || ctx.Err() != nil {
			continue
		}
		if !sent {
			chatAudioHeaders(c, "audio/mpeg")
			sent = true
		}
		if _, err = c.Writer.Write(audio.Audio); err != nil {
			return
		}
		c.Writer.Flush()
	}
	if !sent && c.Request.Context().Err() == nil {
		common.ErrorWithCode(c, common.CodeServerError, "Speech synthesis produced no audio")
	}
}

func (h *ChatHandler) ChatAudioTranscription(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ErrorWithCode(c, code, message)
		return
	}
	request := c.Request
	request.Body = http.MaxBytesReader(c.Writer, request.Body, 64<<20)
	err := request.ParseMultipartForm(4 << 20)
	form := request.MultipartForm
	if form != nil {
		defer form.RemoveAll()
	}
	if err != nil || form == nil || len(form.File) != 1 || len(form.File["file"]) != 1 {
		common.ErrorWithCode(c, common.CodeBadRequest, "Expected one audio file")
		return
	}
	query, field := request.URL.Query()["stream"], form.Value["stream"]
	if len(query) > 1 || len(field) > 1 || len(query) == 1 && len(field) == 1 && !strings.EqualFold(query[0], field[0]) {
		common.ErrorWithCode(c, common.CodeBadRequest, "Conflicting stream options")
		return
	}
	option := strings.ToLower(request.FormValue("stream"))
	if option != "" && option != "true" && option != "false" {
		common.ErrorWithCode(c, common.CodeBadRequest, "Invalid stream option")
		return
	}
	upload := form.File["file"][0]
	config, err := models.NewChatASRConfig(strings.ToLower(strings.TrimPrefix(filepath.Ext(upload.Filename), ".")))
	if err != nil || upload.Size <= 0 || upload.Size > models.MaxMediaBytes {
		common.ErrorWithCode(c, common.CodeBadRequest, "Expected a supported nonempty audio file up to 20 MiB")
		return
	}
	file, err := upload.Open()
	if err != nil {
		common.ErrorWithCode(c, common.CodeBadRequest, "Cannot open uploaded audio")
		return
	}
	defer file.Close()
	audio, err := io.ReadAll(io.LimitReader(file, models.MaxMediaBytes+1))
	if err != nil || models.ValidateMediaBytes(audio) != nil {
		common.ErrorWithCode(c, common.CodeBadRequest, "Cannot read uploaded audio")
		return
	}
	if h.audio == nil {
		common.ErrorWithCode(c, common.CodeServerError, "Speech recognition is unavailable")
		return
	}
	ctx, cancel := context.WithTimeout(c.Request.Context(), 120*time.Second)
	defer cancel()
	driver, name, api, err := h.audio.DefaultAudioModel(ctx, user.ID, entity.ModelTypeSpeech2Text)
	asr, ok := driver.(models.ASRDriver)
	if err != nil || !ok {
		common.ErrorWithCode(c, common.CodeServerError, "Speech recognition is unavailable")
		return
	}
	if option == "true" {
		streamTranscript(c, ctx, asr, name, api, audio, config, len(field) == 1)
		return
	}
	result, err := asr.TranscribeAudio(c.Request.Context(), &name, audio, api, config, nil)
	if err != nil || ctx.Err() != nil || models.ValidateASRResponse(result) != nil || strings.TrimSpace(*result.Text) == "" {
		common.ErrorWithCode(c, common.CodeServerError, "Speech recognition failed")
		return
	}
	common.SuccessWithData(c, result, "success")
}

func streamTranscript(c *gin.Context, ctx context.Context, asr models.ASRDriver, name string, api *models.APIConfig, audio []byte, config *models.ASRConfig, formStream bool) {
	disableWriteDeadlineForSSE(c)
	chatAudioHeaders(c, "text/event-stream")
	emit := func(event, text string) error {
		return writeMediaEvent(c, "message", gin.H{"event": event, "text": text})
	}
	var full strings.Builder
	send := func(part *models.ASRResponse) error {
		if err := ctx.Err(); err != nil {
			return err
		}
		if models.ValidateASRResponse(part) != nil || full.Len()+len(*part.Text) > models.MaxMediaBytes {
			return errors.New("invalid transcript")
		}
		if *part.Text == "" {
			return nil
		}
		full.WriteString(*part.Text)
		return emit("partial", *part.Text)
	}
	var err error
	if driver, ok := asr.(models.ASRStreamDriver); ok {
		err = driver.TranscribeAudioWithSender(ctx, &name, audio, api, config, nil, send)
	} else {
		var result *models.ASRResponse
		result, err = asr.TranscribeAudio(ctx, &name, audio, api, config, nil)
		if err == nil {
			err = send(result)
		}
	}
	if err != nil || ctx.Err() != nil || strings.TrimSpace(full.String()) == "" {
		_ = emit("error", "Speech recognition failed")
	} else if formStream {
		_ = emit("done", "[DONE]")
	} else {
		_ = emit("final", full.String())
	}
}
