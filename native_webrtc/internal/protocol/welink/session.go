package welink

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"mime/multipart"
	"net/http"
	"net/url"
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

const (
	defaultBizRetryInterval = 800 * time.Millisecond
	defaultBizMaxAttempts   = 5
	defaultProxyWaitTimeout = 10 * time.Second
	defaultExitAckTimeout   = 500 * time.Millisecond
	defaultISPOrigin        = "https://endfield.hypergryph.com"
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

	mu           sync.Mutex
	pc           *webrtc.PeerConnection
	dc           *webrtc.DataChannel
	inboundDCs   []*webrtc.DataChannel
	ws           *websocket.Conn
	resolvedGSIP string
	resolvedPort int
	state        string
	cursorMode   string
	lastError    string
	endedReason  string
	protoReady   bool
	mouseX       int32
	mouseY       int32
	lastCurX     int32
	lastCurY     int32
	closed       bool

	oneSDKSetupCount   int
	oneSDKDevInfoFresh bool

	pendingBizMu     sync.Mutex
	pendingBiz       map[string]chan struct{}
	bizSeq           atomic.Uint64
	bizRetryInterval time.Duration
	bizMaxAttempts   int

	readyCh        chan struct{}
	stopCh         chan struct{}
	exitAckCh      chan struct{}
	exitAckOnce    sync.Once
	exitAckTimeout time.Duration
	wg             sync.WaitGroup
	dcOpen         atomic.Bool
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
		id:               id,
		gameID:           req.GameID,
		accountTag:       req.AccountTag,
		width:            w,
		height:           h,
		enableAudio:      req.EnableAudio,
		cfg:              *req.WeLink,
		frames:           fb,
		videoDec:         vdec,
		audioDec:         adec,
		events:           session.NewEventHub(64),
		oneSDK:           NewOneSDKResponderFromWeLink(req.WeLink),
		state:            session.StateConnecting,
		cursorMode:       "show",
		pendingBiz:       make(map[string]chan struct{}),
		bizRetryInterval: defaultBizRetryInterval,
		bizMaxAttempts:   defaultBizMaxAttempts,
		readyCh:          make(chan struct{}),
		stopCh:           make(chan struct{}),
		exitAckCh:        make(chan struct{}),
		exitAckTimeout:   defaultExitAckTimeout,
	}, nil
}

func (s *Session) ID() string       { return s.id }
func (s *Session) Protocol() string { return "welink" }

type gsIPEntry struct {
	Type   string `json:"type"`
	LineIP string `json:"lineIp"`
	IP     string `json:"ip"`
}

func parseMajorVersion(ver string) int {
	ver = strings.TrimSpace(ver)
	if ver == "" {
		return 0
	}
	parts := strings.SplitN(ver, ".", 2)
	major, err := strconv.Atoi(strings.TrimSpace(parts[0]))
	if err != nil {
		return 0
	}
	return major
}

// ResolveGSIP resolves either a plain IP string or a multi-ISP JSON array string
// ([{"type":"CTCC","lineIp":"1.2.3.4"}, ...]) via optional POST {ispURL}/sdk_api/web/getIsp
// with fallback to the first valid lineIp.
func ResolveGSIP(ctx context.Context, rawGSIP string, ispURL string, tenantKey string, origin ...string) string {
	trimmed := strings.TrimSpace(rawGSIP)
	if trimmed == "" {
		return ""
	}
	if !strings.HasPrefix(trimmed, "[") && !strings.Contains(trimmed, `"lineIp"`) && !strings.Contains(trimmed, `"type"`) {
		return trimmed
	}

	var entries []gsIPEntry
	if err := json.Unmarshal([]byte(trimmed), &entries); err != nil || len(entries) == 0 {
		return trimmed
	}

	orig := ""
	if len(origin) > 0 {
		orig = origin[0]
	}

	if strings.TrimSpace(ispURL) != "" {
		if ispType := queryISPType(ctx, strings.TrimSpace(ispURL), strings.TrimSpace(tenantKey), orig); ispType != "" {
			for _, e := range entries {
				if strings.EqualFold(strings.TrimSpace(e.Type), ispType) {
					if ip := strings.TrimSpace(e.LineIP); ip != "" {
						return ip
					}
					if ip := strings.TrimSpace(e.IP); ip != "" {
						return ip
					}
				}
			}
		}
	}

	for _, e := range entries {
		if ip := strings.TrimSpace(e.LineIP); ip != "" {
			return ip
		}
		if ip := strings.TrimSpace(e.IP); ip != "" {
			return ip
		}
	}
	return ""
}

