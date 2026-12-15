// Package format implements the deterministic Mio source formatter.
//
// The formatter works on the lexer's token stream. Tokens are copied verbatim
// from the source (strings, runes, numbers keep their exact spelling); only the
// whitespace between tokens and the indentation of lines are rewritten. Comments
// live in the gaps between tokens and are re-emitted unchanged.
//
// Safety: Format refuses sources that do not lex or parse, and before returning
// it verifies that (1) the token sequence is identical, (2) the comment sequence
// is identical and (3) formatting the output again is a no-op. Any violation is
// reported as an error and the caller must leave the file untouched.
package format

import (
	"errors"
	"fmt"
	"strings"
	"unicode/utf8"

	"Mio/internal/lexer"
	"Mio/internal/parser"
	"Mio/internal/token"
)

const utf8BOM = "\xef\xbb\xbf"

// IndentUnit is the single indentation level (four spaces, as in the examples).
const IndentUnit = "    "

// MaxLineWidth is the column threshold for automatically wrapping single-line
// comma-separated parenthesized/bracketed lists.
const MaxLineWidth = 100

type piece struct {
	typ  token.Type
	text string
	// gap is the raw text between the previous token and this one.
	gap string
}

type layoutPlan struct {
	genericAngles  []bool
	forceNewline   []bool
	forceBlankLine []bool
	colonPad       []int
}

// Format returns the canonical formatting of src.
func Format(src []byte) ([]byte, error) {
	out, err := formatOnce(src)
	if err != nil {
		return nil, err
	}
	if err := verify(src, out); err != nil {
		return nil, err
	}
	again, err := formatOnce(out)
	if err != nil {
		return nil, fmt.Errorf("internal formatter error: output does not parse: %w", err)
	}
	if string(again) != string(out) {
		return nil, errors.New("internal formatter error: formatting is not idempotent for this file")
	}
	return out, nil
}

func tokenize(text string) ([]piece, error) {
	if !utf8.ValidString(text) {
		return nil, errors.New("source is not valid UTF-8")
	}
	lex, err := lexer.NewChecked(text, token.CurrentVersion)
	if err != nil {
		return nil, err
	}
	var pieces []piece
	prev := 0
	for {
		tok := lex.NextToken()
		if tok.Type == token.Illegal {
			return nil, fmt.Errorf("illegal token at line %d column %d", tok.Start.Line, tok.Start.Column)
		}
		if tok.Type == token.EOF {
			pieces = append(pieces, piece{typ: token.EOF, gap: text[prev:]})
			break
		}
		start, end := tok.Start.Offset, tok.End.Offset
		if start < prev || end < start || end > len(text) {
			return nil, fmt.Errorf("inconsistent token offsets at line %d", tok.Start.Line)
		}
		pieces = append(pieces, piece{typ: tok.Type, text: text[start:end], gap: text[prev:start]})
		prev = end
	}
	if err := lex.Err(); err != nil {
		return nil, err
	}
	return pieces, nil
}

// ---- pre-pass layout analysis ----

func analyzePieces(pieces []piece) layoutPlan {
	n := len(pieces)
	plan := layoutPlan{
		genericAngles:  make([]bool, n),
		forceNewline:   make([]bool, n),
		forceBlankLine: make([]bool, n),
		colonPad:       make([]int, n),
	}
	matches := matchDelimiters(pieces)
	markGenericAngles(pieces, plan.genericAngles)
	markStructs(pieces, matches, &plan)
	markTopLevelBlankLines(pieces, &plan)
	markLongListWraps(pieces, matches, &plan)
	return plan
}

func matchDelimiters(pieces []piece) []int {
	matches := make([]int, len(pieces))
	for i := range matches {
		matches[i] = -1
	}
	var stack []int
	for i, p := range pieces {
		switch p.typ {
		case token.LBrace, token.LParen, token.LBracket:
			stack = append(stack, i)
		case token.RBrace, token.RParen, token.RBracket:
			if len(stack) > 0 {
				open := stack[len(stack)-1]
				stack = stack[:len(stack)-1]
				matches[open] = i
				matches[i] = open
			}
		}
	}
	return matches
}

