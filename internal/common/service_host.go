package common

import (
	"net"
	"regexp"
)

var serviceHost = regexp.MustCompile("^[A-Za-z0-9_-]+([.][A-Za-z0-9_-]+)*[.]?$")

// ValidServiceHost accepts a bare hostname or IP, never a URL or credentials.
func ValidServiceHost(host string) bool {
	return host != "-" && (net.ParseIP(host) != nil || serviceHost.MatchString(host))
}
