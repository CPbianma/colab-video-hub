// Package store serializes all state transitions, never network transfers.
package store

import (
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

var (
	ErrMissing  = errors.New("not found")
	ErrConflict = errors.New("invalid state or stale lease")
	ErrQuota    = errors.New("storage quota exceeded")
	ErrFull     = errors.New("metadata limit reached, delete old jobs")
)

const (
	MaxUpload = 20 << 20
	MaxVideo  = 500 << 20
)

type Store struct {
	mu      sync.RWMutex
	data    State
	dir     string
	limit   int64
	changed chan struct{}
}

func Open(dir string, limit int64) (*Store, error) {
	s := &Store{dir: dir, limit: limit, changed: make(chan struct{}), data: State{map[string]Job{}, map[string]Worker{}, map[string]Upload{}, map[string]string{}}}
	for _, name := range []string{"", "uploads", "artifacts"} {
		path := filepath.Join(dir, name)
		if err := os.MkdirAll(path, 0700); err != nil {
			return nil, err
		}
		i, err := os.Lstat(path)
		if err != nil || !i.IsDir() {
			return nil, fmt.Errorf("unsafe data path %s", path)
		}
	}
	f, err := os.Open(filepath.Join(dir, "state.json"))
	if err == nil {
		dec := json.NewDecoder(f)
		if err = dec.Decode(&s.data); err != nil {
			f.Close()
			return nil, err
		}
		end := dec.Decode(new(any))
		f.Close() // release before atomically replacing state on Windows
		if end != io.EOF || s.data.Jobs == nil || s.data.Uploads == nil || s.data.Workers == nil || s.data.Leases == nil {
			return nil, errors.New("bad state")
		}
	} else if !os.IsNotExist(err) {
		return nil, err
	}
	for id, j := range s.data.Jobs {
		if !Valid(id) || id != j.ID || j.Upload != "" && !Valid(j.Upload) {
			return nil, errors.New("invalid job ID in state")
		}
		if j.Bytes > 0 && !regular(s.path(id, true), j.Bytes) {
			j.Evicted = true
			j.Bytes = 0
			s.data.Jobs[id] = j
		}
	}
	for id, u := range s.data.Uploads {
		if !Valid(id) {
			return nil, errors.New("invalid upload ID in state")
		}
		if !regular(s.path(id, false), u.Bytes) {
			delete(s.data.Uploads, id)
		}
	}
	for id, w := range s.data.Workers {
		if !Valid(id) || w.ID != id {
			return nil, errors.New("invalid worker ID in state")
		}
	}
	// Only delete files matching our own naming scheme. A crash can leave a
	// staged file, or a final file whose state transaction did not commit.
	for _, video := range []bool{false, true} {
		folder := filepath.Dir(s.path(ID(), video))
		entries, err := os.ReadDir(folder)
		if err != nil {
			return nil, err
		}
		for _, e := range entries {
			n := e.Name()
			id := n
			if video {
				id = strings.TrimSuffix(n, ".mp4")
			}
			_, ok := s.data.Uploads[id]
			if video {
				ok = s.data.Jobs[id].Bytes > 0
			}
			if !e.IsDir() && (strings.HasPrefix(n, ".part-") || Valid(id) && !ok && n == filepath.Base(s.path(id, video))) {
				remove(filepath.Join(folder, n))
			}
		}
	}
	if err = s.Update(func(*State) error { return nil }); err != nil {
		return nil, err
	}
	return s, nil
}
func regular(p string, n int64) bool {
	i, e := os.Lstat(p)
	return e == nil && i.Mode().IsRegular() && i.Size() == n
}
func remove(p string) {
	if e := os.Remove(p); e != nil && !os.IsNotExist(e) {
		log.Printf("cleanup: %v", e)
	}
}
func syncDir(dir string) {
	if f, e := os.Open(dir); e == nil {
		_ = f.Sync()
		_ = f.Close()
	}
}
func (s *Store) save(d *State) error {
	path := filepath.Join(s.dir, "state.json")
	tmp := path + ".tmp"
	remove(tmp)
	f, err := os.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return err
	}
	defer remove(tmp)
	if err = json.NewEncoder(f).Encode(d); err == nil {
		err = f.Sync()
	}
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	if err = os.Rename(tmp, path); err != nil {
		return err
	}
	syncDir(s.dir)
	return nil
}

