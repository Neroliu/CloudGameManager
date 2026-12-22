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

	op0 := gotOps.Ops[0]
	if op0.InputOP != OpMouseMov || op0.InputState != StateDefault || op0.OPDevice != DeviceMouse ||
		op0.CursorPos == nil || op0.CursorPos.X != 960 || op0.CursorPos.Y != 540 ||
		op0.MousePos == nil || op0.MousePos.X != -45 || op0.MousePos.Y != 120 {
		t.Fatalf("op0 mismatch: %+v", op0)
	}
	op1 := gotOps.Ops[1]
	if op1.InputOP != 87 || op1.InputState != StateDown || op1.OPDevice != DeviceKeyboard {
		t.Fatalf("op1 mismatch: %+v", op1)
	}
	op2 := gotOps.Ops[2]
	if op2.InputOP != OpMouseWheel || op2.Value != -120 || op2.CursorPos == nil || op2.CursorPos.X != 100 {
		t.Fatalf("op2 mismatch: %+v", op2)
	}

	// Verify PackedData encodeURI + base64 encoding.
	packed := NewPackedDataCmd(`{"width":1920}`, "a=1&b=测试 space")
	decB64, err := base64.StdEncoding.DecodeString(string(packed.Data))
	if err != nil {
		t.Fatalf("base64 decode packed data: %v", err)
	}
	if !strings.Contains(string(decB64), "%20") || !strings.Contains(string(decB64), "a=1&b=") {
		t.Fatalf("unexpected encoded packed data: %q", string(decB64))
	}
}

