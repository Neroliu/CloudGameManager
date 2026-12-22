package welink

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gorilla/websocket"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/input"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/media"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/session"
	"github.com/pion/rtcp"
	"github.com/pion/webrtc/v4"
)

// Session implements a full native WeLink WebRTC cloud-gaming session (oknte, okef, okww).
type Session struct {
	id          string
	gameID      string
	accountTag  string
	width       int
	height      int
	enableAudio bool
	cfg         session.WeLinkConfig

	frames   *media.FrameBuffer
	videoDec *media.VideoDecoder
	audioDec *media.AudioDecoder
	events   *session.EventHub
	oneSDK   *OneSDKResponder

	mu          sync.Mutex
	pc          *webrtc.PeerConnection
	dc          *webrtc.DataChannel
	ws          *websocket.Conn
	state       string
	cursorMode  string
	lastError   string
	endedReason string
	protoReady  bool
	mouseX      int32
	mouseY      int32
	lastCurX    int32
	lastCurY    int32
	closed      bool

	readyCh chan struct{}
	stopCh  chan struct{}
	wg      sync.WaitGroup
	dcOpen  atomic.Bool
}

// NewSession constructs a WeLink session (call Start to connect).
func NewSession(id string, req session.CreateRequest) (*Session, error) {
	if req.WeLink == nil {
		return nil, errors.New("welink config is required")
	}
	w := req.Width
	h := req.Height
	if w <= 0 {
		w = 1920
	}
	if h <= 0 {
		h = 1080
	}

	fb := media.NewFrameBuffer()
	vdec, err := media.NewVideoDecoder(fb)
	if err != nil {
		fb.Close()
		return nil, err
	}
	var adec *media.AudioDecoder
	if req.EnableAudio {
		adec, err = media.NewAudioDecoder()
		if err != nil {
			_ = vdec.Close()
			fb.Close()
			return nil, err
		}
	}

	return &Session{
		id:          id,
		gameID:      req.GameID,
		accountTag:  req.AccountTag,
		width:       w,
		height:      h,
		enableAudio: req.EnableAudio,
		cfg:         *req.WeLink,
		frames:      fb,
		videoDec:    vdec,
		audioDec:    adec,
		events:      session.NewEventHub(64),
		oneSDK:      NewOneSDKResponder(req.WeLink.OneSDKLogin),
		state:       session.StateConnecting,
		cursorMode:  "show",
		readyCh:     make(chan struct{}),
		stopCh:      make(chan struct{}),
	}, nil
}

func (s *Session) ID() string       { return s.id }
func (s *Session) Protocol() string { return "welink" }

