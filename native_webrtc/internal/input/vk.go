package input

import (
	"fmt"
	"strconv"
	"strings"
)

// InputCmd represents a unified input action sent over HTTP POST /input or WS /input_ws.
type InputCmd struct {
	Op         string  `json:"op"`
	Key        string  `json:"key,omitempty"`
	VK         int     `json:"vk,omitempty"`
	HoldMs     int     `json:"hold_ms,omitempty"`
	X          float64 `json:"x,omitempty"`
	Y          float64 `json:"y,omitempty"`
	HasPos     bool    `json:"has_pos,omitempty"` // internal helper
	DX         float64 `json:"dx,omitempty"`
	DY         float64 `json:"dy,omitempty"`
	Button     string  `json:"button,omitempty"`
	Delta      int     `json:"delta,omitempty"`
	Ticks      int     `json:"ticks,omitempty"`
	ReleaseKey string  `json:"release_key,omitempty"`
	PressKey   string  `json:"press_key,omitempty"`
}

var namedVK = map[string]int{
	"backspace":    8,
	"bs":           8,
	"back":         8,
	"tab":          9,
	"enter":        13,
	"return":       13,
	"pause":        19,
	"capslock":     20,
	"caps_lock":    20,
	"caps":         20,
	"esc":          27,
	"escape":       27,
	"space":        32,
	"spacebar":     32,
	" ":            32,
	"pageup":       33,
	"page_up":      33,
	"pgup":         33,
	"pagedown":     34,
	"page_down":    34,
	"pgdn":         34,
	"end":          35,
	"home":         36,
	"left":         37,
	"arrowleft":    37,
	"up":           38,
	"arrowup":      38,
	"right":        39,
	"arrowright":   39,
	"down":         40,
	"arrowdown":    40,
	"printscreen":  44,
	"insert":       45,
	"ins":          45,
	"delete":       46,
	"del":          46,
	"lwin":         91,
	"meta":         91,
	"metaleft":     91,
	"windows":      91,
	"windowsleft":  91,
	"rwin":         92,
	"metaright":    92,
	"windowsright": 92,
	"num0":         96,
	"num1":         97,
	"num2":         98,
	"num3":         99,
	"num4":         100,
	"num5":         101,
	"num6":         102,
	"num7":         103,
	"num8":         104,
	"num9":         105,
	"numlock":      144,
	"num_lock":     144,
	"scrolllock":   145,
	"scroll_lock":  145,
	"shift":        160,
	"lshift":       160,
	"shiftleft":    160,
	"left_shift":   160,
	"rshift":       161,
	"shiftright":   161,
	"right_shift":  161,
	"ctrl":         162,
	"control":      162,
	"lctrl":        162,
	"controlleft":  162,
	"left_ctrl":    162,
	"rctrl":        163,
	"controlright": 163,
	"right_ctrl":   163,
	"alt":          164,
	"lalt":         164,
	"altleft":      164,
	"left_alt":     164,
	"ralt":         165,
	"altright":     165,
	"right_alt":    165,
	";":            186,
	"semicolon":    186,
	"=":            187,
	"equal":        187,
	"+":            187,
	",":            188,
	"comma":        188,
	"-":            189,
	"minus":        189,
	".":            190,
	"period":       190,
	"/":            191,
	"slash":        191,
	"~":            192,
	"`":            192,
	"backquote":    192,
	"grave":        192,
	"tilde":        192,
	"[":            219,
	"bracketleft":  219,
	"\\":           220,
	"backslash":    220,
	"]":            221,
	"bracketright": 221,
	"'":            222,
	"quote":        222,
}

// ResolveVK resolves a key name or explicit numeric VK code to a Windows Virtual-Key code.
func ResolveVK(key string, explicitVK int) (int, error) {
	if explicitVK > 0 {
		return explicitVK, nil
	}
	raw := key
	if raw == " " {
		return 32, nil
	}
	k := strings.TrimSpace(strings.ToLower(raw))
	if k == "" {
		return 0, fmt.Errorf("empty key name")
	}

	// Browser DOM code style prefixes: "keyw" -> "w", "digit1" -> "1"
	if strings.HasPrefix(k, "key") && len(k) == 4 && k[3] >= 'a' && k[3] <= 'z' {
		return int(k[3]-'a') + 65, nil
	}
	if strings.HasPrefix(k, "digit") && len(k) == 6 && k[5] >= '0' && k[5] <= '9' {
		return int(k[5]-'0') + 48, nil
	}

	// Single ASCII letter a-z -> 65..90
	if len(k) == 1 && k[0] >= 'a' && k[0] <= 'z' {
		return int(k[0]-'a') + 65, nil
	}
	// Single ASCII digit 0-9 -> 48..57
	if len(k) == 1 && k[0] >= '0' && k[0] <= '9' {
		return int(k[0]-'0') + 48, nil
	}

	// F1..F24 -> 112..135
	if len(k) >= 2 && k[0] == 'f' {
		if n, err := strconv.Atoi(k[1:]); err == nil && n >= 1 && n <= 24 {
			return 111 + n, nil
		}
	}

	if vk, ok := namedVK[k]; ok {
		return vk, nil
	}

	// Numeric VK passthrough (e.g. "87", "0x57", "vk_87")
	numStr := strings.TrimPrefix(k, "vk_")
	numStr = strings.TrimPrefix(numStr, "vk")
	if v, err := strconv.ParseInt(numStr, 0, 32); err == nil && v > 0 && v <= 0xFFFF {
		return int(v), nil
	}

	return 0, fmt.Errorf("unknown key: %q", key)
}
