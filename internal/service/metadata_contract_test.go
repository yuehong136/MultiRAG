package service

import (
	"context"
	"errors"
	"multirag/internal/engine"
	"testing"
)

type metadataProvisioner struct {
	engine.DocEngine
	checked, created    int
	exists              bool
	checkErr, createErr error
}

func (m *metadataProvisioner) MetadataStoreExists(_ context.Context, tenant string) (bool, error) {
	m.checked++
	if tenant != "owner" {
		return false, errors.New("incorrect tenant")
	}
	return m.exists, m.checkErr
}
func (m *metadataProvisioner) CreateMetadataStore(_ context.Context, tenant string) error {
	m.created++
	if tenant != "owner" {
		return errors.New("incorrect tenant")
	}
	if m.createErr == nil {
		m.exists = true
	}
	return m.createErr
}
func TestEnsureMetadataStoreErrors(t *testing.T) {
	denied := errors.New("denied")
	for _, store := range []*metadataProvisioner{{checkErr: denied}, {createErr: denied}} {
		if err := NewMetadataService(store).EnsureMetadataStore(t.Context(), "owner"); !errors.Is(err, denied) || store.checked != 1 || ((store.created == 1) != (store.createErr != nil)) {
			t.Fatal("incorrect failure or provisioning", err, store)
		}
	}
	store := &metadataProvisioner{}
	service := NewMetadataService(store)
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if !errors.Is(service.EnsureMetadataStore(ctx, "owner"), context.Canceled) || service.EnsureMetadataStore(t.Context(), " ") == nil || store.checked != 0 {
		t.Fatal("validated after touching the store")
	}
	for range 2 {
		if err := service.EnsureMetadataStore(t.Context(), "owner"); err != nil {
			t.Fatal(err)
		}
	}
	if store.checked != 2 || store.created != 1 {
		t.Fatal(store)
	}
}
