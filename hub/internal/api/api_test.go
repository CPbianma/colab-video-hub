package api

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"colab-video-hub/internal/config"
	"colab-video-hub/internal/scheduler"
	"colab-video-hub/internal/store"
)

const clientKey = "test-client"
const workerKey = "test-worker"

type fixture struct {
	*testing.T
	handler http.Handler
	q       *scheduler.Scheduler
	dir     string
}

func setup(t *testing.T, quota int64) *fixture {
	t.Helper()
	dir := t.TempDir()
	db, e := store.Open(dir, quota)
	if e != nil {
		t.Fatal(e)
	}
	q := &scheduler.Scheduler{DB: db, Config: config.Config{ClientToken: clientKey, WorkerToken: workerKey, Storage: quota, Offline: 45 * time.Second, Attempts: 2}}
	return &fixture{t, New(q), q, dir}
}
func (f *fixture) call(method, path, key string, body any, want int, headers ...string) *httptest.ResponseRecorder {
	f.Helper()
	var b []byte
	switch x := body.(type) {
	case []byte:
		b = x
	case string:
		b = []byte(x)
	default:
		if x != nil {
			b, _ = json.Marshal(x)
		}
	}
	r := httptest.NewRequest(method, path, bytes.NewReader(b))
	if key != "" {
		r.Header.Set("Authorization", "Bearer "+key)
	}
	for i := 0; i < len(headers); i += 2 {
		r.Header.Set(headers[i], headers[i+1])
	}
	w := httptest.NewRecorder()
	f.handler.ServeHTTP(w, r)
	if w.Code != want {
		f.Fatalf("%s %s: %d, want %d: %s", method, path, w.Code, want, w.Body)
	}
	return w
}
func decoded[T any](t *testing.T, w *httptest.ResponseRecorder) (v T) {
	t.Helper()
	if e := json.Unmarshal(w.Body.Bytes(), &v); e != nil {
		t.Fatal(e)
	}
	return
}

const jobs = "/api/v1/jobs"
const workers = "/worker/v1/"

func machine(label string) store.Machine {
	return store.Machine{Label: label, GPU: "L4", Tier: "l4", VRAM: 22, RAM: 51, CU: 2.2}
}
func (f *fixture) register(label string) string {
	return decoded[store.Worker](f.T, f.call("POST", workers+"register", workerKey, machine(label), 201)).ID
}
func (f *fixture) claim(id string) scheduler.Claim {
	return decoded[scheduler.Claim](f.T, f.call("POST", workers+"claim", workerKey, object{"worker_id": id}, 200))
}

var mp4 = []byte("\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isommp42")