func normalizeOrigin(raw string) string {
	o := strings.TrimSpace(raw)
	if o == "" {
		return defaultISPOrigin
	}
	if u, err := url.Parse(o); err == nil && u.Scheme != "" && u.Host != "" {
		return u.Scheme + "://" + u.Host
	}
	return strings.TrimRight(o, "/")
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

func queryISPType(ctx context.Context, ispURL string, tenantKey string, origin string) string {
	endpoint := strings.TrimRight(ispURL, "/") + "/sdk_api/web/getIsp"
	if strings.HasSuffix(strings.TrimRight(ispURL, "/"), "/sdk_api/web/getIsp") {
		endpoint = strings.TrimRight(ispURL, "/")
	}

	var body bytes.Buffer
	mw := multipart.NewWriter(&body)
	var ridBytes [8]byte
	_, _ = rand.Read(ridBytes[:])
	_ = mw.WriteField("requestId", hex.EncodeToString(ridBytes[:]))
	if tenantKey != "" {
		_ = mw.WriteField("tenantKey", tenantKey)
	}
	_ = mw.Close()

	reqCtx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(reqCtx, http.MethodPost, endpoint, &body)
	if err != nil {
		return ""
	}
	orig := normalizeOrigin(origin)
	req.Header.Set("Content-Type", mw.FormDataContentType())
	req.Header.Set("Origin", orig)
	req.Header.Set("Referer", orig+"/")

	client := &http.Client{Timeout: 3 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return ""
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return ""
	}

	var parsed map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&parsed); err != nil {
		return ""
	}
	if !isGetISPSuccessCode(parsed) {
		return ""
	}
	return extractISPFromResponse(parsed)
}

func isGetISPSuccessCode(m map[string]any) bool {
	if m == nil {
		return false
	}
	rawCode, ok := m["code"]
	if !ok {
		return false
	}
	switch v := rawCode.(type) {
	case float64:
		return v == 200
	case int:
		return v == 200
	case string:
		return strings.TrimSpace(v) == "200"
	default:
		return false
	}
}

func extractISPFromResponse(m map[string]any) string {
	if m == nil {
		return ""
	}
	for _, k := range []string{"type", "isp", "ispType", "lineType"} {
		if s, ok := m[k].(string); ok && strings.TrimSpace(s) != "" {
			return strings.TrimSpace(s)
		}
	}
	for _, nestKey := range []string{"data", "result"} {
		if v, ok := m[nestKey]; ok {
			switch tv := v.(type) {
			case string:
				if strings.TrimSpace(tv) != "" {
					return strings.TrimSpace(tv)
				}
			case map[string]any:
				if found := extractISPFromResponse(tv); found != "" {
					return found
				}
			}
		}
	}
	return ""
}

// ResolveEffectivePort applies the WeLink gsVer >= 5 -> gsPort rule.
func ResolveEffectivePort(webrtcPort int, gsVer string, gsPort int) int {
	if parseMajorVersion(gsVer) >= 5 && gsPort > 0 {
		return gsPort
	}
	if webrtcPort > 0 {
		return webrtcPort
	}
	return gsPort
}

