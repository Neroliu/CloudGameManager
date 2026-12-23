package session

import (
	"context"
	"encoding/json"
	"sync"
	"time"

	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/input"
)

// State represents a streaming session lifecycle state.
const (
	StateConnecting = "connecting"
	StateStreaming  = "streaming"
	StateEnded      = "ended"
	StateError      = "error"
)

// StatusSnapshot is returned by GET /api/sessions/{id}/status and GET /api/sessions.
type StatusSnapshot struct {
	SessionID   string  `json:"session_id"`
	GameID      string  `json:"game_id"`
	AccountTag  string  `json:"account_tag"`
	Protocol    string  `json:"protocol"`
	State       string  `json:"state"`
	Width       int     `json:"width"`
	Height      int     `json:"height"`
	FrameSeq    uint32  `json:"frame_seq"`
	FPS         float64 `json:"fps"`
	ColorSpace  string  `json:"color_space"`
	AudioActive bool    `json:"audio_active"`
	CursorMode  string  `json:"cursor_mode"`
	LastError   string  `json:"last_error"`
	EndedReason string  `json:"ended_reason"`
}

// Event is emitted to WS /api/sessions/{id}/events subscribers.
type Event struct {
	Type      string `json:"type"`
	Key       string `json:"key,omitempty"`
	Reason    string `json:"reason,omitempty"`
	Payload   string `json:"payload,omitempty"`
	Data      any    `json:"data,omitempty"`
	Timestamp int64  `json:"timestamp"`
}

// GameDataRequest is the payload for POST /api/sessions/{id}/game_data.
type GameDataRequest struct {
	Key     string `json:"key,omitempty"`
	Payload string `json:"payload"`
}

// OneSDKLoginConfig configures NTE's AES-128-CBC in-band game RPC auto-responder.
type OneSDKLoginConfig struct {
	AESKey     string          `json:"aes_key"`
	AESIV      string          `json:"aes_iv"`
	Token      string          `json:"token"`
	UserID     string          `json:"user_id"`
	UserIP     string          `json:"user_ip"`
	DeviceID   string          `json:"device_id,omitempty"`
	DeviceInfo json.RawMessage `json:"device_info,omitempty"`
}

// WeLinkConfig configures a WeLink native WebRTC session (oknte, okef, okww).
type WeLinkConfig struct {
	WSURL            string             `json:"ws_url"`
	SignalDomain     string             `json:"signal_domain,omitempty"`
	GSURL            string             `json:"gs_url"`
	GSIP             string             `json:"gs_ip"`
	WebRTCPort       int                `json:"webrtc_port"`
	GSVer            string             `json:"gs_ver,omitempty"`
	GSPort           int                `json:"gs_port,omitempty"`
	ISPURL           string             `json:"isp_url,omitempty"`
	TenantKey        string             `json:"tenant_key,omitempty"`
	Origin           string             `json:"origin,omitempty"`
	IsOldGS          bool               `json:"is_old_gs,omitempty"`
	PackedData       string             `json:"packed_data,omitempty"`
	SDPInfo          json.RawMessage    `json:"sdp_info,omitempty"`
	UserID           string             `json:"user_id,omitempty"`
	GSMToken         string             `json:"gsm_token,omitempty"`
	PlayerID         string             `json:"player_id,omitempty"`
	PlayerRole       string             `json:"player_role,omitempty"`
	CodecType        int                `json:"codec_type,omitempty"`
	SDKVersion       string             `json:"sdk_version,omitempty"`
	Auth             string             `json:"auth,omitempty"`
	Verify           string             `json:"verify,omitempty"`
	OneSDKLogin      *OneSDKLoginConfig `json:"onesdk_login,omitempty"`
	OneSDKCrypto     bool               `json:"onesdk_crypto,omitempty"`
	OneSDKToken      string             `json:"onesdk_token,omitempty"`
	OneSDKUID        string             `json:"onesdk_uid,omitempty"`
	OneSDKIP         string             `json:"onesdk_ip,omitempty"`
	OneSDKDeviceInfo json.RawMessage    `json:"onesdk_device_info,omitempty"`
	DeviceID         string             `json:"device_id,omitempty"`
}