// Start connects to WeLink signaling WS, negotiates WebRTC offer/answer, and opens the "welink" DataChannel.
func (s *Session) Start(ctx context.Context) error {
	wsURL := strings.TrimSpace(s.cfg.WSURL)
	gsURL := strings.TrimSpace(s.cfg.GSURL)
	if gsURL == "" && s.cfg.GSIP != "" && s.cfg.WebRTCPort > 0 {
		gsURL = fmt.Sprintf("ws://%s:%d", s.cfg.GSIP, s.cfg.WebRTCPort)
	}
	if wsURL == "" {
		wsURL = gsURL
	}
	if wsURL == "" {
		return errors.New("welink: ws_url or gs_url is required")
	}

	// Configure pion MediaEngine with H.264 + Opus.
	me := &webrtc.MediaEngine{}
	if err := me.RegisterDefaultCodecs(); err != nil {
		return fmt.Errorf("welink: register codecs: %w", err)
	}
	api := webrtc.NewAPI(webrtc.WithMediaEngine(me))
	pc, err := api.NewPeerConnection(webrtc.Configuration{})
	if err != nil {
		return fmt.Errorf("welink: NewPeerConnection: %w", err)
	}

	if _, err := pc.AddTransceiverFromKind(webrtc.RTPCodecTypeVideo, webrtc.RTPTransceiverInit{
		Direction: webrtc.RTPTransceiverDirectionSendrecv,
	}); err != nil {
		_ = pc.Close()
		return fmt.Errorf("welink: add video transceiver: %w", err)
	}
	if _, err := pc.AddTransceiverFromKind(webrtc.RTPCodecTypeAudio, webrtc.RTPTransceiverInit{
		Direction: webrtc.RTPTransceiverDirectionSendrecv,
	}); err != nil {
		_ = pc.Close()
		return fmt.Errorf("welink: add audio transceiver: %w", err)
	}

	ordered := true
	dc, err := pc.CreateDataChannel("welink", &webrtc.DataChannelInit{Ordered: &ordered})
	if err != nil {
		_ = pc.Close()
		return fmt.Errorf("welink: CreateDataChannel: %w", err)
	}

	s.mu.Lock()
	s.pc = pc
	s.dc = dc
	s.mu.Unlock()

	s.wirePeerCallbacks(pc, dc)

	// Dial signaling WebSocket.
	dialer := websocket.Dialer{
		HandshakeTimeout: 10 * time.Second,
		Proxy:            http.ProxyFromEnvironment,
	}
	wsConn, _, err := dialer.DialContext(ctx, wsURL, nil)
	if err != nil {
		_ = pc.Close()
		s.setError(fmt.Sprintf("signaling dial failed: %v", err))
		return err
	}
	s.mu.Lock()
	s.ws = wsConn
	s.mu.Unlock()

	// Step 1: Send proxy gsUrl + optional auth/verify.
	if gsURL != "" {
		initMsg := map[string]any{"gsUrl": gsURL}
		if s.cfg.Auth != "" {
			initMsg["auth"] = s.cfg.Auth
		}
		if s.cfg.Verify != "" {
			initMsg["verify"] = s.cfg.Verify
		}
		if err := wsConn.WriteJSON(initMsg); err != nil {
			s.setError(fmt.Sprintf("write gsUrl failed: %v", err))
			_ = s.Close()
			return err
		}
	}

	// Step 2: Create SDP Offer, set unmodified local description (JSEP), wait for ICE gathering,
	// then munge Opus stereo=1 on the wire SDP sent over signaling WS.
	offer, err := pc.CreateOffer(nil)
	if err != nil {
		s.setError(fmt.Sprintf("CreateOffer: %v", err))
		_ = s.Close()
		return err
	}
	gatherComplete := webrtc.GatheringCompletePromise(pc)
	if err := pc.SetLocalDescription(offer); err != nil {
		s.setError(fmt.Sprintf("SetLocalDescription: %v", err))
		_ = s.Close()
		return err
	}
	select {
	case <-gatherComplete:
	case <-time.After(1500 * time.Millisecond):
	case <-ctx.Done():
		_ = s.Close()
		return ctx.Err()
	}

	localDesc := pc.LocalDescription()
	if localDesc == nil {
		localDesc = &offer
	}
	sdpOut := MungeOfferOpusStereo(localDesc.SDP)
	offerPayload := map[string]any{
		"type": "offer",
		"sdp":  sdpOut,
	}
	if err := wsConn.WriteJSON(offerPayload); err != nil {
		s.setError(fmt.Sprintf("write offer failed: %v", err))
		_ = s.Close()
		return err
	}

	// Spawn signaling reader loop in background so Start returns promptly once signaling handshake begins.
	s.wg.Add(1)
	go s.signalingLoop(wsConn, pc)
	return nil
}

func (s *Session) wirePeerCallbacks(pc *webrtc.PeerConnection, dc *webrtc.DataChannel) {
	pc.OnConnectionStateChange(func(st webrtc.PeerConnectionState) {
		switch st {
		case webrtc.PeerConnectionStateConnected:
			s.mu.Lock()
			if s.state == session.StateConnecting {
				s.state = session.StateStreaming
			}
			s.mu.Unlock()
		case webrtc.PeerConnectionStateFailed:
			s.setError("webrtc peer connection failed")
		case webrtc.PeerConnectionStateClosed, webrtc.PeerConnectionStateDisconnected:
			s.markEnded("webrtc disconnected")
		}
	})

	pc.OnTrack(func(track *webrtc.TrackRemote, _ *webrtc.RTPReceiver) {
		switch track.Kind() {
		case webrtc.RTPCodecTypeVideo:
			s.wg.Add(1)
			go s.readVideoTrack(pc, track)
		case webrtc.RTPCodecTypeAudio:
			if s.audioDec != nil {
				s.wg.Add(1)
				go s.readAudioTrack(track)
			} else {
				// Drain packets silently if audio is disabled.
				s.wg.Add(1)
				go func() {
					defer s.wg.Done()
					buf := make([]byte, 1500)
					for {
						if _, _, err := track.Read(buf); err != nil {
							return
						}
					}
				}()
			}
		}
	})

	dc.OnOpen(func() {
		s.dcOpen.Store(true)
		s.wg.Add(1)
		go s.readyLoop(dc)
	})

	dc.OnClose(func() {
		s.dcOpen.Store(false)
	})

	dc.OnMessage(func(msg webrtc.DataChannelMessage) {
		s.handleDataChannelMessage(dc, msg)
	})
}

