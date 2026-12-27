package handler

import (
	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"net/url"
	"strconv"
)

// The CLI starts with an unpaged request. Inventory consumers explicitly
// request one-based pages and require a count for the complete filtered set.
type inventoryPage struct{ number, size int }

func inventoryPageFromRequest(c *gin.Context) (inventoryPage, bool) {
	values, err := url.ParseQuery(c.Request.URL.RawQuery)
	if err == nil && !values.Has("page") && !values.Has("page_size") {
		return inventoryPage{}, true
	}
	value := func(key string, fallback, limit int) int {
		if !values.Has(key) {
			return fallback
		}
		raw := values[key]
		if len(raw) != 1 {
			return 0
		}
		n, err := strconv.Atoi(raw[0])
		if err != nil || n < 1 || n > limit || strconv.Itoa(n) != raw[0] {
			return 0
		}
		return n
	}
	page := inventoryPage{number: value("page", 1, 2147483647), size: value("page_size", 100, 100)}
	if err != nil || page.number == 0 || page.size == 0 {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "invalid inventory pagination")
		return inventoryPage{}, false
	}
	return page, true
}

func inventoryFlag(c *gin.Context, name string) (bool, bool) {
	values := c.QueryArray(name)
	if len(values) == 0 {
		return false, true
	}
	if len(values) != 1 || (values[0] != "true" && values[0] != "false") {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "invalid inventory flag")
		return false, false
	}
	return values[0] == "true", true
}

func (p inventoryPage) respond(c *gin.Context, items []map[string]any) {
	if p.size == 0 {
		common.SuccessWithData(c, items, "success")
		return
	}
	if items == nil {
		items = []map[string]any{}
	}
	start := min(int64(len(items)), int64(p.number-1)*int64(p.size))
	end := min(int64(len(items)), start+int64(p.size))
	common.SuccessWithData(c, gin.H{"items": items[start:end], "total": len(items), "page": p.number, "page_size": p.size}, "success")
}
