package scheduler

import (
	"context"
	"crypto/rand"
	"encoding/binary"
	"errors"
	"log"
	"slices"
	"strings"
	"time"

	"colab-video-hub/internal/config"
	"colab-video-hub/internal/store"
)

type Scheduler struct {
	DB     *store.Store
	Config config.Config
}

func now() time.Time { return time.Now().UTC() }
func seed() *int64 {
	var b [8]byte
	rand.Read(b[:])
	v := int64(binary.BigEndian.Uint64(b[:]) & (1<<53 - 1))
	return &v
}

func (q *Scheduler) Create(spec store.Spec, count int) ([]store.Job, error) {
	if count < 1 || count > 32 {
		return nil, ErrInvalid
	}
	if e := normalize(&spec); e != nil {
		return nil, e
	}
	jobs := make([]store.Job, 0, count)
	err := q.DB.Update(func(d *store.State) error {
		if spec.Upload != "" {
			if _, ok := d.Uploads[spec.Upload]; !ok {
				return store.ErrMissing
			}
		}
		for range count {
			t := now()
			if spec.Seed == nil || count > 1 {
				spec.Seed = seed()
			}
			j := store.Job{Spec: spec, ID: store.ID(), Status: "queued", Created: t, Updated: t, Queued: t, History: []store.Failure{}}
			d.Jobs[j.ID] = j
			jobs = append(jobs, j)
		}
		return nil
	})
	return jobs, err
}

func free(d *store.State, j store.Job) store.Worker {
	delete(d.Leases, j.ID)
	w := d.Workers[j.Worker]
	w.Status = "idle"
	w.Job = ""
	w.Idle = 0
	return w
}
func (q *Scheduler) fail(d *store.State, j store.Job, reason string, retry bool) {
	t := now()
	w := free(d, j)
	w.Failed++
	d.Workers[w.ID] = w
	j.Error = reason
	j.Updated = t
	j.Stage = ""
	j.History = append(slices.Clone(j.History), store.Failure{Worker: w.ID, At: t, Reason: reason})
	if len(j.History) > 100 {
		j.History = slices.Clone(j.History[len(j.History)-100:])
	}
	j.Status = "failed"
	j.Finished = t
	if retry && j.Attempts < q.Config.Attempts {
		j.Status = "queued"
		j.Worker = ""
		j.Account = ""
		j.Progress = 0
		j.Finished = time.Time{}
		j.Queued = t
	}
	d.Jobs[j.ID] = j
}
func (q *Scheduler) offline(d *store.State, id, reason string) {
	w := d.Workers[id]
	if w.Job != "" {
		q.fail(d, d.Jobs[w.Job], reason, true)
		w = d.Workers[id]
	}
	w.Status = "offline"
	w.Active = ""
	d.Workers[id] = w
}

func (q *Scheduler) Action(id, action string) (store.Job, error) {
	var j store.Job
	err := q.DB.Update(func(d *store.State) error {
		var ok bool
		if j, ok = d.Jobs[id]; !ok {
			return store.ErrMissing
		}
		t := now()
		switch action {
		case "cancel":
			if j.Status != "running" && j.Status != "queued" {
				return store.ErrConflict
			}
			if j.Status == "running" {
				w := free(d, j)
				d.Workers[w.ID] = w
			}
			j.Status = "cancelled"
			j.Stage = ""
			j.Finished = t
		case "retry":
			if j.Status != "failed" && j.Status != "cancelled" {
				return store.ErrConflict
			}
			if j.Upload != "" {
				if _, ok := d.Uploads[j.Upload]; !ok {
					return store.ErrMissing
				}
			}
			j.Status = "queued"
			j.Queued = t
			j.Finished = time.Time{}
			j.Progress = 0
			j.Error = ""
			j.Stage = ""
			j.Worker = ""
			j.Account = ""
			j.Attempts = 0
		case "delete":
			if j.Status == "running" {
				return store.ErrConflict
			}
			delete(d.Jobs, id)
			if j.Upload != "" && !referenced(d, j.Upload) {
				delete(d.Uploads, j.Upload)
			}
			return nil
		default:
			return ErrInvalid
		}
		j.Updated = t
		d.Jobs[id] = j
		return nil
	})
	return j, err
}
func referenced(d *store.State, id string) bool {
	for _, j := range d.Jobs {
		if j.Upload == id {
			return true
		}
	}
	return false
}
func valid(m store.Machine) bool {
	if strings.TrimSpace(m.Label) == "" || len(m.Label) > 64 || len(m.GPU) > 128 || !tier(m.Tier) || len(m.Active) > 64 || len(m.Installed) > 64 || m.CU < 0 || m.CU > 10000 || m.VRAM < 0 || m.RAM < 0 || m.Disk < 0 || m.Idle < 0 || m.Timeout < 0 {
		return false
	}
	for _, id := range m.Installed {
		if len(id) > 64 {
			return false
		}
	}
	return true
}
func (q *Scheduler) Register(m store.Machine) (store.Worker, error) {
	if !valid(m) {
		return store.Worker{}, ErrInvalid
	}
	w := store.Worker{Machine: m, ID: store.ID(), Status: "idle", Last: now()}
	err := q.DB.Update(func(d *store.State) error {
		for id, prev := range d.Workers {
			if prev.Label == m.Label {
				if prev.Status != "offline" {
					q.offline(d, id, "account reconnected")
				}
				prev = d.Workers[id]
				w.Completed = prev.Completed
				w.Failed = prev.Failed
				delete(d.Workers, id)
			}
		}
		d.Workers[w.ID] = w
		return nil
	})
	return w, err
}
func (q *Scheduler) live(d *store.State, id string) (store.Worker, error) {
	w, ok := d.Workers[id]
	if !ok || w.Status == "offline" || time.Since(w.Last) > q.Config.Offline {
		return w, store.ErrConflict
	}
	return w, nil
}
func (q *Scheduler) Beat(id, current, lease string, m store.Machine) ([]string, error) {
	cancel := []string{}
	err := q.DB.Update(func(d *store.State) error {
		w, e := q.live(d, id)
		if e != nil {
			return e
		}
		if m.Label != "" {
			if !valid(m) || m.Label != w.Label {
				return ErrInvalid
			}
			w.Machine = m
		}
		if current != "" && (w.Job != current || d.Leases[current] != lease) {
			cancel = append(cancel, current)
		}
		w.Last = now()
		d.Workers[id] = w
		return nil
	})
	return cancel, err
}
func (q *Scheduler) Deregister(id string) error {
	return q.DB.Update(func(d *store.State) error {
		if _, ok := d.Workers[id]; !ok {
			return store.ErrMissing
		}
		q.offline(d, id, "worker deregistered")
		return nil
	})
}