func isTypeToken(t token.Type) bool {
	switch t {
	case token.Ident, token.Dot, token.Comma, token.Colon,
		token.LBracket, token.RBracket, token.LParen, token.RParen,
		token.Arrow, token.Question, token.Less, token.Greater:
		return true
	}
	return false
}

func isGenericFollow(t token.Type) bool {
	switch t {
	case token.LBrace, token.LParen, token.Comma, token.RParen,
		token.RBracket, token.Semicolon, token.Assign, token.Question,
		token.Greater, token.Arrow:
		return true
	}
	return false
}

func isTypeContextBefore(pieces []piece, nameIdx int) bool {
	idx := nameIdx
	if idx >= 2 && pieces[idx-1].typ == token.Dot && pieces[idx-2].typ == token.Ident {
		idx -= 2
	}
	if idx == 0 {
		return false
	}
	switch pieces[idx-1].typ {
	case token.Struct, token.Function, token.Enum,
		token.Colon, token.Arrow, token.RBracket, token.Less, token.LBracket:
		return true
	case token.Comma, token.LParen:
		name := pieces[nameIdx].text
		return len(name) > 0 && name[0] >= 'A' && name[0] <= 'Z'
	}
	return false
}

func markGenericAngles(pieces []piece, generic []bool) {
	n := len(pieces)
	for i := 0; i < n; i++ {
		if pieces[i].typ != token.Less || generic[i] {
			continue
		}
		if i == 0 || pieces[i-1].typ != token.Ident {
			continue
		}
		isDecl := i >= 2 && (pieces[i-2].typ == token.Function || pieces[i-2].typ == token.Struct || pieces[i-2].typ == token.Enum)
		if !isDecl && !isTypeContextBefore(pieces, i-1) {
			continue
		}
		angleDepth := 1
		parenDepth := 0
		bracketDepth := 0
		valid := true
		j := i + 1
		for ; j < n && angleDepth > 0; j++ {
			t := pieces[j].typ
			if !isTypeToken(t) {
				valid = false
				break
			}
			switch t {
			case token.Less:
				angleDepth++
			case token.Greater:
				angleDepth--
			case token.LParen:
				parenDepth++
			case token.RParen:
				parenDepth--
				if parenDepth < 0 {
					valid = false
				}
			case token.LBracket:
				bracketDepth++
			case token.RBracket:
				bracketDepth--
				if bracketDepth < 0 {
					valid = false
				}
			}
			if !valid {
				break
			}
		}
		if !valid || angleDepth != 0 || parenDepth != 0 || bracketDepth != 0 {
			continue
		}
		closeIdx := j - 1
		if closeIdx == i+1 {
			continue
		}
		if closeIdx+1 < n {
			nextTyp := pieces[closeIdx+1].typ
			if !isGenericFollow(nextTyp) {
				continue
			}
			if nextTyp == token.LParen && !isDecl {
				continue
			}
		}
		for k := i; k <= closeIdx; k++ {
			if pieces[k].typ == token.Less || pieces[k].typ == token.Greater {
				generic[k] = true
			}
		}
	}
}

type structField struct {
	nameIdx  int
	colonIdx int
	nameLen  int
}

func gapResetsAlignGroup(gap string) bool {
	if strings.Count(gap, "\n") >= 2 {
		return true
	}
	comments, err := splitGap(gap)
	if err != nil {
		return false
	}
	for _, c := range comments {
		if c.newlinesBefore > 0 {
			return true
		}
	}
	return false
}