func TestOneSDKAES128CBCResponder(t *testing.T) {
	resp := NewOneSDKResponder(&session.OneSDKLoginConfig{
		AESKey: DefaultOneSDKAESKey,
		AESIV:  DefaultOneSDKAESIV,
		Token:  "one-token-xyz",
		UserID: "uid-42",
		UserIP: "1.2.3.4",
	})

	reqPlain := []byte(`{"method":"onesdkLogin","callbackId":7}`)
	encReq, err := EncryptAES128CBCBase64(reqPlain, DefaultOneSDKAESKey, DefaultOneSDKAESIV)
	if err != nil {
		t.Fatalf("EncryptAES128CBCBase64: %v", err)
	}

	replyEnc, handled, decoded, err := resp.HandleGameData([]byte(encReq))
	if err != nil {
		t.Fatalf("HandleGameData: %v", err)
	}
	if !handled {
		t.Fatal("expected onesdkLogin to be handled")
	}
	if decoded["method"] != "onesdkLogin" {
		t.Fatalf("decoded method = %v", decoded["method"])
	}

	replyPlain, err := DecryptAES128CBCBase64(string(replyEnc), DefaultOneSDKAESKey, DefaultOneSDKAESIV)
	if err != nil {
		t.Fatalf("DecryptAES128CBCBase64: %v", err)
	}
	var out map[string]any
	if err := json.Unmarshal(replyPlain, &out); err != nil {
		t.Fatalf("unmarshal reply: %v", err)
	}
	if out["token"] != "one-token-xyz" || out["userId"] != "uid-42" || out["userIp"] != "1.2.3.4" {
		t.Fatalf("unexpected onesdkLogin reply: %+v", out)
	}
	if out["callbackId"] != float64(7) {
		t.Fatalf("callbackId = %v, want 7", out["callbackId"])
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
	// Spin up a real mock WeLink signaling WS + pion/webrtc server peer sending H.264 + Opus
	// and receiving DataChannel "welink" messages (READY, ChannelType, PackedData, CtrlMsg, DataToGame, 用户主动退出).
	var (
		mu              sync.Mutex
		gotGSURL        string
		gotReady        bool
		gotChannelType  bool
		gotPackedData   bool
		gotCtrlOps      []OneInputOPData
		gotOneSDKReply  []byte
		gotDataWithKey  SimpleCmd
		gotExitGame     bool
		serverPC        *webrtc.PeerConnection
		stopMediaCh     = make(chan struct{})
		exitReceivedCh  = make(chan struct{}, 1)
		ctrlReceivedCh  = make(chan struct{}, 8)
		sdkReplyCh      = make(chan struct{}, 1)
		keyDataCh       = make(chan struct{}, 1)
	)

	upgrader := websocket.Upgrader{CheckOrigin: func(r *http.Request) bool { return true }}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()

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

		// Add real H.264 video track and Opus audio track on server peer.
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

		// Handle client's "welink" DataChannel.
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
						// Reply with protoVersion to complete WeLink handshake
						pv := SimpleCmd{Cmd: "protoVersion", Arg: "2"}
						_ = dc.Send(pv.Marshal())

						// Send OnCursorData("hide")
						cd := SimpleCmd{Cmd: "OnCursorData", Arg: "hide"}
						_ = dc.Send(cd.Marshal())

						// Send encrypted NTE onesdkLogin RPC
						enc, _ := EncryptAES128CBCBase64([]byte(`{"method":"onesdkLogin","callbackId":99}`), DefaultOneSDKAESKey, DefaultOneSDKAESIV)
						gd := SimpleCmd{Cmd: "onGameData", Data: []byte(enc)}
						_ = dc.Send(gd.Marshal())

						// Send onGameDataWithKey event (like EF/WW RequestLogin)
						gdk := SimpleCmd{Cmd: "onGameDataWithKey", Arg: "RequestLogin", Data: []byte(`{"nonce":"abc"}`)}
						_ = dc.Send(gdk.Marshal())
					}
					return
				}

				cmd, err := UnmarshalSimpleCmd(msg.Data)
				if err != nil {
					return
				}
				switch cmd.Cmd {
				case "ChannelType":
					if cmd.Arg == "主通道" {
						mu.Lock()
						gotChannelType = true
						mu.Unlock()
					}
				case "PackedData":
					mu.Lock()
					gotPackedData = true
					mu.Unlock()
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
				case "DataToGame":
					mu.Lock()
					gotOneSDKReply = append([]byte(nil), cmd.Data...)
					mu.Unlock()
					select {
					case sdkReplyCh <- struct{}{}:
					default:
					}
				case "DataToGameWithKey":
					mu.Lock()
					gotDataWithKey = cmd
					mu.Unlock()
					select {
					case keyDataCh <- struct{}{}:
					default:
					}
				case "用户主动退出":
					mu.Lock()
					gotExitGame = true
					mu.Unlock()
					select {
					case exitReceivedCh <- struct{}{}:
					default:
					}
				}
			})
		})

		// Start feeding real H.264 BT.709 frames + Opus audio once connected.
		pc.OnConnectionStateChange(func(st webrtc.PeerConnectionState) {
			if st == webrtc.PeerConnectionStateConnected {
				go func() {
					// Pre-encode 4 sequential Opus frames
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

		// Read signaling messages: first {"gsUrl":...}, then {"type":"offer","sdp":...}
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
				continue
			}
			if m["type"] == "offer" {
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

	wsURL := "ws" + strings.TrimPrefix(srv.URL, "http")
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
			SDPInfo:    json.RawMessage(`{"fps":30}`),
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

	// 3. Verify OneSDK encrypted auto-reply was received by server peer!
	select {
	case <-sdkReplyCh:
	case <-ctx.Done():
		t.Fatal("timed out waiting for onesdkLogin auto-reply")
	}
	mu.Lock()
	rawReply := append([]byte(nil), gotOneSDKReply...)
	mu.Unlock()
	plainReply, err := DecryptAES128CBCBase64(string(rawReply), DefaultOneSDKAESKey, DefaultOneSDKAESIV)
	if err != nil || !bytes.Contains(plainReply, []byte("nte-tok")) {
		t.Fatalf("unexpected OneSDK auto-reply: err=%v plain=%s", err, string(plainReply))
	}

	// 4. Verify onGameDataWithKey event arrived on EventHub and SendGameData works!
	sawKeyEvent := false
	evDeadline := time.After(3 * time.Second)
	for !sawKeyEvent {
		select {
		case ev := <-evCh:
			if ev.Type == "game_data_with_key" && ev.Key == "RequestLogin" {
				sawKeyEvent = true
			}
		case <-evDeadline:
			t.Fatal("timed out waiting for game_data_with_key event")
		}
	}
	if err := sess.SendGameData(ctx, "OnCloudGameLogin", `{"token":"ok"}`); err != nil {
		t.Fatalf("SendGameData: %v", err)
	}
	select {
	case <-keyDataCh:
	case <-ctx.Done():
		t.Fatal("timed out waiting for DataToGameWithKey on server")
	}

	// 5. Send keyboard + relative mouse input and verify CtrlMsg received on server!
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
	time.Sleep(80 * time.Millisecond)

	// 6. Graceful Close must send SimpleCmd{cmd:"用户主动退出"}!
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
	if gotGSURL != "ws://127.0.0.1:49999" || !gotReady || !gotChannelType || !gotPackedData || !gotExitGame {
		t.Fatalf("handshake flags incomplete: gsURL=%q ready=%v chType=%v packed=%v exit=%v",
			gotGSURL, gotReady, gotChannelType, gotPackedData, gotExitGame)
	}
	if gotDataWithKey.Arg != "OnCloudGameLogin" || string(gotDataWithKey.Data) != `{"token":"ok"}` {
		t.Fatalf("DataToGameWithKey mismatch: %+v", gotDataWithKey)
	}
	if len(gotCtrlOps) < 4 { // W down + W up + 2 clamped mouse_move_rel steps (127 + 73)
		t.Fatalf("expected >=4 CtrlMsg ops, got %d: %+v", len(gotCtrlOps), gotCtrlOps)
	}
	if sess.Status().CursorMode != "hide" {
		t.Fatalf("CursorMode = %q, want hide", sess.Status().CursorMode)
	}
}