func (s *Session) signalingLoop(wsConn *websocket.Conn, pc *webrtc.PeerConnection) {
	defer s.wg.Done()
	for {
		_, raw, err := wsConn.ReadMessage()
		if err != nil {
			select {
			case <-s.stopCh:
			default:
				// Signaling WS can close normally after WebRTC is established; only record error if not yet streaming.
				s.mu.Lock()
				if s.state == session.StateConnecting {
					s.lastError = fmt.Sprintf("signaling closed: %v", err)
				}
				s.mu.Unlock()
			}
			return
		}

		var env map[string]any
		if err := json.Unmarshal(raw, &env); err != nil {
			continue
		}

		// Handle answer wrapped in {"code":0,"answer":{"type":"answer","sdp":"..."}} OR flat {"type":"answer","sdp":"..."}
		answerSDP := ""
		if ansObj, ok := env["answer"].(map[string]any); ok {
			if sdpStr, ok := ansObj["sdp"].(string); ok {
				answerSDP = sdpStr
			}
		} else if t, _ := env["type"].(string); t == "answer" {
			if sdpStr, ok := env["sdp"].(string); ok {
				answerSDP = sdpStr
			}
		}
		if answerSDP != "" {
			if s.cfg.GSIP != "" && s.cfg.WebRTCPort > 0 {
				answerSDP = RewriteAnswerCandidates(answerSDP, s.cfg.GSIP, s.cfg.WebRTCPort)
			}
			if err := pc.SetRemoteDescription(webrtc.SessionDescription{
				Type: webrtc.SDPTypeAnswer,
				SDP:  answerSDP,
			}); err != nil {
				s.setError(fmt.Sprintf("SetRemoteDescription: %v", err))
				return
			}
			continue
		}

		// Handle optional trickle ICE candidate messages.
		if candStr, ok := env["candidate"].(string); ok && candStr != "" {
			_ = pc.AddICECandidate(webrtc.ICECandidateInit{Candidate: candStr})
		} else if candObj, ok := env["candidate"].(map[string]any); ok {
			if c, ok := candObj["candidate"].(string); ok && c != "" {
				_ = pc.AddICECandidate(webrtc.ICECandidateInit{Candidate: c})
			}
		}
	}
}

func (s *Session) readVideoTrack(pc *webrtc.PeerConnection, track *webrtc.TrackRemote) {
	defer s.wg.Done()
	// Send periodic PLI until first frame decodes so keyframe arrives rapidly.
	pliDone := make(chan struct{})
	go func() {
		ticker := time.NewTicker(1 * time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-pliDone:
				return
			case <-s.stopCh:
				return
			case <-ticker.C:
				_, _, seq, _, _ := s.frames.Stats()
				if seq > 0 {
					return
				}
				_ = pc.WriteRTCP([]rtcp.Packet{
					&rtcp.PictureLossIndication{MediaSSRC: uint32(track.SSRC())},
				})
			}
		}
	}()
	defer close(pliDone)

	for {
		pkt, _, err := track.ReadRTP()
		if err != nil {
			return
		}
		n, err := s.videoDec.ProcessRTP(pkt)
		if err == nil && n > 0 {
			s.mu.Lock()
			if s.state == session.StateConnecting {
				s.state = session.StateStreaming
			}
			s.mu.Unlock()
		}
	}
}

func (s *Session) readAudioTrack(track *webrtc.TrackRemote) {
	defer s.wg.Done()
	for {
		pkt, _, err := track.ReadRTP()
		if err != nil {
			return
		}
		_ = s.audioDec.ProcessRTP(pkt)
	}
}