func markStructs(pieces []piece, matches []int, plan *layoutPlan) {
	for openIdx, p := range pieces {
		if p.typ != token.LBrace {
			continue
		}
		closeIdx := matches[openIdx]
		if closeIdx <= openIdx+1 {
			continue
		}
		if pieces[openIdx+1].typ != token.Ident || openIdx+2 >= closeIdx || pieces[openIdx+2].typ != token.Colon {
			continue
		}
		var fields []structField
		depth := 0
		valid := true
		atFieldStart := true
		for i := openIdx + 1; i < closeIdx; i++ {
			t := pieces[i].typ
			if depth == 0 && atFieldStart {
				if t != token.Ident || i+1 >= closeIdx || pieces[i+1].typ != token.Colon {
					valid = false
					break
				}
				fields = append(fields, structField{
					nameIdx:  i,
					colonIdx: i + 1,
					nameLen:  len(pieces[i].text),
				})
				atFieldStart = false
				i++ // skip colon
				continue
			}
			switch t {
			case token.LBrace, token.LParen, token.LBracket:
				depth++
			case token.RBrace, token.RParen, token.RBracket:
				if depth > 0 {
					depth--
				}
			case token.Comma, token.Semicolon:
				if depth == 0 {
					atFieldStart = true
				}
			}
		}
		if !valid || len(fields) < 2 {
			continue
		}
		for _, f := range fields {
			plan.forceNewline[f.nameIdx] = true
		}
		plan.forceNewline[closeIdx] = true

		// Go-style left alignment per contiguous group (reset on blank line or own-line comment).
		groupStart := 0
		for groupStart < len(fields) {
			maxLen := fields[groupStart].nameLen
			groupEnd := groupStart + 1
			for groupEnd < len(fields) {
				if gapResetsAlignGroup(pieces[fields[groupEnd].nameIdx].gap) {
					break
				}
				if fields[groupEnd].nameLen > maxLen {
					maxLen = fields[groupEnd].nameLen
				}
				groupEnd++
			}
			for k := groupStart; k < groupEnd; k++ {
				plan.colonPad[fields[k].colonIdx] = 1 + (maxLen - fields[k].nameLen)
			}
			groupStart = groupEnd
		}
	}
}

func isTopDeclStart(pieces []piece, i int) bool {
	switch pieces[i].typ {
	case token.Function, token.Struct, token.Enum:
		return true
	case token.Export:
		if i+1 < len(pieces) {
			switch pieces[i+1].typ {
			case token.Function, token.Struct, token.Enum:
				return true
			}
		}
	}
	return false
}

func markTopLevelBlankLines(pieces []piece, plan *layoutPlan) {
	depth := 0
	prevTopIsDecl := false
	hasPrevTop := false
	for i, p := range pieces {
		if p.typ == token.EOF {
			break
		}
		if depth == 0 {
			atTopStart := i == 0 || pieces[i-1].typ == token.Semicolon || pieces[i-1].typ == token.RBrace
			if atTopStart {
				curIsDecl := isTopDeclStart(pieces, i)
				if hasPrevTop && (prevTopIsDecl || curIsDecl) {
					plan.forceBlankLine[i] = true
				}
				prevTopIsDecl = curIsDecl
				hasPrevTop = true
			}
		}
		switch p.typ {
		case token.LBrace, token.LParen, token.LBracket:
			depth++
		case token.RBrace, token.RParen, token.RBracket:
			if depth > 0 {
				depth--
			}
		}
	}
}

func hasGapComment(gap string) bool {
	return strings.Contains(gap, "//") || strings.Contains(gap, "/*")
}

func tokenStartsLine(pieces []piece, i int, plan *layoutPlan) bool {
	if i == 0 {
		return true
	}
	return plan.forceNewline[i] || plan.forceBlankLine[i] || strings.Contains(pieces[i].gap, "\n")
}

func computeLineIndentLevel(pieces []piece, target int, plan *layoutPlan) int {
	closeStack := []int{0}
	innerStack := []int{0}
	delimStack := []token.Type{""}
	lineIndent := 0
	for i := 0; i <= target; i++ {
		p := pieces[i]
		prevTyp := token.Type("")
		if i > 0 {
			prevTyp = pieces[i-1].typ
		}
		if tokenStartsLine(pieces, i, plan) {
			if p.typ == token.RBrace || p.typ == token.RParen || p.typ == token.RBracket {
				lineIndent = closeStack[len(closeStack)-1]
			} else {
				base := innerStack[len(innerStack)-1]
				if isContinuation(delimStack[len(delimStack)-1], prevTyp, p.typ) {
					lineIndent = base + 1
				} else {
					lineIndent = base
				}
			}
		}
		if i == target {
			return lineIndent
		}
		switch p.typ {
		case token.LBrace, token.LParen, token.LBracket:
			closeStack = append(closeStack, lineIndent)
			innerStack = append(innerStack, lineIndent+1)
			delimStack = append(delimStack, p.typ)
		case token.RBrace, token.RParen, token.RBracket:
			if len(closeStack) > 1 {
				closeStack = closeStack[:len(closeStack)-1]
				innerStack = innerStack[:len(innerStack)-1]
				delimStack = delimStack[:len(delimStack)-1]
			}
		}
	}
	return lineIndent
}

