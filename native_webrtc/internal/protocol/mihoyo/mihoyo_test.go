package mihoyo

import (
	"bytes"
	"context"
	"encoding/json"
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
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/proto"
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/session"
	"github.com/pion/webrtc/v4"
	pionmedia "github.com/pion/webrtc/v4/pkg/media"
)

func TestPacketFramingAndProtoSchemas(t *testing.T) {
	// 1. StartGameReq (20001) exact field numbers:
	// 1=game_token, 2=aid, 3=sdk_version, 4=terminal_type, 5=offline_mock_info, 6=sid, 7=pod_id, 8=has_rtc_connected, 12=game_config.
	startReq := &StartGameReq{
		GameToken:       "tok-1",
		AID:             "aid-2",
		SDKVersion:      "6.2.0.25",
		TerminalType:    16,
		OfflineMockInfo: "mock-5",
		SID:             "sid-6",
		PodID:           "pod-7",
		HasRTCConnected: true,
		GameConfig:      []byte{0x08, 0x01},
	}
	reqWire := startReq.Marshal()

	// Verify exact protobuf field numbers on the wire.
	seenFields := map[uint32]bool{}
	rem := reqWire
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			t.Fatalf("ConsumeTag: %v", err)
		}
		seenFields[num] = true
		rem = rem[n:]
		k, err := proto.SkipField(rem, wt)
		if err != nil {
			t.Fatalf("SkipField(%d): %v", num, err)
		}
		rem = rem[k:]
	}
	for _, wantField := range []uint32{1, 2, 3, 4, 5, 6, 7, 8, 12} {
		if !seenFields[wantField] {
			t.Fatalf("StartGameReq missing expected protobuf field %d (seen=%v)", wantField, seenFields)
		}
	}

	pkt := &Packet{
		CmdID: CmdStartGameReq,
		Head:  []byte{0xAA, 0xBB},
		Msg:   reqWire,
	}
	wire := pkt.Marshal()
	if wire[0] != 0x45 || wire[1] != 0x67 || wire[len(wire)-2] != 0x89 || wire[len(wire)-1] != 0xAB {
		t.Fatalf("invalid magic bytes: head=%x tail=%x", wire[:2], wire[len(wire)-2:])
	}

	got, err := UnmarshalPacket(wire)
	if err != nil {
		t.Fatalf("UnmarshalPacket: %v", err)
	}
	gotReq, err := UnmarshalStartGameReq(got.Msg)
	if err != nil {
		t.Fatalf("UnmarshalStartGameReq: %v", err)
	}
	if gotReq.GameToken != "tok-1" || gotReq.AID != "aid-2" || gotReq.SDKVersion != "6.2.0.25" ||
		gotReq.TerminalType != 16 || gotReq.OfflineMockInfo != "mock-5" || gotReq.SID != "sid-6" ||
		gotReq.PodID != "pod-7" || !gotReq.HasRTCConnected || !bytes.Equal(gotReq.GameConfig, []byte{0x08, 0x01}) {
		t.Fatalf("StartGameReq roundtrip mismatch: %+v", gotReq)
	}

	// 2. StartGameRsp (20002): 1=retcode(int32), 2=game_app_id(uint32), 3=CaGameConfig{8=web_control_channel_type(int32)}
	rsp := &StartGameRsp{
		Retcode:    0,
		GameAppID:  4,
		GameConfig: &CaGameConfig{WebControlChannelType: 2},
	}
	gotRsp, err := UnmarshalStartGameRsp(rsp.Marshal())
	if err != nil {
		t.Fatalf("UnmarshalStartGameRsp: %v", err)
	}
	if gotRsp.Retcode != 0 || gotRsp.GameAppID != 4 || gotRsp.WebControlChannelType() != 2 {
		t.Fatalf("StartGameRsp roundtrip mismatch: %+v", gotRsp)
	}

	// 3. StopGameReq (20004): ONLY field 1 (game_token), no field 2.
	stopWire := (&StopGameReq{GameToken: "tok-stop"}).Marshal()
	num, wt, n, err := proto.ConsumeTag(stopWire)
	if err != nil || num != 1 || wt != proto.WireBytes {
		t.Fatalf("StopGameReq tag mismatch: num=%d wt=%d err=%v", num, wt, err)
	}
	val, k, err := proto.ConsumeBytes(stopWire[n:])
	if err != nil || string(val) != "tok-stop" || n+k != len(stopWire) {
		t.Fatalf("StopGameReq has unexpected extra bytes: val=%q total=%d consumed=%d", string(val), len(stopWire), n+k)
	}

	// 4. Heartbeat (20029): field 1 = heartbeat_id, field 2 = send_timestamp.
	hb := &Heartbeat{HeartbeatID: 42, SendTimestamp: 1734859200123}
	gotHB, err := UnmarshalHeartbeat(hb.Marshal())
	if err != nil || gotHB.HeartbeatID != 42 || gotHB.SendTimestamp != 1734859200123 {
		t.Fatalf("Heartbeat roundtrip mismatch: %+v err=%v", gotHB, err)
	}

	// 5. KcpSessionMsg (1250..1254)
	kcp := &KcpSessionMsg{SessionID: 987654}
	gotKcp, err := UnmarshalKcpSessionMsg(kcp.Marshal())
	if err != nil || gotKcp.SessionID != 987654 {
		t.Fatalf("KcpSessionMsg mismatch: %+v err=%v", gotKcp, err)
	}

	// 6. WS frame roundtrip
	wsWire := MarshalWSFrame(WSTypeProxy, wire)
	wsType, wsPayload, err := UnmarshalWSFrame(wsWire)
	if err != nil || wsType != WSTypeProxy || !bytes.Equal(wsPayload, wire) {
		t.Fatalf("WS frame mismatch: type=%d len=%d err=%v", wsType, len(wsPayload), err)
	}
}