func (s *Session) readyLoop(dc *webrtc.DataChannel) {
	defer s.wg.Done()
	sendReady := func() {
		if dc.ReadyState() == webrtc.DataChannelStateOpen {
			_ = dc.SendText("READY")
		}
	}
	sendReady()

	ticker := time.NewTicker(1 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-s.readyCh:
			return
		case <-s.stopCh:
			return
		case <-ticker.C:
			sendReady()
		}
	}
}

func (s *Session) startHeartbeatLoops(dc *webrtc.DataChannel) {
	s.wg.Add(1)
	go func() {
		defer s.wg.Done()
		hbTicker := time.NewTicker(2 * time.Second)
		kaTicker := time.NewTicker(30 * time.Second)
		defer hbTicker.Stop()
		defer kaTicker.Stop()
		for {
			select {
			case <-s.stopCh:
				return
			case <-hbTicker.C:
				if dc.ReadyState() == webrtc.DataChannelStateOpen {
					hb := NewHeartbeatCmd(time.Now().UnixMilli())
					_ = dc.Send(hb.Marshal())
				}
			case <-kaTicker.C:
				if dc.ReadyState() == webrtc.DataChannelStateOpen {
					ka := NewKeepAliveCtrlMsg()
					_ = dc.Send(ka.Marshal())
				}
			}
		}
	}()
}

func (s *Session) handleDataChannelMessage(dc *webrtc.DataChannel, msg webrtc.DataChannelMessage) {
	if len(msg.Data) == 0 {
		return
	}
	cmd, err := UnmarshalSimpleCmd(msg.Data)
	if err != nil || cmd.Cmd == "" {
		return
	}

	switch cmd.Cmd {
	case "protoVersion":
		s.mu.Lock()
		already := s.protoReady
		s.protoReady = true
		s.mu.Unlock()
		if !already {
			close(s.readyCh)
			chType := NewChannelTypeCmd()
			_ = dc.Send(chType.Marshal())

			sdpInfo := "{}"
			if len(s.cfg.SDPInfo) > 0 {
				raw := strings.TrimSpace(string(s.cfg.SDPInfo))
				if len(raw) >= 2 && raw[0] == '"' {
					var unq string
					if json.Unmarshal(s.cfg.SDPInfo, &unq) == nil {
						sdpInfo = unq
					}
				} else if raw != "null" {
					sdpInfo = raw
				}
			}
			packed := NewPackedDataCmd(sdpInfo, s.cfg.PackedData)
			_ = dc.Send(packed.Marshal())
			s.startHeartbeatLoops(dc)
			s.events.Publish(session.Event{Type: "proto_ready", Payload: cmd.Arg})
		}

	case "OnCursorData":
		mode := strings.TrimSpace(cmd.Arg)
		if mode == "" && len(cmd.Data) > 0 {
			mode = strings.TrimSpace(string(cmd.Data))
		}
		if mode != "" {
			s.mu.Lock()
			s.cursorMode = mode
			s.mu.Unlock()
			s.events.Publish(session.Event{Type: "cursor_mode", Payload: mode})
		}

	case "onGameData":
		payloadStr := string(cmd.Data)
		if payloadStr == "" {
			payloadStr = cmd.Arg
		}
		var decoded map[string]any
		if s.oneSDK != nil {
			reply, handled, dec, err := s.oneSDK.HandleGameData([]byte(payloadStr))
			decoded = dec
			if err == nil && handled && len(reply) > 0 {
				respCmd := SimpleCmd{Cmd: "DataToGame", Data: reply}
				_ = dc.Send(respCmd.Marshal())
			}
		}
		s.events.Publish(session.Event{
			Type:    "game_data",
			Payload: payloadStr,
			Data:    decoded,
		})

	case "onGameDataWithKey":
		payloadStr := string(cmd.Data)
		if payloadStr == "" {
			payloadStr = cmd.Arg1
		}
		s.events.Publish(session.Event{
			Type:    "game_data_with_key",
			Key:     cmd.Arg,
			Payload: payloadStr,
		})

	case "onExitGame", "ExitGame", "KickOut":
		reason := cmd.Arg
		if reason == "" {
			reason = cmd.Cmd
		}
		s.markEnded(reason)
		s.events.Publish(session.Event{Type: "session_ended", Reason: reason, Payload: reason})
	}
}