func markLongListWraps(pieces []piece, matches []int, plan *layoutPlan) {
	n := len(pieces)
	for openIdx := 0; openIdx < n; openIdx++ {
		t := pieces[openIdx].typ
		if t != token.LParen && t != token.LBracket {
			continue
		}
		closeIdx := matches[openIdx]
		if closeIdx <= openIdx+1 {
			continue
		}
		// Only wrap currently single-line, comment-free lists with >= 2 comma-separated items.
		singleLine := true
		var commas []int
		relDepth := 0
		for k := openIdx + 1; k <= closeIdx; k++ {
			if plan.forceNewline[k] || strings.Contains(pieces[k].gap, "\n") || hasGapComment(pieces[k].gap) {
				singleLine = false
				break
			}
			if k < closeIdx {
				kt := pieces[k].typ
				switch kt {
				case token.LBrace, token.LParen, token.LBracket:
					relDepth++
				case token.RBrace, token.RParen, token.RBracket:
					if relDepth > 0 {
						relDepth--
					}
				case token.Comma:
					if relDepth == 0 {
						commas = append(commas, k)
					}
				}
			}
		}
		if !singleLine || len(commas) == 0 {
			continue
		}
		lineStart := openIdx
		for lineStart > 0 && !tokenStartsLine(pieces, lineStart, plan) {
			lineStart--
		}
		lineEnd := closeIdx
		for lineEnd+1 < n && pieces[lineEnd+1].typ != token.EOF && !tokenStartsLine(pieces, lineEnd+1, plan) {
			lineEnd++
		}
		width := computeLineIndentLevel(pieces, lineStart, plan) * len(IndentUnit)
		for k := lineStart; k <= lineEnd; k++ {
			if k > lineStart {
				width += spacing(k, pieces, pieces[k].typ, pieces[k-1].typ, pieces[k].gap, plan.genericAngles, plan.colonPad)
			}
			width += utf8.RuneCountInString(pieces[k].text)
		}
		if width <= MaxLineWidth {
			continue
		}
		plan.forceNewline[openIdx+1] = true
		for _, cIdx := range commas {
			if cIdx+1 < closeIdx {
				plan.forceNewline[cIdx+1] = true
			}
		}
		plan.forceNewline[closeIdx] = true
	}
}

func isContinuation(enclosing, prevTyp, curTyp token.Type) bool {
	if enclosing == token.LParen || enclosing == token.LBracket {
		return false
	}
	if prevTyp == "" {
		return false
	}
	switch prevTyp {
	case token.Semicolon, token.LBrace, token.RBrace, token.Comma, token.LParen, token.LBracket:
		return false
	}
	switch curTyp {
	case token.RBrace, token.RParen, token.RBracket, token.LBrace, token.Else:
		return false
	}
	return true
}