func (s *Session) resolveEndpoints(ctx context.Context) (wsURL string, gsURL string, gsIP string, port int) {
	port = ResolveEffectivePort(s.cfg.WebRTCPort, s.cfg.GSVer, s.cfg.GSPort)
	gsIP = ResolveGSIP(ctx, s.cfg.GSIP, s.cfg.ISPURL, s.cfg.TenantKey, s.cfg.Origin)

	gsURL = strings.TrimSpace(s.cfg.GSURL)
	gsURLBroken := strings.Contains(gsURL, "[") || strings.Contains(gsURL, `"`)
	if (gsURL == "" || gsURLBroken) && gsIP != "" && port > 0 {
		gsURL = fmt.Sprintf("ws://%s:%d", gsIP, port)
	} else if parseMajorVersion(s.cfg.GSVer) >= 5 && s.cfg.GSPort > 0 && gsIP != "" {
		gsURL = fmt.Sprintf("ws://%s:%d", gsIP, port)
	}

	wsURL = strings.TrimSpace(s.cfg.WSURL)
	if wsURL == "" && strings.TrimSpace(s.cfg.SignalDomain) != "" {
		wsURL = strings.TrimRight(strings.TrimSpace(s.cfg.SignalDomain), "/") + "/ws-proxy"
	}
	if wsURL == "" {
		wsURL = gsURL
	}
	if wsURL != "" && gsURL != "" && wsURL != gsURL && !s.cfg.IsOldGS {
		if u, err := url.Parse(wsURL); err == nil && (u.Path == "" || u.Path == "/") {
			u.Path = "/ws-proxy"
			wsURL = u.String()
		}
	}
	return wsURL, gsURL, gsIP, port
}

// BuildClientSDPInfo builds the live WelinkCloudGame 5.15.x client sdpInfo JSON when sdp_info is empty or "{}".
func (s *Session) BuildClientSDPInfo() string {
	if len(s.cfg.SDPInfo) > 0 {
		raw := strings.TrimSpace(string(s.cfg.SDPInfo))
		if len(raw) >= 2 && raw[0] == '"' {
			var unq string
			if json.Unmarshal(s.cfg.SDPInfo, &unq) == nil {
				raw = strings.TrimSpace(unq)
			}
		}
		if raw != "" && raw != "null" && raw != "{}" {
			return raw
		}
	}

	decode := s.cfg.CodecType
	if decode <= 0 {
		decode = 18
	}
	ver := strings.TrimSpace(s.cfg.SDKVersion)
	if ver == "" {
		ver = "5.15.3.260622023945-wlweb-release"
	}
	userID := strings.TrimSpace(s.cfg.UserID)
	if userID == "" && s.cfg.OneSDKLogin != nil {
		userID = strings.TrimSpace(s.cfg.OneSDKLogin.UserID)
	}
	if userID == "" {
		userID = strings.TrimSpace(s.cfg.OneSDKUID)
	}

	sdpObj := map[string]any{
		"local": map[string]any{
			"v":             ver,
			"os":            "WINDOWS",
			"t":             "h5",
			"dpi":           0,
			"decode":        decode,
			"sample_rate":   48000,
			"channel":       2,
			"audio_format":  "opus",
			"screen_width":  s.width,
			"screen_height": s.height,
		},
		"user": map[string]any{
			"u": userID,
			"t": s.cfg.GSMToken,
			"p": s.cfg.PlayerID,
			"r": s.cfg.PlayerRole,
		},
		"function": map[string]any{
			"tr_file_pb":     0,
			"tr_json_pb":     0,
			"input_ver":      []int{1, 2, 3},
			"support_cmd_v2": true,
		},
		"net": map[string]any{
			"t": "connected",
		},
	}
	raw, _ := json.Marshal(sdpObj)
	return string(raw)
}

