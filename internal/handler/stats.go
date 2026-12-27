package handler

import (
	"time"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/service"
)

type StatsHandler struct {
	statsService *service.StatsService
}

func NewStatsHandler(statsService *service.StatsService) *StatsHandler {
	return &StatsHandler{statsService: statsService}
}

func parseStatsDate(value string, end bool) (time.Time, error) {
	for _, layout := range []string{time.RFC3339, "2006-01-02 15:04:05", "2006-01-02"} {
		if parsed, err := time.Parse(layout, value); err == nil {
			if layout == "2006-01-02" && end {
				parsed = parsed.AddDate(0, 0, 1)
			}
			return parsed, nil
		}
	}
	_, err := time.Parse(time.RFC3339, value)
	return time.Time{}, err
}

func (h *StatsHandler) GetStats(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	for _, key := range []string{"from_date", "to_date", "canvas_id"} {
		if values, ok := c.Request.URL.Query()[key]; ok && (len(values) != 1 || values[0] == "") {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid stats query.")
			return
		}
	}
	now := time.Now().UTC()
	from, err := parseStatsDate(c.DefaultQuery("from_date", now.AddDate(0, 0, -7).Format("2006-01-02")), false)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid from_date.")
		return
	}
	to, err := parseStatsDate(c.DefaultQuery("to_date", now.Format(time.RFC3339)), true)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid to_date.")
		return
	}
	var canvas *string
	if value, ok := c.GetQuery("canvas_id"); ok {
		canvas = &value
	}
	result, code, err := h.statsService.GetStats(c.Request.Context(), user.ID, from, to, canvas)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.ResponseWithCodeData(c, code, result, "success")
}