func TestRMQ1900ProtoAndMultiChunkReassembly(t *testing.T) {
	sdkBytes := (&SdkGameData{Name: "SDK", Data: []byte("encrypted-payload-chunked-0123456789")}).Marshal()
	chunk0 := sdkBytes[:12]
	chunk1 := sdkBytes[12:24]
	chunk2 := sdkBytes[24:]

	rmq := &ReliableMessageQueueData{
		MsgID:    77,
		MsgType:  RMQMsgTypeNormal,
		SeqID:    0,
		SeqCnt:   3,
		TotalLen: uint32(len(sdkBytes)),
		DataLen:  uint32(len(chunk0)),
		Data:     chunk0,
		Tag:      "sdk-tag",
	}
	gotRMQ, err := UnmarshalRMQData(rmq.Marshal())
	if err != nil {
		t.Fatalf("UnmarshalRMQData: %v", err)
	}
	if gotRMQ.MsgID != 77 || gotRMQ.MsgType != RMQMsgTypeNormal || gotRMQ.SeqID != 0 ||
		gotRMQ.SeqCnt != 3 || gotRMQ.TotalLen != uint32(len(sdkBytes)) || gotRMQ.DataLen != uint32(len(chunk0)) ||
		!bytes.Equal(gotRMQ.Data, chunk0) || gotRMQ.Tag != "sdk-tag" {
		t.Fatalf("RMQ roundtrip mismatch: %+v", gotRMQ)
	}

	ack := &ReliableMessageQueueAck{MsgID: 77, SeqID: 2}
	gotAck, err := UnmarshalRMQAck(ack.Marshal())
	if err != nil || gotAck.MsgID != 77 || gotAck.SeqID != 2 {
		t.Fatalf("RMQAck roundtrip mismatch: %+v err=%v", gotAck, err)
	}

	// Verify out-of-order multi-chunk reassembly on Session.
	sess, err := NewSession("rmq-reasm", session.CreateRequest{
		GameID: "m7a",
		MiHoYo: &session.MiHoYoConfig{},
	})
	if err != nil {
		t.Fatalf("NewSession: %v", err)
	}
	defer sess.Close()

	if _, ready := sess.reassembleRMQ(ReliableMessageQueueData{MsgID: 77, SeqID: 2, SeqCnt: 3, Data: chunk2}); ready {
		t.Fatal("should not be ready after 1/3 chunks")
	}
	if _, ready := sess.reassembleRMQ(ReliableMessageQueueData{MsgID: 77, SeqID: 0, SeqCnt: 3, Data: chunk0}); ready {
		t.Fatal("should not be ready after 2/3 chunks")
	}
	full, ready := sess.reassembleRMQ(ReliableMessageQueueData{MsgID: 77, SeqID: 1, SeqCnt: 3, Data: chunk1})
	if !ready || !bytes.Equal(full, sdkBytes) {
		t.Fatalf("reassembly mismatch: ready=%v full=%x want=%x", ready, full, sdkBytes)
	}
}

func TestRtcDataChannelProtoAndMouseButtonEnum(t *testing.T) {
	kbMsg := &RtcDataChannel{
		Type: DataTypeKeyboardDown,
		Keyboard: &RtcKeyboard{
			KeyCode:         87,
			RttTraceSendMs:  1734859200000,
			KeyboardLayout:  0x0409,
			CapslockToggled: false,
			NumlockToggled:  true,
		},
	}
	gotKB, err := UnmarshalRtcDataChannel(kbMsg.Marshal())
	if err != nil || gotKB.Keyboard == nil || gotKB.Keyboard.KeyCode != 87 || !gotKB.Keyboard.NumlockToggled {
		t.Fatalf("keyboard mismatch: %+v err=%v", gotKB, err)
	}

	// Verify RtcMouseButton enum: LEFT=1, RIGHT=2, MIDDLE=3.
	if _, _, b := resolveMouseTypes("left"); b != 1 {
		t.Fatalf("left buttonType = %d, want 1", b)
	}
	if _, _, b := resolveMouseTypes("right"); b != 2 {
		t.Fatalf("right buttonType = %d, want 2", b)
	}
	if _, _, b := resolveMouseTypes("middle"); b != 3 {
		t.Fatalf("middle buttonType = %d, want 3", b)
	}

	mouseMsg := &RtcDataChannel{
		Type: DataTypeMouseZDelta,
		Mouse: &RtcMouse{
			CursorX:         0.5,
			CursorY:         0.25,
			CursorZDelta:    -120.0,
			CursorRelativeX: 35.5,
			CursorRelativeY: -12.25,
			RttTraceSendMs:  1734859200111,
			ButtonType:      RtcMouseButtonMiddle,
		},
	}
	gotMouse, err := UnmarshalRtcDataChannel(mouseMsg.Marshal())
	if err != nil || gotMouse.Mouse == nil || gotMouse.Mouse.ButtonType != 3 ||
		math.Abs(gotMouse.Mouse.CursorX-0.5) > 1e-9 || math.Abs(gotMouse.Mouse.CursorZDelta+120.0) > 1e-9 {
		t.Fatalf("mouse mismatch: %+v err=%v", gotMouse, err)
	}
}