// Start connects to WeLink signaling WS, negotiates ws-proxy handshake + WebRTC offer/answer, and opens the "welink" DataChannel.
func (s *Session) Start(ctx context.Context) error {
	wsURL, gsURL, gsIP, port := s.resolveEndpoints(ctx)
	if wsURL == "" {
		return errors.New("welink: ws_url or gs_url is required")
	}
	if gsURL == "" {
		if u, err := url.Parse(wsURL); err == nil && strings.HasSuffix(strings.TrimRight(u.Path, "/"), "/ws-proxy") {
			err := errors.New("welink: ws-proxy requires non-empty gs_url or gs_ip+port")
			s.setError(err.Error())
			return err
		}
	}

	s.mu.Lock()
	s.resolvedGSIP = gsIP
	s.resolvedPort = port
	s.mu.Unlock()

	// Configure pion MediaEngine with ONLY the codecs cgm-webrtc can decode (H.264 + Opus),
	// and register default RTCP interceptors (NACK + Receiver Reports) so UDP packet loss
	// triggers retransmission instead of corrupting the H.264 reference picture buffer.
	me := &webrtc.MediaEngine{}
	if err := media.RegisterSupportedCodecs(me); err != nil {
		return fmt.Errorf("welink: register codecs: %w", err)
	}
	ir := &interceptor.Registry{}
	if err := webrtc.RegisterDefaultInterceptors(me, ir); err != nil {
		return fmt.Errorf("welink: register interceptors: %w", err)
	}
	se := webrtc.SettingEngine{}
	se.BufferFactory = func(packetType packetio.BufferPacketType, _ uint32) io.ReadWriteCloser {
		buf := packetio.NewBuffer()
		if packetType == packetio.RTPBufferPacket {
			buf.SetLimitSize(4 * 1024 * 1024)
		}
		return buf
	}
	api := webrtc.NewAPI(
		webrtc.WithSettingEngine(se),
		webrtc.WithMediaEngine(me),
		webrtc.WithInterceptorRegistry(ir),
	)
	pc, err := api.NewPeerConnection(webrtc.Configuration{})
	if err != nil {
		return fmt.Errorf("welink: NewPeerConnection: %w", err)
	}

	if _, err := pc.AddTransceiverFromKind(webrtc.RTPCodecTypeVideo, webrtc.RTPTransceiverInit{
		Direction: webrtc.RTPTransceiverDirectionRecvonly,
	}); err != nil {
		_ = pc.Close()
		return fmt.Errorf("welink: add video transceiver: %w", err)
	}
	if _, err := pc.AddTransceiverFromKind(webrtc.RTPCodecTypeAudio, webrtc.RTPTransceiverInit{
		Direction: webrtc.RTPTransceiverDirectionRecvonly,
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
	log.Printf("[welink:%s] ws connected url=%s gs_url=%s", s.id, redactURL(wsURL), redactURL(gsURL))

	// Step 1: ws-proxy handshake — send ONLY {"gsUrl": ...} (include auth/verify only when legacy isOldGS is true),
	// and WAIT for the proxy's {"code": 0, ...} connected reply before sending the SDP offer.
	if gsURL != "" && wsURL != gsURL {
		initMsg := map[string]any{"gsUrl": gsURL}
		if s.cfg.IsOldGS {
			if s.cfg.Auth != "" {
				initMsg["auth"] = s.cfg.Auth
			}
			if s.cfg.Verify != "" {
				initMsg["verify"] = s.cfg.Verify
			}
		}
		if err := wsConn.WriteJSON(initMsg); err != nil {
			s.setError(fmt.Sprintf("write gsUrl failed: %v", err))
			_ = s.Close()
			return err
		}
		if err := waitWSProxyConnected(ctx, wsConn); err != nil {
			s.setError(err.Error())
			_ = s.Close()
			return err
		}
		log.Printf("[welink:%s] ws-proxy connected gs_url=%s", s.id, redactURL(gsURL))
	} else if s.cfg.IsOldGS && (s.cfg.Auth != "" || s.cfg.Verify != "") {
		initMsg := map[string]any{}
		if s.cfg.Auth != "" {
			initMsg["auth"] = s.cfg.Auth
		}
		if s.cfg.Verify != "" {
			initMsg["verify"] = s.cfg.Verify
		}
		if err := wsConn.WriteJSON(initMsg); err != nil {
			s.setError(fmt.Sprintf("write legacy auth failed: %v", err))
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

	// Spawn signaling reader loop in background so Start returns promptly once offer is sent.
	s.wg.Add(1)
	go s.signalingLoop(wsConn, pc)
	return nil
}

func waitWSProxyConnected(ctx context.Context, wsConn *websocket.Conn) error {
	deadline := time.Now().Add(defaultProxyWaitTimeout)
	if d, ok := ctx.Deadline(); ok && d.Before(deadline) {
		deadline = d
	}
	_ = wsConn.SetReadDeadline(deadline)
	defer func() {
		_ = wsConn.SetReadDeadline(time.Time{})
	}()

	done := make(chan struct{})
	defer close(done)
	go func() {
		select {
		case <-ctx.Done():
			_ = wsConn.SetReadDeadline(time.Now())
		case <-done:
		}
	}()

	for {
		_, raw, err := wsConn.ReadMessage()
		if err != nil {
			if ctx.Err() != nil {
				return fmt.Errorf("welink ws-proxy connect cancelled: %w", ctx.Err())
			}
			return fmt.Errorf("welink ws-proxy connect wait failed: %w", err)
		}
		var reply struct {
			Code    *int   `json:"code"`
			Message string `json:"message"`
			Msg     string `json:"msg"`
		}
		if err := json.Unmarshal(raw, &reply); err != nil {
			continue
		}
		if reply.Code == nil {
			continue
		}
		if *reply.Code == 0 {
			return nil
		}
		msg := strings.TrimSpace(reply.Message)
		if msg == "" {
			msg = strings.TrimSpace(reply.Msg)
		}
		return fmt.Errorf("welink ws-proxy error (code=%d): %s", *reply.Code, msg)
	}
}

func (s *Session) wirePeerCallbacks(pc *webrtc.PeerConnection, dc *webrtc.DataChannel) {
	pc.OnConnectionStateChange(func(st webrtc.PeerConnectionState) {
		log.Printf("[welink:%s] pc state=%s", s.id, st.String())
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
		log.Printf("[welink:%s] onTrack kind=%s mime=%s pt=%d ssrc=%d",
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

	// x86 WeLink GS sends server->client SimpleCmd over a server-initiated DataChannel.
	pc.OnDataChannel(func(inDC *webrtc.DataChannel) {
		if inDC == nil {
			return
		}
		log.Printf("[welink:%s] pc.OnDataChannel label=%q", s.id, inDC.Label())
		s.mu.Lock()
		if s.closed {
			s.mu.Unlock()
			_ = inDC.Close()
			return
		}
		for _, existing := range s.inboundDCs {
			if existing == inDC {
				s.mu.Unlock()
				return
			}
		}
		s.inboundDCs = append(s.inboundDCs, inDC)
		s.mu.Unlock()

		inDC.OnMessage(func(msg webrtc.DataChannelMessage) {
			s.handleDataChannelMessage(inDC, msg)
		})
	})

	dc.OnOpen(func() {
		log.Printf("[welink:%s] dc.OnOpen label=%q", s.id, dc.Label())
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

func (s *Session) activeSendDC(fallback *webrtc.DataChannel) *webrtc.DataChannel {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.dc != nil && s.dc.ReadyState() == webrtc.DataChannelStateOpen {
		return s.dc
	}
	if fallback != nil && fallback.ReadyState() == webrtc.DataChannelStateOpen {
		return fallback
	}
	for _, inDC := range s.inboundDCs {
		if inDC != nil && inDC.ReadyState() == webrtc.DataChannelStateOpen {
			return inDC
		}
	}
	return s.dc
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
			s.mu.Lock()
			gsIP := s.resolvedGSIP
			port := s.resolvedPort
			s.mu.Unlock()
			if gsIP != "" && port > 0 {
				answerSDP = RewriteAnswerCandidates(answerSDP, gsIP, port)
			}
			if err := pc.SetRemoteDescription(webrtc.SessionDescription{
				Type: webrtc.SDPTypeAnswer,
				SDP:  answerSDP,
			}); err != nil {
				log.Printf("[welink:%s] sdp answer SetRemoteDescription error: %v", s.id, err)
				s.setError(fmt.Sprintf("SetRemoteDescription: %v", err))
				return
			}
			log.Printf("[welink:%s] sdp answer applied (rewrote_candidates=%v)", s.id, gsIP != "" && port > 0)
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
					log.Printf("[welink:%s] requested keyframe (PLI+FIR seq=%d reason=%s)", s.id, seq, reason)
				}
			}
		}
	}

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
				sendPLI(900*time.Millisecond, "")
			}
		}
	}()
	defer close(pliDone)

	// Decouple network RTP reading from CGO FFmpeg decoding / sws_scale so
	// high-bitrate 1080p60 bursts never stall track.ReadRTP() and drop packets.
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
				log.Printf("[welink:%s] video decode error (%d/3): %v", s.id, decodeErrCount, err)
			}
			sendPLI(500*time.Millisecond, "decode_error")
			continue
		}
		if n > 0 {
			lastDecodedAt = time.Now()
			if !firstFrameLogged {
				firstFrameLogged = true
				fw, fh, _, cs, _ := s.frames.Stats()
				log.Printf("[welink:%s] first video frame decoded %dx%d color_space=%s", s.id, fw, fh, cs)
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

func (s *Session) startHeartbeatLoops() {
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
				if dc := s.activeSendDC(nil); dc != nil && dc.ReadyState() == webrtc.DataChannelStateOpen {
					hb := NewHeartbeatCmd(time.Now().UnixMilli())
					_ = dc.Send(hb.Marshal())
				}
			case <-kaTicker.C:
				if dc := s.activeSendDC(nil); dc != nil && dc.ReadyState() == webrtc.DataChannelStateOpen {
					ka := NewKeepAliveCtrlMsg()
					_ = dc.Send(ka.Marshal())
				}
			}
		}
	}()
}

func (s *Session) handleDataChannelMessage(inDC *webrtc.DataChannel, msg webrtc.DataChannelMessage) {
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
			sendDC := s.activeSendDC(inDC)
			if sendDC != nil && sendDC.ReadyState() == webrtc.DataChannelStateOpen {
				localIm := NewLocalImCmd()
				_ = sendDC.Send(localIm.Marshal())

				chType := NewChannelTypeCmd()
				_ = sendDC.Send(chType.Marshal())

				sdpInfo := s.BuildClientSDPInfo()
				packed := NewPackedDataCmd(sdpInfo, s.cfg.PackedData)
				_ = sendDC.Send(packed.Marshal())
				log.Printf("[welink:%s] protoVersion=%q received -> sent LocalIm + ChannelType + PackedData (packed_len=%d sdp_len=%d)",
					s.id, cmd.Arg, len(packed.Data), len(sdpInfo))
			} else {
				log.Printf("[welink:%s] protoVersion=%q received but send DC not open", s.id, cmd.Arg)
			}
			s.startHeartbeatLoops()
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

	case "BusinessDataConfirm":
		s.ackPendingBiz(cmd.Arg)

	case "BusinessData", "来自游戏的数据":
		// Immediately send BusinessDataConfirm ACK with matching sequence Arg.
		if sendDC := s.activeSendDC(inDC); sendDC != nil && sendDC.ReadyState() == webrtc.DataChannelStateOpen {
			ack := NewBusinessDataConfirmCmd(cmd.Arg)
			_ = sendDC.Send(ack.Marshal())
		}

		// Live WelinkCloudGame 5.15.x: try decoding cmd.Data as inner SimpleCmd f;
		// if strings.HasPrefix(f.Arg2, "wl"), dispatch as keyed game data (key=f.Cmd, data=f.Data),
		// otherwise dispatch as unkeyed game data (data=cmd.Data).
		if inner, ierr := UnmarshalSimpleCmd(cmd.Data); ierr == nil && strings.HasPrefix(inner.Arg2, "wl") {
			s.events.Publish(session.Event{
				Type:    "game_data_with_key",
				Key:     inner.Cmd,
				Payload: string(inner.Data),
			})
			return
		}

		s.handleUnkeyedGameData(cmd.Data)

	case "onGameData":
		raw := cmd.Data
		if len(raw) == 0 && cmd.Arg != "" {
			raw = []byte(cmd.Arg)
		}
		s.handleUnkeyedGameData(raw)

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

	case "GameExit", "GameExitV2", "Offline", "OfflineV2", "踢下线", "onExitGame", "ExitGame", "KickOut":
		reason := cmd.Arg
		if reason == "" {
			reason = cmd.Cmd
		}
		log.Printf("[welink:%s] server exit cmd=%q reason=%q", s.id, cmd.Cmd, reason)
		s.markEnded(reason)
		s.exitAckOnce.Do(func() {
			close(s.exitAckCh)
		})
		s.events.Publish(session.Event{Type: "session_ended", Reason: reason, Payload: reason})
	}
}

