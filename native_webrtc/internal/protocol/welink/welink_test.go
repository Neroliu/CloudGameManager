package welink

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/input"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/media"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/session"
	"github.com/pion/webrtc/v4"
	pionmedia "github.com/pion/webrtc/v4/pkg/media"
)

func TestSimpleCmdAndInputOPDataRoundTrip(t *testing.T) {
	// Verify field 5 (Arg2) + ChannelType + LocalIm + SendDataToGame + DataToGameWithKey + BusinessDataConfirm.
	chType := NewChannelTypeCmd()
	gotCh, err := UnmarshalSimpleCmd(chType.Marshal())
	if err != nil {
		t.Fatalf("UnmarshalSimpleCmd(ChannelType): %v", err)
	}
	if gotCh.Cmd != "ChannelType" || gotCh.Arg != "主通道" || string(gotCh.Data) != "501500001" ||
		gotCh.Arg1 != "0" || gotCh.Arg2 != "23" {
		t.Fatalf("ChannelType fields mismatch: %+v", gotCh)
	}

	localIm := NewLocalImCmd()
	gotIm, err := UnmarshalSimpleCmd(localIm.Marshal())
	if err != nil || gotIm.Cmd != "LocalIm" || gotIm.Arg != "1" {
		t.Fatalf("LocalIm mismatch: %+v err=%v", gotIm, err)
	}

	rawBin := []byte{0x00, 0x20, 0xff, 0x80, 0x0a, 0x0d, 0xfe}
	sendCmd := NewSendDataToGameCmd(rawBin, 7)
	gotSend, err := UnmarshalSimpleCmd(sendCmd.Marshal())
	if err != nil {
		t.Fatalf("UnmarshalSimpleCmd(SendDataToGame): %v", err)
	}
	if gotSend.Cmd != "SendDataToGame" || !bytes.Equal([]byte(gotSend.Arg), rawBin) || len(gotSend.Data) != 0 || gotSend.Arg1 != "7" {
		t.Fatalf("SendDataToGame wire mismatch: cmd=%q arg=%x data=%x arg1=%q", gotSend.Cmd, []byte(gotSend.Arg), gotSend.Data, gotSend.Arg1)
	}

	keyCmd := NewSendDataToGameWithKeyCmd([]byte(`{"LoginCode":1}`), "OnCloudGameLogin", 12)
	gotKey, err := UnmarshalSimpleCmd(keyCmd.Marshal())
	if err != nil {
		t.Fatalf("UnmarshalSimpleCmd(DataToGameWithKey): %v", err)
	}
	if gotKey.Cmd != "DataToGameWithKey" || gotKey.Arg != "12" || string(gotKey.Data) != `{"LoginCode":1}` || gotKey.Arg1 != "OnCloudGameLogin" {
		t.Fatalf("DataToGameWithKey wire mismatch: %+v", gotKey)
	}

	ackCmd := NewBusinessDataConfirmCmd("99")
	gotAck, err := UnmarshalSimpleCmd(ackCmd.Marshal())
	if err != nil || gotAck.Cmd != "BusinessDataConfirm" || gotAck.Arg != "99" {
		t.Fatalf("BusinessDataConfirm mismatch: %+v err=%v", gotAck, err)
	}

	ctrl := NewCtrlMsg(
		OneInputOPData{
			InputOP:    OpMouseMov,
			InputState: StateDefault,
			Value:      0,
			CursorPos:  &CoordinatePos{X: 960, Y: 540},
			MousePos:   &CoordinatePos{X: -45, Y: 120},
			OPDevice:   DeviceMouse,
		},
		OneInputOPData{
			InputOP:    87, // 'W'
			InputState: StateDown,
			OPDevice:   DeviceKeyboard,
		},
		OneInputOPData{
			InputOP:    OpMouseWheel,
			InputState: StateDefault,
			Value:      -120,
			CursorPos:  &CoordinatePos{X: 100, Y: 200},
			OPDevice:   DeviceMouse,
		},
	)

	wire := ctrl.Marshal()
	gotCmd, err := UnmarshalSimpleCmd(wire)
	if err != nil {
		t.Fatalf("UnmarshalSimpleCmd: %v", err)
	}
	if gotCmd.Cmd != "CtrlMsg" {
		t.Fatalf("Cmd = %q, want CtrlMsg", gotCmd.Cmd)
	}
	gotOps, err := UnmarshalInputOPData(gotCmd.Data)
	if err != nil {
		t.Fatalf("UnmarshalInputOPData: %v", err)
	}
	if len(gotOps.Ops) != 3 {
		t.Fatalf("len(Ops) = %d, want 3", len(gotOps.Ops))
	}

	// Verify PackedData writes raw []byte(EncodeURI(packedData)) in protobuf field 3 (NOT Base64 ASCII!).
	rawPacked := "a=1&b=测试 space"
	wantURI := EncodeURI(rawPacked)
	packed := NewPackedDataCmd(`{"width":1920}`, rawPacked)
	gotPacked, err := UnmarshalSimpleCmd(packed.Marshal())
	if err != nil {
		t.Fatalf("UnmarshalSimpleCmd(PackedData): %v", err)
	}
	if gotPacked.Cmd != "PackedData" || gotPacked.Arg != `{"width":1920}` {
		t.Fatalf("PackedData header mismatch: %+v", gotPacked)
	}
	if !bytes.Equal(gotPacked.Data, []byte(wantURI)) {
		t.Fatalf("PackedData field 3 = %q, want raw EncodeURI bytes %q", string(gotPacked.Data), wantURI)
	}
	if b64 := base64.StdEncoding.EncodeToString([]byte(wantURI)); bytes.Equal(gotPacked.Data, []byte(b64)) {
		t.Fatalf("PackedData field 3 must NOT be Base64-encoded ASCII: %q", string(gotPacked.Data))
	}
	if !strings.Contains(string(gotPacked.Data), "%20") || !strings.Contains(string(gotPacked.Data), "a=1&b=") {
		t.Fatalf("unexpected encoded packed data: %q", string(gotPacked.Data))
	}
}

