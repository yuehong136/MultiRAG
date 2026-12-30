package component

import (
	"testing"

	"multirag/internal/testsupport/modelhttp"
)

func TestMain(m *testing.M) {
	cleanup := modelhttp.RouteFixtures()
	defer cleanup()
	m.Run()
}