func (s *Session) handleUnkeyedGameData(raw []byte) {
	var decoded map[string]any
	if s.oneSDK != nil {
		reply, handled, dec, err := s.oneSDK.HandleGameData(raw)
		decoded = dec
		if err == nil && handled {
			rpcType, _ := dec["type"].(string)
			log.Printf("[welink:%s] OneSDK RPC handled type=%q reply_len=%d", s.id, rpcType, len(reply))
			if len(reply) > 0 {
				_ = s.sendDataToGameReliable(reply)
			}
			s.maybeProactivelyPushOneSDKDeviceInfo(rpcType, len(reply) > 0 && reply[0] != '{')
		}
	}
	s.events.Publish(session.Event{
		Type:    "game_data",
		Payload: string(raw),
		Data:    decoded,
	})
}

// maybeProactivelyPushOneSDKDeviceInfo works around an NTE hot-update ("需要重启应用 -> 重启")
// bug where the restarted game process invokes activitySDK_setupSDK and onesdkLogin without
// re-requesting onesdkGetDeviceInfo, losing platformOS=22 and falling back to Mobile Touch HUD
// (breaking PC hotkeys like F1/F2/F5/WASD).
func (s *Session) maybeProactivelyPushOneSDKDeviceInfo(rpcType string, encrypted bool) {
	if s.oneSDK == nil {
		return
	}
	var shouldPush bool
	s.mu.Lock()
	switch rpcType {
	case "onesdkGetDeviceInfo":
		s.oneSDKDevInfoFresh = true
	case "activitySDK_setupSDK":
		shouldPush = !s.oneSDKDevInfoFresh
		s.oneSDKSetupCount++
		s.oneSDKDevInfoFresh = false
	case "onesdkLogin":
		shouldPush = s.oneSDKSetupCount >= 2 && !s.oneSDKDevInfoFresh
	}
	setupCount := s.oneSDKSetupCount
	s.mu.Unlock()

	if !shouldPush {
		return
	}
	devReply, err := s.oneSDK.BuildDeviceInfoReply(encrypted)
	if err != nil || len(devReply) == 0 {
		return
	}
	log.Printf("[welink:%s] OneSDK proactive onesdkGetDeviceInfo push after %q (setup_count=%d reply_len=%d)",
		s.id, rpcType, setupCount, len(devReply))
	_ = s.sendDataToGameReliable(devReply)
}

