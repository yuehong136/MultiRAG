package models

import (
	"regexp"
	"strings"
)

// Only a suffix that can still become a control token is held across events.
// Bound both punctuation and spacing so ordinary text streams immediately.
const minimaxOpen = `[\[\]<>]{1,16}\s{0,8}`
const minimaxControl = `(?i)` + minimaxOpen + `minimax\s{0,8}[\[\]<>]{1,16}`

var minimaxToken = regexp.MustCompile(minimaxControl)
var minimaxFragment = regexp.MustCompile(minimaxControl + "|" + minimaxOpen + `(m|mi|min|mini|minim|minima|minimax\s{0,8})?\z`)

type minimaxContent struct {
	pending string
}

func (d *openAIChatDriver) minimaxFilter() *minimaxContent {
	if d == nil || d.provider != "minimax" {
		return nil
	}
	return &minimaxContent{}
}

func (f *minimaxContent) feed(text string) string {
	if f == nil || text == "" {
		return text
	}
	text = f.pending + text
	f.pending = ""
	var out strings.Builder
	offset := 0
	for _, loc := range minimaxFragment.FindAllStringIndex(text, -1) {
		out.WriteString(text[offset:loc[0]])
		offset = loc[1]
		if offset == len(text) {
			// Closing brackets can arrive one at a time, too.
			f.pending = strings.Clone(text[loc[0]:])
		}
	}
	if offset == 0 {
		return text
	}
	out.WriteString(text[offset:])
	return out.String()
}

func (f *minimaxContent) flush() string {
	if f == nil {
		return ""
	}
	tail := f.pending
	f.pending = ""
	return minimaxToken.ReplaceAllString(tail, "")
}
