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
	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/session"
	"github.com/pion/webrtc/v4"
	pionmedia "github.com/pion/webrtc/v4/pkg/media"
)

func TestPacketFramingAndWSFrameRoundTrip(t *testing.T) {
	pkt := &Packet{
		CmdID: CmdStartGameReq,
		Head:  []byte{0xAA, 0xBB},
		Msg:   (&StartGameReq{GameToken: "tok-1", SID: "sid-2", PodID: "pod-3"}).Marshal(),
	}
	wire := pkt.Marshal()
	if wire[0] != 0x45 || wire[1] != 0x67 || wire[len(wire)-2] != 0x89 || wire[len(wire)-1] != 0xAB {
		t.Fatalf("invalid magic bytes: head=%x tail=%x", wire[:2], wire[len(wire)-2:])
	}

	got, err := UnmarshalPacket(wire)
	if err != nil {
		t.Fatalf("UnmarshalPacket: %v", err)
	}
	if got.CmdID != CmdStartGameReq || !bytes.Equal(got.Head, []byte{0xAA, 0xBB}) {
		t.Fatalf("packet mismatch: %+v", got)
	}
	req, err := UnmarshalStartGameReq(got.Msg)
	if err != nil {
		t.Fatalf("UnmarshalStartGameReq: %v", err)
	}
	if req.GameToken != "tok-1" || req.SID != "sid-2" || req.PodID != "pod-3" {
		t.Fatalf("StartGameReq mismatch: %+v", req)
	}

	wsWire := MarshalWSFrame(WSTypeProxy, wire)
	wsType, wsPayload, err := UnmarshalWSFrame(wsWire)
	if err != nil {
		t.Fatalf("UnmarshalWSFrame: %v", err)
	}
	if wsType != WSTypeProxy || !bytes.Equal(wsPayload, wire) {
		t.Fatalf("WS frame mismatch: type=%d len=%d", wsType, len(wsPayload))
	}
}

func TestRtcDataChannelProtoRoundTrip(t *testing.T) {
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
	if err != nil {
		t.Fatalf("UnmarshalRtcDataChannel(kb): %v", err)
	}
	if gotKB.Type != DataTypeKeyboardDown || gotKB.Keyboard == nil ||
		gotKB.Keyboard.KeyCode != 87 || gotKB.Keyboard.RttTraceSendMs != 1734859200000 || !gotKB.Keyboard.NumlockToggled {
		t.Fatalf("keyboard mismatch: %+v %+v", gotKB, gotKB.Keyboard)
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
			ButtonType:      2,
		},
	}
	gotMouse, err := UnmarshalRtcDataChannel(mouseMsg.Marshal())
	if err != nil {
		t.Fatalf("UnmarshalRtcDataChannel(mouse): %v", err)
	}
	if gotMouse.Type != DataTypeMouseZDelta || gotMouse.Mouse == nil ||
		math.Abs(gotMouse.Mouse.CursorX-0.5) > 1e-9 ||
		math.Abs(gotMouse.Mouse.CursorY-0.25) > 1e-9 ||
		math.Abs(gotMouse.Mouse.CursorZDelta+120.0) > 1e-9 ||
		math.Abs(gotMouse.Mouse.CursorRelativeX-35.5) > 1e-9 ||
		math.Abs(gotMouse.Mouse.CursorRelativeY+12.25) > 1e-9 ||
		gotMouse.Mouse.ButtonType != 2 {
		t.Fatalf("mouse mismatch: %+v %+v", gotMouse, gotMouse.Mouse)
	}
}

