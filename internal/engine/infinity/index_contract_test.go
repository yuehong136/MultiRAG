package infinity

import (
	"errors"
	"fmt"
	"testing"

	sdk "github.com/infiniflow/infinity-go-sdk"
)

func TestMissingStoreRequiresTableCode(t *testing.T) {
	actual := &sdk.InfinityException{ErrorCode: int(sdk.ErrorCodeTableNotExist), ErrorMsg: "table"}
	if !isMissingTable(fmt.Errorf("lookup: %w", actual)) {
		t.Fatal("lost typed missing table")
	}
	for _, err := range []error{nil, errors.New("table not found"), &sdk.InfinityException{ErrorCode: 401, ErrorMsg: "doesn't exist"}} {
		if isMissingTable(err) {
			t.Fatal("unexpected table absence", err)
		}
	}
}
