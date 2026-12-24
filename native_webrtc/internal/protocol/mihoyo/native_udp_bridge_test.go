package mihoyo

import (
	"encoding/binary"
	"net"
	"sync"
	"testing"
	"time"

	"github.com/pion/rtp"
	"github.com/pion/stun/v3"
)

func TestInjectSTUNUseCandidate(t *testing.T) {
	pwd := "testLocalIcePwd1234567890"
	m := stun.New()
	if err := m.Build(
		stun.TransactionID,
		stun.BindingRequest,
		stun.NewUsername("localUfrag:remoteUfrag"),
		stun.NewShortTermIntegrity(pwd),
		stun.Fingerprint,
	); err != nil {
		t.Fatalf("build stun: %v", err)
	}

	out, ok := injectSTUNUseCandidate(m.Raw, pwd)
	if !ok {
		t.Fatalf("expected injectSTUNUseCandidate to rewrite binding request without USE-CANDIDATE")
	}

	var parsed stun.Message
	parsed.Raw = out
	if err := parsed.Decode(); err != nil {
		t.Fatalf("decode rewritten stun: %v", err)
	}
	if !parsed.Contains(stun.AttrUseCandidate) {
		t.Fatalf("rewritten stun missing AttrUseCandidate")
	}
	if parsed.TransactionID != m.TransactionID {
		t.Fatalf("transaction id mismatch")
	}
	if err := stun.NewShortTermIntegrity(pwd).Check(&parsed); err != nil {
		t.Fatalf("integrity check failed: %v", err)
	}
	if err := stun.Fingerprint.Check(&parsed); err != nil {
		t.Fatalf("fingerprint check failed: %v", err)
	}

	// Already has USE-CANDIDATE -> no-op
	if _, ok2 := injectSTUNUseCandidate(out, pwd); ok2 {
		t.Fatalf("expected no-op when USE-CANDIDATE already present")
	}
}

func TestIsPlaintextH264Payload(t *testing.T) {
	// STAP-A containing SPS (0x67, 4 bytes) + PPS (0x68, 3 bytes)
	stapA := []byte{
		0x78, // STAP-A (nalType=24, F=0)
		0x00, 0x04, 0x67, 0x42, 0x00, 0x1f,
		0x00, 0x03, 0x68, 0xce, 0x3c,
	}
	if !isPlaintextH264Payload(stapA) {
		t.Fatalf("expected valid STAP-A to be detected as plaintext H.264")
	}

	// FU-A start packet for IDR (nalType=5)
	fua := []byte{0x7c, 0x85, 0x88, 0x84, 0x21}
	if !isPlaintextH264Payload(fua) {
		t.Fatalf("expected valid FU-A to be detected as plaintext H.264")
	}

	// Encrypted / forbidden bit set -> false
	if isPlaintextH264Payload([]byte{0x9f, 0xaa, 0xbb, 0xcc}) {
		t.Fatalf("expected forbidden_zero_bit=1 payload to be rejected")
	}

	// Malformed STAP-A with trailing SRTP auth tag bytes -> false
	stapWithTag := append(append([]byte(nil), stapA...), make([]byte, 10)...)
	if isPlaintextH264Payload(stapWithTag) {
		t.Fatalf("expected STAP-A with extra SRTP auth tag bytes to be rejected")
	}
}

