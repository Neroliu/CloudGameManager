package mihoyo

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"net/url"
	"sort"
	"strconv"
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

type rmqChunkBuffer struct {
	seqCnt   uint32
	totalLen uint32
	parts    map[uint32][]byte
}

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

	mu                    sync.Mutex
	pc                    *webrtc.PeerConnection
	dc                    *webrtc.DataChannel
	ws                    *websocket.Conn
	ctlWS                 *websocket.Conn
	ctlReady              bool
	ctlLastPong           time.Time
	sessionIDStr          string
	sessionIDNum          uint32
	webControlChannelType int32
	state                 string
	cursorMode            string
	lastError             string
	endedReason           string
	lastNormX             float64
	lastNormY             float64
	rmqMsgID              uint32
	rmqChunks             map[uint32]*rmqChunkBuffer
	hbSeq                 int64
	startRspReceived      bool
	closed                bool

	startRspCh chan error
	stopCh     chan struct{}
	wg         sync.WaitGroup
	dcOpen     atomic.Bool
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
		sdkRPC:      NewSDKRPCResponderFromConfig(req.MiHoYo),
		state:       session.StateConnecting,
		cursorMode:  "show",
		lastNormX:   0.5,
		lastNormY:   0.5,
		rmqChunks:   make(map[uint32]*rmqChunkBuffer),
		startRspCh:  make(chan error, 1),
		stopCh:      make(chan struct{}),
	}, nil
}

func (s *Session) ID() string       { return s.id }
func (s *Session) Protocol() string { return "mihoyo" }

