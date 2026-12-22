package scheduler

import (
	"bytes"
	"colab-video-hub/internal/config"
	"colab-video-hub/internal/store"
	"testing"
	"time"
)

func TestSharedUploadExpiresOnlyWhenUnused(t *testing.T) {
	db, e := store.Open(t.TempDir(), 1000)
	if e != nil {
		t.Fatal(e)
	}
	q := Scheduler{DB: db, Config: config.Config{Storage: 1000}}
	add := func() string {
		b, e := db.Stage(store.ID(), false, bytes.NewReader([]byte("\x89PNG\r\n\x1a\n01234567")))
		if e != nil {
			t.Fatal(e)
		}
		defer b.Discard()
		if e = db.Publish(b, func(*store.State) error { return nil }); e != nil {
			t.Fatal(e)
		}
		return b.ID
	}
	shared := add()
	orphan := add()
	if _, e = q.Create(store.Spec{Prompt: "river", Model: "wan22-5b-ti2v", Upload: shared}, 4); e != nil {
		t.Fatal(e)
	}
	if e = q.Sweep(time.Now().Add(25 * time.Hour)); e != nil {
		t.Fatal(e)
	}
	d, _ := db.Snapshot()
	if d.Uploads[shared].Bytes == 0 || d.Uploads[orphan].Bytes != 0 {
		t.Fatal(d.Uploads)
	}
}
