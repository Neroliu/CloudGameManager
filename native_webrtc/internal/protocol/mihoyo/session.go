package mihoyo

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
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
	"github.com/pion/interceptor"
	"github.com/pion/rtcp"
	"github.com/pion/rtp"
	"github.com/pion/transport/v3/packetio"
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
	udpBridge             *nativeUDPBridge
	isNativeTerminal      bool
	plainFirstFrameLogged atomic.Bool
	plainDecodeErrs       atomic.Int32
	plainLastKeyReqNano   atomic.Int64
	plainLastDecodedNano  atomic.Int64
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
	rmqAckMsgID           uint32
	rmqChunks             map[uint32]*rmqChunkBuffer
	rmqStreamBuf          []byte
	rmqStreamRetransmit   bool
	hbSeq                 int64
	startRspReceived      bool
	startupConfigSent     bool
	answerSent            bool
	pendingLocalCands     []webrtc.ICECandidateInit
	closed                bool

	startRspCh    chan error
	stopAckCh     chan struct{}
	stopAckOnce   sync.Once
	signalingDone chan struct{}
	signalingOnce sync.Once
	stopCh        chan struct{}
	wg            sync.WaitGroup
	dcOpen        atomic.Bool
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
		sdkRPC:      NewSDKRPCResponderForSession(req.GameID, req.MiHoYo),
		state:       session.StateConnecting,
		cursorMode:  "show",
		lastNormX:   0.5,
		lastNormY:   0.5,
		rmqChunks:   make(map[uint32]*rmqChunkBuffer),
		startRspCh:    make(chan error, 1),
		stopAckCh:     make(chan struct{}),
		signalingDone: make(chan struct{}),
		stopCh:        make(chan struct{}),
	}, nil
}

func (s *Session) ID() string       { return s.id }
func (s *Session) Protocol() string { return "mihoyo" }

// NormalizeSignalingWSURL normalizes a miHoYo signaling WSS URL to match live cg-sdk
// WebSessionInfo.getServerWssUrl(): trims trailing slashes, upgrades http(s) to ws(s),
// and ensures the path ends with "/rtc-sdk" while preserving any query string or fragment.
func NormalizeSignalingWSURL(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return ""
	}
	u, err := url.Parse(trimmed)
	if err == nil && u.Scheme != "" && u.Host != "" {
		switch strings.ToLower(u.Scheme) {
		case "https":
			u.Scheme = "wss"
		case "http":
			u.Scheme = "ws"
		}
		p := strings.TrimRight(u.Path, "/")
		if !strings.HasSuffix(p, "/rtc-sdk") {
			p += "/rtc-sdk"
		}
		u.Path = p
		u.RawPath = ""
		return u.String()
	}

	suffix := ""
	base := trimmed
	if idx := strings.IndexAny(base, "?#"); idx >= 0 {
		suffix = base[idx:]
		base = base[:idx]
	}
	base = strings.TrimRight(base, "/")
	if !strings.HasSuffix(base, "/rtc-sdk") {
		base += "/rtc-sdk"
	}
	return base + suffix
}

func (s *Session) wsDialHeaders() http.Header {
	switch strings.ToLower(strings.TrimSpace(s.gameID)) {
	case "m7a":
		return http.Header{"Origin": []string{"https://sr.mihoyo.com"}}
	case "bgi":
		return http.Header{"Origin": []string{"https://ys.mihoyo.com"}}
	default:
		return nil
	}
}