func (s *Session) ackPendingBiz(seqArg string) {
	s.pendingBizMu.Lock()
	ch, ok := s.pendingBiz[seqArg]
	if ok {
		delete(s.pendingBiz, seqArg)
		close(ch)
	}
	s.pendingBizMu.Unlock()
}

func (s *Session) sendReliableGameData(idxStr string, cmd SimpleCmd) error {
	if err := s.sendSimpleCmd(cmd); err != nil {
		return err
	}

	ackCh := make(chan struct{})
	s.pendingBizMu.Lock()
	if old, exists := s.pendingBiz[idxStr]; exists {
		close(old)
	}
	s.pendingBiz[idxStr] = ackCh
	s.pendingBizMu.Unlock()

	interval := s.bizRetryInterval
	if interval <= 0 {
		interval = defaultBizRetryInterval
	}
	maxAttempts := s.bizMaxAttempts
	if maxAttempts <= 0 {
		maxAttempts = defaultBizMaxAttempts
	}

	s.wg.Add(1)
	go func() {
		defer s.wg.Done()
		defer func() {
			s.pendingBizMu.Lock()
			if cur, ok := s.pendingBiz[idxStr]; ok && cur == ackCh {
				delete(s.pendingBiz, idxStr)
			}
			s.pendingBizMu.Unlock()
		}()

		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		for attempt := 1; attempt < maxAttempts; attempt++ {
			select {
			case <-ackCh:
				return
			case <-s.stopCh:
				return
			case <-ticker.C:
				if err := s.sendSimpleCmd(cmd); err != nil {
					return
				}
			}
		}
	}()
	return nil
}