func (f *fixture) complete(c scheduler.Claim, body []byte, want int) {
	f.Helper()
	f.call("POST", workers+"jobs/"+c.ID+"/complete", workerKey, body, want, "X-Worker-ID", c.Worker, "X-Lease-ID", c.Lease)
}
func TestAuthAndSession(t *testing.T) {
	f := setup(t, 1000)
	f.call("GET", "/", "", nil, 200)
	h := decoded[object](t, f.call("GET", "/healthz", "", nil, 200))
	if len(h) != 3 {
		t.Fatal(h)
	}
	f.call("GET", jobs+"?token="+clientKey, "", nil, 401)
	f.call("GET", jobs, workerKey, nil, 401)
	f.call("POST", workers+"register", clientKey, nil, 401)
	path := "/api/v1/auth/session"
	w := f.call("POST", path, clientKey, nil, 200, "X-Forwarded-Proto", "https")
	c := w.Result().Cookies()[0]
	if !c.HttpOnly || !c.Secure || c.SameSite != http.SameSiteStrictMode || strings.Contains(c.Value, clientKey) {
		t.Fatal(c)
	}
	cookie := c.Name + "=" + c.Value
	f.call("GET", jobs, "", nil, 200, "Cookie", cookie)
	f.call("POST", jobs, "", nil, 401, "Cookie", cookie, "Origin", "https://third.example")
	f.call("POST", workers+"claim", "", nil, 401, "Cookie", cookie)
	f.call("DELETE", path, "", nil, 204, "Cookie", cookie)
	f.call("GET", jobs, "", nil, 401, "Cookie", cookie)
	f.call("POST", jobs, clientKey, `{"model":"wan22-14b-i2v","prompt":"test"}`, 400)
	f.call("POST", jobs, clientKey, `{"model":"wan22-5b-ti2v","prompt":"test","upload_id":"../state.json"}`, 400)
	f.call("POST", jobs, clientKey, `{"model":"custom-comfyui","workflow":{"a":{"class_type":"SaveVideo","inputs":{}}}}`, 201)
}
func TestConcurrentClaimsAndRecovery(t *testing.T) {
	f := setup(t, 1000)
	batch := decoded[[]store.Job](t, f.call("POST", jobs+"/batch", clientKey, object{"model": "wan22-5b-ti2v", "prompt": "tea", "count": 4}, 201))
	seen := map[int64]bool{}
	for _, j := range batch {
		seen[*j.Seed] = true
	}
	if len(seen) != 4 {
		t.Fatal(batch)
	}
	ids := []string{}
	for i := range 4 {
		ids = append(ids, f.register(fmt.Sprint(i)))
	}
	var wg sync.WaitGroup
	claims := make(chan scheduler.Claim, 16)
	for range 4 {
		for _, id := range ids {
			wg.Add(1)
			go func() {
				defer wg.Done()
				c, e := f.q.Claim(id)
				if e == nil {
					claims <- c
				} else if e != store.ErrConflict {
					t.Error(e)
				}
				d, _ := f.q.DB.Snapshot()
				_, _ = json.Marshal(d)
			}()
		}
	}
	wg.Wait()
	close(claims)
	unique := map[string]bool{}
	for c := range claims {
		unique[c.ID] = true
	}
	if len(unique) != 4 {
		t.Fatal(unique)
	}
	db, e := store.Open(f.dir, 1000)
	if e != nil {
		t.Fatal(e)
	}
	f.q.DB = db
	if e = f.q.Sweep(time.Now().Add(time.Minute)); e != nil {
		t.Fatal(e)
	}
	d, _ := db.Snapshot()
	for _, j := range d.Jobs {
		if j.Status != "queued" || len(j.History) != 1 {
			t.Fatal(j)
		}
	}
	id := f.register("new")
	c := f.claim(id)
	f.call("POST", workers+"jobs/"+c.ID+"/fail", workerKey, scheduler.Report{Worker: id, Lease: c.Lease, Error: "oom", Retry: true}, 200)
	d, _ = db.Snapshot()
	if d.Jobs[c.ID].Status != "failed" {
		t.Fatal(d.Jobs[c.ID])
	}
	f.call("POST", jobs+"/"+c.ID+"/retry", clientKey, nil, 200)
}
func TestFailoverCancelAndLease(t *testing.T) {
	f := setup(t, 1000)
	id := f.register("a")
	f.call("POST", workers+"claim", workerKey, object{"worker_id": id}, 204)
	f.call("POST", jobs, clientKey, object{"model": "wan22-14b-t2v", "prompt": "tea"}, 201)
	c := f.claim(id)
	f.call("POST", workers+"jobs/"+c.ID+"/progress", workerKey, scheduler.Report{Worker: id, Lease: c.Lease, Progress: 42, Stage: "inference"}, 200)
	if e := f.q.Sweep(time.Now().Add(time.Minute)); e != nil {
		t.Fatal(e)
	}
	c2 := f.claim(f.register("b"))
	if c2.ID != c.ID || c2.Lease == c.Lease {
		t.Fatal(c2)
	}
	f.complete(c, mp4, 409)
	f.call("POST", jobs+"/"+c.ID+"/cancel", clientKey, nil, 200)
	beat := object{"worker_id": c2.Worker, "current_job_id": c2.ID, "lease_id": c2.Lease}
	w := f.call("POST", workers+"heartbeat", workerKey, beat, 200)
	if !strings.Contains(w.Body.String(), c.ID) {
		t.Fatal(w.Body)
	}
	f.call("POST", jobs+"/"+c.ID+"/retry", clientKey, nil, 200)
	c3 := f.claim(c2.Worker)
	f.complete(c2, mp4, 409)
	f.complete(c3, mp4, 200)
}
func TestStorageAndRange(t *testing.T) {
	png := []byte("\x89PNG\r\n\x1a\n01234567")
	f := setup(t, int64(len(mp4)+len(png)))
	id := f.register("a")
	f.call("POST", "/api/v1/uploads", clientKey, mp4, 415)
	u := decoded[map[string]any](t, f.call("POST", "/api/v1/uploads", clientKey, png, 201))["upload_id"].(string)
	f.call("GET", workers+"uploads/"+u, workerKey, nil, 200)
	f.call("POST", jobs+"/batch", clientKey, object{"model": "wan22-14b-i2v", "prompt": "rain", "upload_id": u, "count": 2}, 201)
	c := f.claim(id)
	f.complete(c, png, 415)
	f.complete(c, mp4, 200)
	url := jobs + "/" + c.ID + "/video"
	w := f.call("GET", url+"?download=1", clientKey, nil, 206, "Range", "bytes=4-7")
	if w.Body.String() != "ftyp" || w.Header().Get("Content-Disposition") == "" {
		t.Fatal(w.Body)
	}
	c2 := f.claim(id)
	f.complete(c2, mp4, 200)
	f.call("GET", url, clientKey, nil, 410)
	f.call("DELETE", jobs+"/"+c.ID, clientKey, nil, 200)
	f.call("GET", workers+"uploads/"+u, workerKey, nil, 200)
	f.call("DELETE", jobs+"/"+c2.ID, clientKey, nil, 200)
	f.call("GET", workers+"uploads/"+u, workerKey, nil, 404)
	for _, dir := range []string{"uploads", "artifacts"} {
		entries, e := os.ReadDir(filepath.Join(f.dir, dir))
		if e != nil || len(entries) > 0 {
			t.Fatal(entries, e)
		}
	}
}
func TestAffinityAndAging(t *testing.T) {
	f := setup(t, 1000)
	m := machine("a")
	m.Active = "wan22-14b-t2v"
	m.Installed = []string{"wan22-5b-ti2v"}
	w, e := f.q.Register(m)
	if e != nil {
		t.Fatal(e)
	}
	create := func(s store.Spec) string {
		s.Prompt = "scene"
		js, e := f.q.Create(s, 1)
		if e != nil {
			t.Fatal(e)
		}
		return js[0].ID
	}
	create(store.Spec{Model: m.Active, Priority: 100, Tier: "a100"})
	create(store.Spec{Model: m.Active, Priority: 99, MinVRAM: 40})
	create(store.Spec{Model: m.Active, Priority: 98, Preferred: "b"})
	cold := create(store.Spec{Model: "minimax-h3-t2v"})
	disk := create(store.Spec{Model: m.Installed[0]})
	hot := create(store.Spec{Model: m.Active})
	if f.claim(w.ID).ID != hot {
		t.Fatal("expected active")
	}
	f.completeFail(w.ID, hot)
	if e = f.q.DB.Update(func(d *store.State) error {
		j := d.Jobs[cold]
		j.Queued = j.Queued.Add(-time.Hour)
		d.Jobs[cold] = j
		return nil
	}); e != nil {
		t.Fatal(e)
	}
	if f.claim(w.ID).ID != cold {
		t.Fatal("expected aged")
	}
	f.completeFail(w.ID, cold)
	if f.claim(w.ID).ID != disk {
		t.Fatal("expected installed")
	}
}
func (f *fixture) completeFail(id, job string) {
	d, _ := f.q.DB.Snapshot()
	if e := f.q.Report(job, "fail", scheduler.Report{Worker: id, Lease: d.Leases[job], Error: "test"}, nil); e != nil {
		f.Fatal(e)
	}
}
func TestEventStreamSurvivesIdleHeartbeat(t *testing.T) {
	t.Parallel()
	f := setup(t, 1000)
	s := httptest.NewUnstartedServer(f.handler)
	s.EnableHTTP2 = true
	s.StartTLS()
	defer s.Close()
	req, _ := http.NewRequest("GET", s.URL+"/api/v1/events", nil)
	req.Header.Set("Authorization", "Bearer "+clientKey)
	client := s.Client()
	client.Timeout = 30 * time.Second
	r, e := client.Do(req)
	if e != nil {
		t.Fatal(e)
	}
	defer r.Body.Close()
	if r.ProtoMajor != 2 || r.StatusCode != 200 {
		t.Fatal(r.Proto, r.Status)
	}
	reader := bufio.NewReader(r.Body)
	frame := func() string {
		t.Helper()
		line, err := reader.ReadString('\n')
		if err != nil || !strings.HasPrefix(line, "data: ") {
			t.Fatalf("lost SSE frame: %q %v", line, err)
		}
		if end, err := reader.ReadString('\n'); err != nil || end != "\n" {
			t.Fatalf("bad SSE terminator: %q %v", end, err)
		}
		return strings.TrimSpace(strings.TrimPrefix(line, "data: "))
	}
	first := frame()
	if heartbeat := frame(); heartbeat != first {
		t.Fatalf("idle heartbeat changed: %s", heartbeat)
	}
	id := f.register("acc1")
	if got := frame(); !strings.Contains(got, id) || !strings.Contains(got, `"estimated_cu_per_hour":2.2`) {
		t.Fatal(got)
	}
	f.call("POST", jobs, clientKey, object{"model": "wan22-5b-ti2v", "prompt": "lake"}, 201)
	if got := frame(); !strings.Contains(got, `"queued":1`) {
		t.Fatal(got)
	}
}

