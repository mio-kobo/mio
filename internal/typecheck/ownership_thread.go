package typecheck

import (
	"strings"

	"Mio/internal/ast"
	"Mio/internal/resolver"
	"Mio/internal/token"
	"Mio/mma"
)

const (
	threadSend     = "kiso/thread::send"
	threadStart    = "kiso/thread::start"
	runtimeStart   = "mio/thread/runtime::start"
	channelType    = "kiso/thread::Channel"
	sendResultType = "kiso/thread::SendResult"
	receivedType   = "kiso/thread::Received"
)

func isThreadBoundary(name string) bool {
	return name == threadSend || name == threadStart || name == runtimeStart
}

func ungroup(e ast.Expression) ast.Expression {
	for {
		switch n := e.(type) {
		case *ast.GroupedExpression:
			e = n.Expr
		case *ast.TypeApplyExpression:
			e = n.Function
		default:
			return e
		}
	}
}

func (p *ownershipPass) binding(e ast.Expression) (resolver.Symbol, bool) {
	id, ok := ungroup(e).(*ast.Identifier)
	if !ok {
		return resolver.Symbol{}, false
	}
	return p.c.resolver.BindingOf(id)
}

// Stable package names are assigned by the Bunko loader before resolution.
// Immutable local function aliases preserve that target. Other uses of a
// publication function as a value must not erase its checking obligation.
func (p *ownershipPass) targetBinding(e ast.Expression) (resolver.Symbol, bool) {
	sym, ok := p.binding(e)
	for ok && sym.Kind == resolver.SymbolVariable && !p.assigned[sym] {
		sym, ok = p.binding(p.initial[sym])
	}
	return sym, ok
}

func (p *ownershipPass) targetName(e ast.Expression) string {
	sym, ok := p.targetBinding(e)
	if ok && sym.Kind == resolver.SymbolFunction {
		return sym.Name
	}
	return ""
}

func (p *ownershipPass) indexBoundaryUses(program *ast.Program) {
	p.initial = map[resolver.Symbol]ast.Expression{}
	p.assigned = map[resolver.Symbol]bool{}
	p.boundaryUses = map[*ast.Identifier]bool{}
	mark := func(e ast.Expression) {
		if id, ok := ungroup(e).(*ast.Identifier); ok {
			p.boundaryUses[id] = true
		}
	}
	walkStatements(program.Statements, func(e ast.Expression) {
		if call, ok := e.(*ast.CallExpression); ok {
			mark(call.Function)
		}
	}, func(s ast.Statement) {
		switch n := s.(type) {
		case *ast.LetStatement:
			sym, ok := p.c.resolver.BindingOf(n.Name)
			if ok {
				p.initial[sym] = n.Value
			}
		case *ast.AssignStatement:
			sym, ok := p.c.resolver.BindingOf(n.Name)
			if ok {
				p.assigned[sym] = true
			}
		}
	})
	for sym, value := range p.initial {
		if !p.assigned[sym] {
			mark(value)
		}
	}
}

type graphAccess int

const (
	sharedValue graphAccess = iota
	moveRequired
	unknownAccess
)

func (p *ownershipPass) shareable(kind Kind) bool {
	return p.graphAccess(kind, nil) == sharedValue
}