func (s *Session) sendSimpleCmd(cmd SimpleCmd) error {
	s.mu.Lock()
	dc := s.dc
	closed := s.closed
	s.mu.Unlock()
	if closed {
		return errors.New("welink session closed")
	}
	if dc == nil || dc.ReadyState() != webrtc.DataChannelStateOpen {
		return errors.New("welink data channel not open")
	}
	return dc.Send(cmd.Marshal())
}

// SendGameData sends in-band game RPC payload over DataToGameWithKey (if key != "") or DataToGame.
func (s *Session) SendGameData(_ context.Context, key string, payload string) error {
	if key != "" {
		return s.sendSimpleCmd(SimpleCmd{
			Cmd:  "DataToGameWithKey",
			Arg:  key,
			Data: []byte(payload),
		})
	}
	return s.sendSimpleCmd(SimpleCmd{
		Cmd:  "DataToGame",
		Data: []byte(payload),
	})
}

// SendInput translates unified InputCmd into WeLink InputOPData CtrlMsg packets.
func (s *Session) SendInput(ctx context.Context, cmd input.InputCmd) error {
	op := strings.ToLower(strings.TrimSpace(cmd.Op))
	switch op {
	case "key_down":
		vk, err := input.ResolveVK(cmd.Key, cmd.VK)
		if err != nil {
			return err
		}
		return s.sendKey(int32(vk), StateDown)

	case "key_up":
		vk, err := input.ResolveVK(cmd.Key, cmd.VK)
		if err != nil {
			return err
		}
		return s.sendKey(int32(vk), StateUp)

	case "key_press":
		vk, err := input.ResolveVK(cmd.Key, cmd.VK)
		if err != nil {
			return err
		}
		if err := s.sendKey(int32(vk), StateDown); err != nil {
			return err
		}
		if err := sleepCtx(ctx, holdDuration(cmd.HoldMs, 50)); err != nil {
			return err
		}
		return s.sendKey(int32(vk), StateUp)

	case "release_and_press":
		relVK, err := input.ResolveVK(cmd.ReleaseKey, 0)
		if err != nil {
			return fmt.Errorf("release_key: %w", err)
		}
		pressVK, err := input.ResolveVK(cmd.PressKey, 0)
		if err != nil {
			return fmt.Errorf("press_key: %w", err)
		}
		if err := s.sendKey(int32(relVK), StateUp); err != nil {
			return err
		}
		if err := s.sendKey(int32(pressVK), StateDown); err != nil {
			return err
		}
		if err := sleepCtx(ctx, holdDuration(cmd.HoldMs, 50)); err != nil {
			return err
		}
		return s.sendKey(int32(pressVK), StateUp)

	case "mouse_move":
		x, y := s.normalizeAbsXY(cmd.X, cmd.Y)
		s.mu.Lock()
		s.lastCurX = x
		s.lastCurY = y
		s.mu.Unlock()
		return s.sendSimpleCmd(NewCtrlMsg(OneInputOPData{
			InputOP:    OpMouseMov,
			InputState: StateDefault,
			CursorPos:  &CoordinatePos{X: x, Y: y},
			OPDevice:   DeviceMouse,
		}))

	case "mouse_move_rel":
		return s.sendMouseMoveRel(int(cmd.DX), int(cmd.DY))

	case "mouse_down":
		btn := resolveMouseButton(cmd.Button)
		x, y := s.resolveClickPos(cmd.X, cmd.Y, cmd.HasPos || cmd.X != 0 || cmd.Y != 0)
		return s.sendSimpleCmd(NewCtrlMsg(OneInputOPData{
			InputOP:    btn,
			InputState: StateDown,
			CursorPos:  &CoordinatePos{X: x, Y: y},
			OPDevice:   DeviceMouse,
		}))

	case "mouse_up":
		btn := resolveMouseButton(cmd.Button)
		x, y := s.resolveClickPos(cmd.X, cmd.Y, cmd.HasPos || cmd.X != 0 || cmd.Y != 0)
		return s.sendSimpleCmd(NewCtrlMsg(OneInputOPData{
			InputOP:    btn,
			InputState: StateUp,
			CursorPos:  &CoordinatePos{X: x, Y: y},
			OPDevice:   DeviceMouse,
		}))

	case "mouse_click":
		btn := resolveMouseButton(cmd.Button)
		x, y := s.resolveClickPos(cmd.X, cmd.Y, cmd.HasPos || cmd.X != 0 || cmd.Y != 0)
		if err := s.sendSimpleCmd(NewCtrlMsg(OneInputOPData{
			InputOP:    OpMouseMov,
			InputState: StateDefault,
			CursorPos:  &CoordinatePos{X: x, Y: y},
			OPDevice:   DeviceMouse,
		})); err != nil {
			return err
		}
		if err := s.sendSimpleCmd(NewCtrlMsg(OneInputOPData{
			InputOP:    btn,
			InputState: StateDown,
			CursorPos:  &CoordinatePos{X: x, Y: y},
			OPDevice:   DeviceMouse,
		})); err != nil {
			return err
		}
		if err := sleepCtx(ctx, holdDuration(cmd.HoldMs, 40)); err != nil {
			return err
		}
		return s.sendSimpleCmd(NewCtrlMsg(OneInputOPData{
			InputOP:    btn,
			InputState: StateUp,
			CursorPos:  &CoordinatePos{X: x, Y: y},
			OPDevice:   DeviceMouse,
		}))

	case "mouse_wheel":
		delta := cmd.Delta
		if delta == 0 {
			delta = -120
		}
		ticks := cmd.Ticks
		if ticks <= 0 {
			ticks = 1
		}
		x, y := s.resolveClickPos(cmd.X, cmd.Y, cmd.HasPos || cmd.X != 0 || cmd.Y != 0)
		for i := 0; i < ticks; i++ {
			if err := s.sendSimpleCmd(NewCtrlMsg(OneInputOPData{
				InputOP:    OpMouseWheel,
				InputState: StateDefault,
				Value:      int32(delta),
				CursorPos:  &CoordinatePos{X: x, Y: y},
				OPDevice:   DeviceMouse,
			})); err != nil {
				return err
			}
			if i+1 < ticks {
				if err := sleepCtx(ctx, 15*time.Millisecond); err != nil {
					return err
				}
			}
		}
		return nil

	default:
		return fmt.Errorf("unsupported input op: %q", cmd.Op)
	}
}

