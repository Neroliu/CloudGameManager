package mihoyo

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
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

// Session implements a full native miHoYo Cloud WebRTC session (bgi & m7a).
type Session struct {
	id          string
	gameID      string
	accountTag  string
	width       int
	height      int
	enableAudio bool
	cfg         session.MiHoYoConfig

	frames   *media.FrameBuffer
	videoDec *media.VideoDecoder
	audioDec *media.AudioDecoder
	events   *session.EventHub
	sdkRPC   *SDKRPCResponder

	wsWriteMu  sync.Mutex
	ctlWriteMu sync.Mutex

	mu          sync.Mutex
	pc          *webrtc.PeerConnection
	dc          *webrtc.DataChannel
	ws          *websocket.Conn
	ctlWS       *websocket.Conn
	sessionID   string
	state       string
	cursorMode  string
	lastError   string
	endedReason string
	lastNormX   float64
	lastNormY   float64
	rmqSeq      uint64
	hbSeq       uint32
	closed      bool

	stopCh chan struct{}
	wg     sync.WaitGroup
	dcOpen atomic.Bool
}

// NewSession constructs a miHoYo Cloud session (call Start to connect).
func NewSession(id string, req session.CreateRequest) (*Session, error) {
	if req.MiHoYo == nil {
		return nil, errors.New("mihoyo config is required")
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
		cfg:         *req.MiHoYo,
		frames:      fb,
		videoDec:    vdec,
		audioDec:    adec,
		events:      session.NewEventHub(64),
		sdkRPC:      NewSDKRPCResponder(req.MiHoYo.ComboLoginResult, req.MiHoYo.AutoAcceptAgreement),
		state:       session.StateConnecting,
		cursorMode:  "show",
		lastNormX:   0.5,
		lastNormY:   0.5,
		stopCh:      make(chan struct{}),
	}, nil
}

func (s *Session) ID() string       { return s.id }
func (s *Session) Protocol() string { return "mihoyo" }

// Start connects to miHoYo's signaling WS, sends client hello + StartGameReq, and negotiates server-initiated WebRTC Offer -> Answer.
func (s *Session) Start(ctx context.Context) error {
	wsURL := strings.TrimSpace(s.cfg.WSURL)
	if wsURL == "" {
		return errors.New("mihoyo: ws_url is required")
	}

	me := &webrtc.MediaEngine{}
	if err := me.RegisterDefaultCodecs(); err != nil {
		return fmt.Errorf("mihoyo: register codecs: %w", err)
	}
	api := webrtc.NewAPI(webrtc.WithMediaEngine(me))
	pc, err := api.NewPeerConnection(webrtc.Configuration{})
	if err != nil {
		return fmt.Errorf("mihoyo: NewPeerConnection: %w", err)
	}

	s.mu.Lock()
	s.pc = pc
	s.mu.Unlock()
	s.wirePeerCallbacks(pc)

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

	// Step 1: Send type=3 client hello.
	hello := []byte(`{"client_type":"web","type":"client hello"}`)
	if err := s.writeWSFrame(WSTypeHandshake, hello); err != nil {
		s.setError(fmt.Sprintf("write client hello failed: %v", err))
		_ = s.Close()
		return err
	}

	// Step 2: Send type=2 StartGameReq (CmdId=20001).
	startReq := &StartGameReq{
		GameToken: s.cfg.GameToken,
		SID:       s.cfg.SID,
		PodID:     s.cfg.PodID,
	}
	pkt := &Packet{CmdID: CmdStartGameReq, Msg: startReq.Marshal()}
	if err := s.writeWSFrame(WSTypeProxy, pkt.Marshal()); err != nil {
		s.setError(fmt.Sprintf("write StartGameReq failed: %v", err))
		_ = s.Close()
		return err
	}

	// Start signaling read loop, 10s WS keepalive loop, and 1s Heartbeat=20029 loop.
	s.wg.Add(3)
	go s.signalingLoop(wsConn, pc)
	go s.wsKeepaliveLoop()
	go s.heartbeatLoop()
	return nil
}