func (s *Session) sendDataToGameReliable(data []byte) error {
	idx := int(s.bizSeq.Add(1) - 1)
	cmd := NewSendDataToGameCmd(data, idx)
	return s.sendReliableGameData(strconv.Itoa(idx), cmd)
}

func (s *Session) sendDataToGameWithKeyReliable(data []byte, key string) error {
	idx := int(s.bizSeq.Add(1) - 1)
	cmd := NewSendDataToGameWithKeyCmd(data, key, idx)
	return s.sendReliableGameData(strconv.Itoa(idx), cmd)
}

func (s *Session) sendSimpleCmd(cmd SimpleCmd) error {
	s.mu.Lock()
	closed := s.closed
	s.mu.Unlock()
	if closed {
		return errors.New("welink session closed")
	}
	dc := s.activeSendDC(nil)
	if dc == nil || dc.ReadyState() != webrtc.DataChannelStateOpen {
		return errors.New("welink data channel not open")
	}
	return dc.Send(cmd.Marshal())
}

// SendGameData sends in-band game RPC payload over DataToGameWithKey (if key != "") or SendDataToGame
// with 800ms reliable retry until BusinessDataConfirm arrives.
func (s *Session) SendGameData(_ context.Context, key string, payload string) error {
	if key != "" {
		return s.sendDataToGameWithKeyReliable([]byte(payload), key)
	}
	return s.sendDataToGameReliable([]byte(payload))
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
		// Give UE5/Slate UI at least one frame to register pointer hover before StateDown.
		if err := sleepCtx(ctx, 30*time.Millisecond); err != nil {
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
	inDCs := append([]*webrtc.DataChannel(nil), s.inboundDCs...)
	pc := s.pc
	ws := s.ws
	s.mu.Unlock()

	// Graceful WeLink exit command before tearing down transport, waiting briefly for
	// server GameExit/Offline acknowledgement so the remote VM releases promptly.
	sendDC := dc
	if sendDC == nil || sendDC.ReadyState() != webrtc.DataChannelStateOpen {
		for _, inDC := range inDCs {
			if inDC != nil && inDC.ReadyState() == webrtc.DataChannelStateOpen {
				sendDC = inDC
				break
			}
		}
	}
	if sendDC != nil && sendDC.ReadyState() == webrtc.DataChannelStateOpen {
		exitCmd := NewExitGameCmd()
		if err := sendDC.Send(exitCmd.Marshal()); err == nil {
			waitTimeout := s.exitAckTimeout
			if waitTimeout <= 0 {
				waitTimeout = defaultExitAckTimeout
			}
			select {
			case <-s.exitAckCh:
				log.Printf("[welink:%s] received server exit ack before teardown", s.id)
			case <-time.After(waitTimeout):
			}
		}
	}

	close(s.stopCh)

	if ws != nil {
		_ = ws.Close()
	}
	if dc != nil {
		_ = dc.Close()
	}
	for _, inDC := range inDCs {
		if inDC != nil {
			_ = inDC.Close()
		}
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
