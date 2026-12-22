package server

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/gorilla/websocket"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/input"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/protocol/mihoyo"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/protocol/welink"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/session"
)

const (
	Version = "0.1.0"

	FrameFormatBGR24 uint32 = 1
)

var (
	MagicCGMF = [4]byte{'C', 'G', 'M', 'F'} // 0x43 0x47 0x4D 0x46
	MagicCGMA = [4]byte{'C', 'G', 'M', 'A'} // 0x43 0x47 0x4D 0x41
)

// SessionFactory creates a Session for a CreateRequest. Injectable for unit tests.
type SessionFactory func(id string, req session.CreateRequest) (session.Session, error)

// Server exposes the cgm-webrtc HTTP + binary WebSocket control and media API.
type Server struct {
	token    string
	factory  SessionFactory
	upgrader websocket.Upgrader

	mu       sync.RWMutex
	sessions map[string]session.Session
	mux      *http.ServeMux
}

// New creates a Server with optional bearer token and default WeLink + miHoYo session factory.
func New(token string, factory SessionFactory) *Server {
	if factory == nil {
		factory = DefaultSessionFactory
	}
	s := &Server{
		token:   strings.TrimSpace(token),
		factory: factory,
		upgrader: websocket.Upgrader{
			ReadBufferSize:  4096,
			WriteBufferSize: 64 * 1024,
			CheckOrigin:     func(r *http.Request) bool { return true },
		},
		sessions: make(map[string]session.Session),
		mux:      http.NewServeMux(),
	}
	s.registerRoutes()
	return s
}

// DefaultSessionFactory instantiates WeLink or miHoYo native sessions.
func DefaultSessionFactory(id string, req session.CreateRequest) (session.Session, error) {
	switch strings.ToLower(strings.TrimSpace(req.Protocol)) {
	case "welink":
		return welink.NewSession(id, req)
	case "mihoyo":
		return mihoyo.NewSession(id, req)
	default:
		return nil, fmt.Errorf("unsupported protocol: %q (expected welink or mihoyo)", req.Protocol)
	}
}

func (s *Server) registerRoutes() {
	s.mux.HandleFunc("/health", s.handleHealth)
	s.mux.HandleFunc("/api/sessions", s.withAuth(s.handleSessionsRoot))
	s.mux.HandleFunc("/api/sessions/", s.withAuth(s.handleSessionSubroute))
}

// Handler returns the root http.Handler.
func (s *Server) Handler() http.Handler {
	return s.mux
}

func (s *Server) withAuth(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if s.token != "" && !s.isAuthorized(r) {
			writeJSON(w, http.StatusUnauthorized, map[string]any{"error": "unauthorized"})
			return
		}
		next(w, r)
	}
}

func (s *Server) isAuthorized(r *http.Request) bool {
	if s.token == "" {
		return true
	}
	auth := strings.TrimSpace(r.Header.Get("Authorization"))
	if strings.HasPrefix(auth, "Bearer ") {
		cand := strings.TrimSpace(strings.TrimPrefix(auth, "Bearer "))
		if subtle.ConstantTimeCompare([]byte(cand), []byte(s.token)) == 1 {
			return true
		}
	}
	if qtok := strings.TrimSpace(r.URL.Query().Get("token")); qtok != "" {
		if subtle.ConstantTimeCompare([]byte(qtok), []byte(s.token)) == 1 {
			return true
		}
	}
	return false
}

func (s *Server) handleHealth(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	s.mu.RLock()
	active := len(s.sessions)
	s.mu.RUnlock()

	writeJSON(w, http.StatusOK, map[string]any{
		"status":          "ok",
		"version":         Version,
		"active_sessions": active,
		"protocols":       []string{"welink", "mihoyo"},
		"codecs": map[string]bool{
			"h264": true,
			"opus": true,
		},
	})
}