func (s *Session) writeWSFrame(msgType uint32, payload []byte) error {
	s.mu.Lock()
	ws := s.ws
	closed := s.closed
	s.mu.Unlock()
	if closed || ws == nil {
		return errors.New("mihoyo signaling ws closed")
	}
	frame := MarshalWSFrame(msgType, payload)
	s.wsWriteMu.Lock()
	defer s.wsWriteMu.Unlock()
	return ws.WriteMessage(websocket.BinaryMessage, frame)
}

func (s *Session) wirePeerCallbacks(pc *webrtc.PeerConnection) {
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

	// miHoYo server initiates DataChannel; bind any incoming DataChannel.
	pc.OnDataChannel(func(dc *webrtc.DataChannel) {
		s.mu.Lock()
		s.dc = dc
		s.mu.Unlock()

		dc.OnOpen(func() {
			s.dcOpen.Store(true)
			s.events.Publish(session.Event{Type: "datachannel_open", Payload: dc.Label()})
		})
		dc.OnClose(func() {
			s.dcOpen.Store(false)
		})
		dc.OnMessage(func(msg webrtc.DataChannelMessage) {
			if len(msg.Data) >= PacketMinSize && msg.Data[0] == PacketHeadMagic0 && msg.Data[1] == PacketHeadMagic1 {
				if pkt, err := UnmarshalPacket(msg.Data); err == nil {
					s.handleProxyPacket(pkt)
				}
			}
		})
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
				s.mu.Lock()
				if s.state == session.StateConnecting {
					s.lastError = fmt.Sprintf("signaling closed: %v", err)
				}
				s.mu.Unlock()
			}
			return
		}

		msgType, payload, err := UnmarshalWSFrame(raw)
		if err != nil {
			continue
		}

		switch msgType {
		case WSTypeHandshake:
			var hs map[string]any
			if err := json.Unmarshal(payload, &hs); err == nil {
				if sid, ok := hs["session_id"].(string); ok && sid != "" {
					s.mu.Lock()
					s.sessionID = sid
					s.mu.Unlock()
					if s.cfg.ControlChannelURL != "" {
						s.dialControlChannel(sid)
					}
				}
			}

		case WSTypeWebRTC:
			s.handleWebRTCSignaling(pc, payload)

		case WSTypeProxy:
			pkt, err := UnmarshalPacket(payload)
			if err == nil {
				s.handleProxyPacket(pkt)
			}

		case WSTypeKeepalive:
			// Server keepalive ack; no action needed.
		}
	}
}

func (s *Session) handleWebRTCSignaling(pc *webrtc.PeerConnection, payload []byte) {
	var msg map[string]any
	if err := json.Unmarshal(payload, &msg); err != nil {
		return
	}

	msgType, _ := msg["type"].(string)
	// Handle server-initiated SDP Offer
	if msgType == "offer" || msg["offer"] != nil {
		sdpStr, _ := msg["sdp"].(string)
		if sdpStr == "" {
			if obj, ok := msg["offer"].(map[string]any); ok {
				sdpStr, _ = obj["sdp"].(string)
			}
		}
		if sdpStr == "" {
			return
		}
		if s.cfg.GameSvrAddr != "" && s.cfg.RTCUDPPort > 0 {
			sdpStr = RewriteSDPCandidates(sdpStr, s.cfg.GameSvrAddr, s.cfg.RTCUDPPort)
		}
		if err := pc.SetRemoteDescription(webrtc.SessionDescription{
			Type: webrtc.SDPTypeOffer,
			SDP:  sdpStr,
		}); err != nil {
			s.setError(fmt.Sprintf("SetRemoteDescription(offer): %v", err))
			return
		}
		ans, err := pc.CreateAnswer(nil)
		if err != nil {
			s.setError(fmt.Sprintf("CreateAnswer: %v", err))
			return
		}
		gatherDone := webrtc.GatheringCompletePromise(pc)
		if err := pc.SetLocalDescription(ans); err != nil {
			s.setError(fmt.Sprintf("SetLocalDescription(answer): %v", err))
			return
		}
		select {
		case <-gatherDone:
		case <-time.After(1500 * time.Millisecond):
		case <-s.stopCh:
			return
		}
		local := pc.LocalDescription()
		if local == nil {
			local = &ans
		}
		ansBytes, _ := json.Marshal(map[string]any{
			"type": "answer",
			"sdp":  MungeAnswerSDP(local.SDP),
		})
		_ = s.writeWSFrame(WSTypeWebRTC, ansBytes)
		return
	}

	// Handle trickle ICE candidates (single "candidate" or array "candidates")
	addCand := func(c string) {
		if c == "" {
			return
		}
		if s.cfg.GameSvrAddr != "" && s.cfg.RTCUDPPort > 0 {
			c = RewriteCandidate(c, s.cfg.GameSvrAddr, s.cfg.RTCUDPPort)
		}
		_ = pc.AddICECandidate(webrtc.ICECandidateInit{Candidate: c})
	}
	if cStr, ok := msg["candidate"].(string); ok {
		addCand(cStr)
	} else if cObj, ok := msg["candidate"].(map[string]any); ok {
		if cStr, ok := cObj["candidate"].(string); ok {
			addCand(cStr)
		}
	}
	if cands, ok := msg["candidates"].([]any); ok {
		for _, item := range cands {
			switch v := item.(type) {
			case string:
				addCand(v)
			case map[string]any:
				if cStr, ok := v["candidate"].(string); ok {
					addCand(cStr)
				}
			}
		}
	}
}