// Start connects to miHoYo's signaling WS, sends StartGameReq (20001) FIRST, waits for StartGameRsp (20002)
// with retcode == 0, and ONLY THEN sends "client hello" (WSTypeHandshake=3) to trigger server-initiated WebRTC Offer.
func (s *Session) Start(ctx context.Context) error {
	wsURL := strings.TrimSpace(s.cfg.WSURL)
	if wsURL == "" {
		return errors.New("mihoyo: ws_url is required")
	}

	// Configure pion MediaEngine with ONLY the codecs cgm-webrtc can decode (H.264 + Opus).
	me := &webrtc.MediaEngine{}
	if err := media.RegisterSupportedCodecs(me); err != nil {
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
	log.Printf("[mihoyo:%s] ws connected url=%s", s.id, redactURL(wsURL))

	// Step 1: Send type=2 StartGameReq (CmdId=20001) FIRST (matching live cg-sdk onRtcSignalingConnected).
	sdkVersion := strings.TrimSpace(s.cfg.SDKVersion)
	if sdkVersion == "" {
		sdkVersion = DefaultSDKVersion
	}
	terminalType := s.cfg.TerminalType
	if terminalType == 0 {
		terminalType = DefaultTerminalType
	}
	startReq := &StartGameReq{
		GameToken:       s.cfg.GameToken,
		AID:             s.cfg.AID,
		SDKVersion:      sdkVersion,
		TerminalType:    terminalType,
		OfflineMockInfo: s.cfg.OfflineMockInfo,
		SID:             s.cfg.SID,
		PodID:           s.cfg.PodID,
		HasRTCConnected: false,
		GameConfig:      s.cfg.GameConfig,
	}
	pkt := &Packet{CmdID: CmdStartGameReq, Msg: startReq.Marshal()}
	if err := s.writeWSFrame(WSTypeProxy, pkt.Marshal()); err != nil {
		s.setError(fmt.Sprintf("write StartGameReq failed: %v", err))
		_ = s.Close()
		return err
	}

	// Start signaling read loop so we can receive StartGameRsp (20002).
	s.wg.Add(1)
	go s.signalingLoop(wsConn, pc)

	// Step 2: Wait for StartGameRsp (retcode == 0) before sending "client hello".
	select {
	case err := <-s.startRspCh:
		if err != nil {
			s.setError(err.Error())
			_ = s.Close()
			return err
		}
	case <-ctx.Done():
		err := fmt.Errorf("mihoyo: timed out waiting for StartGameRsp: %w", ctx.Err())
		s.setError(err.Error())
		_ = s.Close()
		return err
	case <-s.stopCh:
		return errors.New("mihoyo: session stopped before StartGameRsp")
	}

	// Start 10s WS KeepAlive loop (empty text frame "") and 1s Heartbeat=20029 loop.
	s.wg.Add(2)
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

func (s *Session) writeWSText(text string) error {
	s.mu.Lock()
	ws := s.ws
	closed := s.closed
	s.mu.Unlock()
	if closed || ws == nil {
		return errors.New("mihoyo signaling ws closed")
	}
	s.wsWriteMu.Lock()
	defer s.wsWriteMu.Unlock()
	return ws.WriteMessage(websocket.TextMessage, []byte(text))
}

func (s *Session) wirePeerCallbacks(pc *webrtc.PeerConnection) {
	pc.OnConnectionStateChange(func(st webrtc.PeerConnectionState) {
		log.Printf("[mihoyo:%s] pc state=%s", s.id, st.String())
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
		codec := track.Codec()
		log.Printf("[mihoyo:%s] onTrack kind=%s mime=%s pt=%d ssrc=%d",
			s.id, track.Kind().String(), codec.MimeType, track.PayloadType(), track.SSRC())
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

func (s *Session) signalStartRsp(err error) {
	select {
	case s.startRspCh <- err:
	default:
	}
}

func (s *Session) signalingLoop(wsConn *websocket.Conn, pc *webrtc.PeerConnection) {
	defer s.wg.Done()
	for {
		msgKind, raw, err := wsConn.ReadMessage()
		if err != nil {
			select {
			case <-s.stopCh:
			default:
				s.mu.Lock()
				if s.state == session.StateConnecting {
					s.lastError = fmt.Sprintf("signaling closed: %v", err)
				}
				gotStart := s.startRspReceived
				s.mu.Unlock()
				if !gotStart {
					s.signalStartRsp(fmt.Errorf("mihoyo: signaling closed before StartGameRsp: %w", err))
				}
			}
			return
		}

		// Empty text frames are keepalive replies/pings; ignore.
		if msgKind == websocket.TextMessage && len(raw) == 0 {
			continue
		}

		msgType, payload, err := UnmarshalWSFrame(raw)
		if err != nil {
			continue
		}

		switch msgType {
		case WSTypeHandshake:
			var hs map[string]any
			if err := json.Unmarshal(payload, &hs); err == nil {
				sidStr, sidNum, ok := parseSessionID(hs["session_id"])
				if ok {
					s.mu.Lock()
					s.sessionIDStr = sidStr
					s.sessionIDNum = sidNum
					gccType := s.webControlChannelType
					s.mu.Unlock()
					if s.cfg.ControlChannelURL != "" && (gccType == 1 || gccType == 2) {
						s.dialControlChannel(sidStr, sidNum)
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

func parseSessionID(v any) (string, uint32, bool) {
	switch tv := v.(type) {
	case float64:
		if tv > 0 {
			n := uint32(tv)
			return strconv.FormatUint(uint64(n), 10), n, true
		}
	case string:
		s := strings.TrimSpace(tv)
		if s == "" {
			return "", 0, false
		}
		if u, err := strconv.ParseUint(s, 10, 32); err == nil {
			return s, uint32(u), true
		}
		return s, 0, true
	}
	return "", 0, false
}

func parseCandidateInit(m map[string]any, fallbackMid string, fallbackMLine *uint16) (webrtc.ICECandidateInit, bool) {
	candStr, _ := m["candidate"].(string)
	if candStr == "" {
		return webrtc.ICECandidateInit{}, false
	}
	init := webrtc.ICECandidateInit{Candidate: candStr}

	mid := fallbackMid
	for _, k := range []string{"sdp-mid", "sdpMid", "sdp_mid"} {
		if s, ok := m[k].(string); ok && s != "" {
			mid = s
			break
		}
	}
	if mid != "" {
		midCopy := mid
		init.SDPMid = &midCopy
	}

	mLine := fallbackMLine
	for _, k := range []string{"sdp-mline-index", "sdpMLineIndex", "sdp_mline_index"} {
		if v, ok := m[k]; ok && v != nil {
			switch tv := v.(type) {
			case float64:
				if tv >= 0 {
					idx := uint16(tv)
					mLine = &idx
				}
			case int:
				if tv >= 0 {
					idx := uint16(tv)
					mLine = &idx
				}
			}
			if mLine != nil {
				break
			}
		}
	}
	if mLine != nil {
		idxCopy := *mLine
		init.SDPMLineIndex = &idxCopy
	}
	return init, true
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
			log.Printf("[mihoyo:%s] sdp offer SetRemoteDescription error: %v", s.id, err)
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
		if err := s.writeWSFrame(WSTypeWebRTC, ansBytes); err != nil {
			log.Printf("[mihoyo:%s] send sdp answer error: %v", s.id, err)
			return
		}
		log.Printf("[mihoyo:%s] sdp offer applied & answer sent", s.id)
		return
	}

	// Extract optional top-level sdp-mid / sdp-mline-index for trickle ICE candidates.
	var (
		topMid   string
		topMLine *uint16
	)
	for _, k := range []string{"sdp-mid", "sdpMid", "sdp_mid"} {
		if v, ok := msg[k].(string); ok && v != "" {
			topMid = v
			break
		}
	}
	for _, k := range []string{"sdp-mline-index", "sdpMLineIndex", "sdp_mline_index"} {
		if v, ok := msg[k]; ok && v != nil {
			if f, ok := v.(float64); ok && f >= 0 {
				idx := uint16(f)
				topMLine = &idx
				break
			}
		}
	}

	addCandInit := func(init webrtc.ICECandidateInit) {
		if init.Candidate == "" {
			return
		}
		if s.cfg.GameSvrAddr != "" && s.cfg.RTCUDPPort > 0 {
			init.Candidate = RewriteCandidate(init.Candidate, s.cfg.GameSvrAddr, s.cfg.RTCUDPPort)
		}
		_ = pc.AddICECandidate(init)
	}

	if init, ok := parseCandidateInit(msg, topMid, topMLine); ok {
		addCandInit(init)
	} else if cObj, ok := msg["candidate"].(map[string]any); ok {
		if init, ok := parseCandidateInit(cObj, topMid, topMLine); ok {
			addCandInit(init)
		}
	}
	if cands, ok := msg["candidates"].([]any); ok {
		for _, item := range cands {
			switch v := item.(type) {
			case string:
				if v != "" {
					init := webrtc.ICECandidateInit{Candidate: v}
					if topMid != "" {
						midCopy := topMid
						init.SDPMid = &midCopy
					}
					if topMLine != nil {
						idxCopy := *topMLine
						init.SDPMLineIndex = &idxCopy
					}
					addCandInit(init)
				}
			case map[string]any:
				if init, ok := parseCandidateInit(v, topMid, topMLine); ok {
					addCandInit(init)
				}
			}
		}
	}
}

func (s *Session) handleProxyPacket(pkt Packet) {
	switch pkt.CmdID {
	case CmdStartGameRsp:
		rsp, err := UnmarshalStartGameRsp(pkt.Msg)
		if err != nil {
			s.signalStartRsp(fmt.Errorf("mihoyo: decode StartGameRsp failed: %w", err))
			return
		}
		s.mu.Lock()
		already := s.startRspReceived
		s.startRspReceived = true
		s.webControlChannelType = rsp.WebControlChannelType()
		s.mu.Unlock()
		log.Printf("[mihoyo:%s] StartGameRsp retcode=%d game_app_id=%d gcc_type=%d",
			s.id, rsp.Retcode, rsp.GameAppID, rsp.WebControlChannelType())

		if rsp.Retcode != 0 {
			errMsg := fmt.Errorf("StartGameRsp retcode=%d game_app_id=%d", rsp.Retcode, rsp.GameAppID)
			s.setError(errMsg.Error())
			s.signalStartRsp(errMsg)
			return
		}

		s.events.Publish(session.Event{
			Type:    "start_game_rsp",
			Payload: strconv.FormatUint(uint64(rsp.GameAppID), 10),
			Data: map[string]any{
				"retcode":                  rsp.Retcode,
				"game_app_id":              rsp.GameAppID,
				"web_control_channel_type": rsp.WebControlChannelType(),
			},
		})

		if !already {
			// ONLY AFTER StartGameRsp(retcode==0) send "client hello" (WSTypeHandshake=3) to start RTC stream!
			hello := []byte(`{"client_type":"web","type":"client hello"}`)
			if err := s.writeWSFrame(WSTypeHandshake, hello); err != nil {
				s.signalStartRsp(fmt.Errorf("write client hello failed: %w", err))
				return
			}
			s.signalStartRsp(nil)
		}

	case CmdRtcNotPlayingTips:
		// Auto-reply RtcKeepPlaying (20015) immediately so idle timeout never triggers!
		kp := &RtcKeepPlaying{GameToken: s.cfg.GameToken}
		replyPkt := &Packet{CmdID: CmdRtcKeepPlaying, Msg: kp.Marshal()}
		_ = s.writeWSFrame(WSTypeProxy, replyPkt.Marshal())
		s.events.Publish(session.Event{Type: "keep_playing_ack"})

	case CmdReliableMessageQueueData:
		rmq, err := UnmarshalRMQData(pkt.Msg)
		if err != nil {
			return
		}
		if rmq.MsgType == RMQMsgTypeAck {
			return
		}
		if rmq.MsgType == RMQMsgTypeNormal || rmq.MsgType == RMQMsgTypeReTransmit || rmq.MsgType == RMQMsgTypeRebuilt {
			// Send ReliableMessageQueueAck immediately (msg_type = 4).
			s.sendRMQAck(rmq.MsgID, rmq.SeqID, rmq.Tag)

			fullData, ready := s.reassembleRMQ(rmq)
			if !ready || len(fullData) == 0 {
				return
			}
			sdk, err := UnmarshalSdkGameData(fullData)
			if err != nil || sdk.Name == "" {
				return
			}
			dataStr := string(sdk.Data)
			var method string
			if sdk.Name == "SDK" && s.sdkRPC != nil {
				replyEnc, handled, m, plain, err := s.sdkRPC.HandleSDKMessage(sdk.Data)
				method = m
				if len(plain) > 0 {
					dataStr = string(plain)
				}
				if err == nil && handled {
					log.Printf("[mihoyo:%s] SDK RPC handled method=%q reply_len=%d", s.id, method, len(replyEnc))
					if len(replyEnc) > 0 {
						_ = s.sendRMQData("SDK", replyEnc)
					}
				}
			}
			s.events.Publish(session.Event{
				Type:    "game_data",
				Key:     sdk.Name,
				Payload: dataStr,
				Data:    map[string]any{"method": method, "msg_id": rmq.MsgID, "seq_id": rmq.SeqID},
			})
		}
	}
}

func (s *Session) sendRMQAck(msgID uint32, seqID uint32, tag string) {
	ackPayload := (&ReliableMessageQueueAck{
		MsgID: msgID,
		SeqID: seqID,
	}).Marshal()
	ackRMQ := &ReliableMessageQueueData{
		MsgID:    msgID,
		MsgType:  RMQMsgTypeAck,
		SeqID:    seqID,
		SeqCnt:   1,
		TotalLen: uint32(len(ackPayload)),
		DataLen:  uint32(len(ackPayload)),
		Data:     ackPayload,
		Tag:      tag,
	}
	pkt := &Packet{CmdID: CmdReliableMessageQueueData, Msg: ackRMQ.Marshal()}
	_ = s.writeWSFrame(WSTypeProxy, pkt.Marshal())
}

func (s *Session) reassembleRMQ(rmq ReliableMessageQueueData) ([]byte, bool) {
	if rmq.SeqCnt <= 1 {
		return rmq.Data, true
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	buf, ok := s.rmqChunks[rmq.MsgID]
	if !ok {
		buf = &rmqChunkBuffer{
			seqCnt:   rmq.SeqCnt,
			totalLen: rmq.TotalLen,
			parts:    make(map[uint32][]byte, rmq.SeqCnt),
		}
		s.rmqChunks[rmq.MsgID] = buf
	}
	buf.parts[rmq.SeqID] = append([]byte(nil), rmq.Data...)
	if uint32(len(buf.parts)) < buf.seqCnt {
		return nil, false
	}

	keys := make([]uint32, 0, len(buf.parts))
	total := 0
	for k, v := range buf.parts {
		keys = append(keys, k)
		total += len(v)
	}
	sort.Slice(keys, func(i, j int) bool { return keys[i] < keys[j] })
	out := make([]byte, 0, total)
	for _, k := range keys {
		out = append(out, buf.parts[k]...)
	}
	delete(s.rmqChunks, rmq.MsgID)
	return out, true
}

func (s *Session) writeControlFrame(isControl bool, pktBytes []byte) error {
	s.mu.Lock()
	conn := s.ctlWS
	closed := s.closed
	s.mu.Unlock()
	if closed || conn == nil {
		return errors.New("mihoyo control channel closed")
	}
	framed := make([]byte, 1+len(pktBytes))
	if isControl {
		framed[0] = 0x00
	} else {
		framed[0] = 0x01
	}
	copy(framed[1:], pktBytes)
	s.ctlWriteMu.Lock()
	defer s.ctlWriteMu.Unlock()
	return conn.WriteMessage(websocket.BinaryMessage, framed)
}

func (s *Session) dialControlChannel(sessionIDStr string, sessionIDNum uint32) {
	s.mu.Lock()
	if s.closed || s.ctlWS != nil || s.cfg.ControlChannelURL == "" {
		s.mu.Unlock()
		return
	}
	rawURL := s.cfg.ControlChannelURL
	s.mu.Unlock()

	target := rawURL
	if sessionIDStr != "" {
		if u, err := url.Parse(rawURL); err == nil {
			q := u.Query()
			if q.Get("sessionId") == "" {
				q.Set("sessionId", sessionIDStr)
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
	s.ctlReady = false
	s.ctlLastPong = time.Now()
	s.mu.Unlock()

	// Send 0x00 + Packet(KcpConnectSync{sessionId}) immediately on connect.
	syncPkt := (&Packet{
		CmdID: CmdKcpConnectSync,
		Msg:   (&KcpSessionMsg{SessionID: sessionIDNum}).Marshal(),
	}).Marshal()
	if err := s.writeControlFrame(true, syncPkt); err != nil {
		s.mu.Lock()
		if s.ctlWS == conn {
			s.ctlWS = nil
		}
		s.mu.Unlock()
		_ = conn.Close()
		return
	}

	ctlDone := make(chan struct{})
	s.wg.Add(1)
	go func() {
		defer s.wg.Done()
		defer close(ctlDone)
		pingStarted := false

		for {
			_, raw, err := conn.ReadMessage()
			if err != nil {
				s.mu.Lock()
				if s.ctlWS == conn {
					s.ctlWS = nil
					s.ctlReady = false
				}
				s.mu.Unlock()
				return
			}
			if len(raw) < 2 {
				continue
			}

			if raw[0] == 0x00 {
				pkt, err := UnmarshalPacket(raw[1:])
				if err != nil {
					continue
				}
				switch pkt.CmdID {
				case CmdKcpConnectSyncAck:
					ackMsg, err := UnmarshalKcpSessionMsg(pkt.Msg)
					if err != nil {
						continue
					}
					ackSID := ackMsg.SessionID
					if ackSID == 0 {
						ackSID = sessionIDNum
					}
					// Complete 3-way handshake with KcpConnectAck (1252).
					ackPkt := (&Packet{
						CmdID: CmdKcpConnectAck,
						Msg:   (&KcpSessionMsg{SessionID: ackSID}).Marshal(),
					}).Marshal()
					_ = s.writeControlFrame(true, ackPkt)

					s.mu.Lock()
					if s.ctlWS == conn {
						s.ctlReady = true
						s.ctlLastPong = time.Now()
					}
					s.mu.Unlock()
					log.Printf("[mihoyo:%s] GameControlChannel KCP handshake complete session_id=%d", s.id, ackSID)

					if !pingStarted {
						pingStarted = true
						s.wg.Add(1)
						go s.controlChannelPingLoop(conn, ackSID, ctlDone)
					}

				case CmdKcpPing:
					pingMsg, err := UnmarshalKcpSessionMsg(pkt.Msg)
					if err != nil {
						continue
					}
					pongSID := pingMsg.SessionID
					if pongSID == 0 {
						pongSID = sessionIDNum
					}
					pongPkt := (&Packet{
						CmdID: CmdKcpPong,
						Msg:   (&KcpSessionMsg{SessionID: pongSID}).Marshal(),
					}).Marshal()
					_ = s.writeControlFrame(true, pongPkt)

				case CmdKcpPong:
					s.mu.Lock()
					s.ctlLastPong = time.Now()
					s.mu.Unlock()
				}
			} else if raw[0] == 0x01 {
				if pkt, err := UnmarshalPacket(raw[1:]); err == nil {
					s.handleProxyPacket(pkt)
				}
			}
		}
	}()
}

func (s *Session) controlChannelPingLoop(conn *websocket.Conn, sessionIDNum uint32, ctlDone <-chan struct{}) {
	defer s.wg.Done()
	ticker := time.NewTicker(2 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-s.stopCh:
			return
		case <-ctlDone:
			return
		case <-ticker.C:
			s.mu.Lock()
			active := s.ctlWS == conn && s.ctlReady
			s.mu.Unlock()
			if !active {
				return
			}
			pingPkt := (&Packet{
				CmdID: CmdKcpPing,
				Msg:   (&KcpSessionMsg{SessionID: sessionIDNum}).Marshal(),
			}).Marshal()
			if err := s.writeControlFrame(true, pingPkt); err != nil {
				return
			}
		}
	}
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
			// Live cg-sdk SignalingChannel KeepAlive sends an empty text frame "".
			_ = s.writeWSText("")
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
			hbID := s.hbSeq
			dc := s.dc
			s.mu.Unlock()
			hb := &Heartbeat{HeartbeatID: hbID, SendTimestamp: time.Now().UnixMilli()}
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

	firstFrameLogged := false
	decodeErrCount := 0
	for {
		pkt, _, err := track.ReadRTP()
		if err != nil {
			return
		}
		n, err := s.videoDec.ProcessRTP(pkt)
		if err != nil {
			if decodeErrCount < 3 {
				decodeErrCount++
				log.Printf("[mihoyo:%s] video decode error (%d/3): %v", s.id, decodeErrCount, err)
			}
			continue
		}
		if n > 0 {
			if !firstFrameLogged {
				firstFrameLogged = true
				fw, fh, _, cs, _ := s.frames.Stats()
				log.Printf("[mihoyo:%s] first video frame decoded %dx%d color_space=%s", s.id, fw, fh, cs)
			}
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

func (s *Session) sendRMQData(name string, data []byte) error {
	if name == "" {
		name = "SDK"
	}
	sdkBytes := (&SdkGameData{
		Name: name,
		Data: data,
	}).Marshal()

	s.mu.Lock()
	s.rmqMsgID++
	msgID := s.rmqMsgID
	s.mu.Unlock()

	rmq := &ReliableMessageQueueData{
		MsgID:    msgID,
		MsgType:  RMQMsgTypeNormal,
		SeqID:    0,
		SeqCnt:   1,
		TotalLen: uint32(len(sdkBytes)),
		DataLen:  uint32(len(sdkBytes)),
		Data:     sdkBytes,
	}
	pkt := &Packet{CmdID: CmdReliableMessageQueueData, Msg: rmq.Marshal()}
	return s.writeWSFrame(WSTypeProxy, pkt.Marshal())
}

// SendGameData sends an in-band RMQ 1900 SdkGameData payload over WS proxy type=2.
// When key is "SDK" (or empty), payload is encrypted with AES-256-ECB-PKCS7 + Base64.
func (s *Session) SendGameData(_ context.Context, key string, payload string) error {
	name := key
	if name == "" {
		name = "SDK"
	}
	wireData := []byte(payload)
	if name == "SDK" {
		enc, err := EncryptSDKPayload(wireData)
		if err != nil {
			return err
		}
		wireData = enc
	}
	return s.sendRMQData(name, wireData)
}

func (s *Session) sendInputPacket(msg *RtcDataChannel) error {
	pktBytes := (&Packet{
		CmdID: CmdRtcDataChannel,
		Msg:   msg.Marshal(),
	}).Marshal()

	s.mu.Lock()
	closed := s.closed
	ctlWS := s.ctlWS
	ctlReady := s.ctlReady
	dc := s.dc
	s.mu.Unlock()
	if closed {
		return errors.New("mihoyo session closed")
	}

	// Prefer GameControlChannel WSS (0x01 prefix + Packet) only after KcpConnectSyncAck handshake completes;
	// otherwise fall back to rtcDataChannel.
	if ctlWS != nil && ctlReady {
		if err := s.writeControlFrame(false, pktBytes); err == nil {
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
		return DataTypeMouseRButtonDown, DataTypeMouseRButtonUp, RtcMouseButtonRight
	case "middle", "m", "3":
		return DataTypeMouseMButtonDown, DataTypeMouseMButtonUp, RtcMouseButtonMiddle
	default:
		return DataTypeMouseLButtonDown, DataTypeMouseLButtonUp, RtcMouseButtonLeft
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

func redactURL(raw string) string {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil || u.Scheme == "" || u.Host == "" {
		return raw
	}
	u.User = nil
	u.RawQuery = ""
	u.Fragment = ""
	return u.String()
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

// Close gracefully sends StopGameReq (CmdId=20004, field 1 only) before closing WebRTC, WS, and C decoders.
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
		stopReq := &StopGameReq{GameToken: gameToken}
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
