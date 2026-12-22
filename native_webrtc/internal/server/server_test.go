package server

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"image/jpeg"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gorilla/websocket"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/input"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/media"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/session"
)

type fakeSession struct {
	id         string
	protocol   string
	gameID     string
	accountTag string
	frames     *media.FrameBuffer
	events     *session.EventHub

	mu           sync.Mutex
	audioSubs    map[chan session.AudioChunk]struct{}
	audioSubCnt  int
	inputs       []input.InputCmd
	gameDataSent []session.GameDataRequest
	closed       bool
}

func newFakeSession(id string, req session.CreateRequest) *fakeSession {
	return &fakeSession{
		id:         id,
		protocol:   req.Protocol,
		gameID:     req.GameID,
		accountTag: req.AccountTag,
		frames:     media.NewFrameBuffer(),
		events:     session.NewEventHub(16),
		audioSubs:  make(map[chan session.AudioChunk]struct{}),
	}
}

func (f *fakeSession) ID() string       { return f.id }
func (f *fakeSession) Protocol() string { return f.protocol }
func (f *fakeSession) Start(_ context.Context) error {
	// Push an initial 16x16 solid RGB(220,40,40) BGR24 frame.
	bgr := make([]byte, 16*16*3)
	for i := 0; i < len(bgr); i += 3 {
		bgr[i+0] = 40  // B
		bgr[i+1] = 40  // G
		bgr[i+2] = 220 // R
	}
	f.frames.Update(16, 16, bgr, "bt709")
	return nil
}

func (f *fakeSession) Status() session.StatusSnapshot {
	w, h, seq, cs, fps := f.frames.Stats()
	f.mu.Lock()
	closed := f.closed
	audioActive := f.audioSubCnt > 0
	f.mu.Unlock()
	state := session.StateStreaming
	if closed {
		state = session.StateEnded
	}
	return session.StatusSnapshot{
		SessionID:   f.id,
		GameID:      f.gameID,
		AccountTag:  f.accountTag,
		Protocol:    f.protocol,
		State:       state,
		Width:       w,
		Height:      h,
		FrameSeq:    seq,
		FPS:         fps,
		ColorSpace:  cs,
		AudioActive: audioActive,
		CursorMode:  "show",
	}
}

func (f *fakeSession) WaitFrame(ctx context.Context, minSeq uint32, strictlyGreater bool) (*session.FrameSnapshot, error) {
	return f.frames.WaitFrame(ctx, minSeq, strictlyGreater)
}

func (f *fakeSession) EncodeJPEG(ctx context.Context, quality int, maxWidth int) ([]byte, *session.FrameSnapshot, error) {
	return f.frames.EncodeJPEG(ctx, quality, maxWidth)
}

func (f *fakeSession) SubscribeAudio() (<-chan session.AudioChunk, func()) {
	ch := make(chan session.AudioChunk, 16)
	f.mu.Lock()
	f.audioSubs[ch] = struct{}{}
	f.audioSubCnt = len(f.audioSubs)
	f.mu.Unlock()
	var once sync.Once
	return ch, func() {
		once.Do(func() {
			f.mu.Lock()
			if _, ok := f.audioSubs[ch]; ok {
				delete(f.audioSubs, ch)
				f.audioSubCnt = len(f.audioSubs)
				close(ch)
			}
			f.mu.Unlock()
		})
	}
}

func (f *fakeSession) pushAudio(samples []float32) {
	f.mu.Lock()
	for ch := range f.audioSubs {
		select {
		case ch <- session.AudioChunk{SampleRate: 48000, Samples: samples}:
		default:
		}
	}
	f.mu.Unlock()
}

func (f *fakeSession) SubscribeEvents() (<-chan session.Event, func()) {
	return f.events.Subscribe()
}

func (f *fakeSession) SendInput(_ context.Context, cmd input.InputCmd) error {
	f.mu.Lock()
	f.inputs = append(f.inputs, cmd)
	f.mu.Unlock()
	return nil
}

func (f *fakeSession) SendGameData(_ context.Context, key string, payload string) error {
	f.mu.Lock()
	f.gameDataSent = append(f.gameDataSent, session.GameDataRequest{Key: key, Payload: payload})
	f.mu.Unlock()
	return nil
}

func (f *fakeSession) Close() error {
	f.mu.Lock()
	f.closed = true
	for ch := range f.audioSubs {
		delete(f.audioSubs, ch)
		close(ch)
	}
	f.audioSubCnt = 0
	f.mu.Unlock()
	f.events.Close()
	f.frames.Close()
	return nil
}

