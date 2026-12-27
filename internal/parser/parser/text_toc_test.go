package parser

import (
	"reflect"
	"testing"
)

func TestTextTOCKeepsRepeatedBodyHeading(t *testing.T) {
	for _, tc := range []struct {
		title, first, other string
		english             bool
	}{
		{" TaBle of Contents@@1", "Chapter One", "Chapter Two", true},
		{"CONTENTS", "(Part 1)", "(Part 2)", true},
		{"目　录", "第一章概述", "第二章背景", false},
		{"目次", "第1節の本文", "第2節の本文", false},
	} {
		body := map[string]any{"text": tc.first, "ck_type": "heading", "positions": []int{1, 2, 3}}
		before := map[string]any{"text": "Intro"}
		after := map[string]any{"text": "Body"}
		items := []map[string]any{before, {"text": tc.title}, {"text": " "}, {"text": tc.first + " 1"}, {"text": tc.other + " 2"}, body, after}
		if isEnglishItems(items) != tc.english {
			t.Errorf("language for %s", tc.first)
		}
		if got := removeContentsTable(items); !reflect.DeepEqual(got, []map[string]any{before, body, after}) {
			t.Errorf("%s: %#v", tc.first, got)
		}
	}
}

func TestTextTOCLimitAndUnmatched(t *testing.T) {
	for _, offset := range []int{127, 128} {
		items := []map[string]any{{"text": "Contents"}, {"text": "Chapter One"}}
		for range offset {
			items = append(items, map[string]any{"text": "Chapter Two"})
		}
		items = append(items, map[string]any{"text": "Chapter One"})
		want := 1
		if offset == 128 {
			want = 129
		}
		if got := removeContentsTable(items); len(got) != want || itemText(got[len(got)-1]) != "Chapter One" {
			t.Errorf("offset %d: %d items", offset, len(got))
		}
	}
	image := map[string]any{"image": "data"}
	if got := removeContentsTable([]map[string]any{{"text": "contents"}, image, {"text": " "}}); len(got) != 1 || got[0]["image"] != "data" {
		t.Fatal(got)
	}
}
