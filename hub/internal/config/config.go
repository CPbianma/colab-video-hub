package config

import (
	"errors"
	"fmt"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"
)

type Config struct {
	Listen, Data, ClientToken, WorkerToken, Base string
	Storage                                      int64
	Offline                                      time.Duration
	Attempts                                     int
}

func env(k, d string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return d
}

func Load() (Config, error) {
	c := Config{Listen: env("LISTEN_ADDR", "127.0.0.1:18090"), Data: env("DATA_DIR", "/var/lib/video-hub"),
		ClientToken: strings.TrimSpace(os.Getenv("CLIENT_API_TOKEN")), WorkerToken: strings.TrimSpace(os.Getenv("WORKER_AUTH_TOKEN")),
		Base: strings.TrimRight(os.Getenv("PUBLIC_BASE_URL"), "/")}
	if c.ClientToken == "" || c.WorkerToken == "" || c.ClientToken == c.WorkerToken {
		return c, errors.New("set distinct nonempty CLIENT_API_TOKEN and WORKER_AUTH_TOKEN")
	}
	if c.Base != "" {
		u, e := url.Parse(c.Base)
		if e != nil || u.Host == "" || u.User != nil || u.Path != "" || u.RawQuery != "" || u.Fragment != "" || (u.Scheme != "https" && u.Scheme != "http") {
			return c, errors.New("PUBLIC_BASE_URL must be an HTTP(S) origin")
		}
	}
	var err error
	number := func(k, d string, max int64) int64 {
		v, e := strconv.ParseInt(env(k, d), 10, 64)
		if e != nil || v < 1 || v > max {
			err = fmt.Errorf("invalid %s", k)
		}
		return v
	}
	c.Storage = number("MAX_STORAGE_BYTES", "10737418240", 1<<60)
	c.Offline = time.Duration(number("WORKER_OFFLINE_TIMEOUT_SEC", "45", 86400)) * time.Second
	c.Attempts = int(number("MAX_JOB_RETRIES", "3", 100))
	return c, err
}
