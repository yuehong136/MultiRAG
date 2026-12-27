package service

// Test-only access to the internals checked by the cross-package HTTP fixtures.
var (
	DecodeCustomModelExtraForTest    = decodeCustomModelExtra
	ErrModelDisabledForTest          = errModelDisabled
	ManualMetadataConfigForTest      = manualMetadataConfig
	ReferenceMetadataSnapshotForTest = referenceMetadataSnapshot
	ResolveModelForTest              = (*ModelProviderService).getModelConfig
)