func TestSDKRPCResponder_AES256ECBAndEnvelopes(t *testing.T) {
	responder := NewSDKRPCResponderFromConfig(&session.MiHoYoConfig{
		DeviceID:            "dev-uuid-1",
		AppID:               "8",
		ChannelID:           "1",
		ComboLoginResult:    json.RawMessage(`{"combo_token":"ct-secret","open_id":"10001","data":"{\"guest\":false,\"account_type\":1}"}`),
		AutoAcceptAgreement: true,
	})

	// Plaintext (unencrypted) payload MUST be rejected!
	if _, _, _, _, err := responder.HandleSDKMessage([]byte(`{"f":"Init","i":1}`)); err == nil {
		t.Fatal("expected unencrypted SDK RPC message to fail AES-256-ECB decryption")
	}

	cases := []struct {
		name           string
		plainReq       string
		wantReplyFunc  string
		wantIndex      int64
		wantMethod     string
		wantDataChecks []string
	}{
		{
			name:           "Init",
			plainReq:       `{"f":"Init","p":"{\"index\":1}","i":1}`,
			wantReplyFunc:  "on_init_response",
			wantIndex:      1,
			wantMethod:     "Init",
			wantDataChecks: []string{`"retcode":0`},
		},
		{
			name:          "loginByCloudGame",
			plainReq:      `{"f":"invoke","p":"{\"f\":\"loginByCloudGame\",\"p\":\"{}\"}","i":2}`,
			wantReplyFunc: "on_get_invoke_response",
			wantIndex:     2,
			wantMethod:    "loginByCloudGame",
			wantDataChecks: []string{
				`"device_id":"dev-uuid-1"`,
				`"app_id":"8"`,
				`"channel_id":"1"`,
				`"channel_token":"ct-secret"`,
				`"combo_token":"ct-secret"`,
				`"open_id":"10001"`,
				`"account_type":1`,
			},
		},
		{
			name:           "agreement",
			plainReq:       `{"f":"invoke","p":"{\"f\":\"launch_show_user_agreement_with_parameters\",\"p\":\"{}\"}","i":3}`,
			wantReplyFunc:  "on_get_invoke_response",
			wantIndex:      3,
			wantMethod:     "launch_show_user_agreement_with_parameters",
			wantDataChecks: []string{`"accepted":true`},
		},
		{
			name:           "cloud_keep_alive",
			plainReq:       `{"f":"invoke","p":"{\"f\":\"cloud_keep_alive\",\"p\":\"{}\"}","i":4}`,
			wantReplyFunc:  "on_get_invoke_response",
			wantIndex:      4,
			wantMethod:     "cloud_keep_alive",
			wantDataChecks: []string{`"alive":true`},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			encReq, err := EncryptSDKPayload([]byte(tc.plainReq))
			if err != nil {
				t.Fatalf("EncryptSDKPayload: %v", err)
			}
			replyEnc, handled, method, plainOut, err := responder.HandleSDKMessage(encReq)
			if err != nil {
				t.Fatalf("HandleSDKMessage: %v", err)
			}
			if !handled || method != tc.wantMethod || string(plainOut) != tc.plainReq {
				t.Fatalf("handled=%v method=%q plain=%q", handled, method, string(plainOut))
			}

			// Decrypt encrypted wire reply and verify exact live combo-web envelope!
			replyPlain, err := DecryptSDKPayload(replyEnc)
			if err != nil {
				t.Fatalf("DecryptSDKPayload(reply): %v", err)
			}
			var env struct {
				F string `json:"f"`
				P string `json:"p"`
			}
			if err := json.Unmarshal(replyPlain, &env); err != nil {
				t.Fatalf("unmarshal reply envelope %s: %v", string(replyPlain), err)
			}
			if env.F != tc.wantReplyFunc {
				t.Fatalf("reply f = %q, want %q (raw=%s)", env.F, tc.wantReplyFunc, string(replyPlain))
			}
			var pObj struct {
				Index int64  `json:"index"`
				Data  string `json:"data"`
			}
			if err := json.Unmarshal([]byte(env.P), &pObj); err != nil {
				t.Fatalf("unmarshal reply.p %s: %v", env.P, err)
			}
			if pObj.Index != tc.wantIndex {
				t.Fatalf("reply.p.index = %d, want %d", pObj.Index, tc.wantIndex)
			}
			for _, sub := range tc.wantDataChecks {
				if !strings.Contains(pObj.Data, sub) {
					t.Fatalf("reply.p.data = %s missing %q", pObj.Data, sub)
				}
			}
		})
	}

	// Verify auto_accept_agreement=false does NOT auto-accept.
	noAgree := NewSDKRPCResponder(json.RawMessage(`{}`), false)
	encAgree, _ := EncryptSDKPayload([]byte(`{"f":"invoke","p":"{\"f\":\"launch_show_user_agreement_with_parameters\",\"p\":\"{}\"}","i":5}`))
	_, handled, _, _, err := noAgree.HandleSDKMessage(encAgree)
	if err != nil || handled {
		t.Fatalf("expected agreement NOT handled when auto_accept_agreement=false, got handled=%v err=%v", handled, err)
	}
}

func TestCandidateRewrite(t *testing.T) {
	cand := "candidate:1 1 udp 2122260223 10.10.0.5 55555 typ host"
	got := RewriteCandidate(cand, "198.51.100.7", 32000)
	if !strings.Contains(got, "198.51.100.7 32000") {
		t.Fatalf("RewriteCandidate failed: %q", got)
	}
}

