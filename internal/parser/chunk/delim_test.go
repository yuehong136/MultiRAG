package chunk

import (
	"slices"
	"testing"
)

func TestParseDelimiterField(t *testing.T) {
	got := ParseDelimiterField("a\r\n\ra`ab`a`xx🧪")
	if !slices.Equal(got, []string{"a", "\n", "`ab`", "`", "x", "🧪"}) {
		t.Fatalf("normalized field = %#v", got)
	}
	if CompileDelimiterPatternList([]string{"", ""}) != nil {
		t.Fatal("empty input should not compile")
	}
}

func TestLiteralDelimiterSpans(t *testing.T) {
	for _, tc := range []struct {
		values []string
		text   string
		want   []string
	}{
		{ParseDelimiterField("A`END`"), "aAendENDmore", []string{"aA", "end", "more"}},
		{ParseDelimiterField("`.*`"), "a.*b...c", []string{"a", "b...c"}},
		{ParseDelimiterField("|`||`"), "x||y|z", []string{"x", "y|", "z"}},
		{[]string{"`🧪``🧪🧪`"}, "甲🧪🧪乙🧪丙", []string{"甲", "乙", "丙"}},
		{[]string{"END", "E", "END"}, "ENDoneENDENDtwoE", []string{"ENDoneENDEND", "twoE"}},
		{[]string{"`ab", "cd`"}, "x`abZcd`y", []string{"x`ab", "Zcd`", "y"}},
		{[]string{"`ABC`", "`abc`"}, "ABCaaaAbcabcbbb", []string{"aaaAbc", "bbb"}},
		{ParseDelimiterField("\r\n|`END`"), "a\nb\nENDc\nd\n", []string{"a\n", "b\n", "c\n", "d\n"}},
		{[]string{"\t", "`END`"}, "a\tENDb\t", []string{"a\t", "b\t"}},
		{ParseDelimiterField(".\r\n"), "..a...\n\nb.", []string{"..a...\n\n", "b."}},
		{[]string{"|"}, "||||||", nil},
		{[]string{"`\\n`"}, "one\\ntwo\nthree", []string{"one", "two\nthree"}},
	} {
		p := CompileDelimiterPatternList(tc.values)
		var got []string
		for _, loc := range p.Split(tc.text) {
			got = append(got, tc.text[loc[0]:loc[1]])
		}
		if !slices.Equal(got, tc.want) {
			t.Errorf("%q / %q = %#v, want %#v", tc.text, tc.values, got, tc.want)
		}
	}
}

func TestJoinParagraphsPreservesSplitLiterals(t *testing.T) {
	pattern := CompileDelimiterPatternList([]string{"`中🧪好`", "`中`"})
	body, starts := JoinParagraphs([]string{"abc中", "🧪", "好def", "tail", "\nend"}, pattern)
	if body != "abc中🧪好def\ntail\nend" || !slices.Equal(starts, []int{0, 6, 10, 17, 21}) {
		t.Fatalf("body %q offsets %v", body, starts)
	}
}