func (s *Session) sendKey(vk int32, state int32) error {
	return s.sendSimpleCmd(NewCtrlMsg(OneInputOPData{
		InputOP:    vk,
		InputState: state,
		OPDevice:   DeviceKeyboard,
	}))
}

func (s *Session) sendMouseMoveRel(dx, dy int) error {
	remX, remY := dx, dy
	if remX == 0 && remY == 0 {
		return nil
	}
	for remX != 0 || remY != 0 {
		stepX := clampInt(remX, -127, 127)
		stepY := clampInt(remY, -127, 127)
		remX -= stepX
		remY -= stepY

		s.mu.Lock()
		s.mouseX += int32(stepX)
		s.mouseY += int32(stepY)
		mx, my := s.mouseX, s.mouseY
		cx, cy := s.lastCurX, s.lastCurY
		s.mu.Unlock()

		if err := s.sendSimpleCmd(NewCtrlMsg(OneInputOPData{
			InputOP:    OpMouseMov,
			InputState: StateDefault,
			CursorPos:  &CoordinatePos{X: cx, Y: cy},
			MousePos:   &CoordinatePos{X: mx, Y: my},
			OPDevice:   DeviceMouse,
		})); err != nil {
			return err
		}
	}
	return nil
}

func (s *Session) normalizeAbsXY(x, y float64) (int32, int32) {
	w, h, _, _, _ := s.frames.Stats()
	if w <= 0 {
		w = s.width
	}
	if h <= 0 {
		h = s.height
	}
	if x > 0 && x <= 1.0 && y > 0 && y <= 1.0 {
		x = x * float64(w)
		y = y * float64(h)
	}
	return int32(clampInt(int(x+0.5), 0, w)), int32(clampInt(int(y+0.5), 0, h))
}

