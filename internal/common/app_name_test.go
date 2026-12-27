package common

import (
	"strings"
	"testing"
)

func TestValidateNameTrimAndByteLimit(t *testing.T) {
	for _, name := range []string{"", "  ", "\t\n　"} {
		if err := ValidateName(name); err == nil || !strings.Contains(err.Error(), "cannot be empty") {
			t.Errorf("blank name %q: %v", name, err)
		}
	}
	boundary := strings.Repeat("界", AppNameLimit/3) + strings.Repeat("a", AppNameLimit%3)
	if err := ValidateName(boundary); err != nil {
		t.Fatal(err)
	}
	if err := ValidateName(boundary + "a"); err == nil {
		t.Fatal("accepted name above the byte limit")
	}
}