var ErrEmpty = errors.New("no matching job")

type Claim struct {
	store.Job
	Lease string `json:"lease_id"`
}

func (q *Scheduler) Claim(id string) (Claim, error) {
	var c Claim
	err := q.DB.Update(func(d *store.State) error {
		w, e := q.live(d, id)
		if e != nil {
			return e
		}
		if w.Job != "" {
			return store.ErrConflict
		}
		t := now()
		var best float64
		for _, j := range d.Jobs {
			if j.Status != "queued" || j.Preferred != "" && j.Preferred != id && j.Preferred != w.Label || j.Tier != "" && j.Tier != w.Tier {
				continue
			}
			m := lookup(j.Model)
			if w.VRAM < max(j.MinVRAM, m.VRAM) || w.RAM < m.RAM {
				continue
			}
			score := float64(j.Priority) + t.Sub(j.Queued).Minutes()
			if w.Active == j.Model {
				score += 8
			} else if slices.Contains(w.Installed, j.Model) {
				score += 4
			}
			if c.ID == "" || score > best || score == best && j.Created.Before(c.Created) {
				c.Job = j
				best = score
			}
		}
		if c.ID == "" {
			return ErrEmpty
		}
		c.Lease = store.ID()
		c.Worker = id
		c.Account = w.Label
		c.Status = "running"
		c.Attempts++
		c.Stage = "准备环境"
		c.Updated = t
		c.Error = ""
		d.Jobs[c.ID] = c.Job
		d.Leases[c.ID] = c.Lease
		w.Job = c.ID
		w.Status = "busy"
		w.Idle = 0
		w.Last = t
		d.Workers[id] = w
		return nil
	})
	return c, err
}

type Report struct {
	Worker   string  `json:"worker_id"`
	Lease    string  `json:"lease_id"`
	Progress float64 `json:"progress"`
	Stage    string  `json:"stage"`
	Error    string  `json:"error"`
	Retry    bool    `json:"retryable"`
}

func (q *Scheduler) Check(d *store.State, id string, r Report) error {
	w, err := q.live(d, r.Worker)
	if err != nil || w.Job != id || d.Jobs[id].Status != "running" || !store.Valid(r.Lease) || d.Leases[id] != r.Lease {
		return store.ErrConflict
	}
	return nil
}
func (q *Scheduler) Report(id, op string, r Report, b *store.Blob) error {
	fn := func(d *store.State) error {
		if e := q.Check(d, id, r); e != nil {
			return e
		}
		j := d.Jobs[id]
		j.Updated = now()
		switch op {
		case "progress":
			if r.Progress < 0 || r.Progress > 100 || len(r.Stage) > 512 {
				return ErrInvalid
			}
			j.Progress = max(j.Progress, min(r.Progress, 99))
			j.Stage = r.Stage
		case "fail":
			if len(r.Error) > 2048 || r.Error == "" {
				return ErrInvalid
			}
			q.fail(d, j, r.Error, r.Retry)
			return nil
		case "complete":
			if b == nil || b.ID != id || !b.Video {
				return ErrInvalid
			}
			w := free(d, j)
			w.Completed++
			w.Active = j.Model
			d.Workers[w.ID] = w
			j.Status = "completed"
			j.Stage = "完成"
			j.Progress = 100
			j.Finished = j.Updated
			j.Bytes = b.Bytes
		default:
			return ErrInvalid
		}
		d.Jobs[id] = j
		return nil
	}
	if b != nil {
		return q.DB.Publish(b, fn)
	}
	return q.DB.Update(fn)
}

var unchanged = errors.New("unchanged")

func (q *Scheduler) Sweep(t time.Time) error {
	err := q.DB.Update(func(d *store.State) error {
		dirty := d.Used() > q.Config.Storage
		for id, w := range d.Workers {
			if w.Status != "offline" && t.Sub(w.Last) > q.Config.Offline {
				q.offline(d, id, "heartbeat timeout")
				dirty = true
			}
			if w.Status == "offline" && t.Sub(w.Last) > 7*24*time.Hour {
				delete(d.Workers, id)
				dirty = true
			}
		}
		for id, u := range d.Uploads {
			if t.Sub(u.Created) > 24*time.Hour && !referenced(d, id) {
				delete(d.Uploads, id)
				dirty = true
			}
		}
		if !dirty {
			return unchanged
		}
		return nil
	})
	if errors.Is(err, unchanged) {
		return nil
	}
	return err
}
func (q *Scheduler) Run(ctx context.Context) {
	tick := time.NewTicker(10 * time.Second)
	defer tick.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case t := <-tick.C:
			if e := q.Sweep(t); e != nil {
				log.Printf("sweep: %v", e)
			}
		}
	}
}
