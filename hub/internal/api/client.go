package api

import (
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"net/http"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"

	"colab-video-hub/internal/scheduler"
	"colab-video-hub/internal/store"
)

func counts(d store.State) object {
	m := object{"status": "ok", "online_workers": 0, "queued": 0, "running": 0, "completed": 0, "failed": 0, "cancelled": 0}
	cu := 0.0
	// Stable summation keeps identical SSE snapshots byte-for-byte equal.
	for _, id := range slices.Sorted(maps.Keys(d.Workers)) {
		v := d.Workers[id]
		if v.Status != "offline" {
			m["online_workers"] = m["online_workers"].(int) + 1
			cu += v.CU
		}
	}
	for _, j := range d.Jobs {
		m[j.Status] = m[j.Status].(int) + 1
	}
	m["estimated_cu_per_hour"] = cu
	return m
}
func (a *API) health(w http.ResponseWriter, r *http.Request) {
	d, _ := a.q.DB.Snapshot()
	m := counts(d)
	respond(w, 200, object{"status": "ok", "online_workers": m["online_workers"], "queued": m["queued"]})
}
func (a *API) summary(w http.ResponseWriter, r *http.Request) {
	d, _ := a.q.DB.Snapshot()
	m := counts(d)
	m["storage_bytes"] = d.Used()
	m["max_storage_bytes"] = a.q.Config.Storage
	m["storage_ratio"] = float64(d.Used()) / float64(a.q.Config.Storage)
	m["public_base_url"] = a.q.Config.Base
	respond(w, 200, m)
}
func (a *API) models(w http.ResponseWriter, r *http.Request) {
	d, _ := a.q.DB.Snapshot()
	ms := slices.Clone(scheduler.Models)
	for i, m := range ms {
		ms[i].Warm = []string{}
		for _, v := range d.Workers {
			if v.Status != "offline" && v.Active == m.ID {
				ms[i].Warm = append(ms[i].Warm, v.Label)
			}
		}
	}
	respond(w, 200, ms)
}
func (a *API) workers(w http.ResponseWriter, r *http.Request) {
	d, _ := a.q.DB.Snapshot()
	ws := []store.Worker{}
	for _, v := range d.Workers {
		ws = append(ws, v)
	}
	sort.Slice(ws, func(i, j int) bool { return ws[i].Label < ws[j].Label })
	respond(w, 200, ws)
}