func TestOneSDKAES128CBCRawBinaryResponder(t *testing.T) {
	resp := NewOneSDKResponder(&session.OneSDKLoginConfig{
		AESKey:     DefaultOneSDKAESKey,
		AESIV:      DefaultOneSDKAESIV,
		Token:      "one-token-xyz",
		UserID:     "uid-42",
		UserIP:     "1.2.3.4",
		DeviceID:   "yhweb_test_dev",
		DeviceInfo: json.RawMessage(`{"deviceRAM":"16384"}`),
	})

	// 1. onesdkLogin with raw binary AES-128-CBC ciphertext (NO Base64!).
	reqPlain := []byte(`{"type":"onesdkLogin"}`)
	encReq, err := EncryptAES128CBC(reqPlain, DefaultOneSDKAESKey, DefaultOneSDKAESIV)
	if err != nil {
		t.Fatalf("EncryptAES128CBC: %v", err)
	}
	if len(encReq)%16 != 0 {
		t.Fatalf("raw AES ciphertext must be multiple of 16 bytes, got %d", len(encReq))
	}

	replyEnc, handled, decoded, err := resp.HandleGameData(encReq)
	if err != nil {
		t.Fatalf("HandleGameData(onesdkLogin): %v", err)
	}
	if !handled || decoded["type"] != "onesdkLogin" {
		t.Fatalf("unexpected handled=%v decoded=%+v", handled, decoded)
	}
	if len(replyEnc)%16 != 0 {
		t.Fatalf("expected raw binary AES ciphertext reply, got len=%d", len(replyEnc))
	}

	replyPlain, err := DecryptAES128CBC(replyEnc, DefaultOneSDKAESKey, DefaultOneSDKAESIV)
	if err != nil {
		t.Fatalf("DecryptAES128CBC(reply): %v", err)
	}
	var out struct {
		Type   string         `json:"type"`
		Result map[string]any `json:"result"`
	}
	if err := json.Unmarshal(replyPlain, &out); err != nil {
		t.Fatalf("unmarshal reply: %v (%s)", err, string(replyPlain))
	}
	if out.Type != "onesdkLogin" || out.Result["status"] != "success" ||
		out.Result["token"] != "one-token-xyz" || out.Result["userId"] != "uid-42" || out.Result["userIp"] != "1.2.3.4" {
		t.Fatalf("unexpected onesdkLogin reply: %+v", out)
	}

	// 2. onesdkGetUserIP
	encIPReq, _ := EncryptAES128CBC([]byte(`{"type":"onesdkGetUserIP"}`), DefaultOneSDKAESKey, DefaultOneSDKAESIV)
	replyIP, handled, _, err := resp.HandleGameData(encIPReq)
	if err != nil || !handled {
		t.Fatalf("HandleGameData(onesdkGetUserIP): handled=%v err=%v", handled, err)
	}
	plainIP, err := DecryptAES128CBC(replyIP, DefaultOneSDKAESKey, DefaultOneSDKAESIV)
	if err != nil {
		t.Fatalf("DecryptAES128CBC(onesdkGetUserIP): %v", err)
	}
	if string(plainIP) != `{"result":{"userIp":"1.2.3.4"},"type":"onesdkGetUserIP"}` {
		t.Fatalf("unexpected onesdkGetUserIP reply: %s", string(plainIP))
	}

	// 3. onesdkGetDeviceInfo (verify merged defaults + overrides)
	encDevReq, _ := EncryptAES128CBC([]byte(`{"type":"onesdkGetDeviceInfo"}`), DefaultOneSDKAESKey, DefaultOneSDKAESIV)
	replyDev, handled, _, err := resp.HandleGameData(encDevReq)
	if err != nil || !handled {
		t.Fatalf("HandleGameData(onesdkGetDeviceInfo): handled=%v err=%v", handled, err)
	}
	plainDev, err := DecryptAES128CBC(replyDev, DefaultOneSDKAESKey, DefaultOneSDKAESIV)
	if err != nil {
		t.Fatalf("DecryptAES128CBC(onesdkGetDeviceInfo): %v", err)
	}
	var devOut struct {
		Type   string         `json:"type"`
		Result map[string]any `json:"result"`
	}
	_ = json.Unmarshal(plainDev, &devOut)
	if devOut.Type != "onesdkGetDeviceInfo" || devOut.Result["deviceId"] != "yhweb_test_dev" ||
		devOut.Result["deviceSys"] != float64(6) || devOut.Result["platformOS"] != float64(22) ||
		devOut.Result["channelMediaId"] != "9_6800" || devOut.Result["channelPlatform"] != "laohu_9" ||
		devOut.Result["deviceRAM"] != "16384" {
		t.Fatalf("unexpected onesdkGetDeviceInfo reply: %+v", devOut)
	}

	// 4. activitySDK_setupSDK and commonGetSafeZoneInfo
	for _, typ := range []string{"activitySDK_setupSDK", "commonGetSafeZoneInfo"} {
		enc, _ := EncryptAES128CBC([]byte(`{"type":"`+typ+`"}`), DefaultOneSDKAESKey, DefaultOneSDKAESIV)
		rep, ok, _, err := resp.HandleGameData(enc)
		if err != nil || !ok {
			t.Fatalf("%s failed: ok=%v err=%v", typ, ok, err)
		}
		pl, err := DecryptAES128CBC(rep, DefaultOneSDKAESKey, DefaultOneSDKAESIV)
		if err != nil {
			t.Fatalf("%s decrypt: %v", typ, err)
		}
		var env struct {
			Type   string         `json:"type"`
			Result map[string]any `json:"result"`
		}
		_ = json.Unmarshal(pl, &env)
		if env.Type != typ || len(env.Result) != 0 {
			t.Fatalf("%s reply mismatch: %s", typ, string(pl))
		}
	}

	// 5. Flat WeLinkConfig onesdk_* fields work too.
	flatResp := NewOneSDKResponderFromWeLink(&session.WeLinkConfig{
		OneSDKCrypto: true,
		OneSDKToken:  "flat-tok",
		OneSDKUID:    "flat-uid",
		OneSDKIP:     "9.8.7.6",
		DeviceID:     "flat-dev",
	})
	if flatResp == nil || flatResp.token != "flat-tok" || flatResp.userID != "flat-uid" || flatResp.deviceInfo["deviceId"] != "flat-dev" {
		t.Fatalf("NewOneSDKResponderFromWeLink flat fields failed: %+v", flatResp)
	}
}