func (s *Session) resolveClickPos(x, y float64, explicit bool) (int32, int32) {
	if explicit {
		nx, ny := s.normalizeAbsXY(x, y)
		s.mu.Lock()
		s.lastCurX = nx
		s.lastCurY = ny
		s.mu.Unlock()
		return nx, ny
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.lastCurX, s.lastCurY
}

func resolveMouseButton(btn string) int32 {
	switch strings.ToLower(strings.TrimSpace(btn)) {
	case "right", "r", "2":
		return OpMouseButtonRight
	case "middle", "m", "1":
		return OpMouseButtonMiddle
	case "xbutton1", "x1", "back":
		return OpMouseXButton1
	case "xbutton2", "x2", "forward":
		return OpMouseXButton2
	default:
		return OpMouseButtonLeft
	}
}

func holdDuration(holdMs int, defaultMs int) time.Duration {
	if holdMs <= 0 {
		holdMs = defaultMs
	}
	return time.Duration(holdMs) * time.Millisecond
}

func sleepCtx(ctx context.Context, d time.Duration) error {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-t.C:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func clampInt(v, lo, hi int) int {
	if v < lo {
		return lo
	}
	if v > hi {
		return hi
	}
	return v
}

func (s *Session) setError(msg string) {
	s.mu.Lock()
	if s.state != session.StateEnded {
		s.state = session.StateError
		s.lastError = msg
	}
	s.mu.Unlock()
}

func (s *Session) markEnded(reason string) {
	s.mu.Lock()
	if s.state != session.StateEnded {
		s.state = session.StateEnded
		s.endedReason = reason
	}
	s.mu.Unlock()
}

// Status returns a point-in-time snapshot of session state and media stats.
func (s *Session) Status() session.StatusSnapshot {
	fw, fh, seq, cs, fps := s.frames.Stats()
	if fw == 0 {
		fw = s.width
	}
	if fh == 0 {
		fh = s.height
	}
	audioActive := s.audioDec != nil && s.audioDec.HasSubscribers()

	s.mu.Lock()
	st := session.StatusSnapshot{
		SessionID:   s.id,
		GameID:      s.gameID,
		AccountTag:  s.accountTag,
		Protocol:    "welink",
		State:       s.state,
		Width:       fw,
		Height:      fh,
		FrameSeq:    seq,
		FPS:         fps,
		ColorSpace:  cs,
		AudioActive: audioActive,
		CursorMode:  s.cursorMode,
		LastError:   s.lastError,
		EndedReason: s.endedReason,
	}
	s.mu.Unlock()
	return st
}

func (s *Session) WaitFrame(ctx context.Context, minSeq uint32, strictlyGreater bool) (*session.FrameSnapshot, error) {
	return s.frames.WaitFrame(ctx, minSeq, strictlyGreater)
}

func (s *Session) EncodeJPEG(ctx context.Context, quality int, maxWidth int) ([]byte, *session.FrameSnapshot, error) {
	return s.frames.EncodeJPEG(ctx, quality, maxWidth)
}

func (s *Session) SubscribeAudio() (<-chan session.AudioChunk, func()) {
	if s.audioDec == nil {
		ch := make(chan session.AudioChunk)
		close(ch)
		return ch, func() {}
	}
	return s.audioDec.Subscribe()
}

func (s *Session) SubscribeEvents() (<-chan session.Event, func()) {
	return s.events.Subscribe()
}

// Close gracefully sends SimpleCmd{cmd:"用户主动退出"} and cleans up WebRTC, WS, and C decoders.
func (s *Session) Close() error {
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		return nil
	}
	s.closed = true
	if s.state != session.StateError {
		s.state = session.StateEnded
		if s.endedReason == "" {
			s.endedReason = "closed"
		}
	}
	dc := s.dc
	pc := s.pc
	ws := s.ws
	s.mu.Unlock()

	// Graceful WeLink exit command before tearing down transport.
	if dc != nil && dc.ReadyState() == webrtc.DataChannelStateOpen {
		exitCmd := NewExitGameCmd()
		_ = dc.Send(exitCmd.Marshal())
		time.Sleep(30 * time.Millisecond)
	}

	close(s.stopCh)

	if ws != nil {
		_ = ws.Close()
	}
	if dc != nil {
		_ = dc.Close()
	}
	if pc != nil {
		_ = pc.Close()
	}

	s.wg.Wait()

	s.events.Close()
	s.frames.Close()
	if s.videoDec != nil {
		_ = s.videoDec.Close()
	}
	if s.audioDec != nil {
		_ = s.audioDec.Close()
	}
	return nil
}
