package api

import (
	"container/list"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"net/netip"
	"strings"
	"sync"
	"time"

	"colab-video-hub/internal/scheduler"
	"colab-video-hub/internal/store"
	"colab-video-hub/internal/web"
)

type API struct {
	q         *scheduler.Scheduler
	mu        sync.Mutex
	sessions  map[string]time.Time
	transfers chan struct{}
	failures  authFailures
}
type object = map[string]any

func New(q *scheduler.Scheduler) http.Handler {
	a := &API{q: q, sessions: map[string]time.Time{}, transfers: make(chan struct{}, 8)}
	mux := http.NewServeMux()
	mux.Handle("/", web.Handler())
	mux.HandleFunc("GET /healthz", a.health)
	mux.HandleFunc("POST /api/v1/auth/session", a.login)
	client := http.NewServeMux()
	client.HandleFunc("DELETE /api/v1/auth/session", a.logout)
	client.HandleFunc("GET /api/v1/summary", a.summary)
	client.HandleFunc("GET /api/v1/models", a.models)
	client.HandleFunc("GET /api/v1/workers", a.workers)
	client.HandleFunc("GET /api/v1/events", a.events)
	client.HandleFunc("POST /api/v1/uploads", a.upload)
	client.HandleFunc("POST /api/v1/jobs", a.create)
	client.HandleFunc("POST /api/v1/jobs/batch", a.create)
	client.HandleFunc("GET /api/v1/jobs", a.jobs)
	client.HandleFunc("GET /api/v1/jobs/{id}", a.job)
	client.HandleFunc("GET /api/v1/jobs/{id}/video", a.video)
	client.HandleFunc("DELETE /api/v1/jobs/{id}", a.action)
	client.HandleFunc("POST /api/v1/jobs/{id}/cancel", a.action)
	client.HandleFunc("POST /api/v1/jobs/{id}/retry", a.action)
	worker := http.NewServeMux()
	worker.HandleFunc("POST /worker/v1/register", a.register)
	worker.HandleFunc("POST /worker/v1/heartbeat", a.beat)
	worker.HandleFunc("POST /worker/v1/claim", a.claim)
	worker.HandleFunc("POST /worker/v1/deregister", a.deregister)
	worker.HandleFunc("GET /worker/v1/uploads/{id}", a.input)
	worker.HandleFunc("POST /worker/v1/jobs/{id}/progress", a.report)
	worker.HandleFunc("POST /worker/v1/jobs/{id}/fail", a.report)
	worker.HandleFunc("POST /worker/v1/jobs/{id}/complete", a.complete)
	mux.HandleFunc("/api/v1/", func(w http.ResponseWriter, r *http.Request) {
		if !bearer(r, q.Config.ClientToken) && !a.cookie(r) {
			a.unauthorized(w, r, "authentication required")
			return
		}
		client.ServeHTTP(w, r)
	})
	mux.HandleFunc("/worker/v1/", func(w http.ResponseWriter, r *http.Request) {
		if !bearer(r, q.Config.WorkerToken) {
			a.unauthorized(w, r, "worker token required")
			return
		}
		worker.ServeHTTP(w, r)
	})
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Referrer-Policy", "no-referrer")
		w.Header().Set("Content-Security-Policy", "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'")
		w.Header().Set("Cache-Control", "no-store")
		mux.ServeHTTP(w, r)
	})
}
func respond(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}
func reject(w http.ResponseWriter, status int, msg string) { respond(w, status, object{"error": msg}) }
func failed(w http.ResponseWriter, err error) bool {
	if err == nil {
		return false
	}
	var large *http.MaxBytesError
	switch {
	case errors.Is(err, scheduler.ErrInvalid):
		reject(w, 400, err.Error())
	case errors.Is(err, store.ErrMissing):
		reject(w, 404, err.Error())
	case errors.Is(err, store.ErrConflict):
		reject(w, 409, err.Error())
	case errors.Is(err, store.ErrQuota), errors.Is(err, store.ErrFull):
		reject(w, 507, err.Error())
	case errors.As(err, &large):
		reject(w, 413, "body too large")
	case errors.Is(err, store.ErrMedia):
		reject(w, 415, err.Error())
	default:
		log.Printf("request failed: %v", err)
		reject(w, 500, "storage or transfer failure")
	}
	return true
}
func read(w http.ResponseWriter, r *http.Request, v any) bool {
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 512<<10))
	dec.DisallowUnknownFields()
	if dec.Decode(v) != nil || dec.Decode(new(any)) != io.EOF {
		reject(w, 400, "expected one JSON object with known fields")
		return false
	}
	return true
}
func bearer(r *http.Request, want string) bool {
	h := r.Header.Get("Authorization")
	return strings.HasPrefix(h, "Bearer ") && subtle.ConstantTimeCompare([]byte(h[7:]), []byte(want)) == 1
}