func (s *Server) handleSessionsRoot(w http.ResponseWriter, r *http.Request) {
	switch r.Method {
	case http.MethodGet:
		s.mu.RLock()
		list := make([]session.StatusSnapshot, 0, len(s.sessions))
		for _, sess := range s.sessions {
			list = append(list, sess.Status())
		}
		s.mu.RUnlock()
		writeJSON(w, http.StatusOK, map[string]any{"sessions": list})

	case http.MethodPost:
		var req session.CreateRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"error": fmt.Sprintf("invalid json: %v", err)})
			return
		}
		req.Protocol = strings.ToLower(strings.TrimSpace(req.Protocol))
		if req.Protocol == "" {
			writeJSON(w, http.StatusBadRequest, map[string]any{"error": "protocol is required"})
			return
		}
		id := strings.TrimSpace(req.SessionID)
		if id == "" {
			id = newSessionID()
		}

		s.mu.RLock()
		_, exists := s.sessions[id]
		s.mu.RUnlock()
		if exists {
			writeJSON(w, http.StatusConflict, map[string]any{"error": fmt.Sprintf("session %q already exists", id)})
			return
		}

		sess, err := s.factory(id, req)
		if err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"error": err.Error()})
			return
		}

		startCtx, cancel := context.WithTimeout(r.Context(), 15*time.Second)
		defer cancel()
		if err := sess.Start(startCtx); err != nil {
			_ = sess.Close()
			writeJSON(w, http.StatusBadGateway, map[string]any{"error": err.Error()})
			return
		}

		s.mu.Lock()
		s.sessions[id] = sess
		s.mu.Unlock()

		st := sess.Status()
		writeJSON(w, http.StatusOK, map[string]any{
			"session_id": id,
			"protocol":   sess.Protocol(),
			"state":      st.State,
		})

	default:
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
	}
}

func (s *Server) handleSessionSubroute(w http.ResponseWriter, r *http.Request) {
	rel := strings.TrimPrefix(r.URL.Path, "/api/sessions/")
	rel = strings.Trim(rel, "/")
	if rel == "" {
		writeJSON(w, http.StatusNotFound, map[string]any{"error": "missing session id"})
		return
	}
	parts := strings.SplitN(rel, "/", 2)
	id := parts[0]
	action := ""
	if len(parts) == 2 {
		action = parts[1]
	}

	if action == "" {
		if r.Method == http.MethodDelete {
			s.handleDeleteSession(w, id)
			return
		}
		if r.Method == http.MethodGet {
			s.handleStatus(w, id)
			return
		}
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}

	sess := s.getSession(id)
	if sess == nil {
		writeJSON(w, http.StatusNotFound, map[string]any{"error": "session not found"})
		return
	}

	switch action {
	case "status":
		if r.Method != http.MethodGet {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
			return
		}
		writeJSON(w, http.StatusOK, sess.Status())

	case "frame.bgr":
		if r.Method != http.MethodGet {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
			return
		}
		s.handleFrameBGR(w, r, sess)

	case "frame.jpg":
		if r.Method != http.MethodGet {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
			return
		}
		s.handleFrameJPG(w, r, sess)

	case "video":
		s.handleVideoWS(w, r, sess)

	case "audio":
		s.handleAudioWS(w, r, sess)

	case "input":
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
			return
		}
		s.handleInputHTTP(w, r, sess)

	case "input_ws":
		s.handleInputWS(w, r, sess)

	case "events":
		s.handleEventsWS(w, r, sess)

	case "game_data":
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
			return
		}
		s.handleGameDataHTTP(w, r, sess)

	default:
		writeJSON(w, http.StatusNotFound, map[string]any{"error": "unknown endpoint"})
	}
}

func (s *Server) getSession(id string) session.Session {
	s.mu.RLock()
	sess := s.sessions[id]
	s.mu.RUnlock()
	return sess
}

func (s *Server) handleStatus(w http.ResponseWriter, id string) {
	sess := s.getSession(id)
	if sess == nil {
		writeJSON(w, http.StatusNotFound, map[string]any{"error": "session not found"})
		return
	}
	writeJSON(w, http.StatusOK, sess.Status())
}

func (s *Server) handleDeleteSession(w http.ResponseWriter, id string) {
	s.mu.Lock()
	sess, ok := s.sessions[id]
	if ok {
		delete(s.sessions, id)
	}
	s.mu.Unlock()
	if !ok {
		writeJSON(w, http.StatusNotFound, map[string]any{"error": "session not found"})
		return
	}
	_ = sess.Close()
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "session_id": id})
}

func (s *Server) handleFrameBGR(w http.ResponseWriter, r *http.Request, sess session.Session) {
	waitSeq := uint32(parseIntQuery(r, "wait_seq", 0))
	timeoutMs := parseIntQuery(r, "timeout_ms", 2000)
	if timeoutMs < 1 {
		timeoutMs = 1
	}
	if timeoutMs > 30000 {
		timeoutMs = 30000
	}

	ctx, cancel := context.WithTimeout(r.Context(), time.Duration(timeoutMs)*time.Millisecond)
	defer cancel()

	snap, err := sess.WaitFrame(ctx, waitSeq, true)
	if err != nil {
		if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled) {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		w.WriteHeader(http.StatusNoContent)
		return
	}

	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("X-Frame-Width", strconv.Itoa(snap.Width))
	w.Header().Set("X-Frame-Height", strconv.Itoa(snap.Height))
	w.Header().Set("X-Frame-Seq", strconv.FormatUint(uint64(snap.Seq), 10))
	w.Header().Set("X-Frame-ColorSpace", snap.ColorSpace)
	w.Header().Set("Content-Length", strconv.Itoa(len(snap.Data)))
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(snap.Data)
}

