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

// ValidServiceName accepts one URL segment, excluding the former numeric ID.
func ValidServiceName(name string) bool {
	return serviceName.MatchString(name) && !serviceIndex.MatchString(name)
}

var serviceName = regexp.MustCompile("^[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}$")
var serviceIndex = regexp.MustCompile("^[0-9]+$")