func TestMultiISPGSIp_GSVerPort_AndClientSDPInfo(t *testing.T) {
	// Mock /sdk_api/web/getIsp endpoint requiring Origin header and returning code=200 + data.type=CUCC.
	var (
		mu           sync.Mutex
		gotTenantKey string
		gotOrigin    string
		gotReferer   string
	)
	ispSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/sdk_api/web/getIsp" || r.Method != http.MethodPost {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		_ = r.ParseMultipartForm(1 << 20)
		mu.Lock()
		gotTenantKey = r.FormValue("tenantKey")
		gotOrigin = r.Header.Get("Origin")
		gotReferer = r.Header.Get("Referer")
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		if r.Header.Get("Origin") == "" {
			_, _ = w.Write([]byte(`{"code":500,"msg":"非法访问！"}`))
			return
		}
		_, _ = w.Write([]byte(`{"code":200,"data":{"type":"CUCC"}}`))
	}))
	defer ispSrv.Close()

	multiIP := `[{"type":"CTCC","lineIp":"198.51.100.1"},{"type":"CUCC","lineIp":"198.51.100.2"}]`

	// With ISP lookup & empty origin -> defaults to https://endfield.hypergryph.com and picks CUCC.
	gotIP := ResolveGSIP(context.Background(), multiIP, ispSrv.URL, "tenant-abc")
	if gotIP != "198.51.100.2" {
		t.Fatalf("ResolveGSIP(with getIsp) = %q, want 198.51.100.2", gotIP)
	}
	mu.Lock()
	if gotTenantKey != "tenant-abc" {
		mu.Unlock()
		t.Fatalf("getIsp tenantKey = %q, want tenant-abc", gotTenantKey)
	}
	if gotOrigin != defaultISPOrigin {
		mu.Unlock()
		t.Fatalf("getIsp default Origin = %q, want %q", gotOrigin, defaultISPOrigin)
	}
	if gotReferer != defaultISPOrigin+"/" {
		mu.Unlock()
		t.Fatalf("getIsp default Referer = %q, want %q", gotReferer, defaultISPOrigin+"/")
	}
	mu.Unlock()

	// With custom origin (including path/trailing slash) -> sends normalized Origin and Referer.
	gotIPCustom := ResolveGSIP(context.Background(), multiIP, ispSrv.URL, "tenant-xyz", "https://nte.wanmei.com/cloud/play")
	if gotIPCustom != "198.51.100.2" {
		t.Fatalf("ResolveGSIP(custom origin) = %q, want 198.51.100.2", gotIPCustom)
	}
	mu.Lock()
	if gotOrigin != "https://nte.wanmei.com" || gotReferer != "https://nte.wanmei.com/" {
		mu.Unlock()
		t.Fatalf("getIsp custom Origin/Referer = (%q, %q), want (https://nte.wanmei.com, https://nte.wanmei.com/)", gotOrigin, gotReferer)
	}
	mu.Unlock()

	// When getIsp returns HTTP 200 with code != 200 (e.g. code=500 "非法访问！"), must fall back cleanly to gsIpList[0].lineIp.
	rejectSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"code":500,"msg":"非法访问！","data":{"type":"CUCC"}}`))
	}))
	defer rejectSrv.Close()
	rejectFallbackIP := ResolveGSIP(context.Background(), multiIP, rejectSrv.URL, "tenant-abc")
	if rejectFallbackIP != "198.51.100.1" {
		t.Fatalf("ResolveGSIP(code=500 fallback) = %q, want 198.51.100.1", rejectFallbackIP)
	}

	// Without ISP lookup -> falls back to gsIpList[0].lineIp.
	fallbackIP := ResolveGSIP(context.Background(), multiIP, "", "")
	if fallbackIP != "198.51.100.1" {
		t.Fatalf("ResolveGSIP(fallback) = %q, want 198.51.100.1", fallbackIP)
	}

	// gs_ver >= 5 uses gs_port; gs_ver < 5 uses webrtc_port.
	if p := ResolveEffectivePort(40000, "5.15.3", 50555); p != 50555 {
		t.Fatalf("ResolveEffectivePort(5.15.3) = %d, want 50555", p)
	}
	if p := ResolveEffectivePort(40000, "4.9.1", 50555); p != 40000 {
		t.Fatalf("ResolveEffectivePort(4.9.1) = %d, want 40000", p)
	}

	// Client-built sdpInfo when sdp_info is empty or "{}".
	sess, err := NewSession("sdp-test", session.CreateRequest{
		GameID: "oknte",
		Width:  1920,
		Height: 1080,
		WeLink: &session.WeLinkConfig{
			SDPInfo:  json.RawMessage(`"{}"`),
			UserID:   "u123",
			GSMToken: "tok-gsm",
		},
	})
	if err != nil {
		t.Fatalf("NewSession: %v", err)
	}
	defer sess.Close()

	built := sess.BuildClientSDPInfo()
	var parsed map[string]any
	if err := json.Unmarshal([]byte(built), &parsed); err != nil {
		t.Fatalf("BuildClientSDPInfo invalid json: %v (%s)", err, built)
	}
	localMap, _ := parsed["local"].(map[string]any)
	userMap, _ := parsed["user"].(map[string]any)
	fnMap, _ := parsed["function"].(map[string]any)
	netMap, _ := parsed["net"].(map[string]any)
	if localMap["os"] != "WINDOWS" || localMap["decode"] != float64(18) || localMap["screen_width"] != float64(1920) ||
		userMap["u"] != "u123" || userMap["t"] != "tok-gsm" ||
		fnMap["support_cmd_v2"] != true || netMap["t"] != "connected" {
		t.Fatalf("BuildClientSDPInfo missing expected fields: %+v", parsed)
	}
}

func TestWeLink_WSProxyRejectsNonZeroCodeAndOmitsAuthUnlessIsOldGS(t *testing.T) {
	upgrader := websocket.Upgrader{CheckOrigin: func(r *http.Request) bool { return true }}

	var (
		mu         sync.Mutex
		gotPath    string
		gotInitMsg map[string]any
		gotOffer   bool
	)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()

		mu.Lock()
		gotPath = r.URL.Path
		mu.Unlock()

		_, raw, err := conn.ReadMessage()
		if err != nil {
			return
		}
		var initM map[string]any
		_ = json.Unmarshal(raw, &initM)
		mu.Lock()
		gotInitMsg = initM
		mu.Unlock()

		// Reply with non-zero code -> client MUST fail without sending offer.
		_ = conn.WriteJSON(map[string]any{"code": 502, "message": "gs unreachable"})

		_ = conn.SetReadDeadline(time.Now().Add(200 * time.Millisecond))
		if _, raw2, err := conn.ReadMessage(); err == nil {
			var m2 map[string]any
			if json.Unmarshal(raw2, &m2) == nil && m2["type"] == "offer" {
				mu.Lock()
				gotOffer = true
				mu.Unlock()
			}
		}
	}))
	defer srv.Close()

	wsDomain := "ws" + strings.TrimPrefix(srv.URL, "http")
	sess, err := NewSession("wl-proxy-err", session.CreateRequest{
		GameID:   "oknte",
		Protocol: "welink",
		WeLink: &session.WeLinkConfig{
			SignalDomain: wsDomain,
			GSIP:         `[{"type":"CTCC","lineIp":"127.0.0.1"}]`,
			GSVer:        "5.15.3",
			GSPort:       49999,
			WebRTCPort:   40000,
			Auth:         "should-not-be-sent",
			Verify:       "should-not-be-sent",
		},
	})
	if err != nil {
		t.Fatalf("NewSession: %v", err)
	}
	defer sess.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	err = sess.Start(ctx)
	if err == nil || !strings.Contains(err.Error(), "code=502") {
		t.Fatalf("expected ws-proxy code=502 error, got: %v", err)
	}

	mu.Lock()
	defer mu.Unlock()
	if gotPath != "/ws-proxy" {
		t.Fatalf("WS path = %q, want /ws-proxy", gotPath)
	}
	if gotInitMsg["gsUrl"] != "ws://127.0.0.1:49999" {
		t.Fatalf("gsUrl = %v, want ws://127.0.0.1:49999", gotInitMsg["gsUrl"])
	}
	if _, hasAuth := gotInitMsg["auth"]; hasAuth {
		t.Fatalf("auth must NOT be sent when is_old_gs is false: %+v", gotInitMsg)
	}
	if _, hasVerify := gotInitMsg["verify"]; hasVerify {
		t.Fatalf("verify must NOT be sent when is_old_gs is false: %+v", gotInitMsg)
	}
	if gotOffer {
		t.Fatal("client sent SDP offer despite ws-proxy returning non-zero code")
	}
}

func TestSDPRewriteAndOpusStereo(t *testing.T) {
	offer := strings.Join([]string{
		"v=0",
		"m=audio 9 UDP/TLS/RTP/SAVPF 111",
		"a=rtpmap:111 opus/48000/2",
		"a=fmtp:111 minptime=10;useinbandfec=1",
	}, "\r\n")
	munged := MungeOfferOpusStereo(offer)
	if !strings.Contains(munged, "a=fmtp:111 minptime=10;useinbandfec=1;stereo=1") {
		t.Fatalf("expected stereo=1 in munged offer, got:\n%s", munged)
	}

	answer := strings.Join([]string{
		"v=0",
		"a=candidate:1 1 udp 2122260223 10.0.0.5 54321 typ host",
		"a=candidate:2 1 udp 1686052607 192.168.1.9 12345 typ srflx raddr 10.0.0.5 rport 54321",
	}, "\r\n")
	rewritten := RewriteAnswerCandidates(answer, "203.0.113.10", 40000)
	if strings.Contains(rewritten, "10.0.0.5 54321") || strings.Contains(rewritten, "192.168.1.9 12345") {
		t.Fatalf("old candidates were not rewritten:\n%s", rewritten)
	}
	if strings.Count(rewritten, "203.0.113.10 40000") != 2 {
		t.Fatalf("expected both candidates rewritten to 203.0.113.10 40000:\n%s", rewritten)
	}
}

func TestWeLink_RealPionWebRTCLoopback(t *testing.T) {
	// Full real pion/webrtc loopback verifying:
	// - ws-proxy handshake ordering (gsUrl -> wait {"code":0} -> offer)
	// - x86 server-initiated DataChannel (pc.OnDataChannel) carrying protoVersion, OnCursorData,
	//   BusinessData (raw AES-128-CBC onesdkLogin + wl-prefixed keyed SimpleCmd), 来自游戏的数据 (unkeyed RequestLogin)
	// - LocalIm, 5-field ChannelType, client-built PackedData sdpInfo, BusinessDataConfirm ACKs
	// - SendDataToGame + DataToGameWithKey wire layout + retry loop cleared by BusinessDataConfirm
	// - Real H.264 BT.709 + Opus SRTP media, CtrlMsg input, and graceful 用户主动退出
	var (
		mu                sync.Mutex
		gotWSPath         string
		gotGSURL          string
		gotOfferBeforeAck bool
		gotReady          bool
		gotLocalIm        bool
		gotChannelType    SimpleCmd
		gotPackedData     SimpleCmd
		gotBizConfirms    []string
		gotCtrlOps        []OneInputOPData
		gotOneSDKReply    SimpleCmd
		gotDataWithKey    []SimpleCmd
		gotExitGame       bool
		serverPC          *webrtc.PeerConnection
		stopMediaCh       = make(chan struct{})
		exitReceivedCh    = make(chan struct{}, 1)
		ctrlReceivedCh    = make(chan struct{}, 8)
		sdkReplyCh        = make(chan struct{}, 1)
		keyDataCh         = make(chan struct{}, 8)
		confirmCount      atomic.Int32
	)

	upgrader := websocket.Upgrader{CheckOrigin: func(r *http.Request) bool { return true }}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()

		mu.Lock()
		gotWSPath = r.URL.Path
		mu.Unlock()

		me := &webrtc.MediaEngine{}
		_ = me.RegisterDefaultCodecs()
		api := webrtc.NewAPI(webrtc.WithMediaEngine(me))
		pc, err := api.NewPeerConnection(webrtc.Configuration{})
		if err != nil {
			t.Errorf("server NewPeerConnection: %v", err)
			return
		}
		mu.Lock()
		serverPC = pc
		mu.Unlock()

		videoTrack, err := webrtc.NewTrackLocalStaticSample(
			webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeH264},
			"video", "welink-stream",
		)
		if err != nil {
			t.Errorf("NewTrackLocalStaticSample video: %v", err)
			return
		}
		if _, err := pc.AddTrack(videoTrack); err != nil {
			t.Errorf("AddTrack video: %v", err)
			return
		}

		audioTrack, err := webrtc.NewTrackLocalStaticSample(
			webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeOpus, ClockRate: 48000, Channels: 2},
			"audio", "welink-stream",
		)
		if err != nil {
			t.Errorf("NewTrackLocalStaticSample audio: %v", err)
			return
		}
		if _, err := pc.AddTrack(audioTrack); err != nil {
			t.Errorf("AddTrack audio: %v", err)
			return
		}

		// Server-initiated DataChannel (x86 WeLink GS behavior: server->client cmds come over server-opened DC!).
		var srvDC *webrtc.DataChannel
		var srvDCOpened sync.Once
		sendInitialServerMsgs := func(targetDC *webrtc.DataChannel) {
			// 1. protoVersion
			_ = targetDC.Send((&SimpleCmd{Cmd: "protoVersion", Arg: "2"}).Marshal())
			// 2. OnCursorData("hide")
			_ = targetDC.Send((&SimpleCmd{Cmd: "OnCursorData", Arg: "hide"}).Marshal())
			// 3. Raw binary AES-128-CBC onesdkLogin via "BusinessData" (seq="101")
			enc, _ := EncryptAES128CBC([]byte(`{"type":"onesdkLogin"}`), DefaultOneSDKAESKey, DefaultOneSDKAESIV)
			_ = targetDC.Send((&SimpleCmd{Cmd: "BusinessData", Arg: "101", Data: enc}).Marshal())
			// 4. Keyed game data via "来自游戏的数据" (seq="102") with inner SimpleCmd Arg2="wl_v1"
			innerKeyed := (&SimpleCmd{
				Cmd:  "RequestLoginKeyed",
				Data: []byte(`{"nonce":"abc"}`),
				Arg2: "wl_v1",
			}).Marshal()
			_ = targetDC.Send((&SimpleCmd{Cmd: "来自游戏的数据", Arg: "102", Data: innerKeyed}).Marshal())
			// 5. Unkeyed game data via "来自游戏的数据" (seq="103") like Kuro RequestLogin
			_ = targetDC.Send((&SimpleCmd{Cmd: "来自游戏的数据", Arg: "103", Data: []byte("RequestLogin")}).Marshal())
		}

		// Handle client's "welink" DataChannel (client->server).
		pc.OnDataChannel(func(dc *webrtc.DataChannel) {
			if dc.Label() != "welink" {
				return
			}
			dc.OnMessage(func(msg webrtc.DataChannelMessage) {
				if msg.IsString && string(msg.Data) == "READY" {
					mu.Lock()
					first := !gotReady
					gotReady = true
					mu.Unlock()
					if first {
						// Open server-initiated x86 DataChannel to send server->client commands!
						ordered := true
						sdc, err := pc.CreateDataChannel("welink-srv-x86", &webrtc.DataChannelInit{Ordered: &ordered})
						if err != nil {
							t.Errorf("server CreateDataChannel: %v", err)
							return
						}
						srvDC = sdc
						sdc.OnOpen(func() {
							srvDCOpened.Do(func() {
								sendInitialServerMsgs(sdc)
							})
						})
					}
					return
				}

				cmd, err := UnmarshalSimpleCmd(msg.Data)
				if err != nil {
					return
				}
				switch cmd.Cmd {
				case "LocalIm":
					if cmd.Arg == "1" {
						mu.Lock()
						gotLocalIm = true
						mu.Unlock()
					}
				case "ChannelType":
					mu.Lock()
					gotChannelType = cmd
					mu.Unlock()
				case "PackedData":
					mu.Lock()
					gotPackedData = cmd
					mu.Unlock()
				case "BusinessDataConfirm":
					mu.Lock()
					gotBizConfirms = append(gotBizConfirms, cmd.Arg)
					mu.Unlock()
					confirmCount.Add(1)
				case "CtrlMsg":
					inOps, err := UnmarshalInputOPData(cmd.Data)
					if err == nil {
						mu.Lock()
						gotCtrlOps = append(gotCtrlOps, inOps.Ops...)
						mu.Unlock()
						select {
						case ctrlReceivedCh <- struct{}{}:
						default:
						}
					}
				case "SendDataToGame":
					mu.Lock()
					gotOneSDKReply = cmd
					mu.Unlock()
					// ACK the SendDataToGame index on server-initiated DC
					if srvDC != nil && srvDC.ReadyState() == webrtc.DataChannelStateOpen {
						ack := NewBusinessDataConfirmCmd(cmd.Arg1)
						_ = srvDC.Send(ack.Marshal())
					}
					select {
					case sdkReplyCh <- struct{}{}:
					default:
					}
				case "DataToGameWithKey":
					mu.Lock()
					gotDataWithKey = append(gotDataWithKey, cmd)
					attemptCnt := len(gotDataWithKey)
					mu.Unlock()
					// Deliberately skip ACK on 1st attempt to prove retry loop fires, then ACK on 2nd attempt!
					if attemptCnt >= 2 && srvDC != nil && srvDC.ReadyState() == webrtc.DataChannelStateOpen {
						ack := NewBusinessDataConfirmCmd(cmd.Arg)
						_ = srvDC.Send(ack.Marshal())
					}
					select {
					case keyDataCh <- struct{}{}:
					default:
					}
				case "用户主动退出":
					mu.Lock()
					gotExitGame = true
					mu.Unlock()
					if srvDC != nil && srvDC.ReadyState() == webrtc.DataChannelStateOpen {
						ackExit := SimpleCmd{Cmd: "GameExit", Arg: "user_exit"}
						_ = srvDC.Send(ackExit.Marshal())
					}
					select {
					case exitReceivedCh <- struct{}{}:
					default:
					}
				}
			})
		})

		pc.OnConnectionStateChange(func(st webrtc.PeerConnectionState) {
			if st == webrtc.PeerConnectionStateConnected {
				go func() {
					rawAudio := make([][]float32, 4)
					for f := 0; f < 4; f++ {
						buf := make([]float32, 960*2)
						for i := 0; i < 960; i++ {
							v := float32(0.4 * math.Sin(2*math.Pi*440.0*float64(f*960+i)/48000.0))
							buf[2*i] = v
							buf[2*i+1] = v
						}
						rawAudio[f] = buf
					}
					opusPkts, _ := media.EncodeTestOpusStereoFrames(rawAudio)
					h264Frame := media.BuildTestH264IPCMFrame(64, 64, 220, 40, 40, 1, false, 0)

					ticker := time.NewTicker(40 * time.Millisecond)
					defer ticker.Stop()
					idx := 0
					for {
						select {
						case <-stopMediaCh:
							return
						case <-ticker.C:
							_ = videoTrack.WriteSample(pionmedia.Sample{
								Data:     h264Frame,
								Duration: 40 * time.Millisecond,
							})
							if len(opusPkts) > 0 {
								_ = audioTrack.WriteSample(pionmedia.Sample{
									Data:     opusPkts[idx%len(opusPkts)],
									Duration: 20 * time.Millisecond,
								})
							}
							idx++
						}
					}
				}()
			}
		})

		// Read signaling messages: first {"gsUrl":...}, delay slightly then send {"code":0,"message":"connected to gs"},
		// and verify offer only arrives AFTER proxy connected reply!
		proxyAckSent := false
		for {
			_, raw, err := conn.ReadMessage()
			if err != nil {
				return
			}
			var m map[string]any
			if err := json.Unmarshal(raw, &m); err != nil {
				continue
			}
			if gs, ok := m["gsUrl"].(string); ok {
				mu.Lock()
				gotGSURL = gs
				mu.Unlock()
				// Sleep 30ms before replying {"code":0} to verify client truly waits.
				time.Sleep(30 * time.Millisecond)
				proxyAckSent = true
				_ = conn.WriteJSON(map[string]any{"code": 0, "message": "connected to gs"})
				continue
			}
			if m["type"] == "offer" {
				if !proxyAckSent {
					mu.Lock()
					gotOfferBeforeAck = true
					mu.Unlock()
				}
				sdpStr, _ := m["sdp"].(string)
				if err := pc.SetRemoteDescription(webrtc.SessionDescription{
					Type: webrtc.SDPTypeOffer,
					SDP:  sdpStr,
				}); err != nil {
					t.Errorf("server SetRemoteDescription: %v", err)
					return
				}
				ans, err := pc.CreateAnswer(nil)
				if err != nil {
					t.Errorf("server CreateAnswer: %v", err)
					return
				}
				gatherDone := webrtc.GatheringCompletePromise(pc)
				if err := pc.SetLocalDescription(ans); err != nil {
					t.Errorf("server SetLocalDescription: %v", err)
					return
				}
				<-gatherDone
				_ = conn.WriteJSON(map[string]any{
					"code": 0,
					"answer": map[string]any{
						"type": "answer",
						"sdp":  pc.LocalDescription().SDP,
					},
				})
			}
		}
	}))
	defer func() {
		close(stopMediaCh)
		mu.Lock()
		pc := serverPC
		mu.Unlock()
		if pc != nil {
			_ = pc.Close()
		}
		srv.Close()
	}()

	wsURL := "ws" + strings.TrimPrefix(srv.URL, "http") + "/ws-proxy"
	sess, err := NewSession("wl-loopback-1", session.CreateRequest{
		GameID:      "oknte",
		AccountTag:  "test",
		Protocol:    "welink",
		Width:       1920,
		Height:      1080,
		EnableAudio: true,
		WeLink: &session.WeLinkConfig{
			WSURL:      wsURL,
			GSURL:      "ws://127.0.0.1:49999",
			PackedData: "token=abc&user=1",
			SDPInfo:    json.RawMessage(`"{}"`),
			UserID:     "nte-uid",
			OneSDKLogin: &session.OneSDKLoginConfig{
				AESKey: DefaultOneSDKAESKey,
				AESIV:  DefaultOneSDKAESIV,
				Token:  "nte-tok",
				UserID: "nte-uid",
				UserIP: "127.0.0.1",
			},
		},
	})
	if err != nil {
		t.Fatalf("NewSession: %v", err)
	}
	// Speed up retry loop in unit test so we verify retry + ACK cancellation quickly.
	sess.bizRetryInterval = 40 * time.Millisecond

	evCh, unsubEv := sess.SubscribeEvents()
	defer unsubEv()
	audioCh, unsubAudio := sess.SubscribeAudio()
	defer unsubAudio()

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := sess.Start(ctx); err != nil {
		t.Fatalf("sess.Start: %v", err)
	}

	// 1. Wait for a real decoded H.264 BT.709 frame over pion/webrtc SRTP!
	snap, err := sess.WaitFrame(ctx, 0, true)
	if err != nil {
		t.Fatalf("WaitFrame: %v", err)
	}
	if snap.Width != 64 || snap.Height != 64 || snap.ColorSpace != "bt709" {
		t.Fatalf("unexpected decoded loopback frame: %dx%d cs=%s", snap.Width, snap.Height, snap.ColorSpace)
	}
	idx := (32*64 + 32) * 3
	if math.Abs(float64(snap.Data[idx+2])-220) > 3 || math.Abs(float64(snap.Data[idx+1])-40) > 3 {
		t.Fatalf("loopback BT.709 pixel mismatch: RGB(%d,%d,%d)", snap.Data[idx+2], snap.Data[idx+1], snap.Data[idx+0])
	}

	// 2. Wait for real decoded Opus mono float32 audio chunk over pion/webrtc SRTP!
	select {
	case chunk := <-audioCh:
		if chunk.SampleRate != 48000 || len(chunk.Samples) != 960 {
			t.Fatalf("unexpected audio chunk: sr=%d n=%d", chunk.SampleRate, len(chunk.Samples))
		}
	case <-ctx.Done():
		t.Fatal("timed out waiting for loopback Opus audio chunk")
	}

	// 3. Verify OneSDK raw binary AES-128-CBC auto-reply was received via SendDataToGame!
	select {
	case <-sdkReplyCh:
	case <-ctx.Done():
		t.Fatal("timed out waiting for onesdkLogin auto-reply")
	}
	mu.Lock()
	replyCmd := gotOneSDKReply
	mu.Unlock()
	if replyCmd.Cmd != "SendDataToGame" || replyCmd.Arg1 == "" {
		t.Fatalf("unexpected SendDataToGame cmd: %+v", replyCmd)
	}
	plainReply, err := DecryptAES128CBC([]byte(replyCmd.Arg), DefaultOneSDKAESKey, DefaultOneSDKAESIV)
	if err != nil || !bytes.Contains(plainReply, []byte(`"type":"onesdkLogin"`)) || !bytes.Contains(plainReply, []byte(`"status":"success"`)) || !bytes.Contains(plainReply, []byte("nte-tok")) {
		t.Fatalf("unexpected OneSDK raw AES auto-reply: err=%v plain=%s", err, string(plainReply))
	}

	// 4. Verify BOTH wl-prefixed keyed event AND unkeyed RequestLogin event arrived on EventHub!
	sawKeyEvent := false
	sawUnkeyedRequestLogin := false
	evDeadline := time.After(3 * time.Second)
	for !sawKeyEvent || !sawUnkeyedRequestLogin {
		select {
		case ev := <-evCh:
			if ev.Type == "game_data_with_key" && ev.Key == "RequestLoginKeyed" && ev.Payload == `{"nonce":"abc"}` {
				sawKeyEvent = true
			}
			if ev.Type == "game_data" && ev.Payload == "RequestLogin" {
				sawUnkeyedRequestLogin = true
			}
		case <-evDeadline:
			t.Fatalf("timed out waiting for events: keyed=%v unkeyed=%v", sawKeyEvent, sawUnkeyedRequestLogin)
		}
	}

	// 5. SendGameData with key -> verify DataToGameWithKey wire fields AND retry until BusinessDataConfirm!
	if err := sess.SendGameData(ctx, "OnCloudGameLogin", `{"LoginCode":1,"Token":"ok"}`); err != nil {
		t.Fatalf("SendGameData: %v", err)
	}
	// Expect at least 2 arrivals (1st un-ACKed -> retry fires -> 2nd ACKed -> stops retrying).
	for i := 0; i < 2; i++ {
		select {
		case <-keyDataCh:
		case <-ctx.Done():
			t.Fatalf("timed out waiting for DataToGameWithKey attempt %d", i+1)
		}
	}
	// Wait longer than 2 retry intervals to ensure retries stopped after BusinessDataConfirm!
	time.Sleep(120 * time.Millisecond)

	// 6. Send keyboard + relative mouse input and verify CtrlMsg received on server!
	if err := sess.SendInput(ctx, input.InputCmd{Op: "key_press", Key: "w", HoldMs: 10}); err != nil {
		t.Fatalf("SendInput key_press: %v", err)
	}
	if err := sess.SendInput(ctx, input.InputCmd{Op: "mouse_move_rel", DX: 200, DY: -30}); err != nil {
		t.Fatalf("SendInput mouse_move_rel: %v", err)
	}
	select {
	case <-ctrlReceivedCh:
	case <-ctx.Done():
		t.Fatal("timed out waiting for CtrlMsg")
	}
	time.Sleep(60 * time.Millisecond)

	// 7. Graceful Close must send SimpleCmd{cmd:"用户主动退出"}!
	if err := sess.Close(); err != nil {
		t.Fatalf("sess.Close: %v", err)
	}
	select {
	case <-exitReceivedCh:
	case <-time.After(2 * time.Second):
		t.Fatal("server did not receive 用户主动退出 on graceful Close()")
	}

	mu.Lock()
	defer mu.Unlock()
	if gotWSPath != "/ws-proxy" || gotGSURL != "ws://127.0.0.1:49999" || gotOfferBeforeAck {
		t.Fatalf("ws-proxy handshake mismatch: path=%q gsURL=%q offerBeforeAck=%v", gotWSPath, gotGSURL, gotOfferBeforeAck)
	}
	if !gotReady || !gotLocalIm || !gotExitGame {
		t.Fatalf("handshake flags incomplete: ready=%v localIm=%v exit=%v", gotReady, gotLocalIm, gotExitGame)
	}
	if gotChannelType.Cmd != "ChannelType" || gotChannelType.Arg != "主通道" ||
		string(gotChannelType.Data) != "501500001" || gotChannelType.Arg1 != "0" || gotChannelType.Arg2 != "23" {
		t.Fatalf("ChannelType 5-field mismatch: %+v", gotChannelType)
	}
	if gotPackedData.Cmd != "PackedData" || !strings.Contains(gotPackedData.Arg, `"support_cmd_v2":true`) || !strings.Contains(gotPackedData.Arg, `"decode":18`) {
		t.Fatalf("PackedData client-built sdpInfo mismatch: %+v", gotPackedData)
	}
	if string(gotPackedData.Data) != EncodeURI("token=abc&user=1") {
		t.Fatalf("PackedData wire Data = %q, want raw EncodeURI %q", string(gotPackedData.Data), EncodeURI("token=abc&user=1"))
	}
	if len(gotBizConfirms) < 3 {
		t.Fatalf("expected >=3 BusinessDataConfirm ACKs (101, 102, 103), got %+v", gotBizConfirms)
	}
	if len(gotDataWithKey) != 2 {
		t.Fatalf("expected exactly 2 DataToGameWithKey sends (1st + 1 retry stopped by ACK), got %d", len(gotDataWithKey))
	}
	if gotDataWithKey[0].Arg1 != "OnCloudGameLogin" || gotDataWithKey[0].Arg == "" || string(gotDataWithKey[0].Data) != `{"LoginCode":1,"Token":"ok"}` {
		t.Fatalf("DataToGameWithKey wire mismatch: %+v", gotDataWithKey[0])
	}
	if len(gotCtrlOps) < 4 {
		t.Fatalf("expected >=4 CtrlMsg ops, got %d: %+v", len(gotCtrlOps), gotCtrlOps)
	}
	if sess.Status().CursorMode != "hide" {
		t.Fatalf("CursorMode = %q, want hide", sess.Status().CursorMode)
	}
}

func TestWeLinkSession_H264OnlyRemoteAnswer(t *testing.T) {
	// Regression test: WeLink GS answers with ONLY video/H264 (profile-level-id=42e01f) + audio/opus
	// and NO VP8. With Recvonly transceivers, Pion must NOT create a dummy VP8 local sender track,
	// so SetRemoteDescription succeeds without ErrUnsupportedCodec, DataChannel opens, and
	// protoVersion handshake completes cleanly.
	var (
		mu             sync.Mutex
		serverPC       *webrtc.PeerConnection
		gotOfferSDP    string
		gotAnswerSDP   string
		gotReady       bool
		gotChannelType bool
		handshakeDone  = make(chan struct{}, 1)
	)

	upgrader := websocket.Upgrader{CheckOrigin: func(r *http.Request) bool { return true }}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()

		// Mock WeLink GS MediaEngine with ONLY video/H264 (profile-level-id=42e01f) + audio/opus (NO VP8!).
		me := &webrtc.MediaEngine{}
		videoRTCPFeedback := []webrtc.RTCPFeedback{
			{Type: "goog-remb"},
			{Type: "ccm", Parameter: "fir"},
			{Type: "nack"},
			{Type: "nack", Parameter: "pli"},
		}
		if err := me.RegisterCodec(webrtc.RTPCodecParameters{
			RTPCodecCapability: webrtc.RTPCodecCapability{
				MimeType:     webrtc.MimeTypeH264,
				ClockRate:    90000,
				SDPFmtpLine:  "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f",
				RTCPFeedback: videoRTCPFeedback,
			},
			PayloadType: 106,
		}, webrtc.RTPCodecTypeVideo); err != nil {
			t.Errorf("server register H264: %v", err)
			return
		}
		if err := me.RegisterCodec(webrtc.RTPCodecParameters{
			RTPCodecCapability: webrtc.RTPCodecCapability{
				MimeType:    webrtc.MimeTypeOpus,
				ClockRate:   48000,
				Channels:    2,
				SDPFmtpLine: "minptime=10;useinbandfec=1",
			},
			PayloadType: 111,
		}, webrtc.RTPCodecTypeAudio); err != nil {
			t.Errorf("server register Opus: %v", err)
			return
		}

		api := webrtc.NewAPI(webrtc.WithMediaEngine(me))
		pc, err := api.NewPeerConnection(webrtc.Configuration{})
		if err != nil {
			t.Errorf("server NewPeerConnection: %v", err)
			return
		}
		mu.Lock()
		serverPC = pc
		mu.Unlock()

		videoTrack, err := webrtc.NewTrackLocalStaticSample(
			webrtc.RTPCodecCapability{
				MimeType:    webrtc.MimeTypeH264,
				ClockRate:   90000,
				SDPFmtpLine: "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f",
			},
			"video", "welink-h264-only",
		)
		if err != nil {
			t.Errorf("server video track: %v", err)
			return
		}
		if _, err := pc.AddTransceiverFromTrack(videoTrack, webrtc.RTPTransceiverInit{
			Direction: webrtc.RTPTransceiverDirectionSendonly,
		}); err != nil {
			t.Errorf("server AddTransceiverFromTrack video: %v", err)
			return
		}

		audioTrack, err := webrtc.NewTrackLocalStaticSample(
			webrtc.RTPCodecCapability{
				MimeType:  webrtc.MimeTypeOpus,
				ClockRate: 48000,
				Channels:  2,
			},
			"audio", "welink-h264-only",
		)
		if err != nil {
			t.Errorf("server audio track: %v", err)
			return
		}
		if _, err := pc.AddTransceiverFromTrack(audioTrack, webrtc.RTPTransceiverInit{
			Direction: webrtc.RTPTransceiverDirectionSendonly,
		}); err != nil {
			t.Errorf("server AddTransceiverFromTrack audio: %v", err)
			return
		}

		pc.OnDataChannel(func(dc *webrtc.DataChannel) {
			if dc.Label() != "welink" {
				return
			}
			dc.OnMessage(func(msg webrtc.DataChannelMessage) {
				if msg.IsString && string(msg.Data) == "READY" {
					mu.Lock()
					first := !gotReady
					gotReady = true
					mu.Unlock()
					if first {
						_ = dc.Send((&SimpleCmd{Cmd: "protoVersion", Arg: "2"}).Marshal())
					}
					return
				}
				cmd, err := UnmarshalSimpleCmd(msg.Data)
				if err != nil {
					return
				}
				if cmd.Cmd == "ChannelType" {
					mu.Lock()
					gotChannelType = true
					mu.Unlock()
					select {
					case handshakeDone <- struct{}{}:
					default:
					}
				}
			})
		})

		for {
			_, raw, err := conn.ReadMessage()
			if err != nil {
				return
			}
			var m map[string]any
			if err := json.Unmarshal(raw, &m); err != nil {
				continue
			}
			if _, ok := m["gsUrl"]; ok {
				_ = conn.WriteJSON(map[string]any{"code": 0, "message": "connected to gs"})
				continue
			}
			if m["type"] == "offer" {
				sdpStr, _ := m["sdp"].(string)
				mu.Lock()
				gotOfferSDP = sdpStr
				mu.Unlock()

				if err := pc.SetRemoteDescription(webrtc.SessionDescription{
					Type: webrtc.SDPTypeOffer,
					SDP:  sdpStr,
				}); err != nil {
					t.Errorf("server SetRemoteDescription: %v", err)
					return
				}
				ans, err := pc.CreateAnswer(nil)
				if err != nil {
					t.Errorf("server CreateAnswer: %v", err)
					return
				}
				gatherDone := webrtc.GatheringCompletePromise(pc)
				if err := pc.SetLocalDescription(ans); err != nil {
					t.Errorf("server SetLocalDescription: %v", err)
					return
				}
				<-gatherDone

				ansSDP := pc.LocalDescription().SDP
				mu.Lock()
				gotAnswerSDP = ansSDP
				mu.Unlock()

				_ = conn.WriteJSON(map[string]any{
					"code": 0,
					"answer": map[string]any{
						"type": "answer",
						"sdp":  ansSDP,
					},
				})
			}
		}
	}))
	defer func() {
		mu.Lock()
		pc := serverPC
		mu.Unlock()
		if pc != nil {
			_ = pc.Close()
		}
		srv.Close()
	}()

	wsURL := "ws" + strings.TrimPrefix(srv.URL, "http") + "/ws-proxy"
	sess, err := NewSession("wl-h264-only", session.CreateRequest{
		GameID:      "oknte",
		Protocol:    "welink",
		Width:       1920,
		Height:      1080,
		EnableAudio: true,
		WeLink: &session.WeLinkConfig{
			WSURL:   wsURL,
			GSURL:   "ws://127.0.0.1:49999",
			SDPInfo: json.RawMessage(`"{}"`),
		},
	})
	if err != nil {
		t.Fatalf("NewSession: %v", err)
	}
	defer sess.Close()

	evCh, unsub := sess.SubscribeEvents()
	defer unsub()

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := sess.Start(ctx); err != nil {
		t.Fatalf("sess.Start: %v", err)
	}

	// Wait for proto_ready event proving SetRemoteDescription succeeded, DataChannel opened,
	// and protoVersion handshake completed.
	gotProtoReady := false
	for !gotProtoReady {
		select {
		case ev := <-evCh:
			if ev.Type == "proto_ready" && ev.Payload == "2" {
				gotProtoReady = true
			}
		case <-ctx.Done():
			st := sess.Status()
			t.Fatalf("timed out waiting for proto_ready (state=%s lastError=%q)", st.State, st.LastError)
		}
	}

	select {
	case <-handshakeDone:
	case <-ctx.Done():
		st := sess.Status()
		t.Fatalf("timed out waiting for server ChannelType after protoVersion (state=%s lastError=%q)", st.State, st.LastError)
	}

	st := sess.Status()
	if st.LastError != "" {
		t.Fatalf("unexpected session LastError: %q", st.LastError)
	}
	if !sess.dcOpen.Load() {
		t.Fatal("expected DataChannel to be open")
	}

	mu.Lock()
	offerSDP := gotOfferSDP
	answerSDP := gotAnswerSDP
	readyOK := gotReady
	chTypeOK := gotChannelType
	mu.Unlock()

	if !readyOK || !chTypeOK {
		t.Fatalf("expected READY and ChannelType handshake, got ready=%v channelType=%v", readyOK, chTypeOK)
	}
	if strings.Count(offerSDP, "a=recvonly") != 2 {
		t.Fatalf("client offer should have recvonly on video and audio transceivers:\n%s", offerSDP)
	}
	if appIdx := strings.Index(offerSDP, "m=application"); appIdx > 0 && strings.Contains(offerSDP[:appIdx], "a=sendrecv") {
		t.Fatalf("client offer media sections should not use sendrecv:\n%s", offerSDP)
	}
	for _, forbidden := range []string{"VP8/90000", "VP9/90000", "AV1/90000", "H265/90000", "G722/", "PCMU/", "PCMA/"} {
		if strings.Contains(offerSDP, forbidden) {
			t.Fatalf("client offer must NOT advertise unsupported codec %q:\n%s", forbidden, offerSDP)
		}
	}
	var sawOfferH264, sawOfferRTX, sawOfferOpus bool
	var curSection string
	for _, rawLine := range strings.Split(strings.ReplaceAll(offerSDP, "\r\n", "\n"), "\n") {
		line := strings.TrimSpace(rawLine)
		if strings.HasPrefix(line, "m=") {
			curSection = strings.Fields(line)[0]
			continue
		}
		if !strings.HasPrefix(line, "a=rtpmap:") {
			continue
		}
		parts := strings.SplitN(strings.TrimPrefix(line, "a=rtpmap:"), " ", 2)
		if len(parts) != 2 {
			continue
		}
		codec := strings.ToLower(parts[1])
		switch curSection {
		case "m=video":
			switch codec {
			case "h264/90000":
				sawOfferH264 = true
			case "rtx/90000":
				sawOfferRTX = true
			default:
				t.Fatalf("client offer advertised unexpected video codec %q:\n%s", parts[1], offerSDP)
			}
		case "m=audio":
			if codec == "opus/48000/2" {
				sawOfferOpus = true
			} else {
				t.Fatalf("client offer advertised unexpected audio codec %q:\n%s", parts[1], offerSDP)
			}
		}
	}
	if !sawOfferH264 || !sawOfferRTX || !sawOfferOpus {
		t.Fatalf("client offer missing required codecs (h264=%v rtx=%v opus=%v):\n%s", sawOfferH264, sawOfferRTX, sawOfferOpus, offerSDP)
	}
	if strings.Contains(answerSDP, "VP8") {
		t.Fatalf("mock WeLink answer must not include VP8:\n%s", answerSDP)
	}
	if !strings.Contains(answerSDP, "H264/90000") || !strings.Contains(answerSDP, "a=sendonly") {
		t.Fatalf("mock WeLink answer must be H264-only sendonly:\n%s", answerSDP)
	}
}

func TestWeLink_ServerExitCommandNames(t *testing.T) {
	for _, exitCmd := range []string{"GameExit", "GameExitV2", "Offline", "OfflineV2", "踢下线"} {
		t.Run(exitCmd, func(t *testing.T) {
			sess, err := NewSession("exit-"+exitCmd, session.CreateRequest{
				GameID: "oknte",
				WeLink: &session.WeLinkConfig{},
			})
			if err != nil {
				t.Fatalf("NewSession: %v", err)
			}
			defer sess.Close()
			evCh, unsub := sess.SubscribeEvents()
			defer unsub()

			sess.handleDataChannelMessage(nil, webrtc.DataChannelMessage{
				Data: (&SimpleCmd{Cmd: exitCmd, Arg: "kicked"}).Marshal(),
			})
			if sess.Status().State != session.StateEnded || sess.Status().EndedReason != "kicked" {
				t.Fatalf("exit cmd %q did not end session: %+v", exitCmd, sess.Status())
			}
			select {
			case ev := <-evCh:
				if ev.Type != "session_ended" || ev.Reason != "kicked" {
					t.Fatalf("unexpected event for %q: %+v", exitCmd, ev)
				}
			case <-time.After(time.Second):
				t.Fatalf("missing session_ended event for %q", exitCmd)
			}
		})
	}
}

func TestWeLink_WSProxyRejectsEmptyGSURL(t *testing.T) {
	sess, err := NewSession("wl-empty-gs", session.CreateRequest{
		GameID:   "okef",
		Protocol: "welink",
		WeLink: &session.WeLinkConfig{
			WSURL: "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy",
			GSURL: "",
			GSIP:  "",
		},
	})
	if err != nil {
		t.Fatalf("NewSession: %v", err)
	}
	defer sess.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	err = sess.Start(ctx)
	if err == nil || !strings.Contains(err.Error(), "ws-proxy requires non-empty gs_url") {
		t.Fatalf("expected fast ws-proxy empty gs_url error, got: %v", err)
	}
}

func TestOneSDK_ProactiveDeviceInfoPushAfterHotUpdateRestart(t *testing.T) {
	// Verify state machine across:
	// 1) Boot 1 (normal): onesdkGetDeviceInfo -> activitySDK_setupSDK -> no extra push
	// 2) Boot 2 (post hot-update restart, skips onesdkGetDeviceInfo):
	//    activitySDK_setupSDK -> proactively pushes onesdkGetDeviceInfo (platformOS=22)
	//    onesdkLogin -> proactively pushes onesdkGetDeviceInfo once more
	var (
		mu             sync.Mutex
		sentTypes      []string
		sentPlatformOS []float64
	)

	upgrader := websocket.Upgrader{CheckOrigin: func(*http.Request) bool { return true }}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()

		pc, err := webrtc.NewPeerConnection(webrtc.Configuration{})
		if err != nil {
			return
		}
		defer pc.Close()

		var dc *webrtc.DataChannel
		dcReady := make(chan struct{})
		pc.OnDataChannel(func(inDC *webrtc.DataChannel) {
			if inDC.Label() != "welink" {
				return
			}
			dc = inDC
			inDC.OnMessage(func(msg webrtc.DataChannelMessage) {
				if msg.IsString && string(msg.Data) == "READY" {
					_ = inDC.Send((&SimpleCmd{Cmd: "protoVersion", Arg: "2.2"}).Marshal())
					return
				}
				cmd, err := UnmarshalSimpleCmd(msg.Data)
				if err != nil {
					return
				}
				if cmd.Cmd == "PackedData" {
					select {
					case <-dcReady:
					default:
						close(dcReady)
					}
					return
				}
				if cmd.Cmd == "SendDataToGame" {
					ack := NewBusinessDataConfirmCmd(cmd.Arg1)
					_ = inDC.Send(ack.Marshal())
					plain, derr := DecryptAES128CBC([]byte(cmd.Arg), DefaultOneSDKAESKey, DefaultOneSDKAESIV)
					if derr != nil {
						return
					}
					var env struct {
						Type   string         `json:"type"`
						Result map[string]any `json:"result"`
					}
					if json.Unmarshal(plain, &env) == nil {
						mu.Lock()
						sentTypes = append(sentTypes, env.Type)
						if env.Type == "onesdkGetDeviceInfo" {
							if v, ok := env.Result["platformOS"].(float64); ok {
								sentPlatformOS = append(sentPlatformOS, v)
							}
						}
						mu.Unlock()
					}
				}
			})
		})

		go func() {
			<-dcReady
			sendRPC := func(seq string, typ string) {
				enc, _ := EncryptAES128CBC([]byte(`{"type":"`+typ+`"}`), DefaultOneSDKAESKey, DefaultOneSDKAESIV)
				_ = dc.Send((&SimpleCmd{Cmd: "BusinessData", Arg: seq, Data: enc}).Marshal())
				time.Sleep(40 * time.Millisecond)
			}
			// Boot 1 (before restart): requests onesdkGetDeviceInfo before activitySDK_setupSDK
			sendRPC("1", "onesdkGetDeviceInfo")
			sendRPC("2", "activitySDK_setupSDK")
			// Boot 2 (after hot-update restart): omits onesdkGetDeviceInfo!
			sendRPC("3", "activitySDK_setupSDK")
			sendRPC("4", "onesdkLogin")
		}()

		for {
			_, raw, err := conn.ReadMessage()
			if err != nil {
				return
			}
			var m map[string]any
			if json.Unmarshal(raw, &m) != nil {
				continue
			}
			if m["type"] == "offer" {
				sdpStr, _ := m["sdp"].(string)
				_ = pc.SetRemoteDescription(webrtc.SessionDescription{Type: webrtc.SDPTypeOffer, SDP: sdpStr})
				ans, _ := pc.CreateAnswer(nil)
				gatherDone := webrtc.GatheringCompletePromise(pc)
				_ = pc.SetLocalDescription(ans)
				<-gatherDone
				_ = conn.WriteJSON(map[string]any{
					"code":   0,
					"answer": map[string]any{"type": "answer", "sdp": pc.LocalDescription().SDP},
				})
			}
		}
	}))
	defer srv.Close()

	wsURL := "ws" + strings.TrimPrefix(srv.URL, "http")
	sess, err := NewSession("wl-hotupdate-devinfo", session.CreateRequest{
		GameID:   "oknte",
		Protocol: "welink",
		WeLink: &session.WeLinkConfig{
			WSURL: wsURL,
			OneSDKLogin: &session.OneSDKLoginConfig{
				AESKey:   DefaultOneSDKAESKey,
				AESIV:    DefaultOneSDKAESIV,
				Token:    "tok-123",
				UserID:   "uid-123",
				UserIP:   "127.0.0.1",
				DeviceID: "yhweb_test",
			},
		},
	})
	if err != nil {
		t.Fatalf("NewSession: %v", err)
	}
	defer sess.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := sess.Start(ctx); err != nil {
		t.Fatalf("sess.Start: %v", err)
	}

	deadline := time.Now().Add(6 * time.Second)
	for time.Now().Before(deadline) {
		mu.Lock()
		n := len(sentTypes)
		mu.Unlock()
		if n >= 6 {
			break
		}
		time.Sleep(30 * time.Millisecond)
	}

	mu.Lock()
	gotTypes := append([]string(nil), sentTypes...)
	gotOS := append([]float64(nil), sentPlatformOS...)
	mu.Unlock()

	want := []string{
		"onesdkGetDeviceInfo",  // Boot 1 explicit request
		"activitySDK_setupSDK", // Boot 1 setup (no duplicate push)
		"activitySDK_setupSDK", // Boot 2 setup (post-restart)
		"onesdkGetDeviceInfo",  // Boot 2 proactive push #1
		"onesdkLogin",          // Boot 2 login
		"onesdkGetDeviceInfo",  // Boot 2 proactive push #2
	}
	if len(gotTypes) != len(want) {
		t.Fatalf("sentTypes mismatch: got %v, want %v", gotTypes, want)
	}
	for i := range want {
		if gotTypes[i] != want[i] {
			t.Fatalf("sentTypes[%d]=%q, want %q (full got=%v)", i, gotTypes[i], want[i], gotTypes)
		}
	}
	if len(gotOS) != 3 {
		t.Fatalf("expected 3 onesdkGetDeviceInfo deliveries with platformOS=22, got %v", gotOS)
	}
	for i, osVal := range gotOS {
		if osVal != 22 {
			t.Fatalf("platformOS[%d]=%v, want 22", i, osVal)
		}
	}
}
