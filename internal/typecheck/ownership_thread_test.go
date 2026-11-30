package typecheck

import (
	"encoding/json"
	"errors"

	"os"
	"path/filepath"

	"testing"

	"Mio/internal/bunko"
	"Mio/internal/constant"
	"Mio/internal/diagnostic"

	"Mio/internal/resolver"
	"Mio/internal/stdlib"
)

func checkThreadSource(source string) error {
	loaded, err := bunko.LoadSourceFS(source, os.DirFS("../../bunko"))
	if err != nil {
		return err
	}
	return checkLoadedThread(loaded)
}

func checkLoadedThread(loaded *bunko.Program) error {
	if err := constant.Fold(loaded.AST); err != nil {
		return err
	}
	r := resolver.New()
	if err := r.ResolveProgram(loaded.AST); err != nil {
		return err
	}
	return NewWithResolver(r).CheckProgram(loaded.AST)
}

func TestThreadPublication(t *testing.T) {
	data, err := os.ReadFile("../../tests/threads/testdata/publication.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name, Source, Code string
		Offset             int
	}
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	for _, tc := range cases {
		t.Run(tc.Name, func(t *testing.T) {
			err := checkThreadSource(tc.Source)
			if tc.Code == "" {
				if err != nil {
					t.Fatal(err)
				}
				return
			}
			var d *diagnostic.Diagnostic
			if !errors.As(err, &d) || d.Code != tc.Code {
				t.Fatalf("want %s, got %v", tc.Code, err)
			}
			if len(d.Labels) == 0 {
				t.Fatal("missing source location")
			}
			span := d.Labels[0].Span
			if span.Start.Offset < 0 || span.End.Offset <= span.Start.Offset || span.End.Offset > len(tc.Source) || tc.Offset >= 0 && span.Start.Offset != tc.Offset {
				t.Fatalf("wrong source range %+v, expected offset %d", span, tc.Offset)
			}
		})
	}
}

// Exercise the loader with repository programs, including factory-local mutable
// captures, concurrent scalar sends, GC roots, and a full consumer/producer.
func TestReferenceChecksNativeThreadPrograms(t *testing.T) {
	for _, name := range []string{"captures", "channel_basic", "channel_mpmc", "stack_overflow", "concurrent_join", "alloc_lock_stress", "channel_races", "heap_epochs", "heap_invariants", "channel_forward", "blocking_io", "socket_gc_progress"} {
		t.Run(name, func(t *testing.T) {
			registry, err := stdlib.NewRegistry()
			if err != nil {
				t.Fatal(err)
			}
			loaded, err := bunko.LoadProgramWithRegistry(filepath.Join("../../tests/threads", name+".mio"), "../../bunko", registry)
			if err != nil {
				t.Fatal(err)
			}
			if err := checkLoadedThread(loaded); err != nil {
				t.Fatal(err)
			}
		})
	}
}

// Native resource tokens can be relative to the creating thread, even when
// managed aliases are absent. A fresh allocation does not prove portability.
func TestThreadLocalResourceCannotBePublished(t *testing.T) {
	const source = `yobu "mio/sys/socket";
yobu "kiso/thread";
waza transfer(c: thread.Channel<resource>) -> unit {
	kaku handle = socket.reactor_open(1);
	thread.send(c, yuzuru handle);
}`
	path := filepath.Join(t.TempDir(), "handle.mio")
	if err := os.WriteFile(path, []byte(source), 0o600); err != nil {
		t.Fatal(err)
	}
	registry, err := stdlib.NewRegistry()
	if err != nil {
		t.Fatal(err)
	}
	loaded, err := bunko.LoadProgramWithRegistry(path, "../../bunko", registry)
	if err != nil {
		t.Fatal(err)
	}
	var d *diagnostic.Diagnostic
	if err := checkLoadedThread(loaded); !errors.As(err, &d) || d.Code != "E0705" {
		t.Fatalf("expected E0705 for native resource at send, got %v", err)
	}
}
