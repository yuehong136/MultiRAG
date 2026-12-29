package nav

import (
	"sync"
	"testing"
)

type observedService struct{ NavService }

func TestNavigationRegistryConcurrentReaders(t *testing.T) {
	previous := GetNavService()
	t.Cleanup(func() { SetNavService(previous) })
	var wg sync.WaitGroup
	for range 64 {
		wg.Go(func() {
			SetNavService(&observedService{})
			if _, ok := GetNavService().(*observedService); !ok {
				t.Error("registry lost navigation reader")
			}
		})
	}
	wg.Wait()
	SetNavService(nil)
	if GetNavService() != nil {
		t.Fatal("navigation reader survived shutdown")
	}
}
