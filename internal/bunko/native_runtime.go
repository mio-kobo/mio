package bunko

import (
	"fmt"

	"Mio/internal/ast"
)

// Static declarations for native-only modules make the same Bunko functions
// available to check, LSP and AOT. The reference VM has no implementations.
func nativeRuntimeDeclarations(path string) *packageUnit {
	integer := &ast.TypeRef{Name: "int64"}
	text := &ast.TypeRef{Name: "string"}
	bytes := &ast.TypeRef{Name: "[]", Element: &ast.TypeRef{Name: "uint8"}}
	arguments := &ast.TypeRef{Name: "[]", Element: text}
	entry := &ast.TypeRef{Name: "fn", Result: integer}
	unit := &packageUnit{path: path, exported: make(map[string]string)}
	add := func(op string, types ...*ast.TypeRef) {
		name := stableName(path, op)
		params := make([]*ast.Identifier, len(types))
		for i, kind := range types {
			params[i] = &ast.Identifier{Name: fmt.Sprintf("arg%d", i), DeclaredType: kind}
		}
		unit.exported[op] = name
		unit.statements = append(unit.statements, &ast.FunctionStatement{
			Name: &ast.Identifier{Name: name}, Parameters: params, ReturnType: integer,
			Body: &ast.BlockStatement{}, Native: true, Exported: true,
		})
	}
	switch path {
	case "mio/thread/runtime":
		add("start", entry)
		add("join", integer)
		add("join_status")
		add("words_new", integer)
		add("words_free", integer, integer)
		add("word_get", integer, integer)
		add("word_set", integer, integer, integer)
		add("word_cas", integer, integer, integer, integer)
		add("word_add", integer, integer, integer)
		add("word_wait", integer, integer, integer)
		add("word_wake", integer, integer, integer)
	case "mio/os/runtime":
		for _, op := range []string{"argc", "pid", "monotonic_ms", "stdin_ready"} {
			add(op)
		}
		for _, op := range []string{"arg_size", "exit", "stdin_wait"} {
			add(op, integer)
		}
		for _, op := range []string{"remove", "rmdir", "env_size"} {
			add(op, text)
		}
		for _, op := range []string{"env_copy", "real_path"} {
			add(op, text, bytes)
		}
		for _, op := range []string{"spawn", "exec"} {
			add(op, text, arguments)
		}
		add("arg_copy", integer, bytes)
		add("chmod", text, integer)
		add("replace_file", text, text)
		add("spawn_test", text, arguments, text, text, text, integer)
	}
	return unit
}