// Traverse the full instantiated field/variant graph. An exact back edge is
// already being checked. Expanding polymorphic recursion is unprovable.
func (p *ownershipPass) graphAccess(kind Kind, visiting map[string]Kind) graphAccess {
	kind = kind.NonNullable()
	switch {
	case kind.IsArray():
		return max(moveRequired, p.graphAccess(kind.ElementKind(), visiting))
	case kind.IsInteger() || kind == KindUint64 || kind == KindFloat || kind == KindFloat32 || kind == KindString || kind == KindBool || kind == KindNil || kind == KindUnit:
		return sharedValue
	case !kind.IsNamed():
		// Opaque pointers, thread-local resource tokens, closures and generic
		// types have no cross-thread ownership contract.
		return unknownAccess
	}
	name, args, _ := kind.NamedParts()
	if p.thread && name == channelType {
		return sharedValue
	}
	if kind.IsMap() {
		return max(moveRequired, p.graphAccess(args[0], visiting), p.graphAccess(args[1], visiting))
	}
	if seen, ok := visiting[name]; ok {
		if seen == kind {
			return sharedValue
		}
		return unknownAccess
	}
	if visiting == nil {
		visiting = map[string]Kind{}
	}
	visiting[name] = kind
	defer delete(visiting, name)
	var fields []Kind
	var params []string
	if def, ok := p.c.structs[name]; ok {
		params = def.TypeParams
		for _, field := range def.Fields {
			fields = append(fields, field.Type)
		}
	} else if def, ok := p.c.enums[name]; ok {
		params = def.TypeParams
		for _, variant := range def.Variants {
			fields = append(fields, variant.Fields...)
		}
	} else {
		return unknownAccess
	}
	if len(params) != len(args) {
		return unknownAccess
	}
	bindings := make(map[string]Kind, len(params))
	for i, param := range params {
		bindings[param] = args[i]
	}
	result := sharedValue
	for _, field := range fields {
		result = max(result, p.graphAccess(substitute(field, bindings), visiting))
	}
	return result
}

func (p *ownershipPass) rejectBoundary(e ast.Expression, reason string) {
	p.report("E0705", reason, e.Span(), "", nil)
}

// These operations synchronize their own internal state. A successful receive
// and a failed send return a payload independently of the Channel handle.
func (f *ownFunction) threadCall(call *ast.CallExpression, st *ownState) bool {
	p := f.pass
	name := p.targetName(call.Function)
	if !strings.HasPrefix(name, "kiso/thread::") && name != runtimeStart {
		return false
	}
	f.expression(call.Function, st)
	for _, arg := range call.Arguments {
		f.expression(arg, st)
	}
	switch name {
	case threadSend:
		if len(call.Arguments) != 2 {
			return true
		}
		payload := call.Arguments[1]
		kind, _ := p.c.TypeOf(payload)
		switch p.graphAccess(kind, nil) {
		case moveRequired:
			if _, moved := ungroup(payload).(*ast.TransferExpression); !moved {
				p.rejectBoundary(payload, "mutable channel payload requires yuzuru at this send")
			}
		case unknownAccess:
			p.rejectBoundary(payload, "cannot prove ownership of this channel payload")
		}
	case threadStart, runtimeStart:
		if len(call.Arguments) == 1 && !p.safeEntry(call.Arguments[0]) {
			p.rejectBoundary(call.Arguments[0], "thread entry may access shared mutable state or an unknown target")
		}
	}
	return true
}

func (p *ownershipPass) checkThreadAccess(e ast.Expression, st *ownState) {
	switch n := e.(type) {
	case *ast.StructLiteral:
		if n.TypeName == channelType {
			p.rejectBoundary(n, "channels must be created by the thread package")
		}
	case *ast.FieldExpression:
		kind, _ := p.c.TypeOf(n.Left)
		name, args, _ := kind.NonNullable().NamedParts()
		if name == channelType {
			p.rejectBoundary(n, "channel storage is private to the thread package")
			return
		}
		if (name == sendResultType && n.Name == "back" || name == receivedType && n.Name == "item") && len(args) == 1 && !p.shareable(args[0]) {
			sym, ok := p.binding(n.Left)
			if !ok || !st.payload[sym] {
				p.rejectBoundary(n, "test !result.sent or !result.closed before reading this mutable payload")
			}
		}
	}
}

func (p *ownershipPass) resultFact(e ast.Expression, truth bool, st *ownState) {
	switch n := ungroup(e).(type) {
	case *ast.PrefixExpression:
		if n.Operator == token.Bang {
			p.resultFact(n.Right, !truth, st)
		}
	case *ast.FieldExpression:
		if truth {
			return
		}
		kind, _ := p.c.TypeOf(n.Left)
		name, _, _ := kind.NamedParts()
		if (name == sendResultType && n.Name == "sent") || (name == receivedType && n.Name == "closed") {
			if sym, ok := p.binding(n.Left); ok && !p.c.resolver.HasCapturedWrite(sym) {
				st.payload[sym] = true
			}
		}
	case *ast.InfixExpression:
		if n.Operator == token.And && truth || n.Operator == token.Or && !truth {
			p.resultFact(n.Left, truth, st)
			p.resultFact(n.Right, truth, st)
		}
	}
}

