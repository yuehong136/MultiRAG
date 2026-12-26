//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package service

import (
	"strings"

	"multirag/internal/tokenizer"
)

const thinkOpen = "<think>"
const thinkClose = "</think>"

// Feed consumes provider deltas. NextThinkDelta projects parsed snapshots. Only
// a possible tag suffix is buffered, so splitting a tag cannot expose thought.
// Nested and unclosed blocks remain in the independent reasoning channel.
type ThinkStreamState struct {
	pending                   string
	thought, answer           string
	thinkBuffer, answerBuffer string
	closePending              bool
	inThink                   bool
	depth                     int
}

func (s *ThinkStreamState) Feed(delta string) (visible, reasoning string) {
	var answer, thought strings.Builder
	s.feedSections(delta, func(text string, thinking bool) {
		if thinking {
			thought.WriteString(text)
		} else {
			answer.WriteString(text)
		}
	})
	return answer.String(), thought.String()
}

// feedSections preserves order when one provider delta contains both the
// closing think tag and the start of the visible answer.
func (s *ThinkStreamState) feedSections(delta string, emit func(text string, thinking bool)) {
	s.pending += delta
	for s.pending != "" {
		lower := strings.ToLower(s.pending)
		if strings.HasPrefix(lower, "<think>") {
			s.depth++
			s.pending = s.pending[len("<think>"):]
			continue
		}
		if strings.HasPrefix(lower, "</think>") {
			if s.depth > 0 {
				s.depth--
			}
			s.pending = s.pending[len("</think>"):]
			continue
		}
		if strings.HasPrefix("<think>", lower) || strings.HasPrefix("</think>", lower) {
			break
		}
		next := strings.Index(s.pending[1:], "<")
		n := len(s.pending)
		if next >= 0 {
			n = next + 1
		}
		emit(s.pending[:n], s.depth > 0)
		s.pending = s.pending[n:]
	}
}

// Finish discards ambiguous tag prefixes and unclosed private content at EOF.
func (s *ThinkStreamState) Finish() { s.pending = "" }

func ExtractVisibleAnswer(raw string) string {
	var s ThinkStreamState
	visible, _ := s.Feed(raw)
	s.Finish()
	return visible
}

// ThinkDeltaKind describes the type of a think-tag delta event.
type ThinkDeltaKind int

const (
	ThinkDeltaText   ThinkDeltaKind = iota // think-side or answer-side text
	ThinkDeltaMarker                       // <think> or </think> tag boundary
)

// ThinkDelta is a single event produced by NextThinkDelta.
type ThinkDelta struct {
	Kind  ThinkDeltaKind
	Value string
}

// emitText returns the batched text and its kind.
func emitText(state *ThinkStreamState, section string, text string, minTokens int) (string, ThinkDeltaKind) {
	if text == "" {
		return "", 0
	}
	if section == "think" {
		state.thinkBuffer += text
		if minTokens <= 0 || tokenizer.NumTokensFromString(state.thinkBuffer) >= minTokens {
			out := state.thinkBuffer
			state.thinkBuffer = ""
			return out, ThinkDeltaText
		}
		return "", 0
	}
	state.answerBuffer += text
	if minTokens <= 0 || tokenizer.NumTokensFromString(state.answerBuffer) >= minTokens {
		out := state.answerBuffer
		state.answerBuffer = ""
		return out, ThinkDeltaText
	}
	return "", 0
}

func flushThinkBufferInternal(state *ThinkStreamState) ThinkDelta {
	if state.thinkBuffer == "" {
		return ThinkDelta{}
	}
	out := state.thinkBuffer
	state.thinkBuffer = ""
	return ThinkDelta{Kind: ThinkDeltaText, Value: out}
}

func flushAnswerBufferInternal(state *ThinkStreamState) ThinkDelta {
	if state.answerBuffer == "" {
		return ThinkDelta{}
	}
	out := state.answerBuffer
	state.answerBuffer = ""
	return ThinkDelta{Kind: ThinkDeltaText, Value: out}
}

// NextThinkDelta receives the two already separated snapshots produced by
// streamVisibleAnswer. A citation rewrite can replace earlier text, so only
// append new suffixes here. The final frame carries the authoritative answer.
func NextThinkDelta(state *ThinkStreamState, frame AnswerFrame, minTokens int) []ThinkDelta {
	if state == nil {
		return nil
	}
	var deltas []ThinkDelta
	if strings.HasPrefix(frame.ReasoningContent, state.thought) && len(frame.ReasoningContent) > len(state.thought) {
		if !state.inThink {
			if d := flushAnswerBufferInternal(state); d.Value != "" {
				deltas = append(deltas, d)
			}
			state.inThink = true
			deltas = append(deltas, ThinkDelta{Kind: ThinkDeltaMarker, Value: thinkOpen})
		}
		text := frame.ReasoningContent[len(state.thought):]
		state.thought = frame.ReasoningContent
		if out, kind := emitText(state, "think", text, minTokens); out != "" {
			deltas = append(deltas, ThinkDelta{Kind: kind, Value: out})
		}
		// Hold the closing marker until visible text arrives.
		state.closePending = true
	}
	if strings.HasPrefix(frame.Answer, state.answer) && len(frame.Answer) > len(state.answer) {
		// Always flush the first visible piece. Callers may wait for it before
		// allowing generation to continue, or disconnect immediately afterwards.
		if state.answer == "" {
			minTokens = 0
		}
		text := frame.Answer[len(state.answer):]
		state.answer = frame.Answer
		deltas = append(deltas, BufferAnswerDelta(state, text, minTokens)...)
	}
	return deltas
}

// FlushRemaining drains all remaining buffered text and handles deferred
// markers. Call this after all LLM chunks have been processed.
func FlushRemaining(state *ThinkStreamState) []ThinkDelta {
	if state == nil {
		return nil
	}
	var deltas []ThinkDelta
	if state.thinkBuffer != "" {
		deltas = append(deltas, ThinkDelta{Kind: ThinkDeltaText, Value: state.thinkBuffer})
		state.thinkBuffer = ""
	}
	if state.closePending {
		state.inThink = false
		state.closePending = false
		deltas = append(deltas, ThinkDelta{Kind: ThinkDeltaMarker, Value: thinkClose})
	}
	if state.answerBuffer != "" {
		deltas = append(deltas, ThinkDelta{Kind: ThinkDeltaText, Value: state.answerBuffer})
		state.answerBuffer = ""
	}
	return deltas
}

// BufferAnswerDelta processes an answer delta through the think-state lifecycle.
// When closePending is true, it first flushes the deferred think buffer and </think> marker.
func BufferAnswerDelta(state *ThinkStreamState, text string, minTokens int) []ThinkDelta {
	if state == nil || text == "" {
		return nil
	}

	var deltas []ThinkDelta
	if state.closePending {
		state.closePending = false
		if piece := flushThinkBufferInternal(state); piece.Value != "" {
			deltas = append(deltas, piece)
		}
		state.inThink = false
		deltas = append(deltas, ThinkDelta{Kind: ThinkDeltaMarker, Value: thinkClose})

	}

	if out, kind := emitText(state, "answer", text, minTokens); out != "" {
		deltas = append(deltas, ThinkDelta{Kind: kind, Value: out})
	}
	return deltas
}