func TestMiHoYo_StartGameRspErrorBlocksClientHello(t *testing.T) {
	upgrader := websocket.Upgrader{CheckOrigin: func(r *http.Request) bool { return true }}
	var (
		mu       sync.Mutex
		gotHello bool
	)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()

		for {
			_, raw, err := conn.ReadMessage()
			if err != nil {
				return
			}
			msgType, payload, err := UnmarshalWSFrame(raw)
			if err != nil {
				continue
			}
			if msgType == WSTypeHandshake {
				mu.Lock()
				gotHello = true
				mu.Unlock()
			}
			if msgType == WSTypeProxy {
				pkt, err := UnmarshalPacket(payload)
				if err == nil && pkt.CmdID == CmdStartGameReq {
					rsp := &StartGameRsp{Retcode: -100, GameAppID: 8}
					_ = conn.WriteMessage(websocket.BinaryMessage, MarshalWSFrame(WSTypeProxy, (&Packet{CmdID: CmdStartGameRsp, Msg: rsp.Marshal()}).Marshal()))
				}
			}
		}
	}))
	defer srv.Close()

	wsURL := "ws" + strings.TrimPrefix(srv.URL, "http")
	sess, err := NewSession("mhy-fail-1", session.CreateRequest{
		GameID:   "m7a",
		Protocol: "mihoyo",
		MiHoYo: &session.MiHoYoConfig{
			WSURL:     wsURL,
			GameToken: "bad-tok",
		},
	})
	if err != nil {
		t.Fatalf("NewSession: %v", err)
	}
	defer sess.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	err = sess.Start(ctx)
	if err == nil || !strings.Contains(err.Error(), "retcode=-100") {
		t.Fatalf("expected StartGameRsp retcode=-100 error, got: %v", err)
	}

	mu.Lock()
	defer mu.Unlock()
	if gotHello {
		t.Fatal("client sent client hello despite StartGameRsp retcode != 0")
	}
}

