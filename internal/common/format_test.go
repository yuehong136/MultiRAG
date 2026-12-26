package common

import "testing"

func TestChunkID_NotPanic(t *testing.T) {
	_ = ChunkID("", "")
	_ = ChunkID("doc-1", "content")
}

func TestChunkIDTableRow(t *testing.T) {
	// Table keys include NUL separators. Keep them in the hashed content.
	if got := ChunkID("d", "\x00table:k\x00row"); got != "19a00c55787e9048" {
		t.Fatalf("table chunk ID = %q, want 19a00c55787e9048", got)
	}
}

func TestChunkID_PreservesLeadingZero(t *testing.T) {
	got := ChunkID("doc-1", "")
	want := "037fe13bd80c56aa"
	if got != want {
		t.Fatalf("ChunkID(%q, %q) = %q, want %q", "doc-1", "", got, want)
	}
	if len(got) != 16 {
		t.Fatalf("ChunkID length = %d, want 16", len(got))
	}
}