func (s *Server) handleFrameJPG(w http.ResponseWriter, r *http.Request, sess session.Session) {
	quality := parseIntQuery(r, "quality", 75)
	maxWidth := parseIntQuery(r, "width", 1280)
	timeoutMs := parseIntQuery(r, "timeout_ms", 1000)
	if timeoutMs < 1 {
		timeoutMs = 1
	}

	ctx, cancel := context.WithTimeout(r.Context(), time.Duration(timeoutMs)*time.Millisecond)
	defer cancel()

	jpg, snap, err := sess.EncodeJPEG(ctx, quality, maxWidth)
	if err != nil {
		w.WriteHeader(http.StatusNoContent)
		return
	}

	w.Header().Set("Content-Type", "image/jpeg")
	w.Header().Set("X-Frame-Width", strconv.Itoa(snap.Width))
	w.Header().Set("X-Frame-Height", strconv.Itoa(snap.Height))
	w.Header().Set("X-Frame-Seq", strconv.FormatUint(uint64(snap.Seq), 10))
	w.Header().Set("X-Frame-ColorSpace", snap.ColorSpace)
	w.Header().Set("Content-Length", strconv.Itoa(len(jpg)))
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(jpg)
}

// PackCGMF packs a binary video frame: [4B "CGMF"][4B width LE][4B height LE][4B seq LE][4B format=1 LE][BGR24].
func PackCGMF(snap *session.FrameSnapshot) []byte {
	buf := make([]byte, 20+len(snap.Data))
	copy(buf[0:4], MagicCGMF[:])
	binary.LittleEndian.PutUint32(buf[4:8], uint32(snap.Width))
	binary.LittleEndian.PutUint32(buf[8:12], uint32(snap.Height))
	binary.LittleEndian.PutUint32(buf[12:16], snap.Seq)
	binary.LittleEndian.PutUint32(buf[16:20], FrameFormatBGR24)
	copy(buf[20:], snap.Data)
	return buf
}

// PackCGMA packs a binary audio chunk: [4B "CGMA"][4B sample_rate LE][4B num_samples LE][float32 LE mono PCM].
func PackCGMA(chunk session.AudioChunk) []byte {
	n := len(chunk.Samples)
	buf := make([]byte, 12+n*4)
	copy(buf[0:4], MagicCGMA[:])
	binary.LittleEndian.PutUint32(buf[4:8], uint32(chunk.SampleRate))
	binary.LittleEndian.PutUint32(buf[8:12], uint32(n))
	off := 12
	for _, sample := range chunk.Samples {
		binary.LittleEndian.PutUint32(buf[off:off+4], math.Float32bits(sample))
		off += 4
	}
	return buf
}

type videoReqMsg struct {
	Op        string `json:"op"`
	MinSeq    uint32 `json:"min_seq"`
	WaitSeq   uint32 `json:"wait_seq"`
	TimeoutMs int    `json:"timeout_ms"`
}

func (s *Server) handleVideoWS(w http.ResponseWriter, r *http.Request, sess session.Session) {
	conn, err := s.upgrader.Upgrade(w, r, nil)
	if err != nil {
		return
	}
	defer conn.Close()

	for {
		_, raw, err := conn.ReadMessage()
		if err != nil {
			return
		}
		text := strings.TrimSpace(string(raw))
		var (
			targetSeq       uint32
			strictlyGreater = true
			timeoutMs       = 2000
		)
		if strings.EqualFold(text, "REQ") {
			targetSeq = 0
			strictlyGreater = true
		} else {
			var req videoReqMsg
			if err := json.Unmarshal(raw, &req); err != nil {
				continue
			}
			if req.TimeoutMs > 0 {
				timeoutMs = req.TimeoutMs
			}
			if req.MinSeq > 0 {
				targetSeq = req.MinSeq
				strictlyGreater = false
			} else if req.WaitSeq > 0 {
				targetSeq = req.WaitSeq
				strictlyGreater = true
			}
		}

		ctx, cancel := context.WithTimeout(r.Context(), time.Duration(timeoutMs)*time.Millisecond)
		snap, err := sess.WaitFrame(ctx, targetSeq, strictlyGreater)
		cancel()
		if err != nil {
			// On timeout, notify client cleanly with JSON or keep waiting for next REQ.
			if errors.Is(err, context.DeadlineExceeded) {
				_ = conn.WriteJSON(map[string]any{"op": "no_frame"})
				continue
			}
			return
		}

		if err := conn.WriteMessage(websocket.BinaryMessage, PackCGMF(snap)); err != nil {
			return
		}
	}
}