// Start connects to miHoYo's signaling WS, sends StartGameReq (20001) FIRST, waits for StartGameRsp (20002)
// with retcode == 0, and ONLY THEN sends "client hello" (WSTypeHandshake=3) to trigger server-initiated WebRTC Offer.
func (s *Session) Start(ctx context.Context) error {
	wsURL := NormalizeSignalingWSURL(s.cfg.WSURL)
	if wsURL == "" {
		return errors.New("mihoyo: ws_url is required")
	}

	terminalType := s.cfg.TerminalType
	if terminalType == 0 {
		terminalType = DefaultTerminalType
	}
	isNativeTerminal := terminalType > 0 && terminalType <= 4
	s.mu.Lock()
	s.isNativeTerminal = isNativeTerminal
	s.mu.Unlock()

	var udpBridge *nativeUDPBridge
	if isNativeTerminal && strings.TrimSpace(s.cfg.GameSvrAddr) != "" && s.cfg.RTCUDPPort > 0 {
		host := ExtractCandidateHost(s.cfg.GameSvrAddr)
		bridge, bridgeErr := newNativeUDPBridge(
			s.id,
			host,
			s.cfg.RTCUDPPort,
			s.handlePlaintextVideoRTP,
			s.handlePlaintextAudioRTP,
		)
		if bridgeErr != nil {
			s.setError(fmt.Sprintf("native udp bridge failed: %v", bridgeErr))
			return bridgeErr
		}
		udpBridge = bridge
		s.mu.Lock()
		s.udpBridge = bridge
		s.mu.Unlock()
		log.Printf("[mihoyo:%s] native UDP bridge active 127.0.0.1:%d <-> %s:%d (terminal=%d)",
			s.id, bridge.LocalPort(), host, s.cfg.RTCUDPPort, terminalType)
	}

	// Configure pion MediaEngine with ONLY the codecs cgm-webrtc can decode (H.264 + Opus),
	// and register default RTCP interceptors (NACK + Receiver Reports) so UDP packet loss
	// triggers retransmission instead of corrupting the H.264 reference picture buffer.
	me := &webrtc.MediaEngine{}
	if err := media.RegisterSupportedCodecs(me); err != nil {
		if udpBridge != nil {
			udpBridge.Close()
		}
		return fmt.Errorf("mihoyo: register codecs: %w", err)
	}
	ir := &interceptor.Registry{}
	if err := webrtc.RegisterDefaultInterceptors(me, ir); err != nil {
		if udpBridge != nil {
			udpBridge.Close()
		}
		return fmt.Errorf("mihoyo: register interceptors: %w", err)
	}
	se := webrtc.SettingEngine{}
	se.BufferFactory = func(packetType packetio.BufferPacketType, _ uint32) io.ReadWriteCloser {
		buf := packetio.NewBuffer()
		if packetType == packetio.RTPBufferPacket {
			buf.SetLimitSize(4 * 1024 * 1024)
		}
		return buf
	}
	if udpBridge != nil {
		se.SetIncludeLoopbackCandidate(true)
	}
	api := webrtc.NewAPI(
		webrtc.WithSettingEngine(se),
		webrtc.WithMediaEngine(me),
		webrtc.WithInterceptorRegistry(ir),
	)
	pc, err := api.NewPeerConnection(webrtc.Configuration{
		SDPSemantics: webrtc.SDPSemanticsUnifiedPlan,
	})
	if err != nil {
		if udpBridge != nil {
			udpBridge.Close()
		}
		return fmt.Errorf("mihoyo: NewPeerConnection: %w", err)
	}

	s.mu.Lock()
	s.pc = pc
	s.mu.Unlock()
	s.wirePeerCallbacks(pc)

	startBegin := time.Now()
	dialer := websocket.Dialer{
		HandshakeTimeout: 10 * time.Second,
		Proxy:            http.ProxyFromEnvironment,
	}
	wsConn, _, err := dialer.DialContext(ctx, wsURL, s.wsDialHeaders())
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
	linkMs := uint32(time.Since(startBegin).Milliseconds())
	if linkMs == 0 {
		linkMs = 1
	}
	gameConfig := s.cfg.GameConfig
	if gameConfig == nil {
		gameConfig = []byte{} // Emit empty SdkGameConfig (field 12) matching live cg-sdk google-protobuf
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
		SinceStartSec:   1,
		LinkTasksMs:     linkMs,
		GameConfig:      gameConfig,
	}
	pktBytes := (&Packet{CmdID: CmdStartGameReq, Msg: startReq.Marshal()}).Marshal()
	if err := s.writeWSFrame(WSTypeProxy, pktBytes); err != nil {
		s.setError(fmt.Sprintf("write StartGameReq failed: %v", err))
		_ = s.Close()
		return err
	}
	log.Printf("[mihoyo:%s] sent StartGameReq cmd=%d pkt_len=%d sdk=%s terminal=%d has_token=%v has_aid=%v has_sid=%v has_pod=%v",
		s.id, CmdStartGameReq, len(pktBytes), sdkVersion, terminalType,
		s.cfg.GameToken != "", s.cfg.AID != "", s.cfg.SID != "", s.cfg.PodID != "")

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

	// Start 10s WS KeepAlive loop (empty text frame ""), 1s Heartbeat=20029 loop,
	// and 60s periodic RtcKeepPlaying=20015 loop.
	s.wg.Add(3)
	go s.wsKeepaliveLoop()
	go s.heartbeatLoop()
	go s.keepPlayingLoop()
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
			s.sendStartupConfigOnce("pc connected")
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

	// Trickle local ICE candidates over WSTypeWebRTC matching live cg-sdk onicecandidate.
	// Buffer any candidates gathered before the SDP answer is sent so they are always sent after answer.
	pc.OnICECandidate(func(c *webrtc.ICECandidate) {
		if c == nil {
			return
		}
		init := c.ToJSON()
		if init.Candidate == "" {
			return
		}
		s.mu.Lock()
		if !s.answerSent {
			s.pendingLocalCands = append(s.pendingLocalCands, init)
			s.mu.Unlock()
			return
		}
		s.mu.Unlock()
		s.sendLocalCandidate(init)
	})

	// miHoYo server initiates DataChannel; bind any incoming DataChannel.
	pc.OnDataChannel(func(dc *webrtc.DataChannel) {
		s.mu.Lock()
		s.dc = dc
		s.mu.Unlock()

		dc.OnOpen(func() {
			s.dcOpen.Store(true)
			log.Printf("[mihoyo:%s] rtcDataChannel open label=%q", s.id, dc.Label())
			s.events.Publish(session.Event{Type: "datachannel_open", Payload: dc.Label()})
			s.sendStartupConfigOnce("datachannel open")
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

func hexPreview(b []byte, maxBytes int) string {
	if len(b) > maxBytes {
		b = b[:maxBytes]
	}
	return hex.EncodeToString(b)
}

func (s *Session) signalingLoop(wsConn *websocket.Conn, pc *webrtc.PeerConnection) {
	defer s.wg.Done()
	defer s.signalingOnce.Do(func() { close(s.signalingDone) })
	for {
		msgKind, raw, err := wsConn.ReadMessage()
		if err != nil {
			select {
			case <-s.stopCh:
			default:
				log.Printf("[mihoyo:%s] signaling read error: %v", s.id, err)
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
			log.Printf("[mihoyo:%s] signaling UnmarshalWSFrame error: kind=%d raw_len=%d head=%s err=%v",
				s.id, msgKind, len(raw), hexPreview(raw, 16), err)
			continue
		}

		hdrLen := uint32(0)
		if len(raw) >= 8 {
			hdrLen = binary.BigEndian.Uint32(raw[4:8])
		}

		switch msgType {
		case WSTypeHandshake:
			var hs map[string]any
			if err := json.Unmarshal(payload, &hs); err == nil {
				sidStr, sidNum, ok := parseSessionID(hs["session_id"])
				log.Printf("[mihoyo:%s] signaling recv handshake len=%d has_session_id=%v", s.id, len(payload), ok)
				if ok {
					s.mu.Lock()
					s.sessionIDStr = sidStr
					s.sessionIDNum = sidNum
					gccType := s.webControlChannelType
					s.mu.Unlock()
					if s.hasControlChannelURLs() && (gccType == 1 || gccType == 2) {
						s.dialControlChannel(sidStr, sidNum)
					}
				}
			} else {
				log.Printf("[mihoyo:%s] signaling handshake JSON error: len=%d err=%v", s.id, len(payload), err)
			}

		case WSTypeWebRTC:
			var meta struct {
				Type string `json:"type"`
			}
			_ = json.Unmarshal(payload, &meta)
			log.Printf("[mihoyo:%s] signaling recv webrtc type=%q len=%d hdr_len=%d", s.id, meta.Type, len(payload), hdrLen)
			s.handleWebRTCSignaling(pc, payload)

		case WSTypeProxy:
			pkt, err := UnmarshalPacket(payload)
			if err != nil {
				log.Printf("[mihoyo:%s] signaling proxy UnmarshalPacket error: raw_len=%d hdr_len=%d payload_len=%d head=%s err=%v",
					s.id, len(raw), hdrLen, len(payload), hexPreview(payload, 16), err)
				continue
			}
			if pkt.CmdID != CmdHeartbeat && pkt.CmdID != 20018 {
				log.Printf("[mihoyo:%s] signaling recv proxy cmd=%d head_len=%d msg_len=%d hdr_len=%d",
					s.id, pkt.CmdID, len(pkt.Head), len(pkt.Msg), hdrLen)
			}
			s.handleProxyPacket(pkt)

		case WSTypeKeepalive:
			// Server keepalive ack; no action needed.

		default:
			log.Printf("[mihoyo:%s] signaling recv unknown ws_type=%d raw_len=%d hdr_len=%d head=%s",
				s.id, msgType, len(raw), hdrLen, hexPreview(raw, 16))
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
		rawSummary := SummarizeOfferSDP(sdpStr)
		sdpStr = NormalizeOfferSDPForUnifiedPlan(sdpStr)
		normSummary := SummarizeOfferSDP(sdpStr)
		log.Printf("[mihoyo:%s] offer sdp raw=[%s] normalized=[%s]", s.id, rawSummary, normSummary)
		s.mu.Lock()
		bridge := s.udpBridge
		s.mu.Unlock()
		if bridge != nil {
			sdpStr = RewriteSDPCandidates(sdpStr, bridge.LocalHost(), bridge.LocalPort())
		} else if s.cfg.GameSvrAddr != "" && s.cfg.RTCUDPPort > 0 {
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
		s.mu.Lock()
		s.answerSent = false
		s.pendingLocalCands = nil
		s.mu.Unlock()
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
		if bridge != nil {
			bridge.ConfigureFromAnswerSDP(local.SDP)
		}
		ansBytes, _ := json.Marshal(map[string]any{
			"type": "answer",
			"sdp":  MungeAnswerSDP(local.SDP),
		})
		if err := s.writeWSFrame(WSTypeWebRTC, ansBytes); err != nil {
			log.Printf("[mihoyo:%s] send sdp answer error: %v", s.id, err)
			return
		}
		s.mu.Lock()
		s.answerSent = true
		queuedCands := s.pendingLocalCands
		s.pendingLocalCands = nil
		s.mu.Unlock()
		for _, cand := range queuedCands {
			s.sendLocalCandidate(cand)
		}
		log.Printf("[mihoyo:%s] sdp offer applied & answer sent (trickled_cands=%d)", s.id, len(queuedCands))
		// Request an application-level keyframe shortly after SDP answer to speed up first frame.
		s.wg.Add(1)
		go func() {
			defer s.wg.Done()
			t := time.NewTimer(1 * time.Second)
			defer t.Stop()
			select {
			case <-s.stopCh:
				return
			case <-t.C:
				_, _, seq, _, _ := s.frames.Stats()
				if seq == 0 {
					s.sendKeyFrameReq()
				}
			}
		}()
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
		init.Candidate = strings.TrimPrefix(init.Candidate, "a=")
		s.mu.Lock()
		bridge := s.udpBridge
		s.mu.Unlock()
		if bridge != nil {
			if strings.Contains(strings.ToLower(init.Candidate), " tcp ") {
				return
			}
			init.Candidate = RewriteCandidate(init.Candidate, bridge.LocalHost(), bridge.LocalPort())
		} else if s.cfg.GameSvrAddr != "" && s.cfg.RTCUDPPort > 0 {
			init.Candidate = RewriteCandidate(init.Candidate, s.cfg.GameSvrAddr, s.cfg.RTCUDPPort)
		}
		if err := pc.AddICECandidate(init); err != nil {
			log.Printf("[mihoyo:%s] AddICECandidate error: cand=%q err=%v", s.id, init.Candidate, err)
		}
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

func (s *Session) sendLocalCandidate(init webrtc.ICECandidateInit) {
	if init.Candidate == "" {
		return
	}
	payload := map[string]any{
		"type":      "candidates",
		"candidate": init.Candidate,
	}
	if init.SDPMid != nil {
		payload["sdp-mid"] = *init.SDPMid
	}
	if init.SDPMLineIndex != nil {
		payload["sdp-mline-index"] = *init.SDPMLineIndex
	}
	b, err := json.Marshal(payload)
	if err != nil {
		return
	}
	_ = s.writeWSFrame(WSTypeWebRTC, b)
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

		if rsp.Retcode != ResultCodeRtcSucc {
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
			// ONLY AFTER StartGameRsp(retcode==1) send "client hello" (WSTypeHandshake=3) to start RTC stream!
			s.mu.Lock()
			nativeTerm := s.isNativeTerminal
			s.mu.Unlock()
			hello := []byte(`{"client_type":"web","type":"client hello"}`)
			if nativeTerm {
				hello = []byte(`{"type":"client hello"}`)
			}
			if err := s.writeWSFrame(WSTypeHandshake, hello); err != nil {
				s.signalStartRsp(fmt.Errorf("write client hello failed: %w", err))
				return
			}
			s.signalStartRsp(nil)
		}

	case CmdStopGameRsp:
		s.stopAckOnce.Do(func() { close(s.stopAckCh) })
		rsp, err := UnmarshalStopGameRsp(pkt.Msg)
		if err != nil {
			log.Printf("[mihoyo:%s] StopGameRsp decode error: %v", s.id, err)
			return
		}
		log.Printf("[mihoyo:%s] StopGameRsp event=%d msg=%q", s.id, rsp.Event, rsp.Msg)
		reason := fmt.Sprintf("StopGameRsp event=%d msg=%s", rsp.Event, rsp.Msg)
		s.mu.Lock()
		gotStart := s.startRspReceived
		s.mu.Unlock()
		if !gotStart {
			s.setError(reason)
			s.signalStartRsp(fmt.Errorf("mihoyo: %s", reason))
		}
		s.markEnded(reason)

	case CmdRtcNotPlayingTips:
		// Auto-reply RtcKeepPlaying (20015) immediately so idle timeout never triggers!
		kp := &RtcKeepPlaying{GameToken: s.cfg.GameToken}
		replyPkt := &Packet{CmdID: CmdRtcKeepPlaying, Msg: kp.Marshal()}
		_ = s.writeWSFrame(WSTypeProxy, replyPkt.Marshal())
		s.events.Publish(session.Event{Type: "keep_playing_ack"})

	case CmdReliableMessageQueueData:
		rmq, err := UnmarshalRMQData(pkt.Msg)
		if err != nil {
			log.Printf("[mihoyo:%s] RMQ UnmarshalRMQData error: len=%d err=%v", s.id, len(pkt.Msg), err)
			return
		}
		if rmq.MsgType == RMQMsgTypeAck {
			return
		}
		if rmq.MsgType == RMQMsgTypeNormal || rmq.MsgType == RMQMsgTypeReTransmit || rmq.MsgType == RMQMsgTypeRebuilt {
			fullData, ready := s.reassembleRMQ(rmq)
			if !ready || len(fullData) == 0 {
				return
			}
			// Send ReliableMessageQueueAck matching live RmqReceiver.sendAck (sequential ack msg_id, seq_id=1, seq_cnt=1).
			s.sendRMQAck(rmq.MsgID)

			sdk, err := UnmarshalSdkGameData(fullData)
			if err != nil {
				log.Printf("[mihoyo:%s] RMQ UnmarshalSdkGameData error: msg_id=%d len=%d err=%v", s.id, rmq.MsgID, len(fullData), err)
				return
			}
			if sdk.Name == "" {
				log.Printf("[mihoyo:%s] RMQ SdkGameData empty name: msg_id=%d data_len=%d", s.id, rmq.MsgID, len(sdk.Data))
				return
			}
			dataStr := string(sdk.Data)
			var method string
			if sdk.Name == "SDK" && s.sdkRPC != nil {
				res, err := s.sdkRPC.HandleSDKMessageDetail(sdk.Data)
				method = res.Method
				if len(res.Plain) > 0 {
					dataStr = string(res.Plain)
				}
				log.Printf("[mihoyo:%s] RMQ SDK RPC msg_id=%d invoker=%q method=%q index=%d handled=%v fallback=%v reply_len=%d extra=%d err=%v",
					s.id, rmq.MsgID, res.Invoker, res.Method, res.Index, res.Handled, res.Fallback, len(res.ReplyEnc), len(res.ExtraRepliesEnc), err)
				if err == nil && res.Handled {
					for _, extraEnc := range res.ExtraRepliesEnc {
						if len(extraEnc) > 0 {
							if sendErr := s.sendRMQData("SDK", extraEnc); sendErr != nil {
								log.Printf("[mihoyo:%s] RMQ SDK RPC send extra reply error: method=%q err=%v", s.id, res.Method, sendErr)
							}
						}
					}
					if len(res.ReplyEnc) > 0 {
						if sendErr := s.sendRMQData("SDK", res.ReplyEnc); sendErr != nil {
							log.Printf("[mihoyo:%s] RMQ SDK RPC send reply error: method=%q err=%v", s.id, res.Method, sendErr)
						}
					}
				}
			} else {
				log.Printf("[mihoyo:%s] RMQ game_data msg_id=%d name=%q data_len=%d", s.id, rmq.MsgID, sdk.Name, len(sdk.Data))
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

func (s *Session) sendRMQAck(receivedMsgID uint32) {
	ackPayload := (&ReliableMessageQueueAck{
		MsgID: receivedMsgID,
	}).Marshal()
	s.mu.Lock()
	s.rmqAckMsgID++
	ackMsgID := s.rmqAckMsgID
	s.mu.Unlock()
	ackRMQ := &ReliableMessageQueueData{
		MsgID:    ackMsgID,
		MsgType:  RMQMsgTypeAck,
		SeqID:    1,
		SeqCnt:   1,
		TotalLen: uint32(len(ackPayload)),
		DataLen:  uint32(len(ackPayload)),
		Data:     ackPayload,
	}
	pkt := &Packet{CmdID: CmdReliableMessageQueueData, Msg: ackRMQ.Marshal()}
	_ = s.writeWSFrame(WSTypeProxy, pkt.Marshal())
}

func (s *Session) reassembleRMQ(rmq ReliableMessageQueueData) ([]byte, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()

	// Case 1: Multi-chunk within a single MsgID (SeqCnt > 1), keyed by MsgID + SeqID.
	if rmq.SeqCnt > 1 {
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

	// Case 2: Live cg-sdk RmqReceiver stream reassembly across consecutive MsgIDs when
	// total_len > len(data) (e.g. msg_id=3540 39321B + msg_id=3541 26224B -> total_len=65545).
	if rmq.MsgType == RMQMsgTypeNormal && s.rmqStreamRetransmit {
		s.rmqStreamRetransmit = false
		s.rmqStreamBuf = nil
	} else if rmq.MsgType == RMQMsgTypeReTransmit && !s.rmqStreamRetransmit {
		s.rmqStreamRetransmit = true
		s.rmqStreamBuf = nil
	}

	if len(s.rmqStreamBuf) == 0 && (rmq.TotalLen == 0 || uint32(len(rmq.Data)) >= rmq.TotalLen) {
		return rmq.Data, true
	}

	s.rmqStreamBuf = append(s.rmqStreamBuf, rmq.Data...)
	if rmq.TotalLen > 0 && uint32(len(s.rmqStreamBuf)) < rmq.TotalLen {
		return nil, false
	}

	out := append([]byte(nil), s.rmqStreamBuf...)
	s.rmqStreamBuf = nil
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

func (s *Session) controlChannelURLCandidates() []string {
	seen := make(map[string]struct{}, 1+len(s.cfg.AdditionalControlChannelURLs))
	out := make([]string, 0, 1+len(s.cfg.AdditionalControlChannelURLs))
	add := func(raw string) {
		trimmed := strings.TrimSpace(raw)
		if trimmed == "" {
			return
		}
		if _, exists := seen[trimmed]; exists {
			return
		}
		seen[trimmed] = struct{}{}
		out = append(out, trimmed)
	}
	add(s.cfg.ControlChannelURL)
	for _, extra := range s.cfg.AdditionalControlChannelURLs {
		add(extra)
	}
	return out
}

func (s *Session) hasControlChannelURLs() bool {
	return len(s.controlChannelURLCandidates()) > 0
}

func (s *Session) dialControlChannel(sessionIDStr string, sessionIDNum uint32) {
	candidates := s.controlChannelURLCandidates()
	s.mu.Lock()
	if s.closed || s.ctlWS != nil || len(candidates) == 0 {
		s.mu.Unlock()
		return
	}
	s.mu.Unlock()

	dialer := websocket.Dialer{
		HandshakeTimeout: 5 * time.Second,
		Proxy:            http.ProxyFromEnvironment,
	}
	var (
		conn *websocket.Conn
		err  error
	)
	for _, rawURL := range candidates {
		target := rawURL
		var targetHost string
		if u, parseErr := url.Parse(rawURL); parseErr == nil {
			switch strings.ToLower(u.Scheme) {
			case "https":
				u.Scheme = "wss"
			case "http":
				u.Scheme = "ws"
			}
			targetHost = u.Hostname()
			if sessionIDStr != "" {
				q := u.Query()
				if q.Get("sessionId") == "" {
					q.Set("sessionId", sessionIDStr)
					u.RawQuery = q.Encode()
				}
			}
			target = u.String()
		}
		conn, _, err = dialer.Dial(target, s.wsDialHeaders())
		if err == nil && conn != nil {
			break
		}
		// Some miHoYo GameControlChannel (:5443) edge nodes carry an expired *.mhystatic.com
		// certificate while port 443 is renewed. Retry with full CA-chain + hostname verification
		// anchored within the cert's validity window if strict TLS failed solely due to expiry.
		if isExpiredCertErr(err) && isMiHoYoControlHost(targetHost) {
			log.Printf("[mihoyo:%s] GameControlChannel strict TLS expired (%s), retrying with CA+hostname verification ignoring expiry", s.id, redactURL(target))
			fallbackDialer := dialer
			fallbackDialer.TLSClientConfig = makeExpiryTolerantTLSConfig(targetHost)
			conn, _, err = fallbackDialer.Dial(target, s.wsDialHeaders())
			if err == nil && conn != nil {
				break
			}
		}
		log.Printf("[mihoyo:%s] GameControlChannel dial failed (%s): %v", s.id, redactURL(target), err)
	}
	if conn == nil {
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
			lastPong := s.ctlLastPong
			s.mu.Unlock()
			if !active {
				return
			}
			if !lastPong.IsZero() && time.Since(lastPong) > 5*time.Second {
				log.Printf("[mihoyo:%s] GameControlChannel pong timeout (>5s); closing and falling back to rtcDataChannel", s.id)
				s.mu.Lock()
				if s.ctlWS == conn {
					s.ctlReady = false
					s.ctlWS = nil
				}
				s.mu.Unlock()
				_ = conn.Close()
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

func (s *Session) sendKeyFrameReq() {
	pkt := &Packet{CmdID: CmdKeyFrameReq}
	_ = s.writeWSFrame(WSTypeProxy, pkt.Marshal())
}

func (s *Session) sendStartupConfigOnce(reason string) {
	s.mu.Lock()
	if s.closed || s.startupConfigSent {
		s.mu.Unlock()
		return
	}
	s.startupConfigSent = true
	s.mu.Unlock()

	gfxMode := uint32(0)
	if s.cfg.GraphicsMode != nil {
		gfxMode = *s.cfg.GraphicsMode
	}
	kickoutMs := s.cfg.KeepaliveKickoutMs
	if kickoutMs == 0 {
		kickoutMs = 300000
	}
	tipsMs := s.cfg.KeepaliveTipsMs
	if tipsMs == 0 {
		tipsMs = 20000
	}
	sdkVersion := strings.TrimSpace(s.cfg.SDKVersion)
	if sdkVersion == "" {
		sdkVersion = DefaultSDKVersion
	}
	terminalType := s.cfg.TerminalType
	if terminalType == 0 {
		terminalType = DefaultTerminalType
	}
	deviceName := strings.TrimSpace(s.cfg.DeviceName)
	if deviceName == "" {
		deviceName = "Chrome"
	}
	gpuModel := strings.TrimSpace(s.cfg.GPUModel)
	if gpuModel == "" {
		gpuModel = "Unknown"
	}
	osVer := strings.TrimSpace(s.cfg.OSVersion)
	if osVer == "" {
		osVer = "Windows 10"
	}
	candIP := ExtractCandidateHost(s.cfg.GameSvrAddr)

	// Match official cg-sdk post-connect config sequence:
	// GraphicsMode(20036) -> BitrateMultiplier(20039) -> KeepaliveCfg(20021) -> Resume(20008) -> SdkDeviceInfo(20017).
	_ = s.writeWSFrame(WSTypeProxy, (&Packet{
		CmdID: CmdRtcSetGraphicsMode,
		Msg:   (&RtcSetGraphicsMode{Mode: gfxMode}).Marshal(),
	}).Marshal())
	if s.cfg.BitrateMultiplier > 0 {
		_ = s.writeWSFrame(WSTypeProxy, (&Packet{
			CmdID: CmdRtcSetBitrateMultiplier,
			Msg:   (&RtcSetBitrateMultiplier{Multiplier: s.cfg.BitrateMultiplier}).Marshal(),
		}).Marshal())
	}
	_ = s.writeWSFrame(WSTypeProxy, (&Packet{
		CmdID: CmdRtcKeepaliveCfg,
		Msg:   (&RtcKeepaliveCfg{KickoutDuration: kickoutMs, TipsDuration: tipsMs}).Marshal(),
	}).Marshal())
	_ = s.writeWSFrame(WSTypeProxy, (&Packet{
		CmdID: CmdRtcResumeReq,
		Msg:   (&RtcResumeReq{GameToken: s.cfg.GameToken}).Marshal(),
	}).Marshal())
	_ = s.writeWSFrame(WSTypeProxy, (&Packet{
		CmdID: CmdSdkDeviceInfo,
		Msg: (&SdkDeviceInfo{
			GameToken:         s.cfg.GameToken,
			SDKVersion:        sdkVersion,
			TerminalType:      terminalType,
			DeviceID:          strings.TrimSpace(s.cfg.DeviceID),
			DeviceName:        deviceName,
			GPUModel:          gpuModel,
			OSVersion:         osVer,
			ScreenWidth:       uint32(s.width),
			ScreenHeight:      uint32(s.height),
			CandidateIP:       candIP,
			TransportProtocol: "udp",
		}).Marshal(),
	}).Marshal())
	log.Printf("[mihoyo:%s] sent startup config (%s): gfx=%d bitrate_mul=%.2f kickout_ms=%d",
		s.id, reason, gfxMode, s.cfg.BitrateMultiplier, kickoutMs)
}

func (s *Session) keepPlayingLoop() {
	defer s.wg.Done()
	ticker := time.NewTicker(60 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-s.stopCh:
			return
		case <-ticker.C:
			kp := &RtcKeepPlaying{GameToken: s.cfg.GameToken}
			replyPkt := &Packet{CmdID: CmdRtcKeepPlaying, Msg: kp.Marshal()}
			_ = s.writeWSFrame(WSTypeProxy, replyPkt.Marshal())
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
			ctlWS := s.ctlWS
			ctlReady := s.ctlReady
			dc := s.dc
			s.mu.Unlock()
			hb := &Heartbeat{HeartbeatID: hbID, SendTimestamp: time.Now().UnixMilli()}
			pkt := &Packet{CmdID: CmdHeartbeat, Msg: hb.Marshal()}
			pktBytes := pkt.Marshal()
			if ctlWS != nil && ctlReady {
				if err := s.writeControlFrame(false, pktBytes); err == nil {
					continue
				}
			}
			if dc != nil && dc.ReadyState() == webrtc.DataChannelStateOpen {
				_ = dc.Send(pktBytes)
			}
		}
	}
}

func (s *Session) readVideoTrack(pc *webrtc.PeerConnection, track *webrtc.TrackRemote) {
	defer s.wg.Done()
	ssrc := uint32(track.SSRC())
	var lastPLINano atomic.Int64
	var lastPLILogNano atomic.Int64
	var firSeq atomic.Uint32
	sendPLI := func(minInterval time.Duration, reason string) {
		now := time.Now().UnixNano()
		prev := lastPLINano.Load()
		if prev != 0 && time.Duration(now-prev) < minInterval {
			return
		}
		if !lastPLINano.CompareAndSwap(prev, now) {
			return
		}
		seq := uint8(firSeq.Add(1))
		_ = pc.WriteRTCP([]rtcp.Packet{
			&rtcp.PictureLossIndication{MediaSSRC: ssrc},
			&rtcp.FullIntraRequest{
				MediaSSRC: ssrc,
				FIR:       []rtcp.FIREntry{{SSRC: ssrc, SequenceNumber: seq}},
			},
		})
		if reason != "" {
			prevLog := lastPLILogNano.Load()
			if prevLog == 0 || time.Duration(now-prevLog) >= 5*time.Second {
				if lastPLILogNano.CompareAndSwap(prevLog, now) {
					log.Printf("[mihoyo:%s] requested keyframe (PLI+FIR seq=%d reason=%s)", s.id, seq, reason)
				}
			}
		}
	}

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
				sendPLI(900*time.Millisecond, "")
			}
		}
	}()
	defer close(pliDone)

	// Decouple network RTP reading from CGO FFmpeg decoding / sws_scale so
	// high-bitrate bursts never stall track.ReadRTP() and drop packets.
	rtpCh := make(chan *rtp.Packet, 1024)
	go func() {
		defer close(rtpCh)
		for {
			pkt, _, err := track.ReadRTP()
			if err != nil {
				return
			}
			select {
			case rtpCh <- pkt:
			case <-s.stopCh:
				return
			}
		}
	}()

	firstFrameLogged := false
	decodeErrCount := 0
	lastDecodedAt := time.Now()
	for pkt := range rtpCh {
		n, err := s.videoDec.ProcessRTP(pkt)
		if err != nil {
			if decodeErrCount < 3 {
				decodeErrCount++
				log.Printf("[mihoyo:%s] video decode error (%d/3): %v", s.id, decodeErrCount, err)
			}
			sendPLI(500*time.Millisecond, "decode_error")
			continue
		}
		if n > 0 {
			lastDecodedAt = time.Now()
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
		if s.videoDec.ConsumeNeedPLI() {
			sendPLI(500*time.Millisecond, "rtp_loss_or_corrupt")
		} else if firstFrameLogged && time.Since(lastDecodedAt) >= 2*time.Second {
			sendPLI(1*time.Second, "frame_stall")
			s.sendKeyFrameReq()
		}
	}
}

func (s *Session) handlePlaintextVideoRTP(pkt *rtp.Packet) {
	if s.videoDec == nil || pkt == nil {
		return
	}
	now := time.Now().UnixNano()
	reqKeyFrame := func() {
		prev := s.plainLastKeyReqNano.Load()
		if prev != 0 && time.Duration(now-prev) < time.Second {
			return
		}
		if s.plainLastKeyReqNano.CompareAndSwap(prev, now) {
			s.sendKeyFrameReq()
		}
	}
	n, err := s.videoDec.ProcessRTP(pkt)
	if err != nil {
		if c := s.plainDecodeErrs.Add(1); c <= 3 {
			log.Printf("[mihoyo:%s] native plaintext video decode error (%d/3): %v", s.id, c, err)
		}
		reqKeyFrame()
		return
	}
	if n > 0 {
		s.plainLastDecodedNano.Store(now)
		if s.plainFirstFrameLogged.CompareAndSwap(false, true) {
			fw, fh, _, cs, _ := s.frames.Stats()
			log.Printf("[mihoyo:%s] first video frame decoded (native plaintext RTP) %dx%d color_space=%s", s.id, fw, fh, cs)
		}
		s.mu.Lock()
		if s.state == session.StateConnecting {
			s.state = session.StateStreaming
		}
		s.mu.Unlock()
	}
	lastDec := s.plainLastDecodedNano.Load()
	if s.videoDec.ConsumeNeedPLI() || (lastDec > 0 && time.Duration(now-lastDec) >= 2*time.Second) {
		reqKeyFrame()
	}
}

func (s *Session) handlePlaintextAudioRTP(pkt *rtp.Packet) {
	if s.audioDec == nil || pkt == nil {
		return
	}
	_ = s.audioDec.ProcessRTP(pkt)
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
		SeqID:    1,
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
		s.mu.Lock()
		prevX, prevY := s.lastNormX, s.lastNormY
		s.mu.Unlock()
		nx, ny := s.resolveClickCoords(cmd.X, cmd.Y, cmd.HasPos || cmd.X != 0 || cmd.Y != 0)
		moved := nx != prevX || ny != prevY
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
		if moved {
			if err := sleepCtx(ctx, 25*time.Millisecond); err != nil {
				return err
			}
		}
		if err := s.sendInputPacket(&RtcDataChannel{
			Type: downType,
			Mouse: &RtcMouse{
				CursorX:        nx,
				CursorY:        ny,
				RttTraceSendMs: time.Now().UnixMilli(),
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

func genericModifierVK(vk uint32) uint32 {
	switch vk {
	case 160, 161:
		return 16 // VK_SHIFT
	case 162, 163:
		return 17 // VK_CONTROL
	case 164, 165:
		return 18 // VK_MENU (Alt)
	default:
		return 0
	}
}

func (s *Session) sendKey(vk uint32, dt uint32, nowMs int64) error {
	// miHoYo web SDK emits both generic and side-specific VKs for Shift/Ctrl/Alt:
	// key_down: generic first then specific (e.g. 17 -> 162);
	// key_up: specific first then generic (e.g. 162 -> 17).
	generic := genericModifierVK(vk)
	if generic != 0 && dt == DataTypeKeyboardDown {
		_ = s.sendInputPacket(&RtcDataChannel{
			Type: dt,
			Keyboard: &RtcKeyboard{
				KeyCode:        generic,
				RttTraceSendMs: nowMs,
			},
		})
	}
	err := s.sendInputPacket(&RtcDataChannel{
		Type: dt,
		Keyboard: &RtcKeyboard{
			KeyCode:        vk,
			RttTraceSendMs: nowMs,
		},
	})
	if err == nil && generic != 0 && dt == DataTypeKeyboardUp {
		_ = s.sendInputPacket(&RtcDataChannel{
			Type: dt,
			Keyboard: &RtcKeyboard{
				KeyCode:        generic,
				RttTraceSendMs: nowMs,
			},
		})
	}
	return err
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
	udpBridge := s.udpBridge
	dc := s.dc
	pc := s.pc
	gameToken := s.cfg.GameToken
	s.mu.Unlock()

	// Graceful StopGameReq (CmdId=20004) and wait up to 2s for StopGameRsp (CmdId=20005)
	// before tearing down WS so the cloud instance releases immediately.
	if ws != nil {
		stopReq := &StopGameReq{GameToken: gameToken}
		pkt := &Packet{CmdID: CmdStopGameReq, Msg: stopReq.Marshal()}
		frame := MarshalWSFrame(WSTypeProxy, pkt.Marshal())
		s.wsWriteMu.Lock()
		writeErr := ws.WriteMessage(websocket.BinaryMessage, frame)
		s.wsWriteMu.Unlock()
		if writeErr == nil {
			timer := time.NewTimer(2 * time.Second)
			select {
			case <-s.stopAckCh:
			case <-s.signalingDone:
			case <-timer.C:
			}
			timer.Stop()
		}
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
	if udpBridge != nil {
		udpBridge.Close()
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

func isExpiredCertErr(err error) bool {
	if err == nil {
		return false
	}
	var certErr x509.CertificateInvalidError
	if errors.As(err, &certErr) && certErr.Reason == x509.Expired {
		return true
	}
	return strings.Contains(strings.ToLower(err.Error()), "certificate has expired")
}

func isMiHoYoControlHost(host string) bool {
	h := strings.ToLower(strings.TrimSpace(host))
	return strings.HasSuffix(h, ".mhystatic.com") ||
		strings.HasSuffix(h, ".mihoyo.com") ||
		strings.HasSuffix(h, ".hoyoverse.com")
}

func makeExpiryTolerantTLSConfig(serverName string) *tls.Config {
	return &tls.Config{
		ServerName:         serverName,
		InsecureSkipVerify: true, // Manual CA-chain + hostname verification below, tolerating expired notAfter only.
		VerifyPeerCertificate: func(rawCerts [][]byte, _ [][]*x509.Certificate) error {
			if len(rawCerts) == 0 {
				return errors.New("mihoyo control channel: no peer certificates")
			}
			certs := make([]*x509.Certificate, 0, len(rawCerts))
			for _, raw := range rawCerts {
				c, err := x509.ParseCertificate(raw)
				if err != nil {
					return err
				}
				certs = append(certs, c)
			}
			leaf := certs[0]
			inters := x509.NewCertPool()
			for _, c := range certs[1:] {
				inters.AddCert(c)
			}
			verifyTime := leaf.NotBefore.Add(24 * time.Hour)
			if !verifyTime.Before(leaf.NotAfter) {
				verifyTime = leaf.NotBefore
			}
			_, err := leaf.Verify(x509.VerifyOptions{
				DNSName:       serverName,
				Intermediates: inters,
				CurrentTime:   verifyTime,
				KeyUsages:     []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
			})
			return err
		},
	}
}