func (p *ownershipPass) safeEntry(entry ast.Expression) bool {
	// A call returning a fresh closure is consumed directly. Once stored in
	// a local, a potentially mutable closure requires an explicit transfer.
	allowFactory := true
	if moved, ok := ungroup(entry).(*ast.TransferExpression); ok {
		entry = moved.Operand
	} else if sym, ok := p.binding(entry); ok && sym.Kind == resolver.SymbolVariable {
		allowFactory = false
	}
	for {
		switch n := ungroup(entry).(type) {
		case *ast.Identifier:
			sym, ok := p.binding(n)
			if !ok {
				return false
			}
			if fn := p.functions[sym]; fn != nil {
				return p.workerFunction(fn, map[*ast.FunctionStatement]bool{})
			}
			if p.assigned[sym] || p.initial[sym] == nil {
				return false
			}
			entry = p.initial[sym]
		case *ast.FunctionLiteral:
			return p.workerBody(n.Body, n.Parameters, map[*ast.FunctionStatement]bool{})
		case *ast.CallExpression:
			if !allowFactory {
				return false
			}
			sym, _ := p.targetBinding(n.Function)
			fn := p.functions[sym]
			if fn == nil {
				return false
			}
			for _, arg := range n.Arguments {
				kind, _ := p.c.TypeOf(arg)
				if !p.shareable(kind) {
					return false
				}
			}
			return simpleEntryFactory(fn) && p.workerFunction(fn, map[*ast.FunctionStatement]bool{})
		default:
			return false
		}
	}
}

// This proof covers a new closure over scalar/Channel arguments and newly
// allocated locals. Calls in the factory could leak a reference before return.
func simpleEntryFactory(fn *ast.FunctionStatement) bool {
	if fn.Body == nil || len(fn.Body.Statements) == 0 {
		return false
	}
	statements := fn.Body.Statements
	ret, ok := statements[len(statements)-1].(*ast.ReturnStatement)
	if !ok {
		return false
	}
	if _, ok := ungroup(ret.Value).(*ast.FunctionLiteral); !ok {
		return false
	}
	for _, s := range statements[:len(statements)-1] {
		if _, ok := s.(*ast.LetStatement); !ok {
			return false
		}
	}
	safe := true
	walkStatements(statements[:len(statements)-1], func(e ast.Expression) {
		switch e.(type) {
		case *ast.CallExpression, *ast.FunctionLiteral, *ast.TransferExpression:
			safe = false
		}
	}, nil)
	return safe
}

func (p *ownershipPass) workerFunction(fn *ast.FunctionStatement, visited map[*ast.FunctionStatement]bool) bool {
	if visited[fn] {
		return true
	}
	visited[fn] = true
	if strings.HasPrefix(fn.Name.Name, "kiso/thread::") || fn.Native && strings.HasPrefix(fn.Name.Name, "mio/thread/runtime::") || fn.Intrinsic != "" {
		return true
	}
	// The Darwin FFI package protects its shared registries with its lock
	// and pins in-flight calls and buffers. Only checked public operations
	// with a native lifecycle test have this contract.
	if fn.Exported {
		switch fn.Name.Name {
		case "kiso/ffi/darwin::open", "kiso/ffi/darwin::close", "kiso/ffi/darwin::bind_c", "kiso/ffi/darwin::release",
			"kiso/ffi/darwin::alloc", "kiso/ffi/darwin::write", "kiso/ffi/darwin::read", "kiso/ffi/darwin::free",
			"kiso/ffi/darwin::invoke", "kiso/ffi/darwin::invoke_int64", "kiso/ffi/darwin::invoke_int64_1", "kiso/ffi/darwin::invoke_int64_2", "kiso/ffi/darwin::symbol":
			return true
		}
	}
	if fn.Native {
		return nativeBorrow(fn)
	}
	if fn.CSymbol != "" || fn.Body == nil {
		return false
	}
	return p.workerBody(fn.Body, fn.Parameters, visited)
}