func (a *API) events(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("X-Accel-Buffering", "no")
	rc := http.NewResponseController(w)
	tick := time.NewTicker(15 * time.Second)
	defer tick.Stop()
	for {
		if !bearer(r, a.q.Config.ClientToken) && !a.cookie(r) {
			return
		}
		d, changed := a.q.DB.Snapshot()
		jobs := []object{}
		for _, j := range d.Jobs {
			if j.Status == "running" {
				jobs = append(jobs, object{"job_id": j.ID, "progress": j.Progress, "stage": j.Stage, "worker_id": j.Worker})
			}
		}
		sort.Slice(jobs, func(i, j int) bool { return jobs[i]["job_id"].(string) < jobs[j]["job_id"].(string) })
		payload, _ := json.Marshal(object{"workers": d.Workers, "running": jobs, "summary": counts(d)})
		_ = rc.SetWriteDeadline(time.Now().Add(10 * time.Second))
		if _, err := fmt.Fprintf(w, "data: %s\n\n", payload); err != nil || rc.Flush() != nil {
			return
		}
		_ = rc.SetWriteDeadline(time.Time{})
		select {
		case <-r.Context().Done():
			return
		case <-changed:
		case <-tick.C:
		}
	}
}
func (a *API) create(w http.ResponseWriter, r *http.Request) {
	var p struct {
		store.Spec
		Count int `json:"count"`
	}
	if !read(w, r, &p) {
		return
	}
	batch := strings.HasSuffix(r.URL.Path, "/batch")
	if !batch {
		if p.Count != 0 {
			reject(w, 400, "use /jobs/batch for count")
			return
		}
		p.Count = 1
	}
	jobs, e := a.q.Create(p.Spec, p.Count)
	if failed(w, e) {
		return
	}
	if batch {
		respond(w, 201, jobs)
	} else {
		respond(w, 201, jobs[0])
	}
}
func (a *API) jobs(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	status := q.Get("status")
	page, _ := strconv.Atoi(q.Get("page"))
	size, _ := strconv.Atoi(q.Get("page_size"))
	if page < 1 {
		page = 1
	}
	if size < 1 {
		size = 20
	}
	size = min(size, 100)
	d, _ := a.q.DB.Snapshot()
	jobs := []store.Job{}
	for _, j := range d.Jobs {
		if status == "" || j.Status == status {
			jobs = append(jobs, j)
		}
	}
	sort.Slice(jobs, func(i, j int) bool { return jobs[i].Created.After(jobs[j].Created) })
	start := min(min(page-1, len(jobs))*size, len(jobs))
	respond(w, 200, object{"total": len(jobs), "page": page, "page_size": size, "items": jobs[start:min(start+size, len(jobs))]})
}
func (a *API) job(w http.ResponseWriter, r *http.Request) {
	d, _ := a.q.DB.Snapshot()
	j, ok := d.Jobs[r.PathValue("id")]
	if !ok {
		failed(w, store.ErrMissing)
		return
	}
	respond(w, 200, j)
}
func (a *API) action(w http.ResponseWriter, r *http.Request) {
	action := "delete"
	if r.Method == "POST" {
		action = r.URL.Path[strings.LastIndex(r.URL.Path, "/")+1:]
	}
	j, e := a.q.Action(r.PathValue("id"), action)
	if !failed(w, e) {
		respond(w, 200, j)
	}
}
func (a *API) media(w http.ResponseWriter, r *http.Request, video bool) {
	id := r.PathValue("id")
	d, _ := a.q.DB.Snapshot()
	if video {
		j := d.Jobs[id]
		if j.Evicted {
			reject(w, 410, "video evicted")
			return
		}
		if j.Bytes == 0 {
			failed(w, store.ErrMissing)
			return
		}
		w.Header().Set("Content-Type", "video/mp4")
		if r.URL.Query().Get("download") == "1" {
			w.Header().Set("Content-Disposition", `attachment; filename="`+id+`.mp4"`)
		}
	} else {
		u, ok := d.Uploads[id]
		if !ok {
			failed(w, store.ErrMissing)
			return
		}
		w.Header().Set("Content-Type", u.MIME)
	}
	f, info, e := a.q.DB.File(id, video)
	if failed(w, e) {
		return
	}
	defer f.Close()
	http.ServeContent(w, r, info.Name(), info.ModTime(), f)
}
func (a *API) video(w http.ResponseWriter, r *http.Request) { a.media(w, r, true) }
func (a *API) input(w http.ResponseWriter, r *http.Request) { a.media(w, r, false) }
func (a *API) slot(w http.ResponseWriter) bool {
	select {
	case a.transfers <- struct{}{}:
		return true
	default:
		reject(w, 503, "too many transfers")
		return false
	}
}
func (a *API) upload(w http.ResponseWriter, r *http.Request) {
	if !a.slot(w) {
		return
	}
	defer func() { <-a.transfers }()
	var reader io.Reader = http.MaxBytesReader(w, r.Body, store.MaxUpload+1)
	if strings.HasPrefix(r.Header.Get("Content-Type"), "multipart/form-data") {
		r.Body = http.MaxBytesReader(w, r.Body, store.MaxUpload+(64<<10))
		m, e := r.MultipartReader()
		if e != nil {
			reject(w, 400, "bad multipart body")
			return
		}
		part, e := m.NextPart()
		if e != nil || part.FormName() != "file" {
			reject(w, 400, "first part must be file")
			return
		}
		reader = part
	}
	b, e := a.q.DB.Stage(store.ID(), false, reader)
	if failed(w, e) {
		return
	}
	defer b.Discard()
	if !failed(w, a.q.DB.Publish(b, func(*store.State) error { return nil })) {
		respond(w, 201, object{"upload_id": b.ID, "bytes": b.Bytes, "mime": b.MIME})
	}
}