func (s *Server) handleAudioWS(w http.ResponseWriter, r *http.Request, sess session.Session) {
	conn, err := s.upgrader.Upgrade(w, r, nil)
	if err != nil {
		return
	}
	defer conn.Close()

	audioCh, unsub := sess.SubscribeAudio()
	defer unsub()

	clientClosed := make(chan struct{})
	go func() {
		defer close(clientClosed)
		for {
			if _, _, err := conn.ReadMessage(); err != nil {
				return
			}
		}
	}()

	for {
		select {
		case <-clientClosed:
			return
		case <-r.Context().Done():
			return
		case chunk, ok := <-audioCh:
			if !ok {
				return
			}
			if err := conn.WriteMessage(websocket.BinaryMessage, PackCGMA(chunk)); err != nil {
				return
			}
		}
	}
}

func decodeInputCmd(raw []byte) (input.InputCmd, error) {
	var cmd input.InputCmd
	if err := json.Unmarshal(raw, &cmd); err != nil {
		return cmd, err
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err == nil {
		_, hasX := fields["x"]
		_, hasY := fields["y"]
		if hasX || hasY {
			cmd.HasPos = true
		}
	}
	return cmd, nil
}

func (s *Server) handleInputHTTP(w http.ResponseWriter, r *http.Request, sess session.Session) {
	var raw json.RawMessage
	if err := json.NewDecoder(r.Body).Decode(&raw); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"error": fmt.Sprintf("invalid json: %v", err)})
		return
	}
	cmd, err := decodeInputCmd(raw)
	if err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"error": err.Error()})
		return
	}
	if err := sess.SendInput(r.Context(), cmd); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"error": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handleInputWS(w http.ResponseWriter, r *http.Request, sess session.Session) {
	conn, err := s.upgrader.Upgrade(w, r, nil)
	if err != nil {
		return
	}
	defer conn.Close()

	for {
		_, raw, err := conn.ReadMessage()
		if err != nil {
			return
		}
		cmd, err := decodeInputCmd(raw)
		if err != nil {
			_ = conn.WriteJSON(map[string]any{"ok": false, "error": err.Error()})
			continue
		}
		if err := sess.SendInput(r.Context(), cmd); err != nil {
			_ = conn.WriteJSON(map[string]any{"ok": false, "error": err.Error()})
			continue
		}
		_ = conn.WriteJSON(map[string]any{"ok": true})
	}
}

func (s *Server) handleEventsWS(w http.ResponseWriter, r *http.Request, sess session.Session) {
	conn, err := s.upgrader.Upgrade(w, r, nil)
	if err != nil {
		return
	}
	defer conn.Close()

	evCh, unsub := sess.SubscribeEvents()
	defer unsub()

	clientClosed := make(chan struct{})
	go func() {
		defer close(clientClosed)
		for {
			if _, _, err := conn.ReadMessage(); err != nil {
				return
			}
		}
	}()

	for {
		select {
		case <-clientClosed:
			return
		case <-r.Context().Done():
			return
		case ev, ok := <-evCh:
			if !ok {
				return
			}
			if err := conn.WriteJSON(ev); err != nil {
				return
			}
		}
	}
}

func (s *Server) handleGameDataHTTP(w http.ResponseWriter, r *http.Request, sess session.Session) {
	var req session.GameDataRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"error": fmt.Sprintf("invalid json: %v", err)})
		return
	}
	if err := sess.SendGameData(r.Context(), req.Key, req.Payload); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"error": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

// CloseAll gracefully closes all active sessions (invoked on SIGINT/SIGTERM).
func (s *Server) CloseAll() {
	s.mu.Lock()
	active := make([]session.Session, 0, len(s.sessions))
	for id, sess := range s.sessions {
		active = append(active, sess)
		delete(s.sessions, id)
	}
	s.mu.Unlock()

	var wg sync.WaitGroup
	for _, sess := range active {
		wg.Add(1)
		go func(ss session.Session) {
			defer wg.Done()
			_ = ss.Close()
		}(sess)
	}
	wg.Wait()
}

func parseIntQuery(r *http.Request, key string, def int) int {
	raw := strings.TrimSpace(r.URL.Query().Get(key))
	if raw == "" {
		return def
	}
	v, err := strconv.Atoi(raw)
	if err != nil {
		return def
	}
	return v
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	raw, _ := json.Marshal(v)
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Content-Length", strconv.Itoa(len(raw)))
	w.WriteHeader(code)
	_, _ = w.Write(raw)
}

func newSessionID() string {
	var b [8]byte
	_, _ = rand.Read(b[:])
	return "sess-" + hex.EncodeToString(b[:])
}
