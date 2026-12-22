package store

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestAtomicRollback(t *testing.T) {
	root := t.TempDir()
	s, e := Open(root, 1<<20)
	if e != nil {
		t.Fatal(e)
	}
	tmp := filepath.Join(root, "state.json.tmp")
	if e = os.Mkdir(tmp, 0700); e != nil {
		t.Fatal(e)
	}
	if e = os.WriteFile(filepath.Join(tmp, "block"), nil, 0600); e != nil {
		t.Fatal(e)
	}
	id := ID()
	b, e := s.Stage(id, false, bytes.NewReader([]byte("\x89PNG\r\n\x1a\n01234567")))
	if e != nil {
		t.Fatal(e)
	}
	defer b.Discard()
	if e = s.Publish(b, func(*State) error { return nil }); e == nil {
		t.Fatal("failed state write should reject commit")
	}
	d, _ := s.Snapshot()
	if len(d.Uploads) != 0 {
		t.Fatal(d)
	}
	if _, e = os.Stat(s.path(id, false)); !os.IsNotExist(e) {
		t.Fatal("blob was not rolled back")
	}
}
func TestMediaLimits(t *testing.T) {
	dir := t.TempDir()
	s, e := Open(dir, 16)
	if e != nil {
		t.Fatal(e)
	}
	for _, id := range []string{"../state.json", strings.Repeat("a", 31), "", strings.Repeat("F", 32), "x/y"} {
		if _, e = s.Stage(id, false, strings.NewReader("test")); e != ErrMissing {
			t.Fatal(id, e)
		}
	}
	for _, v := range []string{"", "\x00\x00\x00\x18ftypisom0000", "\x00\x00\x00\x10ftypavif0000"} {
		if _, e = s.Stage(ID(), true, strings.NewReader(v)); !errors.Is(e, ErrMedia) {
			t.Fatal(v, e)
		}
	}
	if _, e = s.Stage(ID(), false, strings.NewReader("\x89PNG\r\n\x1a\n0123456789")); e != ErrQuota {
		t.Fatal(e)
	}
	if files, e := os.ReadDir(filepath.Join(dir, "uploads")); e != nil || len(files) > 0 {
		t.Fatal(files, e)
	}
}
func TestOrphanCleanup(t *testing.T) {
	root := t.TempDir()
	s, e := Open(root, 100)
	if e != nil {
		t.Fatal(e)
	}
	for _, name := range []string{s.path(ID(), false), s.path(ID(), true), filepath.Join(root, "uploads", ".part-demo")} {
		if e = os.WriteFile(name, nil, 0600); e != nil {
			t.Fatal(e)
		}
		if _, e = Open(root, 100); e != nil {
			t.Fatal(e)
		}
		if _, e = os.Stat(name); !os.IsNotExist(e) {
			t.Fatal("orphan retained")
		}
	}
}
