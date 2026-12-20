//go:build cgo

// Package pdfsync provides a single process-wide mutex that serializes ALL
// access to the PDFium C library, regardless of which Go binding issues the
// call.
//
package pdfsync

import "sync"

// Mu serializes all PDFium C API calls across every binding linked into the
// process. Acquire it (via With / WithErr) around every FPDF_* call and every
// pdf_oxide Rust call that re-enters the same PDFium instance.
var Mu sync.Mutex

// With runs f while holding the shared PDFium mutex.
func With(f func()) {
	Mu.Lock()
	defer Mu.Unlock()
	f()
}

// WithErr runs f while holding the shared PDFium mutex and propagates its
// error unchanged.
func WithErr(f func() error) error {
	Mu.Lock()
	defer Mu.Unlock()
	return f()
}
