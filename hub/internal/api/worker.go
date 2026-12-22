package api

import (
	"colab-video-hub/internal/scheduler"
	"colab-video-hub/internal/store"
	"errors"
	"net/http"
	"strings"
)

func (a *API) register(w http.ResponseWriter, r *http.Request) {
	var m store.Machine
	if !read(w, r, &m) {
		return
	}
	v, e := a.q.Register(m)
	if !failed(w, e) {
		respond(w, 201, v)
	}
}

type identity struct {
	ID string `json:"worker_id"`
}

func (a *API) beat(w http.ResponseWriter, r *http.Request) {
	var p struct {
		store.Machine
		identity
		Current string `json:"current_job_id"`
		Lease   string `json:"lease_id"`
	}
	if !read(w, r, &p) {
		return
	}
	cancel, e := a.q.Beat(p.ID, p.Current, p.Lease, p.Machine)
	if !failed(w, e) {
		respond(w, 200, object{"ok": true, "cancel_job_ids": cancel})
	}
}
func (a *API) claim(w http.ResponseWriter, r *http.Request) {
	var p identity
	if !read(w, r, &p) {
		return
	}
	c, e := a.q.Claim(p.ID)
	if errors.Is(e, scheduler.ErrEmpty) {
		w.WriteHeader(204)
		return
	}
	if !failed(w, e) {
		respond(w, 200, c)
	}
}
func (a *API) deregister(w http.ResponseWriter, r *http.Request) {
	var p identity
	if !read(w, r, &p) {
		return
	}
	if !failed(w, a.q.Deregister(p.ID)) {
		respond(w, 200, object{"ok": true})
	}
}
func (a *API) report(w http.ResponseWriter, r *http.Request) {
	var p scheduler.Report
	if !read(w, r, &p) {
		return
	}
	op := r.URL.Path[strings.LastIndex(r.URL.Path, "/")+1:]
	if !failed(w, a.q.Report(r.PathValue("id"), op, p, nil)) {
		respond(w, 200, object{"ok": true})
	}
}
func (a *API) complete(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	p := scheduler.Report{Worker: r.Header.Get("X-Worker-ID"), Lease: r.Header.Get("X-Lease-ID")}
	d, _ := a.q.DB.Snapshot()
	if failed(w, a.q.Check(&d, id, p)) || !a.slot(w) {
		return
	}
	defer func() { <-a.transfers }()
	if r.ContentLength > store.MaxVideo {
		reject(w, 413, "video too large")
		return
	}
	b, e := a.q.DB.Stage(id, true, http.MaxBytesReader(w, r.Body, store.MaxVideo+1))
	if failed(w, e) {
		return
	}
	defer b.Discard()
	if !failed(w, a.q.Report(id, "complete", p, b)) {
		respond(w, 200, object{"ok": true, "stored": true, "artifact_bytes": b.Bytes})
	}
}
