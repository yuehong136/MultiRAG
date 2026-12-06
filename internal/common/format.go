package common

import "encoding/base64"

func EncodeEmail(email string) string {
	return base64.StdEncoding.EncodeToString([]byte(email))
}

func DecodeEmail(encoded string) (string, error) {
	decoded, err := base64.StdEncoding.DecodeString(encoded)
	if err != nil {
		return "", err
	}
	return string(decoded), nil
}