func formatOnce(src []byte) ([]byte, error) {
	text := string(src)
	bom := ""
	if strings.HasPrefix(text, utf8BOM) {
		bom, text = utf8BOM, text[len(utf8BOM):]
	}
	eol := "\n"
	for i := 0; i < len(text); i++ {
		if text[i] != '\r' {
			continue
		}
		if i+1 == len(text) || text[i+1] != '\n' {
			return nil, errors.New("bare carriage return in source")
		}
		eol = "\r\n"
	}
	// The source must be a valid program; formatting never "fixes" errors.
	if _, err := parser.New(lexer.New(text, token.CurrentVersion)).ParseProgram(); err != nil {
		return nil, fmt.Errorf("source does not parse: %w", err)
	}
	pieces, err := tokenize(text)
	if err != nil {
		return nil, err
	}
	plan := analyzePieces(pieces)
	b := builder{eol: eol}
	closeStack := []int{0}
	innerStack := []int{0}
	delimStack := []token.Type{""}
	lineIndent := 0
	for i, p := range pieces {
		comments, err := splitGap(p.gap)
		if err != nil {
			return nil, err
		}
		prev := piece{typ: ""}
		if i > 0 {
			prev = pieces[i-1]
		}
		isCloser := p.typ == token.RBrace || p.typ == token.RParen || p.typ == token.RBracket
		// Ensure blank line before top-level declarations (attached before leading doc comments).
		ownLineApplied := false
		if plan.forceBlankLine[i] && b.hasContent() {
			for idx := range comments {
				if comments[idx].newlinesBefore > 0 {
					if comments[idx].newlinesBefore < 2 {
						comments[idx].newlinesBefore = 2
					}
					ownLineApplied = true
					break
				}
			}
		}
		commentLevel := innerStack[len(innerStack)-1]
		if isContinuation(delimStack[len(delimStack)-1], prev.typ, p.typ) {
			commentLevel++
		}
		for _, c := range comments {
			switch {
			case c.newlinesBefore == 0 && b.hasContent():
				b.trailingComment(c.text, c.spacesBefore)
			default:
				b.ownLineComment(c.newlinesBefore, commentLevel, c.text, b.hasContent())
			}
		}
		if p.typ == token.EOF {
			break
		}
		newlines := trailingNewlines(p.gap, comments)
		if plan.forceBlankLine[i] && !ownLineApplied && b.hasContent() && newlines < 2 {
			newlines = 2
		}
		if plan.forceNewline[i] && b.hasContent() && newlines < 1 {
			newlines = 1
		}
		if newlines > 0 && b.hasContent() {
			b.breakLines(newlines)
		}
		if b.atLineStart() {
			var level int
			if isCloser {
				level = closeStack[len(closeStack)-1]
			} else {
				level = innerStack[len(innerStack)-1]
				if isContinuation(delimStack[len(delimStack)-1], prev.typ, p.typ) {
					level++
				}
			}
			if level < 0 {
				level = 0
			}
			lineIndent = level
			b.indent(level)
		} else {
			if len(comments) > 0 && newlines == 0 {
				b.space(1)
			} else {
				b.space(spacing(i, pieces, p.typ, prev.typ, p.gap, plan.genericAngles, plan.colonPad))
			}
		}
		b.write(p.text)
		switch p.typ {
		case token.LBrace, token.LParen, token.LBracket:
			closeStack = append(closeStack, lineIndent)
			innerStack = append(innerStack, lineIndent+1)
			delimStack = append(delimStack, p.typ)
		case token.RBrace, token.RParen, token.RBracket:
			if len(closeStack) > 1 {
				closeStack = closeStack[:len(closeStack)-1]
				innerStack = innerStack[:len(innerStack)-1]
				delimStack = delimStack[:len(delimStack)-1]
			}
		}
	}
	return []byte(bom + b.finish()), nil
}

// ---- gap handling ----

type gapComment struct {
	text           string
	newlinesBefore int // newlines between the previous item (token/comment) and this comment
	spacesBefore   int // horizontal blanks directly before the comment (tabs count as one)
}

// splitGap extracts comments from a whitespace/comment gap.
func splitGap(gap string) ([]gapComment, error) {
	var out []gapComment
	newlines := 0
	blanks := 0
	i := 0
	for i < len(gap) {
		switch {
		case gap[i] == '\n' || gap[i] == '\r' && i+1 < len(gap) && gap[i+1] == '\n':
			if gap[i] == '\r' {
				i++
			}
			newlines++
			blanks = 0
			i++
		case gap[i] == ' ' || gap[i] == '\t' || gap[i] == '\f' || gap[i] == '\v':
			blanks++
			i++
		case strings.HasPrefix(gap[i:], "//"):
			end := strings.IndexAny(gap[i:], "\r\n")
			if end < 0 {
				end = len(gap) - i
			}
			out = append(out, gapComment{text: gap[i : i+end], newlinesBefore: newlines, spacesBefore: blanks})
			i += end
			newlines = 0
			blanks = 0
		case strings.HasPrefix(gap[i:], "/*"):
			end := strings.Index(gap[i+2:], "*/")
			if end < 0 {
				return nil, errors.New("unterminated block comment")
			}
			text := gap[i : i+2+end+2]
			out = append(out, gapComment{text: text, newlinesBefore: newlines, spacesBefore: blanks})
			i += len(text)
			newlines = 0
			blanks = 0
		default:
			return nil, fmt.Errorf("unexpected character %q between tokens", gap[i])
		}
	}
	return out, nil
}

