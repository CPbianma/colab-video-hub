package scheduler

import (
	"encoding/json"
	"errors"
	"strings"

	"colab-video-hub/internal/store"
)

type Model struct {
	ID          string   `json:"id"`
	Name        string   `json:"name"`
	Mode        string   `json:"mode"`
	FPS         int      `json:"fps"`
	Fast        int      `json:"turbo_steps"`
	VRAM        float64  `json:"min_vram_gb"`
	RAM         float64  `json:"min_ram_gb"`
	Recommended string   `json:"recommended_gpu"`
	Note        string   `json:"features"`
	Warm        []string `json:"warm_workers"`
}

var Models = []Model{
	{"wan22-14b-t2v", "Wan 2.2 · 14B", "T2V", 16, 4, 20, 24, "L4 / A100", "LightX2V · 官方 4090D 640² 二次生成约 71 s", nil},
	{"wan22-14b-i2v", "Wan 2.2 · 14B", "I2V", 16, 4, 20, 24, "L4 / A100", "LightX2V · 官方 4090D 640² 二次生成约 71 s", nil},
	{"wan22-5b-ti2v", "Wan 2.2 · 5B", "TI2V", 24, 0, 14, 12, "L4 / A100", "20 步 · 首帧可选", nil},
	{"minimax-h3-t2v", "MiniMax H3", "T2V", 24, 8, 20, 48, "L4 高内存 / A100", "同步音画 · 24 fps", nil},
	{"minimax-h3-i2v", "MiniMax H3", "I2V", 24, 8, 20, 48, "L4 高内存 / A100", "同步音画 · 适配首帧比例", nil},
	{"custom-comfyui", "ComfyUI API", "JSON", 0, 0, 0, 0, "自选", "使用节点已有的模型和插件", nil},
}

func lookup(id string) Model {
	for _, m := range Models {
		if m.ID == id {
			return m
		}
	}
	return Model{}
}
func tier(t string) bool {
	switch t {
	case "t4", "l4", "a100", "h100", "other":
		return true
	}
	return false
}

var ErrInvalid = errors.New("invalid request")

func normalize(p *store.Spec) error {
	m := lookup(p.Model)
	if m.ID == "" || p.Priority < 0 || p.Priority > 100 || p.MinVRAM < 0 || p.MinVRAM > 1024 || len(p.Preferred) > 64 || p.Tier != "" && !tier(p.Tier) || p.Upload != "" && !store.Valid(p.Upload) || p.Seed != nil && (*p.Seed < 0 || *p.Seed > 1<<53-1) {
		return ErrInvalid
	}
	if len(p.Prompt) > 16384 || len(p.Negative) > 8192 {
		return ErrInvalid
	}
	if m.Mode == "JSON" {
		var g map[string]struct {
			Type   string         `json:"class_type"`
			Inputs map[string]any `json:"inputs"`
		}
		if len(p.Custom) > 256<<10 || json.Unmarshal(p.Custom, &g) != nil || len(g) == 0 {
			return ErrInvalid
		}
		for k, n := range g {
			if k == "" || n.Type == "" || n.Inputs == nil {
				return ErrInvalid
			}
		}
		return nil
	}
	if len(p.Custom) > 0 || strings.TrimSpace(p.Prompt) == "" || m.Mode == "I2V" && p.Upload == "" || m.Mode == "T2V" && p.Upload != "" {
		return ErrInvalid
	}
	if p.Width == 0 {
		p.Width = 832
	}
	if p.Height == 0 {
		p.Height = 480
	}
	if p.Duration == 0 {
		p.Duration = 5
	}
	if p.FPS == 0 {
		p.FPS = m.FPS
	}
	if p.Turbo == nil {
		v := m.Fast > 0
		p.Turbo = &v
	}
	if *p.Turbo && m.Fast == 0 || p.Width < 128 || p.Height < 128 || p.Width > 2048 || p.Height > 2048 || p.Width%32 != 0 || p.Height%32 != 0 || p.Duration < 1 || p.Duration > 15 || p.FPS < 8 || p.FPS > 30 {
		return ErrInvalid
	}
	if strings.HasPrefix(p.Model, "minimax-") && (p.FPS != 24 || p.Negative != "") {
		return ErrInvalid
	}
	return nil
}