// MiHoYoConfig configures a miHoYo Cloud native WebRTC session (bgi, m7a).
type MiHoYoConfig struct {
	WSURL                        string          `json:"ws_url"`
	GameToken                    string          `json:"game_token"`
	AID                          string          `json:"aid,omitempty"`
	SDKVersion                   string          `json:"sdk_version,omitempty"`
	TerminalType                 int32           `json:"terminal_type,omitempty"`
	OfflineMockInfo              string          `json:"offline_mock_info,omitempty"`
	SID                          string          `json:"sid,omitempty"`
	PodID                        string          `json:"pod_id,omitempty"`
	GameConfig                   []byte          `json:"game_config,omitempty"`
	GameSvrAddr                  string          `json:"game_svr_addr,omitempty"`
	RTCUDPPort                   int             `json:"rtc_udp_port,omitempty"`
	ControlChannelURL            string          `json:"control_channel_url,omitempty"`
	AdditionalControlChannelURLs []string        `json:"additional_control_channel_urls,omitempty"`
	ComboLoginResult             json.RawMessage `json:"combo_login_result,omitempty"`
	DeviceID                     string          `json:"device_id,omitempty"`
	AppID                        string          `json:"app_id,omitempty"`
	ChannelID                    string          `json:"channel_id,omitempty"`
	OpenID                       string          `json:"open_id,omitempty"`
	ComboToken                   string          `json:"combo_token,omitempty"`
	AutoAcceptAgreement          bool            `json:"auto_accept_agreement"`
	CloudDataPath                string          `json:"cloud_data_path,omitempty"`
	InitialCloudData             map[string]any  `json:"initial_cloud_data,omitempty"`
	AutoEnableBattle             bool            `json:"auto_enable_battle,omitempty"`
	GraphicsMode                 *uint32         `json:"graphics_mode,omitempty"`
	BitrateMultiplier            float32         `json:"bitrate_multiplier,omitempty"`
	KeepaliveKickoutMs           uint32          `json:"keepalive_kickout_ms,omitempty"`
	KeepaliveTipsMs              uint32          `json:"keepalive_tips_ms,omitempty"`
	DeviceName                   string          `json:"device_name,omitempty"`
	GPUModel                     string          `json:"gpu_model,omitempty"`
	OSVersion                    string          `json:"os_version,omitempty"`
}

// CreateRequest is the JSON body for POST /api/sessions.
type CreateRequest struct {
	SessionID   string        `json:"session_id,omitempty"`
	GameID      string        `json:"game_id"`
	AccountTag  string        `json:"account_tag"`
	Protocol    string        `json:"protocol"`
	Width       int           `json:"width"`
	Height      int           `json:"height"`
	EnableAudio bool          `json:"enable_audio"`
	WeLink      *WeLinkConfig `json:"welink,omitempty"`
	MiHoYo      *MiHoYoConfig `json:"mihoyo,omitempty"`
}

// FrameSnapshot holds an immutable copy of a decoded BGR24 frame.
type FrameSnapshot struct {
	Width      int
	Height     int
	Seq        uint32
	ColorSpace string
	Data       []byte
}

// AudioChunk holds a decoded mono float32 PCM chunk.
type AudioChunk struct {
	SampleRate int
	Samples    []float32
}

// Session is the unified interface implemented by WeLink, miHoYo, and test mock sessions.
type Session interface {
	ID() string
	Protocol() string
	Start(ctx context.Context) error
	Status() StatusSnapshot
	WaitFrame(ctx context.Context, minSeq uint32, strictlyGreater bool) (*FrameSnapshot, error)
	EncodeJPEG(ctx context.Context, quality int, maxWidth int) ([]byte, *FrameSnapshot, error)
	SubscribeAudio() (<-chan AudioChunk, func())
	SubscribeEvents() (<-chan Event, func())
	SendInput(ctx context.Context, cmd input.InputCmd) error
	SendGameData(ctx context.Context, key string, payload string) error
	Close() error
}

// EventHub broadcasts session events to connected /events WebSocket subscribers.
type EventHub struct {
	mu     sync.Mutex
	closed bool
	subs   map[chan Event]struct{}
	recent []Event
	maxBuf int
}

// NewEventHub creates an EventHub with a small recent-event backlog so early RPC events aren't missed.
func NewEventHub(backlog int) *EventHub {
	if backlog <= 0 {
		backlog = 32
	}
	return &EventHub{
		subs:   make(map[chan Event]struct{}),
		maxBuf: backlog,
	}
}

// Publish emits an event to all active subscribers.
func (h *EventHub) Publish(ev Event) {
	if ev.Timestamp == 0 {
		ev.Timestamp = time.Now().UnixMilli()
	}
	h.mu.Lock()
	if h.closed {
		h.mu.Unlock()
		return
	}
	if len(h.recent) >= h.maxBuf {
		copy(h.recent, h.recent[1:])
		h.recent[len(h.recent)-1] = ev
	} else {
		h.recent = append(h.recent, ev)
	}
	for ch := range h.subs {
		select {
		case ch <- ev:
		default:
		}
	}
	h.mu.Unlock()
}

// Subscribe returns a channel of events and an unsubscribe function.
func (h *EventHub) Subscribe() (<-chan Event, func()) {
	ch := make(chan Event, 64)
	h.mu.Lock()
	if h.closed {
		close(ch)
		h.mu.Unlock()
		return ch, func() {}
	}
	for _, ev := range h.recent {
		select {
		case ch <- ev:
		default:
		}
	}
	h.subs[ch] = struct{}{}
	h.mu.Unlock()

	var once sync.Once
	return ch, func() {
		once.Do(func() {
			h.mu.Lock()
			if _, ok := h.subs[ch]; ok {
				delete(h.subs, ch)
				close(ch)
			}
			h.mu.Unlock()
		})
	}
}

// Close closes all subscriber channels.
func (h *EventHub) Close() {
	h.mu.Lock()
	if h.closed {
		h.mu.Unlock()
		return
	}
	h.closed = true
	for ch := range h.subs {
		delete(h.subs, ch)
		close(ch)
	}
	h.mu.Unlock()
}