func TestAuthFailureLimitSharedAndIsolated(t *testing.T) {
	f := setup(t, 1000)
	paths := []string{"/api/v1/auth/session", jobs, workers + "claim"}
	for i := range 15 {
		r := httptest.NewRequest("POST", paths[i%3], nil)
		r.RemoteAddr = fmt.Sprintf("127.0.0.1:%d", 8000+i)
		r.Header.Set("X-Real-IP", "2001:db8::42")
		w := httptest.NewRecorder()
		f.handler.ServeHTTP(w, r)
		if i < 12 && w.Code != 401 || i >= 12 && (w.Code != 429 || w.Header().Get("Retry-After") != "60") {
			t.Fatalf("failure %d: %d %v", i+1, w.Code, w.Header())
		}
	}
	for _, tc := range []struct {
		ip, token string
		want      int
	}{
		{"2001:db8::43", "", 401}, {"2001:db8::42", clientKey, 200},
	} {
		r := httptest.NewRequest("GET", jobs, nil)
		r.RemoteAddr = "[::1]:4321"
		r.Header.Set("X-Real-IP", tc.ip)
		r.Header.Set("Authorization", "Bearer "+tc.token)
		w := httptest.NewRecorder()
		f.handler.ServeHTTP(w, r)
		if w.Code != tc.want {
			t.Fatal(w.Code)
		}
	}
	// A direct client cannot bypass the limit with rotating forged headers or ports.
	for i := range 13 {
		r := httptest.NewRequest("GET", jobs, nil)
		r.RemoteAddr = fmt.Sprintf("192.0.2.1:%d", 4100+i)
		r.Header.Set("X-Real-IP", fmt.Sprintf("198.51.100.%d", i+1))
		w := httptest.NewRecorder()
		f.handler.ServeHTTP(w, r)
		if (w.Code == 429) != (i == 12) {
			t.Fatalf("attempt %d: %d", i+1, w.Code)
		}
	}
}