func TestNativeUDPBridgeSTUNAndPlaintextRTP(t *testing.T) {
	// Simulated miHoYo native server UDP socket
	srvSock, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		t.Fatalf("listen server udp: %v", err)
	}
	defer srvSock.Close()
	srvPort := srvSock.LocalAddr().(*net.UDPAddr).Port

	var (
		mu       sync.Mutex
		gotVideo []*rtp.Packet
		gotAudio []*rtp.Packet
	)
	bridge, err := newNativeUDPBridge(
		"test-sess",
		"127.0.0.1",
		srvPort,
		func(p *rtp.Packet) {
			mu.Lock()
			gotVideo = append(gotVideo, p)
			mu.Unlock()
		},
		func(p *rtp.Packet) {
			mu.Lock()
			gotAudio = append(gotAudio, p)
			mu.Unlock()
		},
	)
	if err != nil {
		t.Fatalf("newNativeUDPBridge: %v", err)
	}
	defer bridge.Close()

	pwd := "pionLocalPwd1234567890ab"
	bridge.ConfigureFromAnswerSDP("v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=ice-pwd:" + pwd + "\r\na=rtpmap:111 opus/48000/2\r\nm=video 9 UDP/TLS/RTP/SAVPF 98\r\na=rtpmap:98 H264/90000\r\n")

	// Simulated Pion socket talks to bridge loopback port
	pionSock, err := net.DialUDP("udp4", nil, &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: bridge.LocalPort()})
	if err != nil {
		t.Fatalf("dial bridge: %v", err)
	}
	defer pionSock.Close()

	// 1. Pion sends initial STUN to register pionAddr in bridge
	if _, err := pionSock.Write([]byte{0x00, 0x01, 0x00, 0x00, 0x21, 0x12, 0xa4, 0x42, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12}); err != nil {
		t.Fatalf("pion write: %v", err)
	}
	buf := make([]byte, 2048)
	_ = srvSock.SetReadDeadline(time.Now().Add(2 * time.Second))
	_, bridgeClientAddr, err := srvSock.ReadFromUDP(buf)
	if err != nil {
		t.Fatalf("server read initial stun: %v", err)
	}

	// 2. Server sends STUN Binding Request WITHOUT USE-CANDIDATE -> Pion must receive it WITH USE-CANDIDATE
	req := stun.New()
	_ = req.Build(stun.TransactionID, stun.BindingRequest, stun.NewUsername("l:r"), stun.NewShortTermIntegrity(pwd), stun.Fingerprint)
	_, _ = srvSock.WriteToUDP(req.Raw, bridgeClientAddr)

	_ = pionSock.SetReadDeadline(time.Now().Add(2 * time.Second))
	n, err := pionSock.Read(buf)
	if err != nil {
		t.Fatalf("pion read rewritten stun: %v", err)
	}
	var gotStun stun.Message
	gotStun.Raw = append([]byte(nil), buf[:n]...)
	if err := gotStun.Decode(); err != nil || !gotStun.Contains(stun.AttrUseCandidate) {
		t.Fatalf("expected Pion to receive STUN with USE-CANDIDATE, err=%v", err)
	}

	// 3. Server sends plaintext H.264 STAP-A RTP (pt=98) and Opus silence RTP (pt=111)
	vidPkt := &rtp.Packet{
		Header:  rtp.Header{Version: 2, PayloadType: 98, SequenceNumber: 1, Timestamp: 90000, SSRC: 12345},
		Payload: []byte{0x78, 0x00, 0x04, 0x67, 0x42, 0x00, 0x1f, 0x00, 0x03, 0x68, 0xce, 0x3c},
	}
	vidRaw, _ := vidPkt.Marshal()
	_, _ = srvSock.WriteToUDP(vidRaw, bridgeClientAddr)

	audPkt := &rtp.Packet{
		Header:  rtp.Header{Version: 2, PayloadType: 111, SequenceNumber: 2, Timestamp: 48000, SSRC: 67890},
		Payload: []byte{0xfc, 0xff, 0xfe},
	}
	audRaw, _ := audPkt.Marshal()
	_, _ = srvSock.WriteToUDP(audRaw, bridgeClientAddr)

	// 4. Server sends DTLS record (byte 0 = 22) -> must pass through to Pion
	dtlsRec := make([]byte, 32)
	dtlsRec[0] = 22
	binary.BigEndian.PutUint16(dtlsRec[1:3], 0xfeff)
	_, _ = srvSock.WriteToUDP(dtlsRec, bridgeClientAddr)

	_ = pionSock.SetReadDeadline(time.Now().Add(2 * time.Second))
	n, err = pionSock.Read(buf)
	if err != nil || n != len(dtlsRec) || buf[0] != 22 {
		t.Fatalf("expected DTLS passthrough to Pion, n=%d b0=%d err=%v", n, buf[0], err)
	}

	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		mu.Lock()
		vc, ac := len(gotVideo), len(gotAudio)
		mu.Unlock()
		if vc == 1 && ac == 1 {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	mu.Lock()
	defer mu.Unlock()
	t.Fatalf("expected 1 video & 1 audio plaintext RTP, got video=%d audio=%d", len(gotVideo), len(gotAudio))
}