// Check all reads, writes and direct callees, including those in the entry
// returned by a factory. Locals allocated by this invocation stay private.
func (p *ownershipPass) workerBody(body *ast.BlockStatement, params []*ast.Identifier, visited map[*ast.FunctionStatement]bool) bool {
	if body == nil {
		return false
	}
	owned := map[resolver.Symbol]bool{}
	declare := func(id *ast.Identifier) {
		if sym, ok := p.c.resolver.BindingOf(id); ok {
			owned[sym] = true
		}
	}
	for _, param := range params {
		declare(param)
	}
	walkStatements(body.Statements, func(e ast.Expression) {
		if lit, ok := e.(*ast.FunctionLiteral); ok {
			for _, param := range lit.Parameters {
				declare(param)
			}
		}
	}, func(s ast.Statement) {
		switch n := s.(type) {
		case *ast.LetStatement:
			declare(n.Name)
		case *ast.MatchStatement:
			for _, arm := range n.Arms {
				for _, b := range arm.Bindings {
					declare(b)
				}
			}
		case *ast.FunctionStatement:
			for _, param := range n.Parameters {
				declare(param)
			}
		}
	})
	safe := true
	check := func(id *ast.Identifier) {
		sym, ok := p.c.resolver.BindingOf(id)
		if !ok || owned[sym] || sym.Kind != resolver.SymbolParameter && sym.Kind != resolver.SymbolVariable {
			return
		}
		kind, _ := p.c.TypeOfSymbol(sym)
		if p.assigned[sym] || !p.shareable(kind) {
			safe = false
		}
	}
	walkStatements(body.Statements, func(e ast.Expression) {
		if !safe {
			return
		}
		switch n := e.(type) {
		case *ast.Identifier:
			check(n)
		case *ast.CallExpression:
			if n.EnumType != "" || n.MapCreate {
				return
			}
			sym, _ := p.binding(n.Function)
			if owned[sym] && !p.assigned[sym] {
				if _, local := p.initial[sym].(*ast.FunctionLiteral); local {
					return
				}
			}
			sym, ok := p.targetBinding(n.Function)
			if ok && sym.Kind == resolver.SymbolBuiltin {
				return
			}
			fn := p.functions[sym]
			if fn == nil || !p.workerFunction(fn, visited) {
				safe = false
			}
		}
	}, func(s ast.Statement) {
		if assign, ok := s.(*ast.AssignStatement); ok {
			check(assign.Name)
		}
	})
	return safe
}

// These native operations retain no Mio argument or callback beyond the
// call. Open and accept allocate an independent resource. reactor_ctl
// registers a kernel watch, without holding the managed handle.
func nativeBorrow(fn *ast.FunctionStatement) bool {
	if !fn.Native {
		return false
	}
	if strings.HasPrefix(fn.Name.Name, "mio/os/runtime::") {
		return true
	}
	id, _, ok := mma.ParseBindingKey(fn.Name.Name)
	if !ok {
		return false
	}
	switch id.Module {
	case "mio/sys/socket":
		switch id.Name {
		case "open", "accept", "status", "bind_ipv4", "connect_ipv4", "listen", "read", "write", "close", "set_nonblocking", "finish_connect", "reactor_open", "reactor_ctl", "reactor_wait", "reactor_signal", "reactor_ack":
			return true
		}
	case "mio/fs/runtime":
		switch id.Name {
		case "open", "file_status", "read", "write", "close", "stat", "mkdir", "open_dir", "dir_status", "dir_next", "dir_name", "dir_is_dir", "dir_is_file", "dir_close":
			return true
		}
	}
	return false
}