func TestSDKRPCResponder(t *testing.T) {
	responder := NewSDKRPCResponder(json.RawMessage(`{"combo_token":"ct-secret","open_id":"10001"}`), true)

	cases := []struct {
		name         string
		raw          string
		wantHandled  bool
		wantMethod   string
		wantContains string
	}{
		{
			name:         "Init",
			raw:          `{"f":"invoke","p":"{\"f\":\"Init\",\"p\":\"{}\"}","i":1}`,
			wantHandled:  true,
			wantMethod:   "Init",
			wantContains: `"retcode":0`,
		},
		{
			name:         "login",
			raw:          `{"f":"invoke","p":"{\"f\":\"login\",\"p\":\"{}\"}","i":2}`,
			wantHandled:  true,
			wantMethod:   "login",
			wantContains: `ct-secret`,
		},
		{
			name:         "agreement",
			raw:          `{"f":"invoke","p":"{\"f\":\"launch_show_user_agreement_with_parameters\",\"p\":\"{}\"}","i":3}`,
			wantHandled:  true,
			wantMethod:   "launch_show_user_agreement_with_parameters",
			wantContains: `"accepted":true`,
		},
		{
			name:         "cloud_keep_alive",
			raw:          `{"f":"invoke","p":"{\"f\":\"cloud_keep_alive\",\"p\":\"{}\"}","i":4}`,
			wantHandled:  true,
			wantMethod:   "cloud_keep_alive",
			wantContains: `"alive":true`,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			reply, handled, method, err := responder.HandleSDKMessage([]byte(tc.raw))
			if err != nil {
				t.Fatalf("HandleSDKMessage: %v", err)
			}
			if handled != tc.wantHandled || method != tc.wantMethod {
				t.Fatalf("handled=%v method=%q, want %v %q", handled, method, tc.wantHandled, tc.wantMethod)
			}
			var env struct {
				F string `json:"f"`
				I int64  `json:"i"`
				P string `json:"p"`
			}
			if err := json.Unmarshal(reply, &env); err != nil {
				t.Fatalf("unmarshal callback envelope %s: %v", string(reply), err)
			}
			if env.F != "callback" || !strings.Contains(env.P, tc.wantContains) {
				t.Fatalf("reply envelope %+v missing %q", env, tc.wantContains)
			}
		})
	}

	// Verify auto_accept_agreement=false does NOT auto-accept.
	noAgree := NewSDKRPCResponder(json.RawMessage(`{}`), false)
	_, handled, _, err := noAgree.HandleSDKMessage([]byte(`{"f":"invoke","p":"{\"f\":\"launch_show_user_agreement_with_parameters\",\"p\":\"{}\"}","i":5}`))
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

