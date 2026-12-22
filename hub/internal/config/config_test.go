package config

import (
	"testing"
	"time"
)

func TestEnvironment(t *testing.T) {
	for _, k := range []string{"LISTEN_ADDR", "DATA_DIR", "CLIENT_API_TOKEN", "WORKER_AUTH_TOKEN", "MAX_STORAGE_BYTES", "WORKER_OFFLINE_TIMEOUT_SEC", "MAX_JOB_RETRIES", "PUBLIC_BASE_URL"} {
		t.Setenv(k, "")
	}
	if _, e := Load(); e == nil {
		t.Fatal("requires tokens")
	}
	t.Setenv("CLIENT_API_TOKEN", "a")
	t.Setenv("WORKER_AUTH_TOKEN", "a")
	if _, e := Load(); e == nil {
		t.Fatal("reject shared key")
	}
	t.Setenv("WORKER_AUTH_TOKEN", "b")
	c, e := Load()
	if e != nil || c.Offline != 45*time.Second || c.Storage != 10<<30 || c.Attempts != 3 || c.Listen != "127.0.0.1:18090" {
		t.Fatal(e, c)
	}
	t.Setenv("MAX_STORAGE_BYTES", "-1")
	if _, e := Load(); e == nil {
		t.Fatal("expected validation")
	}
}