func (s *Session) handleProxyPacket(pkt Packet) {
	switch pkt.CmdID {
	case CmdStartGameRsp:
		rsp, err := UnmarshalStartGameRsp(pkt.Msg)
		if err == nil {
			if rsp.Retcode != 0 {
				s.setError(fmt.Sprintf("StartGameRsp retcode=%d msg=%s", rsp.Retcode, rsp.Msg))
			} else {
				s.events.Publish(session.Event{Type: "start_game_rsp", Payload: rsp.Msg})
				if (rsp.WebControlChannelType == 1 || rsp.WebControlChannelType == 2) && s.cfg.ControlChannelURL != "" {
					s.mu.Lock()
					sid := s.sessionID
					s.mu.Unlock()
					s.dialControlChannel(sid)
				}
			}
		}

	case CmdRtcNotPlayingTips:
		// Auto-reply RtcKeepPlaying (20015) immediately so idle timeout never triggers!
		kp := &RtcKeepPlaying{GameToken: s.cfg.GameToken}
		replyPkt := &Packet{CmdID: CmdRtcKeepPlaying, Msg: kp.Marshal()}
		_ = s.writeWSFrame(WSTypeProxy, replyPkt.Marshal())
		s.events.Publish(session.Event{Type: "keep_playing_ack"})

	case CmdReliableMessageQueueData:
		rmq, err := UnmarshalRMQData(pkt.Msg)
		if err != nil || rmq.SdkData == nil {
			return
		}
		name := rmq.SdkData.Name
		dataStr := string(rmq.SdkData.Data)
		var method string
		if name == "SDK" && s.sdkRPC != nil {
			replyJSON, handled, m, err := s.sdkRPC.HandleSDKMessage(rmq.SdkData.Data)
			method = m
			if err == nil && handled && len(replyJSON) > 0 {
				_ = s.sendRMQData("SDK", replyJSON, rmq.Seq)
			}
		}
		s.events.Publish(session.Event{
			Type:    "game_data",
			Key:     name,
			Payload: dataStr,
			Data:    map[string]any{"method": method, "seq": rmq.Seq},
		})
	}
}

func (s *Session) dialControlChannel(sessionID string) {
	s.mu.Lock()
	if s.closed || s.ctlWS != nil || s.cfg.ControlChannelURL == "" {
		s.mu.Unlock()
		return
	}
	rawURL := s.cfg.ControlChannelURL
	s.mu.Unlock()

	target := rawURL
	if sessionID != "" {
		if u, err := url.Parse(rawURL); err == nil {
			q := u.Query()
			if q.Get("sessionId") == "" {
				q.Set("sessionId", sessionID)
				u.RawQuery = q.Encode()
				target = u.String()
			}
		}
	}

	dialer := websocket.Dialer{
		HandshakeTimeout: 5 * time.Second,
		Proxy:            http.ProxyFromEnvironment,
	}
	conn, _, err := dialer.Dial(target, nil)
	if err != nil {
		// Fall back cleanly to rtcDataChannel.
		return
	}

	s.mu.Lock()
	if s.closed || s.ctlWS != nil {
		s.mu.Unlock()
		_ = conn.Close()
		return
	}
	s.ctlWS = conn
	s.mu.Unlock()

	s.wg.Add(1)
	go func() {
		defer s.wg.Done()
		for {
			_, _, err := conn.ReadMessage()
			if err != nil {
				s.mu.Lock()
				if s.ctlWS == conn {
					s.ctlWS = nil
				}
				s.mu.Unlock()
				return
			}
		}
	}()
}

