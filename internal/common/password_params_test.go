package common

import (
	"encoding/hex"
	"strings"
	"testing"

	"golang.org/x/crypto/scrypt"
)

func TestScryptParameterBounds(t *testing.T) {
	digest, err := scrypt.Key([]byte("fixture"), []byte("salt"), 16, 8, 1, 64)
	if err != nil {
		t.Fatal(err)
	}
	suffix := "$salt$" + hex.EncodeToString(digest)
	if !verifyScryptPassword("scrypt:16:8:1"+suffix, "fixture") {
		t.Fatal("valid fixture rejected")
	}
	for i := range 3 {
		for _, bad := range []string{"0", "-1", "18446744073709551615", "invalid"} {
			params := []string{"16", "8", "1"}
			params[i] = bad
			if verifyScryptPassword("scrypt:"+strings.Join(params, ":")+suffix, "fixture") {
				t.Fatal(i, bad)
			}
		}
	}
}