// Values and their nested slices are immutable after publication. Writers
// replace map entries and copy slices before appending. Readers need no lock
// while encoding a snapshot or streaming a file.
func (s *Store) Snapshot() (State, <-chan struct{}) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.data, s.changed
}
func (s *Store) Update(fn func(*State) error) error { return s.commit(fn, nil) }
func (s *Store) commit(fn func(*State) error, blob *Blob) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	old := s.data
	d := State{maps.Clone(old.Jobs), maps.Clone(old.Workers), maps.Clone(old.Uploads), maps.Clone(old.Leases)}
	if err := fn(&d); err != nil {
		return err
	}
	if len(d.Jobs) > 2000 || len(d.Uploads) > 2048 || len(d.Workers) > 128 {
		return ErrFull
	}
	// Bound serialization and snapshot memory, including custom workflows.
	size := 0
	for _, j := range d.Jobs {
		size += len(j.Custom) + len(j.Prompt) + len(j.Negative) + len(j.Error)
		for _, h := range j.History {
			size += len(h.Reason)
		}
	}
	// Limits reject new work only. Never block failure recovery or cleanup.
	if size > 4<<20 && len(d.Jobs) > len(old.Jobs) {
		return ErrFull
	}
	if err := trim(&d, s.limit); err != nil {
		return err
	}
	if blob != nil {
		if !Valid(blob.ID) {
			return ErrMissing
		}
		target := s.path(blob.ID, blob.Video)
		if _, e := os.Lstat(target); !os.IsNotExist(e) {
			return ErrConflict
		}
		if err := os.Rename(blob.temp, target); err != nil {
			return err
		}
		syncDir(filepath.Dir(target))
	}
	if err := s.save(&d); err != nil {
		if blob != nil {
			remove(s.path(blob.ID, blob.Video))
		}
		return err
	}
	s.data = d
	close(s.changed)
	s.changed = make(chan struct{})
	for id, j := range old.Jobs {
		if j.Bytes > 0 && d.Jobs[id].Bytes == 0 {
			remove(s.path(id, true))
		}
	}
	for id := range old.Uploads {
		if _, ok := d.Uploads[id]; !ok {
			remove(s.path(id, false))
		}
	}
	return nil
}

func trim(d *State, limit int64) error {
	used := d.Used()
	if used <= limit {
		return nil
	}
	jobs := []Job{}
	for _, j := range d.Jobs {
		if j.Status == "completed" && j.Bytes > 0 {
			jobs = append(jobs, j)
		}
	}
	sort.Slice(jobs, func(i, j int) bool { return jobs[i].Finished.Before(jobs[j].Finished) })
	for _, j := range jobs {
		used -= j.Bytes
		j.Bytes = 0
		j.Evicted = true
		d.Jobs[j.ID] = j
		if used <= limit {
			return nil
		}
	}
	return ErrQuota
}
func (s *Store) path(id string, video bool) string {
	if !Valid(id) {
		panic("invalid storage ID")
	}
	if video {
		return filepath.Join(s.dir, "artifacts", id+".mp4")
	}
	return filepath.Join(s.dir, "uploads", id)
}
func (s *Store) File(id string, video bool) (*os.File, os.FileInfo, error) {
	if !Valid(id) {
		return nil, nil, ErrMissing
	}
	p := s.path(id, video)
	i, e := os.Lstat(p)
	if e != nil || !i.Mode().IsRegular() {
		return nil, nil, ErrMissing
	}
	f, e := os.Open(p)
	if e != nil {
		return nil, nil, ErrMissing
	}
	return f, i, nil
}

type Blob struct {
	ID    string
	Video bool
	Upload
	temp string
}

func (b *Blob) Discard() { remove(b.temp) }
func (s *Store) Publish(b *Blob, fn func(*State) error) error {
	return s.commit(func(d *State) error {
		if err := fn(d); err != nil {
			return err
		}
		if b.Video {
			// Reject a single unstoreable result without evicting unrelated videos.
			n := b.Bytes
			for _, u := range d.Uploads {
				n += u.Bytes
			}
			if n > s.limit {
				return ErrQuota
			}
		} else {
			d.Uploads[b.ID] = b.Upload
		}
		return nil
	}, b)
}

var ErrMedia = errors.New("invalid or oversized media")

func (s *Store) Stage(id string, video bool, r io.Reader) (*Blob, error) {
	if !Valid(id) {
		return nil, ErrMissing
	}
	limit := int64(MaxUpload)
	if video {
		limit = MaxVideo
	}
	r = io.LimitReader(r, limit+1)
	var head [512]byte
	n, err := io.ReadFull(r, head[:])
	if (err != nil && err != io.ErrUnexpectedEOF) || n < 12 {
		return nil, ErrMedia
	}
	mime := http.DetectContentType(head[:n])
	if video {
		box := int(binary.BigEndian.Uint32(head[:4]))
		if n < 16 || string(head[4:8]) != "ftyp" || box < 16 || box > n || box%4 != 0 {
			return nil, ErrMedia
		}
		// Reject other ISO BMFF files (e.g. AVIF and HEIF) with ftyp too.
		compatible := false
		for off := 8; off < box; off += 4 {
			if off == 12 {
				continue
			} // minor_version
			brand := string(head[off : off+4])
			if strings.HasPrefix(brand, "iso") || strings.HasPrefix(brand, "mp4") || brand == "avc1" || brand == "M4V " {
				compatible = true
			}
		}
		if !compatible {
			return nil, ErrMedia
		}
		mime = "video/mp4"
	} else if mime != "image/png" && mime != "image/jpeg" && mime != "image/webp" {
		return nil, ErrMedia
	}
	f, err := os.CreateTemp(filepath.Dir(s.path(id, video)), ".part-")
	if err != nil {
		return nil, err
	}
	ok := false
	defer func() {
		f.Close()
		if !ok {
			remove(f.Name())
		}
	}()
	if _, err = f.Write(head[:n]); err != nil {
		return nil, err
	}
	rest, err := io.Copy(f, r)
	if err != nil {
		return nil, err
	}
	total := int64(n) + rest
	if total > limit {
		return nil, ErrMedia
	}
	if total > s.limit {
		return nil, ErrQuota
	}
	if err = f.Sync(); err != nil {
		return nil, err
	}
	if err = f.Close(); err != nil {
		return nil, err
	}
	ok = true
	return &Blob{id, video, Upload{mime, total, time.Now().UTC()}, f.Name()}, nil
}