func TestAuthFailureExpiryCapacityAndConcurrency(t *testing.T) {
	var f authFailures
	now := time.Now()
	ip := netip.MustParseAddr("192.0.2.1")
	var wg sync.WaitGroup
	limited := make(chan bool, 64)
	for range cap(limited) {
		wg.Add(1)
		go func() { defer wg.Done(); limited <- f.limited(ip, now) }()
	}
	wg.Wait()
	close(limited)
	accepted := 0
	for hit := range limited {
		if !hit {
			accepted++
		}
	}
	if accepted != 12 {
		t.Fatal(accepted)
	}
	for i := range maxIPs + 10 {
		key := netip.AddrFrom4([4]byte{10, 0, byte(i >> 8), byte(i)})
		f.limited(key, now)
	}
	if len(f.byIP) != maxIPs || f.recent.Len() != maxIPs {
		t.Fatal("unbounded failure table")
	}
	if f.limited(ip, now.Add(time.Minute)) || len(f.byIP) != 1 || f.recent.Len() != 1 {
		t.Fatal("expired entries retained")
	}
	for range 11 {
		f.limited(ip, now.Add(90*time.Second))
	}
	if !f.limited(ip, now.Add(119*time.Second)) || !f.limited(ip, now.Add(120*time.Second)) || f.limited(ip, now.Add(150*time.Second)) {
		t.Fatal("expected a sliding one-minute window")
	}
}