func TestMiHoYo_RealPionWebRTCLoopback(t *testing.T) {
	var (
		mu                sync.Mutex
		msgOrder          []string
		gotStartReq       StartGameReq
		gotKeepPlaying    RtcKeepPlaying
		gotRMQAcks        []ReliableMessageQueueAck
		gotSDKReplies     []string
		gotControlSync    uint32
		gotControlAck     uint32
		gotControlPong    uint32
		gotControlInputs  []RtcDataChannel
		gotDCInputs       []RtcDataChannel
		gotStopReq        StopGameReq
		gotStopWireLen    int
		serverPC          *webrtc.PeerConnection
		stopMediaCh       = make(chan struct{})
		keepPlayingCh     = make(chan struct{}, 1)
		rmqAckCh          = make(chan struct{}, 4)
		sdkReplyCh        = make(chan struct{}, 4)
		ctlSyncAckDoneCh  = make(chan struct{}, 1)
		ctlPongCh         = make(chan struct{}, 1)
		ctlInputCh        = make(chan struct{}, 8)
		stopReqCh         = make(chan struct{}, 1)
	)

	upgrader := websocket.Upgrader{CheckOrigin: func(r *http.Request) bool { return true }}

	// Mock GameControlChannel WSS verifying 0x00 + KcpConnectSync -> KcpConnectSyncAck -> KcpConnectAck,
	// KcpPing -> KcpPong, and 0x01 + CmdRtcDataChannel input!
	ctlSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()

		for {
			_, raw, err := conn.ReadMessage()
			if err != nil {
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
				case CmdKcpConnectSync:
					m, _ := UnmarshalKcpSessionMsg(pkt.Msg)
					mu.Lock()
					gotControlSync = m.SessionID
					mu.Unlock()
					// Reply KcpConnectSyncAck
					ackPkt := (&Packet{CmdID: CmdKcpConnectSyncAck, Msg: (&KcpSessionMsg{SessionID: m.SessionID}).Marshal()}).Marshal()
					_ = conn.WriteMessage(websocket.BinaryMessage, append([]byte{0x00}, ackPkt...))
					// Also send a server KcpPing to verify client replies KcpPong!
					pingPkt := (&Packet{CmdID: CmdKcpPing, Msg: (&KcpSessionMsg{SessionID: m.SessionID}).Marshal()}).Marshal()
					_ = conn.WriteMessage(websocket.BinaryMessage, append([]byte{0x00}, pingPkt...))

				case CmdKcpConnectAck:
					m, _ := UnmarshalKcpSessionMsg(pkt.Msg)
					mu.Lock()
					gotControlAck = m.SessionID
					mu.Unlock()
					select {
					case ctlSyncAckDoneCh <- struct{}{}:
					default:
					}

				case CmdKcpPong:
					m, _ := UnmarshalKcpSessionMsg(pkt.Msg)
					mu.Lock()
					gotControlPong = m.SessionID
					mu.Unlock()
					select {
					case ctlPongCh <- struct{}{}:
					default:
					}
				}
			} else if raw[0] == 0x01 {
				pkt, err := UnmarshalPacket(raw[1:])
				if err == nil && pkt.CmdID == CmdRtcDataChannel {
					if rdc, err := UnmarshalRtcDataChannel(pkt.Msg); err == nil {
						mu.Lock()
						gotControlInputs = append(gotControlInputs, rdc)
						mu.Unlock()
						select {
						case ctlInputCh <- struct{}{}:
						default:
						}
					}
				}
			}
		}
	}))
	defer ctlSrv.Close()

	// Mock Signaling WS verifying:
	// 1) StartGameReq (20001) arrives FIRST (before client hello!)
	// 2) StartGameRsp (20002) with CaGameConfig{WebControlChannelType:1} triggers client hello
	// 3) Server replies session_id + SDP Offer + trickle ICE with sdp-mid/sdp-mline-index
	// 4) RMQ 1900 encrypted SDK loginByCloudGame -> verifies RMQ ACK (msg_type=4) + encrypted on_get_invoke_response!
	sigSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()

		var writeMu sync.Mutex
		sendWS := func(msgType uint32, payload []byte) {
			writeMu.Lock()
			_ = conn.WriteMessage(websocket.BinaryMessage, MarshalWSFrame(msgType, payload))
			writeMu.Unlock()
		}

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
			"video", "mihoyo-stream",
		)
		if err != nil {
			t.Errorf("NewTrackLocalStaticSample: %v", err)
			return
		}
		if _, err := pc.AddTrack(videoTrack); err != nil {
			t.Errorf("AddTrack: %v", err)
			return
		}

		ordered := true
		dc, err := pc.CreateDataChannel("input", &webrtc.DataChannelInit{Ordered: &ordered})
		if err != nil {
			t.Errorf("CreateDataChannel: %v", err)
			return
		}
		dc.OnMessage(func(msg webrtc.DataChannelMessage) {
			pkt, err := UnmarshalPacket(msg.Data)
			if err != nil {
				return
			}
			if pkt.CmdID == CmdRtcDataChannel {
				if rdc, err := UnmarshalRtcDataChannel(pkt.Msg); err == nil {
					mu.Lock()
					gotDCInputs = append(gotDCInputs, rdc)
					mu.Unlock()
				}
			}
		})

		pc.OnConnectionStateChange(func(st webrtc.PeerConnectionState) {
			if st == webrtc.PeerConnectionStateConnected {
				go func() {
					frame := media.BuildTestH264IPCMFrame(64, 64, 220, 40, 40, 1, false, 0)
					ticker := time.NewTicker(40 * time.Millisecond)
					defer ticker.Stop()
					for {
						select {
						case <-stopMediaCh:
							return
						case <-ticker.C:
							_ = videoTrack.WriteSample(pionmedia.Sample{
								Data:     frame,
								Duration: 40 * time.Millisecond,
							})
						}
					}
				}()
			}
		})

		for {
			_, raw, err := conn.ReadMessage()
			if err != nil {
				return
			}
			msgType, payload, err := UnmarshalWSFrame(raw)
			if err != nil {
				continue
			}

			switch msgType {
			case WSTypeHandshake:
				mu.Lock()
				msgOrder = append(msgOrder, "client_hello")
				mu.Unlock()

				// Send session_id (numeric, as in live cg-sdk)
				sendWS(WSTypeHandshake, []byte(`{"session_id":98765}`))

				// Send server-initiated WebRTC Offer over type=1
				offer, err := pc.CreateOffer(nil)
				if err != nil {
					t.Errorf("server CreateOffer: %v", err)
					return
				}
				gatherDone := webrtc.GatheringCompletePromise(pc)
				if err := pc.SetLocalDescription(offer); err != nil {
					t.Errorf("server SetLocalDescription: %v", err)
					return
				}
				<-gatherDone
				offerJSON, _ := json.Marshal(map[string]any{
					"type": "offer",
					"sdp":  pc.LocalDescription().SDP,
				})
				sendWS(WSTypeWebRTC, offerJSON)

				// Send trickle ICE candidate with sdp-mid / sdp-mline-index
				candJSON, _ := json.Marshal(map[string]any{
					"type":            "candidates",
					"candidate":       "candidate:1 1 udp 2122260223 127.0.0.1 9999 typ host",
					"sdp-mid":         "0",
					"sdp-mline-index": 0,
				})
				sendWS(WSTypeWebRTC, candJSON)

				// Trigger RtcNotPlayingTips (20014) -> expect client RtcKeepPlaying (20015)
				sendWS(WSTypeProxy, (&Packet{CmdID: CmdRtcNotPlayingTips}).Marshal())

				// Trigger RMQ 1900 encrypted SDK loginByCloudGame -> expect RMQ ACK + encrypted on_get_invoke_response
				encLoginReq, _ := EncryptSDKPayload([]byte(`{"f":"invoke","p":"{\"f\":\"loginByCloudGame\",\"p\":\"{}\"}","i":11}`))
				sdkBytes := (&SdkGameData{Name: "SDK", Data: encLoginReq}).Marshal()
				rmqLogin := &ReliableMessageQueueData{
					MsgID:    501,
					MsgType:  RMQMsgTypeNormal,
					SeqID:    0,
					SeqCnt:   1,
					TotalLen: uint32(len(sdkBytes)),
					DataLen:  uint32(len(sdkBytes)),
					Data:     sdkBytes,
				}
				sendWS(WSTypeProxy, (&Packet{CmdID: CmdReliableMessageQueueData, Msg: rmqLogin.Marshal()}).Marshal())

			case WSTypeProxy:
				pkt, err := UnmarshalPacket(payload)
				if err != nil {
					continue
				}
				switch pkt.CmdID {
				case CmdStartGameReq:
					req, _ := UnmarshalStartGameReq(pkt.Msg)
					mu.Lock()
					msgOrder = append(msgOrder, "start_game_req")
					gotStartReq = req
					mu.Unlock()

					// Reply StartGameRsp (20002) with CaGameConfig{WebControlChannelType: 1}
					rsp := &StartGameRsp{
						Retcode:    0,
						GameAppID:  4,
						GameConfig: &CaGameConfig{WebControlChannelType: 1},
					}
					sendWS(WSTypeProxy, (&Packet{CmdID: CmdStartGameRsp, Msg: rsp.Marshal()}).Marshal())

				case CmdRtcKeepPlaying:
					kp, _ := UnmarshalRtcKeepPlaying(pkt.Msg)
					mu.Lock()
					gotKeepPlaying = kp
					mu.Unlock()
					select {
					case keepPlayingCh <- struct{}{}:
					default:
					}

				case CmdReliableMessageQueueData:
					rmq, err := UnmarshalRMQData(pkt.Msg)
					if err != nil {
						continue
					}
					if rmq.MsgType == RMQMsgTypeAck {
						ack, err := UnmarshalRMQAck(rmq.Data)
						if err == nil {
							mu.Lock()
							gotRMQAcks = append(gotRMQAcks, ack)
							mu.Unlock()
							select {
							case rmqAckCh <- struct{}{}:
							default:
							}
						}
					} else if rmq.MsgType == RMQMsgTypeNormal {
						sdk, err := UnmarshalSdkGameData(rmq.Data)
						if err == nil && sdk.Name == "SDK" {
							plain, derr := DecryptSDKPayload(sdk.Data)
							if derr == nil {
								mu.Lock()
								gotSDKReplies = append(gotSDKReplies, string(plain))
								mu.Unlock()
								select {
								case sdkReplyCh <- struct{}{}:
								default:
								}
							}
						}
					}

				case CmdStopGameReq:
					sr, _ := UnmarshalStopGameReq(pkt.Msg)
					mu.Lock()
					gotStopReq = sr
					gotStopWireLen = len(pkt.Msg)
					mu.Unlock()
					select {
					case stopReqCh <- struct{}{}:
					default:
					}
				}

			case WSTypeWebRTC:
				var m map[string]any
				if json.Unmarshal(payload, &m) == nil && m["type"] == "answer" {
					sdpStr, _ := m["sdp"].(string)
					if err := pc.SetRemoteDescription(webrtc.SessionDescription{
						Type: webrtc.SDPTypeAnswer,
						SDP:  sdpStr,
					}); err != nil {
						t.Errorf("server SetRemoteDescription(answer): %v", err)
					}
				}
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
		sigSrv.Close()
	}()

	wsURL := "ws" + strings.TrimPrefix(sigSrv.URL, "http")
	ctlURL := "ws" + strings.TrimPrefix(ctlSrv.URL, "http")
	sess, err := NewSession("mhy-loopback-1", session.CreateRequest{
		GameID:     "bgi",
		AccountTag: "acc1",
		Protocol:   "mihoyo",
		Width:      1920,
		Height:     1080,
		MiHoYo: &session.MiHoYoConfig{
			WSURL:               wsURL,
			GameToken:           "mhy-game-tok",
			AID:                 "aid-99",
			SID:                 "mhy-sid",
			PodID:               "mhy-pod",
			ControlChannelURL:   ctlURL,
			DeviceID:            "dev-bgi-1",
			AppID:               "4",
			ChannelID:           "1",
			ComboLoginResult:    json.RawMessage(`{"combo_token":"mhy-combo-tok","open_id":"888"}`),
			AutoAcceptAgreement: true,
		},
	})
	if err != nil {
		t.Fatalf("NewSession: %v", err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := sess.Start(ctx); err != nil {
		t.Fatalf("sess.Start: %v", err)
	}

	// 1. Wait for decoded H.264 BT.709 frame over pion/webrtc SRTP!
	snap, err := sess.WaitFrame(ctx, 0, true)
	if err != nil {
		t.Fatalf("WaitFrame: %v", err)
	}
	if snap.Width != 64 || snap.Height != 64 || snap.ColorSpace != "bt709" {
		t.Fatalf("unexpected frame: %dx%d cs=%s", snap.Width, snap.Height, snap.ColorSpace)
	}

	// 2. Verify RtcKeepPlaying (20015), RMQ ACK (msg_type=4), and encrypted SDK loginByCloudGame reply!
	select {
	case <-keepPlayingCh:
	case <-ctx.Done():
		t.Fatal("timed out waiting for RtcKeepPlaying (20015)")
	}
	select {
	case <-rmqAckCh:
	case <-ctx.Done():
		t.Fatal("timed out waiting for RMQ ACK (msg_type=4)")
	}
	select {
	case <-sdkReplyCh:
	case <-ctx.Done():
		t.Fatal("timed out waiting for RMQ 1900 encrypted SDK loginByCloudGame reply")
	}

	// 3. Verify GameControlChannel KcpConnectSync -> KcpConnectSyncAck -> KcpConnectAck + KcpPing -> KcpPong!
	select {
	case <-ctlSyncAckDoneCh:
	case <-ctx.Done():
		t.Fatal("timed out waiting for KcpConnectAck handshake on GameControlChannel")
	}
	select {
	case <-ctlPongCh:
	case <-ctx.Done():
		t.Fatal("timed out waiting for KcpPong on GameControlChannel")
	}

	// 4. Send inputs -> should flow over ready GameControlChannel (0x01 + Packet)!
	if err := sess.SendInput(ctx, input.InputCmd{Op: "key_press", Key: "w", HoldMs: 10}); err != nil {
		t.Fatalf("SendInput key_press: %v", err)
	}
	if err := sess.SendInput(ctx, input.InputCmd{Op: "mouse_down", Button: "left", X: 100, Y: 200}); err != nil {
		t.Fatalf("SendInput mouse_down: %v", err)
	}
	if err := sess.SendInput(ctx, input.InputCmd{Op: "mouse_wheel", Delta: -120, Ticks: 1}); err != nil {
		t.Fatalf("SendInput mouse_wheel: %v", err)
	}

	select {
	case <-ctlInputCh:
	case <-ctx.Done():
		t.Fatal("timed out waiting for CmdId=20010 input on GameControlChannel")
	}
	time.Sleep(80 * time.Millisecond)

	// 5. Graceful Close must send StopGameReq (20004) with field 1 ONLY!
	if err := sess.Close(); err != nil {
		t.Fatalf("sess.Close: %v", err)
	}
	select {
	case <-stopReqCh:
	case <-time.After(2 * time.Second):
		t.Fatal("server did not receive StopGameReq (20004) on Close()")
	}

	mu.Lock()
	defer mu.Unlock()
	if len(msgOrder) < 2 || msgOrder[0] != "start_game_req" || msgOrder[1] != "client_hello" {
		t.Fatalf("signaling startup order WRONG: got %v, want [start_game_req, client_hello]", msgOrder)
	}
	if gotStartReq.GameToken != "mhy-game-tok" || gotStartReq.AID != "aid-99" ||
		gotStartReq.SDKVersion != DefaultSDKVersion || gotStartReq.TerminalType != DefaultTerminalType ||
		gotStartReq.SID != "mhy-sid" || gotStartReq.PodID != "mhy-pod" {
		t.Fatalf("StartGameReq fields mismatch: %+v", gotStartReq)
	}
	if gotKeepPlaying.GameToken != "mhy-game-tok" {
		t.Fatalf("RtcKeepPlaying mismatch: %+v", gotKeepPlaying)
	}
	if len(gotRMQAcks) == 0 || gotRMQAcks[0].MsgID != 501 || gotRMQAcks[0].SeqID != 0 {
		t.Fatalf("RMQ ACK mismatch: %+v", gotRMQAcks)
	}
	if len(gotSDKReplies) == 0 || !strings.Contains(gotSDKReplies[0], `"f":"on_get_invoke_response"`) ||
		!strings.Contains(gotSDKReplies[0], "mhy-combo-tok") || !strings.Contains(gotSDKReplies[0], "dev-bgi-1") {
		t.Fatalf("SDK reply mismatch: %+v", gotSDKReplies)
	}
	if gotControlSync != 98765 || gotControlAck != 98765 || gotControlPong != 98765 {
		t.Fatalf("GameControlChannel KCP handshake mismatch: sync=%d ack=%d pong=%d", gotControlSync, gotControlAck, gotControlPong)
	}
	if len(gotControlInputs) < 4 {
		t.Fatalf("expected >=4 CmdId=20010 inputs on GameControlChannel, got %d (dc=%d)", len(gotControlInputs), len(gotDCInputs))
	}
	sawLeftBtn := false
	for _, inp := range gotControlInputs {
		if inp.Type == DataTypeMouseLButtonDown && inp.Mouse != nil && inp.Mouse.ButtonType == RtcMouseButtonLeft {
			sawLeftBtn = true
		}
	}
	if !sawLeftBtn {
		t.Fatalf("expected left mouse button with ButtonType=1 in GameControlChannel inputs: %+v", gotControlInputs)
	}
	wantStopLen := len((&StopGameReq{GameToken: "mhy-game-tok"}).Marshal())
	if gotStopReq.GameToken != "mhy-game-tok" || gotStopWireLen != wantStopLen {
		t.Fatalf("StopGameReq mismatch: %+v wireLen=%d wantLen=%d", gotStopReq, gotStopWireLen, wantStopLen)
	}
}

func TestMiHoYoSession_MultiCodecOfferSelectsH264OpusOnly(t *testing.T) {
	// Regression test: when a miHoYo server offers multiple codecs with VP8/H265/PCMU
	// listed BEFORE H264/Opus, the client's SDP answer MUST select ONLY H.264 (+RTX)
	// and Opus (never VP8/VP9/AV1/H265/PCMU/PCMA/G722), and the WebRTC handshake
	// must complete cleanly.
	var (
		mu           sync.Mutex
		serverPC     *webrtc.PeerConnection
		gotOfferSDP  string
		gotAnswerSDP string
		answerDoneCh = make(chan struct{}, 1)
	)

	upgrader := websocket.Upgrader{CheckOrigin: func(r *http.Request) bool { return true }}
	sigSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()

		var writeMu sync.Mutex
		sendWS := func(msgType uint32, payload []byte) {
			writeMu.Lock()
			_ = conn.WriteMessage(websocket.BinaryMessage, MarshalWSFrame(msgType, payload))
			writeMu.Unlock()
		}

		// Configure mock server with PCMU/PCMA/G722 ahead of Opus and VP8/H265 ahead of H264/VP9/AV1.
		me := &webrtc.MediaEngine{}
		for _, ac := range []webrtc.RTPCodecParameters{
			{
				RTPCodecCapability: webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypePCMU, ClockRate: 8000},
				PayloadType:        0,
			},
			{
				RTPCodecCapability: webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypePCMA, ClockRate: 8000},
				PayloadType:        8,
			},
			{
				RTPCodecCapability: webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeG722, ClockRate: 8000},
				PayloadType:        9,
			},
			{
				RTPCodecCapability: webrtc.RTPCodecCapability{
					MimeType:    webrtc.MimeTypeOpus,
					ClockRate:   48000,
					Channels:    2,
					SDPFmtpLine: "minptime=10;useinbandfec=1",
				},
				PayloadType: 111,
			},
		} {
			if err := me.RegisterCodec(ac, webrtc.RTPCodecTypeAudio); err != nil {
				t.Errorf("server register audio codec %s: %v", ac.MimeType, err)
				return
			}
		}

		videoRTCPFeedback := []webrtc.RTCPFeedback{
			{Type: "goog-remb"},
			{Type: "ccm", Parameter: "fir"},
			{Type: "nack"},
			{Type: "nack", Parameter: "pli"},
		}
		for _, vc := range []webrtc.RTPCodecParameters{
			{
				RTPCodecCapability: webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeVP8, ClockRate: 90000, RTCPFeedback: videoRTCPFeedback},
				PayloadType:        96,
			},
			{
				RTPCodecCapability: webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeRTX, ClockRate: 90000, SDPFmtpLine: "apt=96"},
				PayloadType:        97,
			},
			{
				RTPCodecCapability: webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeH265, ClockRate: 90000, RTCPFeedback: videoRTCPFeedback},
				PayloadType:        116,
			},
			{
				RTPCodecCapability: webrtc.RTPCodecCapability{
					MimeType:     webrtc.MimeTypeH264,
					ClockRate:    90000,
					SDPFmtpLine:  "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f",
					RTCPFeedback: videoRTCPFeedback,
				},
				PayloadType: 106,
			},
			{
				RTPCodecCapability: webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeRTX, ClockRate: 90000, SDPFmtpLine: "apt=106"},
				PayloadType:        107,
			},
			{
				RTPCodecCapability: webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeVP9, ClockRate: 90000, SDPFmtpLine: "profile-id=0", RTCPFeedback: videoRTCPFeedback},
				PayloadType:        98,
			},
			{
				RTPCodecCapability: webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeAV1, ClockRate: 90000, RTCPFeedback: videoRTCPFeedback},
				PayloadType:        45,
			},
		} {
			if err := me.RegisterCodec(vc, webrtc.RTPCodecTypeVideo); err != nil {
				t.Errorf("server register video codec %s: %v", vc.MimeType, err)
				return
			}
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
			"video", "mihoyo-multi-codec",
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
			"audio", "mihoyo-multi-codec",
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
		ordered := true
		if _, err := pc.CreateDataChannel("input", &webrtc.DataChannelInit{Ordered: &ordered}); err != nil {
			t.Errorf("server CreateDataChannel: %v", err)
			return
		}

		for {
			_, raw, err := conn.ReadMessage()
			if err != nil {
				return
			}
			msgType, payload, err := UnmarshalWSFrame(raw)
			if err != nil {
				continue
			}

			switch msgType {
			case WSTypeProxy:
				pkt, err := UnmarshalPacket(payload)
				if err == nil && pkt.CmdID == CmdStartGameReq {
					rsp := &StartGameRsp{Retcode: 0, GameAppID: 4}
					sendWS(WSTypeProxy, (&Packet{CmdID: CmdStartGameRsp, Msg: rsp.Marshal()}).Marshal())
				}

			case WSTypeHandshake:
				sendWS(WSTypeHandshake, []byte(`{"session_id":12345}`))
				offer, err := pc.CreateOffer(nil)
				if err != nil {
					t.Errorf("server CreateOffer: %v", err)
					return
				}
				gatherDone := webrtc.GatheringCompletePromise(pc)
				if err := pc.SetLocalDescription(offer); err != nil {
					t.Errorf("server SetLocalDescription: %v", err)
					return
				}
				<-gatherDone
				offerSDP := pc.LocalDescription().SDP
				mu.Lock()
				gotOfferSDP = offerSDP
				mu.Unlock()
				offerJSON, _ := json.Marshal(map[string]any{
					"type": "offer",
					"sdp":  offerSDP,
				})
				sendWS(WSTypeWebRTC, offerJSON)

			case WSTypeWebRTC:
				var m map[string]any
				if json.Unmarshal(payload, &m) == nil && m["type"] == "answer" {
					sdpStr, _ := m["sdp"].(string)
					if err := pc.SetRemoteDescription(webrtc.SessionDescription{
						Type: webrtc.SDPTypeAnswer,
						SDP:  sdpStr,
					}); err != nil {
						t.Errorf("server SetRemoteDescription(answer): %v", err)
						return
					}
					mu.Lock()
					gotAnswerSDP = sdpStr
					mu.Unlock()
					select {
					case answerDoneCh <- struct{}{}:
					default:
					}
				}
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
		sigSrv.Close()
	}()

	wsURL := "ws" + strings.TrimPrefix(sigSrv.URL, "http")
	sess, err := NewSession("mhy-h264-opus-only", session.CreateRequest{
		GameID:      "bgi",
		Protocol:    "mihoyo",
		Width:       1920,
		Height:      1080,
		EnableAudio: true,
		MiHoYo: &session.MiHoYoConfig{
			WSURL:     wsURL,
			GameToken: "mhy-tok",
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

	select {
	case <-answerDoneCh:
	case <-ctx.Done():
		st := sess.Status()
		t.Fatalf("timed out waiting for miHoYo SDP answer (state=%s lastError=%q)", st.State, st.LastError)
	}

	if st := sess.Status(); st.LastError != "" {
		t.Fatalf("unexpected session LastError: %q", st.LastError)
	}

	mu.Lock()
	offerSDP := gotOfferSDP
	answerSDP := gotAnswerSDP
	mu.Unlock()

	// Confirm the mock server actually offered the forbidden codecs alongside H.264 + Opus.
	for _, expectedInOffer := range []string{"VP8/90000", "H265/90000", "H264/90000", "PCMU/8000", "opus/48000/2"} {
		if !strings.Contains(offerSDP, expectedInOffer) {
			t.Fatalf("mock server offer missing expected codec %q:\n%s", expectedInOffer, offerSDP)
		}
	}

	// Confirm the client answer rejected EVERY unsupported codec and selected ONLY H.264 (+RTX) + Opus.
	for _, forbidden := range []string{"VP8/90000", "VP9/90000", "AV1/90000", "H265/90000", "G722/", "PCMU/", "PCMA/"} {
		if strings.Contains(answerSDP, forbidden) {
			t.Fatalf("miHoYo client answer must NOT select unsupported codec %q:\n%s", forbidden, answerSDP)
		}
	}

	var sawAnswerH264, sawAnswerOpus bool
	var curSection string
	for _, rawLine := range strings.Split(strings.ReplaceAll(answerSDP, "\r\n", "\n"), "\n") {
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
				sawAnswerH264 = true
			case "rtx/90000":
				// RTX paired with H264 is allowed.
			default:
				t.Fatalf("miHoYo client answer selected unexpected video codec %q:\n%s", parts[1], answerSDP)
			}
		case "m=audio":
			if codec == "opus/48000/2" {
				sawAnswerOpus = true
			} else {
				t.Fatalf("miHoYo client answer selected unexpected audio codec %q:\n%s", parts[1], answerSDP)
			}
		}
	}
	if !sawAnswerH264 || !sawAnswerOpus {
		t.Fatalf("miHoYo client answer missing required codecs (h264=%v opus=%v):\n%s", sawAnswerH264, sawAnswerOpus, answerSDP)
	}
	if !strings.Contains(answerSDP, "stereo=1") {
		t.Fatalf("miHoYo client answer missing stereo=1 on Opus fmtp:\n%s", answerSDP)
	}
}