// trailingNewlines counts newlines after the last comment (or in the whole gap
// when there is no comment) — the line break that separates it from the token.
func trailingNewlines(gap string, comments []gapComment) int {
	if len(comments) == 0 {
		return strings.Count(gap, "\n")
	}
	last := comments[len(comments)-1]
	idx := strings.LastIndex(gap, last.text)
	if idx < 0 {
		return 0
	}
	n := strings.Count(gap[idx+len(last.text):], "\n")
	// A line comment always ends its line.
	if strings.HasPrefix(last.text, "//") && n == 0 {
		n = 1
	}
	return n
}

// ---- output builder ----

type builder struct {
	sb          strings.Builder
	eol         string
	lineHasText bool
	any         bool
}

func (b *builder) hasContent() bool { return b.any }

func (b *builder) atLineStart() bool { return !b.lineHasText }

func (b *builder) write(s string) {
	b.sb.WriteString(s)
	b.lineHasText = true
	b.any = true
}

func (b *builder) space(n int) {
	if n > 0 {
		b.sb.WriteString(strings.Repeat(" ", n))
	}
}

func (b *builder) indent(level int) {
	b.sb.WriteString(strings.Repeat(IndentUnit, level))
}

// breakLines ends the current line; n>=2 keeps exactly one blank line.
func (b *builder) breakLines(n int) {
	if n > 2 {
		n = 2
	}
	if b.lineHasText {
		b.sb.WriteString(b.eol)
		n--
	} else {
		// A line comment already consumed one newline.
		n--
	}
	for ; n > 0; n-- {
		b.sb.WriteString(b.eol)
	}
	b.lineHasText = false
}

func (b *builder) trailingComment(text string, spaces int) {
	if b.lineHasText {
		if spaces < 1 {
			spaces = 1
		}
		b.sb.WriteString(strings.Repeat(" ", spaces))
	}
	b.sb.WriteString(text)
	b.lineHasText = true
}

func (b *builder) ownLineComment(newlinesBefore, level int, text string, started bool) {
	if started && newlinesBefore > 0 {
		b.breakLines(newlinesBefore)
	}
	if level < 0 {
		level = 0
	}
	b.indent(level)
	b.sb.WriteString(text)
	b.lineHasText = true
	b.any = true
	if strings.HasPrefix(text, "//") {
		// a line comment must be followed by a line break
		b.sb.WriteString(b.eol)
		b.lineHasText = false
	}
}

func (b *builder) finish() string {
	if b.lineHasText {
		b.sb.WriteString(b.eol)
	}
	return b.sb.String()
}

// ---- verification ----

func verify(src, out []byte) error {
	a, err := tokenize(strings.TrimPrefix(string(src), utf8BOM))
	if err != nil {
		return err
	}
	b, err := tokenize(strings.TrimPrefix(string(out), utf8BOM))
	if err != nil {
		return fmt.Errorf("internal formatter error: output does not lex: %w", err)
	}
	if len(a) != len(b) {
		return errors.New("internal formatter error: token count changed")
	}
	var ca, cb []string
	for i := range a {
		if a[i].typ != b[i].typ || a[i].text != b[i].text {
			return fmt.Errorf("internal formatter error: token %d changed (%q -> %q)", i, a[i].text, b[i].text)
		}
		x, _ := splitGap(a[i].gap)
		y, _ := splitGap(b[i].gap)
		for _, c := range x {
			ca = append(ca, c.text)
		}
		for _, c := range y {
			cb = append(cb, c.text)
		}
	}
	if strings.Join(ca, "\x00") != strings.Join(cb, "\x00") {
		return errors.New("internal formatter error: comments changed")
	}
	return nil
}