func TestMiHoYo_RealPionWebRTCLoopback(t *testing.T) {
	var (
		mu             sync.Mutex
		gotHello       bool
		gotStartReq    StartGameReq
		gotKeepPlaying RtcKeepPlaying
		gotSDKReplies  []string
		gotInputs      []RtcDataChannel
		gotStopReq     StopGameReq
		serverPC       *webrtc.PeerConnection
		stopMediaCh    = make(chan struct{})
		keepPlayingCh  = make(chan struct{}, 1)
		sdkReplyCh     = make(chan struct{}, 4)
		inputCh        = make(chan struct{}, 8)
		stopReqCh      = make(chan struct{}, 1)
	)

	upgrader := websocket.Upgrader{CheckOrigin: func(r *http.Request) bool { return true }}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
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

		// miHoYo server initiates the ordered DataChannel.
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
					gotInputs = append(gotInputs, rdc)
					mu.Unlock()
					select {
					case inputCh <- struct{}{}:
					default:
					}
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
				gotHello = true
				mu.Unlock()
				sendWS(WSTypeHandshake, []byte(`{"session_id":"mhy-sess-1"}`))

			case WSTypeProxy:
				pkt, err := UnmarshalPacket(payload)
				if err != nil {
					continue
				}
				switch pkt.CmdID {
				case CmdStartGameReq:
					req, _ := UnmarshalStartGameReq(pkt.Msg)
					mu.Lock()
					gotStartReq = req
					mu.Unlock()

					// Send StartGameRsp (20002)
					rsp := &StartGameRsp{Retcode: 0, Msg: "ok"}
					sendWS(WSTypeProxy, (&Packet{CmdID: CmdStartGameRsp, Msg: rsp.Marshal()}).Marshal())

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

					// Trigger RtcNotPlayingTips (20014) -> expect client RtcKeepPlaying (20015)
					sendWS(WSTypeProxy, (&Packet{CmdID: CmdRtcNotPlayingTips}).Marshal())

					// Trigger RMQ 1900 SDK JSON-RPC login -> expect client reply with combo_login_result
					rmqLogin := &ReliableMessageQueueData{
						Seq: 1,
						SdkData: &SdkGameData{
							Name: "SDK",
							Data: []byte(`{"f":"invoke","p":"{\"f\":\"login\",\"p\":\"{}\"}","i":11}`),
						},
					}
					sendWS(WSTypeProxy, (&Packet{CmdID: CmdReliableMessageQueueData, Msg: rmqLogin.Marshal()}).Marshal())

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
					if err == nil && rmq.SdkData != nil {
						mu.Lock()
						gotSDKReplies = append(gotSDKReplies, string(rmq.SdkData.Data))
						mu.Unlock()
						select {
						case sdkReplyCh <- struct{}{}:
						default:
						}
					}

				case CmdStopGameReq:
					sr, _ := UnmarshalStopGameReq(pkt.Msg)
					mu.Lock()
					gotStopReq = sr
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
		srv.Close()
	}()

	wsURL := "ws" + strings.TrimPrefix(srv.URL, "http")
	sess, err := NewSession("mhy-loopback-1", session.CreateRequest{
		GameID:     "bgi",
		AccountTag: "acc1",
		Protocol:   "mihoyo",
		Width:      1920,
		Height:     1080,
		MiHoYo: &session.MiHoYoConfig{
			WSURL:               wsURL,
			GameToken:           "mhy-game-tok",
			SID:                 "mhy-sid",
			PodID:               "mhy-pod",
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

	// 2. Verify RtcKeepPlaying (20015) auto-reply arrived on server!
	select {
	case <-keepPlayingCh:
	case <-ctx.Done():
		t.Fatal("timed out waiting for RtcKeepPlaying (20015)")
	}

	// 3. Verify RMQ 1900 SDK login reply arrived on server!
	select {
	case <-sdkReplyCh:
	case <-ctx.Done():
		t.Fatal("timed out waiting for RMQ 1900 SDK login reply")
	}

	// Wait briefly until DataChannel is open, then send keyboard + relative mouse + wheel inputs.
	deadline := time.Now().Add(3 * time.Second)
	for !sess.dcOpen.Load() && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if err := sess.SendInput(ctx, input.InputCmd{Op: "key_press", Key: "w", HoldMs: 10}); err != nil {
		t.Fatalf("SendInput key_press: %v", err)
	}
	if err := sess.SendInput(ctx, input.InputCmd{Op: "mouse_move_rel", DX: 42, DY: -15}); err != nil {
		t.Fatalf("SendInput mouse_move_rel: %v", err)
	}
	if err := sess.SendInput(ctx, input.InputCmd{Op: "mouse_wheel", Delta: -120, Ticks: 1}); err != nil {
		t.Fatalf("SendInput mouse_wheel: %v", err)
	}

	select {
	case <-inputCh:
	case <-ctx.Done():
		t.Fatal("timed out waiting for CmdId=20010 input on server")
	}
	time.Sleep(80 * time.Millisecond)

	// 4. Graceful Close must send StopGameReq (20004)!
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
	if !gotHello || gotStartReq.GameToken != "mhy-game-tok" || gotKeepPlaying.GameToken != "mhy-game-tok" || gotStopReq.GameToken != "mhy-game-tok" {
		t.Fatalf("miHoYo control flow mismatch: hello=%v start=%+v kp=%+v stop=%+v",
			gotHello, gotStartReq, gotKeepPlaying, gotStopReq)
	}
	if len(gotSDKReplies) == 0 || !strings.Contains(gotSDKReplies[0], "mhy-combo-tok") {
		t.Fatalf("unexpected SDK replies: %+v", gotSDKReplies)
	}
	if len(gotInputs) < 4 { // W down, W up, rel move, wheel
		t.Fatalf("expected >=4 CmdId=20010 input packets, got %d: %+v", len(gotInputs), gotInputs)
	}
}