const (
	maxFailures = 12
	maxIPs      = 1024
)

// Each IP retains only the last 12 failure timestamps. The list orders
// buckets by last activity, so expiry and capacity eviction are amortized O(1).
type failureWindow struct {
	ip    netip.Addr
	times [maxFailures]time.Time
	next  int
	last  time.Time
}

type authFailures struct {
	mu     sync.Mutex
	byIP   map[netip.Addr]*list.Element
	recent list.List
}

func (f *authFailures) limited(ip netip.Addr, now time.Time) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.byIP == nil {
		f.byIP = make(map[netip.Addr]*list.Element)
	}
	cutoff := now.Add(-time.Minute)
	for e := f.recent.Back(); e != nil; e = f.recent.Back() {
		old := e.Value.(*failureWindow)
		if old.last.After(cutoff) {
			break
		}
		delete(f.byIP, old.ip)
		f.recent.Remove(e)
	}
	e := f.byIP[ip]
	if e == nil {
		if len(f.byIP) >= maxIPs {
			old := f.recent.Remove(f.recent.Back()).(*failureWindow)
			delete(f.byIP, old.ip)
		}
		e = f.recent.PushFront(&failureWindow{ip: ip})
		f.byIP[ip] = e
	} else {
		f.recent.MoveToFront(e)
	}
	b := e.Value.(*failureWindow)
	limited := b.times[b.next].After(cutoff)
	b.times[b.next] = now
	b.next = (b.next + 1) % maxFailures
	b.last = now
	return limited
}

func clientIP(r *http.Request) netip.Addr {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		host = r.RemoteAddr
	}
	ip, _ := netip.ParseAddr(host)
	ip = ip.Unmap().WithZone("")
	// The deployed nginx overwrites X-Real-IP and connects via loopback.
	// Direct public connections must not choose their own rate-limit key.
	if ip.IsLoopback() {
		if real, err := netip.ParseAddr(strings.TrimSpace(r.Header.Get("X-Real-IP"))); err == nil {
			return real.Unmap().WithZone("")
		}
	}
	return ip
}

func (a *API) unauthorized(w http.ResponseWriter, r *http.Request, message string) {
	if a.failures.limited(clientIP(r), time.Now()) {
		w.Header().Set("Retry-After", "60")
		reject(w, http.StatusTooManyRequests, "too many authentication failures")
		return
	}
	reject(w, http.StatusUnauthorized, message)
}

const session = "video_session"

func (a *API) cookie(r *http.Request) bool {
	c, e := r.Cookie(session)
	if e != nil {
		return false
	}
	if r.Method != "GET" && r.Method != "HEAD" {
		if site := r.Header.Get("Sec-Fetch-Site"); site != "" && site != "same-origin" {
			return false
		}
		if o := r.Header.Get("Origin"); o != "" && o != a.q.Config.Base && !(a.q.Config.Base == "" && (o == "http://"+r.Host || o == "https://"+r.Host)) {
			return false
		}
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.sessions[c.Value].After(time.Now())
}
func (a *API) set(w http.ResponseWriter, r *http.Request, id string, age int) {
	http.SetCookie(w, &http.Cookie{Name: session, Value: id, MaxAge: age, Path: "/api/v1/", HttpOnly: true, Secure: r.TLS != nil || strings.HasPrefix(a.q.Config.Base, "https://") || r.Header.Get("X-Forwarded-Proto") == "https", SameSite: http.SameSiteStrictMode})
}
func (a *API) login(w http.ResponseWriter, r *http.Request) {
	if !bearer(r, a.q.Config.ClientToken) {
		a.unauthorized(w, r, "invalid token")
		return
	}
	id := store.ID()
	a.mu.Lock()
	for k, t := range a.sessions {
		if time.Now().After(t) {
			delete(a.sessions, k)
		}
	}
	if len(a.sessions) >= 64 {
		for k := range a.sessions {
			delete(a.sessions, k)
			break
		}
	}
	a.sessions[id] = time.Now().Add(12 * time.Hour)
	a.mu.Unlock()
	a.set(w, r, id, 43200)
	respond(w, 200, object{"ok": true})
}
func (a *API) logout(w http.ResponseWriter, r *http.Request) {
	if c, e := r.Cookie(session); e == nil {
		a.mu.Lock()
		delete(a.sessions, c.Value)
		a.mu.Unlock()
	}
	a.set(w, r, "", -1)
	w.WriteHeader(204)
}
