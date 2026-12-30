// Package templates exposes the same ingestion definitions used by the Python application.
package templates

import "embed"

// Ingestion contains only public, bundled ingestion canvases.
//
//go:embed ingestion_pipeline_*.json
var Ingestion embed.FS

// Compiler is a ready-to-edit canvas, independent of the built-in parser IDs.
//
//go:embed compiler.json
var Compiler []byte
