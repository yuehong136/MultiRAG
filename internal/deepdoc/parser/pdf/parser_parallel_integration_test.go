//go:build cgo && pdf_native && integration

package pdf

import "testing"

func TestParser_PageParallel_DeterministicOrder(t *testing.T) {
	checkNativePageOrder(t, mustConnectInferenceClient(t))
}