func TestServer_AllEndpointsAndAuth(t *testing.T) {
	const tok = "secret-bearer-token"

	var (
		mu       sync.Mutex
		created  *fakeSession
	)
	srv := New(tok, func(id string, req session.CreateRequest) (session.Session, error) {
		fs := newFakeSession(id, req)
		mu.Lock()
		created = fs
		mu.Unlock()
		return fs, nil
	})
	ts := httptest.NewServer(srv.Handler())
	defer func() {
		srv.CloseAll()
		ts.Close()
	}()

	client := ts.Client()
	authHeader := "Bearer " + tok

	// 1. /health works WITHOUT auth
	resp, err := client.Get(ts.URL + "/health")
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /health failed: resp=%v err=%v", resp, err)
	}
	var health map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&health)
	resp.Body.Close()
	if health["status"] != "ok" || health["version"] != Version {
		t.Fatalf("unexpected health: %+v", health)
	}

	// 2. /api/sessions requires bearer auth
	resp, err = client.Get(ts.URL + "/api/sessions")
	if err != nil || resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 without token, got %v err=%v", resp.StatusCode, err)
	}
	resp.Body.Close()

	// 3. POST /api/sessions with Bearer token
	req, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/sessions",
		strings.NewReader(`{"game_id":"oknte","account_tag":"acc1","protocol":"welink","width":1920,"height":1080,"enable_audio":true}`))
	req.Header.Set("Authorization", authHeader)
	req.Header.Set("Content-Type", "application/json")
	resp, err = client.Do(req)
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/sessions failed: status=%d err=%v", resp.StatusCode, err)
	}
	var createOut map[string]string
	_ = json.NewDecoder(resp.Body).Decode(&createOut)
	resp.Body.Close()
	sessID := createOut["session_id"]
	if sessID == "" || createOut["protocol"] != "welink" {
		t.Fatalf("unexpected create output: %+v", createOut)
	}

	mu.Lock()
	fs := created
	mu.Unlock()

	// 4. GET /api/sessions & GET /api/sessions/{id}/status
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/api/sessions", nil)
	req.Header.Set("Authorization", authHeader)
	resp, err = client.Do(req)
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /api/sessions: %v", err)
	}
	var listOut struct {
		Sessions []session.StatusSnapshot `json:"sessions"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&listOut)
	resp.Body.Close()
	if len(listOut.Sessions) != 1 || listOut.Sessions[0].SessionID != sessID {
		t.Fatalf("unexpected sessions list: %+v", listOut.Sessions)
	}

	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/api/sessions/"+sessID+"/status", nil)
	req.Header.Set("Authorization", authHeader)
	resp, err = client.Do(req)
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /status: %v", err)
	}
	var st session.StatusSnapshot
	_ = json.NewDecoder(resp.Body).Decode(&st)
	resp.Body.Close()
	if st.FrameSeq != 1 || st.ColorSpace != "bt709" {
		t.Fatalf("unexpected status: %+v", st)
	}

	// 5. GET /frame.bgr (immediate + 204 timeout when wait_seq=99)
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/api/sessions/"+sessID+"/frame.bgr?wait_seq=0&timeout_ms=500", nil)
	req.Header.Set("Authorization", authHeader)
	resp, err = client.Do(req)
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /frame.bgr: status=%d err=%v", resp.StatusCode, err)
	}
	bgrBytes, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if len(bgrBytes) != 16*16*3 || resp.Header.Get("X-Frame-Width") != "16" || resp.Header.Get("X-Frame-ColorSpace") != "bt709" {
		t.Fatalf("unexpected frame.bgr len=%d headers=%v", len(bgrBytes), resp.Header)
	}

	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/api/sessions/"+sessID+"/frame.bgr?wait_seq=99&timeout_ms=60", nil)
	req.Header.Set("Authorization", authHeader)
	resp, err = client.Do(req)
	if err != nil || resp.StatusCode != http.StatusNoContent {
		t.Fatalf("expected 204 on frame.bgr timeout, got %d err=%v", resp.StatusCode, err)
	}
	resp.Body.Close()

	// 6. GET /frame.jpg
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/api/sessions/"+sessID+"/frame.jpg?quality=80&width=8", nil)
	req.Header.Set("Authorization", authHeader)
	resp, err = client.Do(req)
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /frame.jpg: status=%d err=%v", resp.StatusCode, err)
	}
	jpgBytes, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	img, err := jpeg.Decode(bytes.NewReader(jpgBytes))
	if err != nil || img.Bounds().Dx() != 8 || img.Bounds().Dy() != 8 {
		t.Fatalf("unexpected frame.jpg decode: err=%v bounds=%v", err, img.Bounds())
	}

	// 7. WS /video (CGMF binary protocol via ?token= query auth)
	wsBase := "ws" + strings.TrimPrefix(ts.URL, "http")
	vConn, _, err := websocket.DefaultDialer.Dial(wsBase+"/api/sessions/"+sessID+"/video?token="+tok, nil)
	if err != nil {
		t.Fatalf("dial /video: %v", err)
	}
	if err := vConn.WriteMessage(websocket.TextMessage, []byte("REQ")); err != nil {
		t.Fatalf("write REQ: %v", err)
	}
	msgType, vPayload, err := vConn.ReadMessage()
	if err != nil || msgType != websocket.BinaryMessage {
		t.Fatalf("read CGMF: type=%d err=%v", msgType, err)
	}
	if len(vPayload) != 20+16*16*3 || string(vPayload[0:4]) != "CGMF" {
		t.Fatalf("bad CGMF header: magic=%q len=%d", string(vPayload[0:4]), len(vPayload))
	}
	if binary.LittleEndian.Uint32(vPayload[4:8]) != 16 ||
		binary.LittleEndian.Uint32(vPayload[8:12]) != 16 ||
		binary.LittleEndian.Uint32(vPayload[12:16]) != 1 ||
		binary.LittleEndian.Uint32(vPayload[16:20]) != FrameFormatBGR24 {
		t.Fatalf("bad CGMF fields")
	}
	_ = vConn.Close()

	// 8. WS /audio (CGMA binary protocol + subscribe/unsubscribe cleanly)
	aConn, _, err := websocket.DefaultDialer.Dial(wsBase+"/api/sessions/"+sessID+"/audio?token="+tok, nil)
	if err != nil {
		t.Fatalf("dial /audio: %v", err)
	}
	// Wait briefly for server handler to register subscription
	deadline := time.Now().Add(time.Second)
	for !fs.Status().AudioActive && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}
	if !fs.Status().AudioActive {
		t.Fatal("expected AudioActive=true while /audio WS is connected")
	}
	fs.pushAudio([]float32{0.25, -0.5, 0.75})
	msgType, aPayload, err := aConn.ReadMessage()
	if err != nil || msgType != websocket.BinaryMessage {
		t.Fatalf("read CGMA: type=%d err=%v", msgType, err)
	}
	if len(aPayload) != 12+3*4 || string(aPayload[0:4]) != "CGMA" {
		t.Fatalf("bad CGMA frame: magic=%q len=%d", string(aPayload[0:4]), len(aPayload))
	}
	if binary.LittleEndian.Uint32(aPayload[4:8]) != 48000 || binary.LittleEndian.Uint32(aPayload[8:12]) != 3 {
		t.Fatalf("bad CGMA header fields")
	}
	s1 := math.Float32frombits(binary.LittleEndian.Uint32(aPayload[16:20]))
	if s1 != -0.5 {
		t.Fatalf("CGMA sample[1] = %v, want -0.5", s1)
	}
	_ = aConn.Close()
	deadline = time.Now().Add(time.Second)
	for fs.Status().AudioActive && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if fs.Status().AudioActive {
		t.Fatal("expected AudioActive=false after /audio WS disconnected")
	}

	// 9. POST /input AND WS /input_ws
	req, _ = http.NewRequest(http.MethodPost, ts.URL+"/api/sessions/"+sessID+"/input",
		strings.NewReader(`{"op":"mouse_click","button":"left","x":100,"y":200}`))
	req.Header.Set("Authorization", authHeader)
	resp, err = client.Do(req)
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /input: status=%d err=%v", resp.StatusCode, err)
	}
	resp.Body.Close()

	inConn, _, err := websocket.DefaultDialer.Dial(wsBase+"/api/sessions/"+sessID+"/input_ws?token="+tok, nil)
	if err != nil {
		t.Fatalf("dial /input_ws: %v", err)
	}
	_ = inConn.WriteJSON(map[string]any{"op": "key_press", "key": "f", "hold_ms": 20})
	var inAck map[string]any
	if err := inConn.ReadJSON(&inAck); err != nil || inAck["ok"] != true {
		t.Fatalf("input_ws ack failed: %+v err=%v", inAck, err)
	}
	_ = inConn.Close()

	// 10. WS /events AND POST /game_data
	evConn, _, err := websocket.DefaultDialer.Dial(wsBase+"/api/sessions/"+sessID+"/events?token="+tok, nil)
	if err != nil {
		t.Fatalf("dial /events: %v", err)
	}
	fs.events.Publish(session.Event{Type: "game_data_with_key", Key: "RequestLogin", Payload: `{"ok":1}`})
	var gotEv session.Event
	if err := evConn.ReadJSON(&gotEv); err != nil || gotEv.Type != "game_data_with_key" || gotEv.Key != "RequestLogin" {
		t.Fatalf("unexpected /events message: %+v err=%v", gotEv, err)
	}
	_ = evConn.Close()

	req, _ = http.NewRequest(http.MethodPost, ts.URL+"/api/sessions/"+sessID+"/game_data",
		strings.NewReader(`{"key":"OnLoginResult","payload":"{\"code\":0}"}`))
	req.Header.Set("Authorization", authHeader)
	resp, err = client.Do(req)
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /game_data: status=%d err=%v", resp.StatusCode, err)
	}
	resp.Body.Close()

	// 11. DELETE /api/sessions/{id}
	req, _ = http.NewRequest(http.MethodDelete, ts.URL+"/api/sessions/"+sessID, nil)
	req.Header.Set("Authorization", authHeader)
	resp, err = client.Do(req)
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("DELETE /api/sessions/{id}: status=%d err=%v", resp.StatusCode, err)
	}
	resp.Body.Close()

	fs.mu.Lock()
	defer fs.mu.Unlock()
	if !fs.closed || len(fs.inputs) != 2 || len(fs.gameDataSent) != 1 || fs.gameDataSent[0].Key != "OnLoginResult" {
		t.Fatalf("session state mismatch: closed=%v inputs=%d gameData=%+v", fs.closed, len(fs.inputs), fs.gameDataSent)
	}
}
