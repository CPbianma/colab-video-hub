package store

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"regexp"
	"time"
)

var validID = regexp.MustCompile(`^[0-9a-f]{32}$`)

func Valid(id string) bool { return validID.MatchString(id) }
func ID() string           { var b [16]byte; rand.Read(b[:]); return hex.EncodeToString(b[:]) }

type Spec struct {
	Model     string          `json:"model"`
	Prompt    string          `json:"prompt"`
	Negative  string          `json:"negative_prompt"`
	Width     int             `json:"width"`
	Height    int             `json:"height"`
	Duration  float64         `json:"duration"`
	FPS       int             `json:"fps"`
	Turbo     *bool           `json:"turbo"`
	Seed      *int64          `json:"seed"`
	Upload    string          `json:"upload_id,omitempty"`
	Custom    json.RawMessage `json:"workflow,omitempty"`
	Priority  int             `json:"priority"`
	MinVRAM   float64         `json:"min_vram_gb"`
	Tier      string          `json:"required_gpu_tier,omitempty"`
	Preferred string          `json:"preferred_worker,omitempty"`
}
type Failure struct {
	Worker string    `json:"worker_id"`
	At     time.Time `json:"at"`
	Reason string    `json:"reason"`
}
type Job struct {
	Spec
	ID       string    `json:"job_id"`
	Status   string    `json:"status"`
	Worker   string    `json:"worker_id,omitempty"`
	Account  string    `json:"account_label,omitempty"`
	Attempts int       `json:"attempts"`
	Progress float64   `json:"progress"`
	Stage    string    `json:"stage"`
	Error    string    `json:"error,omitempty"`
	Created  time.Time `json:"created_at"`
	Queued   time.Time `json:"queued_at"`
	Updated  time.Time `json:"updated_at"`
	Finished time.Time `json:"finished_at,omitzero"`
	History  []Failure `json:"failover_history"`
	Bytes    int64     `json:"artifact_bytes"`
	Evicted  bool      `json:"artifact_evicted"`
}

type Machine struct {
	Label     string   `json:"account_label"`
	GPU       string   `json:"gpu_name"`
	Tier      string   `json:"gpu_tier"`
	VRAM      float64  `json:"vram_gb"`
	RAM       float64  `json:"ram_gb"`
	Disk      float64  `json:"disk_free_gb"`
	Installed []string `json:"installed_models"`
	Active    string   `json:"active_model"`
	Idle      int      `json:"idle_seconds"`
	Timeout   int      `json:"idle_timeout_sec"`
	CU        float64  `json:"estimated_cu_per_hour"`
}
type Worker struct {
	Machine
	ID        string    `json:"worker_id"`
	Status    string    `json:"status"`
	Job       string    `json:"current_job_id"`
	Last      time.Time `json:"last_heartbeat"`
	Completed int       `json:"completed_jobs"`
	Failed    int       `json:"failed_jobs"`
}
type Upload struct {
	MIME    string    `json:"mime"`
	Bytes   int64     `json:"bytes"`
	Created time.Time `json:"created_at"`
}
type State struct {
	Jobs    map[string]Job    `json:"jobs"`
	Workers map[string]Worker `json:"workers"`
	Uploads map[string]Upload `json:"uploads"`
	Leases  map[string]string `json:"leases"`
}

func (s State) Used() int64 {
	var n int64
	for _, j := range s.Jobs {
		n += j.Bytes
	}
	for _, u := range s.Uploads {
		n += u.Bytes
	}
	return n
}
