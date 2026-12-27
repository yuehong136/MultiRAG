package utility

import (
	"strings"
	"testing"
)

func TestVisualFileTypeByExtension(t *testing.T) {
	for _, ext := range strings.Fields("png jpg jpeg gif bmp tiff tif webp svg ico avif heic apng") {
		for _, suffix := range []string{ext, strings.ToUpper(ext)} {
			if got := GetFileType("dir.with.dot/image.v2." + suffix); got != FileTypeVISUAL {
				t.Errorf("%s: %s", suffix, got)
			}
		}
	}
	for _, name := range []string{"png", "x.png.txt", "x.heic.docx", "x.JPG.pdf", "x.mp3", "x.mp4", "x.unknown", "x."} {
		if GetFileType(name) == FileTypeVISUAL {
			t.Errorf("%s must not be a picture", name)
		}
	}
}