func (s *Session) wsKeepaliveLoop() {
	defer s.wg.Done()
	ticker := time.NewTicker(10 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-s.stopCh:
			return
		case <-ticker.C:
			_ = s.writeWSFrame(WSTypeKeepalive, nil)
		}
	}
}

func (s *Session) heartbeatLoop() {
	defer s.wg.Done()
	ticker := time.NewTicker(1 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-s.stopCh:
			return
		case <-ticker.C:
			s.mu.Lock()
			s.hbSeq++
			seq := s.hbSeq
			dc := s.dc
			s.mu.Unlock()
			hb := &Heartbeat{SendTime: time.Now().UnixMilli(), Seq: seq}
			pkt := &Packet{CmdID: CmdHeartbeat, Msg: hb.Marshal()}
			if dc != nil && dc.ReadyState() == webrtc.DataChannelStateOpen {
				_ = dc.Send(pkt.Marshal())
			}
		}
	}
}

func (s *Session) readVideoTrack(pc *webrtc.PeerConnection, track *webrtc.TrackRemote) {
	defer s.wg.Done()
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

func (s *Session) sendRMQData(name string, data []byte, ack uint64) error {
	if name == "" {
		name = "SDK"
	}
	s.mu.Lock()
	s.rmqSeq++
	seq := s.rmqSeq
	s.mu.Unlock()

	rmq := &ReliableMessageQueueData{
		Seq: seq,
		Ack: ack,
		SdkData: &SdkGameData{
			Name: name,
			Data: data,
		},
	}
	pkt := &Packet{CmdID: CmdReliableMessageQueueData, Msg: rmq.Marshal()}
	return s.writeWSFrame(WSTypeProxy, pkt.Marshal())
}

// SendGameData sends an in-band RMQ 1900 SdkGameData payload over WS proxy type=2.
func (s *Session) SendGameData(_ context.Context, key string, payload string) error {
	return s.sendRMQData(key, []byte(payload), 0)
}

func (s *Session) sendInputPacket(msg *RtcDataChannel) error {
	pktBytes := (&Packet{
		CmdID: CmdRtcDataChannel,
		Msg:   msg.Marshal(),
	}).Marshal()

	s.mu.Lock()
	closed := s.closed
	ctlWS := s.ctlWS
	dc := s.dc
	s.mu.Unlock()
	if closed {
		return errors.New("mihoyo session closed")
	}

	// Prefer optional GameControlChannel WSS (0x01 prefix + Packet) when connected; fall back to rtcDataChannel.
	if ctlWS != nil {
		framed := make([]byte, 1+len(pktBytes))
		framed[0] = 0x01
		copy(framed[1:], pktBytes)
		s.ctlWriteMu.Lock()
		err := ctlWS.WriteMessage(websocket.BinaryMessage, framed)
		s.ctlWriteMu.Unlock()
		if err == nil {
			return nil
		}
	}

	if dc == nil || dc.ReadyState() != webrtc.DataChannelStateOpen {
		return errors.New("mihoyo input data channel not open")
	}
	return dc.Send(pktBytes)
}

// SendInput translates unified InputCmd into miHoYo CmdId=20010 RtcDataChannel packets.
func (s *Session) SendInput(ctx context.Context, cmd input.InputCmd) error {
	op := strings.ToLower(strings.TrimSpace(cmd.Op))
	nowMs := time.Now().UnixMilli()

	switch op {
	case "key_down":
		vk, err := input.ResolveVK(cmd.Key, cmd.VK)
		if err != nil {
			return err
		}
		return s.sendKey(uint32(vk), DataTypeKeyboardDown, nowMs)

	case "key_up":
		vk, err := input.ResolveVK(cmd.Key, cmd.VK)
		if err != nil {
			return err
		}
		return s.sendKey(uint32(vk), DataTypeKeyboardUp, nowMs)

	case "key_press":
		vk, err := input.ResolveVK(cmd.Key, cmd.VK)
		if err != nil {
			return err
		}
		if err := s.sendKey(uint32(vk), DataTypeKeyboardDown, nowMs); err != nil {
			return err
		}
		if err := sleepCtx(ctx, holdDuration(cmd.HoldMs, 50)); err != nil {
			return err
		}
		return s.sendKey(uint32(vk), DataTypeKeyboardUp, time.Now().UnixMilli())

	case "release_and_press":
		relVK, err := input.ResolveVK(cmd.ReleaseKey, 0)
		if err != nil {
			return fmt.Errorf("release_key: %w", err)
		}
		pressVK, err := input.ResolveVK(cmd.PressKey, 0)
		if err != nil {
			return fmt.Errorf("press_key: %w", err)
		}
		if err := s.sendKey(uint32(relVK), DataTypeKeyboardUp, nowMs); err != nil {
			return err
		}
		if err := s.sendKey(uint32(pressVK), DataTypeKeyboardDown, nowMs); err != nil {
			return err
		}
		if err := sleepCtx(ctx, holdDuration(cmd.HoldMs, 50)); err != nil {
			return err
		}
		return s.sendKey(uint32(pressVK), DataTypeKeyboardUp, time.Now().UnixMilli())

	case "mouse_move":
		nx, ny := s.normalizeCoords(cmd.X, cmd.Y)
		s.mu.Lock()
		s.lastNormX = nx
		s.lastNormY = ny
		s.mu.Unlock()
		return s.sendInputPacket(&RtcDataChannel{
			Type: DataTypeMouseMove,
			Mouse: &RtcMouse{
				CursorX:        nx,
				CursorY:        ny,
				RttTraceSendMs: nowMs,
			},
		})

	case "mouse_move_rel":
		s.mu.Lock()
		nx, ny := s.lastNormX, s.lastNormY
		s.mu.Unlock()
		return s.sendInputPacket(&RtcDataChannel{
			Type: DataTypeMouseMove,
			Mouse: &RtcMouse{
				CursorX:         nx,
				CursorY:         ny,
				CursorRelativeX: cmd.DX,
				CursorRelativeY: cmd.DY,
				RttTraceSendMs:  nowMs,
			},
		})

	case "mouse_down":
		downType, _, btnType := resolveMouseTypes(cmd.Button)
		nx, ny := s.resolveClickCoords(cmd.X, cmd.Y, cmd.HasPos || cmd.X != 0 || cmd.Y != 0)
		return s.sendInputPacket(&RtcDataChannel{
			Type: downType,
			Mouse: &RtcMouse{
				CursorX:        nx,
				CursorY:        ny,
				RttTraceSendMs: nowMs,
				ButtonType:     btnType,
			},
		})

	case "mouse_up":
		_, upType, btnType := resolveMouseTypes(cmd.Button)
		nx, ny := s.resolveClickCoords(cmd.X, cmd.Y, cmd.HasPos || cmd.X != 0 || cmd.Y != 0)
		return s.sendInputPacket(&RtcDataChannel{
			Type: upType,
			Mouse: &RtcMouse{
				CursorX:        nx,
				CursorY:        ny,
				RttTraceSendMs: nowMs,
				ButtonType:     btnType,
			},
		})

	case "mouse_click":
		downType, upType, btnType := resolveMouseTypes(cmd.Button)
		nx, ny := s.resolveClickCoords(cmd.X, cmd.Y, cmd.HasPos || cmd.X != 0 || cmd.Y != 0)
		if err := s.sendInputPacket(&RtcDataChannel{
			Type: DataTypeMouseMove,
			Mouse: &RtcMouse{
				CursorX:        nx,
				CursorY:        ny,
				RttTraceSendMs: nowMs,
			},
		}); err != nil {
			return err
		}
		if err := s.sendInputPacket(&RtcDataChannel{
			Type: downType,
			Mouse: &RtcMouse{
				CursorX:        nx,
				CursorY:        ny,
				RttTraceSendMs: nowMs,
				ButtonType:     btnType,
			},
		}); err != nil {
			return err
		}
		if err := sleepCtx(ctx, holdDuration(cmd.HoldMs, 40)); err != nil {
			return err
		}
		return s.sendInputPacket(&RtcDataChannel{
			Type: upType,
			Mouse: &RtcMouse{
				CursorX:        nx,
				CursorY:        ny,
				RttTraceSendMs: time.Now().UnixMilli(),
				ButtonType:     btnType,
			},
		})

	case "mouse_wheel":
		delta := cmd.Delta
		if delta == 0 {
			delta = -120
		}
		ticks := cmd.Ticks
		if ticks <= 0 {
			ticks = 1
		}
		nx, ny := s.resolveClickCoords(cmd.X, cmd.Y, cmd.HasPos || cmd.X != 0 || cmd.Y != 0)
		for i := 0; i < ticks; i++ {
			if err := s.sendInputPacket(&RtcDataChannel{
				Type: DataTypeMouseZDelta,
				Mouse: &RtcMouse{
					CursorX:        nx,
					CursorY:        ny,
					CursorZDelta:   float64(delta),
					RttTraceSendMs: time.Now().UnixMilli(),
				},
			}); err != nil {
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

func (s *Session) sendKey(vk uint32, dt uint32, nowMs int64) error {
	// miHoYo web SDK sends [16, 160] for LeftShift (and [16, 161] for RightShift).
	if vk == 160 || vk == 161 {
		_ = s.sendInputPacket(&RtcDataChannel{
			Type: dt,
			Keyboard: &RtcKeyboard{
				KeyCode:        16,
				RttTraceSendMs: nowMs,
			},
		})
	}
	return s.sendInputPacket(&RtcDataChannel{
		Type: dt,
		Keyboard: &RtcKeyboard{
			KeyCode:        vk,
			RttTraceSendMs: nowMs,
		},
	})
}

func (s *Session) normalizeCoords(x, y float64) (float64, float64) {
	w, h, _, _, _ := s.frames.Stats()
	if w <= 0 {
		w = s.width
	}
	if h <= 0 {
		h = s.height
	}
	nx := x
	ny := y
	if x > 1.0 || y > 1.0 {
		if w > 0 {
			nx = x / float64(w)
		}
		if h > 0 {
			ny = y / float64(h)
		}
	}
	return clampFloat(nx, 0.0, 1.0), clampFloat(ny, 0.0, 1.0)
}

func (s *Session) resolveClickCoords(x, y float64, explicit bool) (float64, float64) {
	if explicit {
		nx, ny := s.normalizeCoords(x, y)
		s.mu.Lock()
		s.lastNormX = nx
		s.lastNormY = ny
		s.mu.Unlock()
		return nx, ny
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.lastNormX, s.lastNormY
}

func resolveMouseTypes(btn string) (down uint32, up uint32, btnType uint32) {
	switch strings.ToLower(strings.TrimSpace(btn)) {
	case "right", "r", "2":
		return DataTypeMouseRButtonDown, DataTypeMouseRButtonUp, 2
	case "middle", "m", "1":
		return DataTypeMouseMButtonDown, DataTypeMouseMButtonUp, 1
	default:
		return DataTypeMouseLButtonDown, DataTypeMouseLButtonUp, 0
	}
}

func clampFloat(v, lo, hi float64) float64 {
	if v < lo {
		return lo
	}
	if v > hi {
		return hi
	}
	return v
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

// Status returns a snapshot of current miHoYo session state and media metrics.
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
		Protocol:    "mihoyo",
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

// Close gracefully sends StopGameReq (CmdId=20004) before closing WebRTC, WS, and C decoders.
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
	ws := s.ws
	ctlWS := s.ctlWS
	dc := s.dc
	pc := s.pc
	gameToken := s.cfg.GameToken
	s.mu.Unlock()

	// Graceful StopGameReq (CmdId=20004) before tearing down WS.
	if ws != nil {
		stopReq := &StopGameReq{GameToken: gameToken, Reason: 1}
		pkt := &Packet{CmdID: CmdStopGameReq, Msg: stopReq.Marshal()}
		frame := MarshalWSFrame(WSTypeProxy, pkt.Marshal())
		s.wsWriteMu.Lock()
		_ = ws.WriteMessage(websocket.BinaryMessage, frame)
		s.wsWriteMu.Unlock()
		time.Sleep(30 * time.Millisecond)
	}

	close(s.stopCh)

	if ctlWS != nil {
		_ = ctlWS.Close()
	}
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
