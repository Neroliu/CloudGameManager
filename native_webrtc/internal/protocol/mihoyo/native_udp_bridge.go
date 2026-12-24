package mihoyo

import (
	"bytes"
	"encoding/binary"
	"fmt"
	"log"
	"net"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"

	"github.com/pion/rtp"
	"github.com/pion/stun/v3"
)

// nativeUDPBridge bridges UDP between Pion (127.0.0.1:<localPort>) and a miHoYo native
// hoyo_rtc server (terminal_type <= 4, e.g. Cloud ZZZ PC CTT_PC=1).
//
// miHoYo native hoyo_rtc differs from web (terminal_type=5) in two ways:
//  1. With enable_p2p_dynamic_switch=1, server STUN Binding Requests carry ICE-CONTROLLING
//     without USE-CANDIDATE (libwebrtc starts DTLS on writable pairs, while Pion waits for
//     nomination). The bridge appends USE-CANDIDATE and re-signs with Pion's local ice-pwd.
//  2. Media RTP/RTCP (128..191) is sent as plaintext (unencrypted) over the UDP 5-tuple while
//     DTLS/SCTP DataChannel (20..63) remains encrypted. The bridge auto-detects plaintext RTP
//     and dispatches H.264/Opus packets directly to the decoders; if encrypted SRTP is ever
//     observed, packets pass through to Pion transparently.
type nativeUDPBridge struct {
	sessionID  string
	localSock  *net.UDPConn
	remoteSock *net.UDPConn
	localPort  int

	onVideoRTP func(*rtp.Packet)
	onAudioRTP func(*rtp.Packet)

	localICEPwd atomic.Value // string
	pionAddr    atomic.Value // *net.UDPAddr

	ptMu     sync.RWMutex
	videoPTs map[uint8]bool
	audioPTs map[uint8]bool

	// plaintextMode: 0=unknown, 1=plaintext confirmed, 2=encrypted SRTP confirmed
	plaintextMode atomic.Int32

	closeOnce sync.Once
	closed    atomic.Bool
	wg        sync.WaitGroup
}

func newNativeUDPBridge(
	sessionID string,
	remoteHost string,
	remotePort int,
	onVideoRTP func(*rtp.Packet),
	onAudioRTP func(*rtp.Packet),
) (*nativeUDPBridge, error) {
	if strings.TrimSpace(remoteHost) == "" || remotePort <= 0 {
		return nil, fmt.Errorf("mihoyo native bridge: invalid remote addr %q:%d", remoteHost, remotePort)
	}
	raddr, err := net.ResolveUDPAddr("udp4", net.JoinHostPort(remoteHost, strconv.Itoa(remotePort)))
	if err != nil {
		return nil, fmt.Errorf("mihoyo native bridge: resolve remote: %w", err)
	}
	localSock, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		return nil, fmt.Errorf("mihoyo native bridge: listen loopback: %w", err)
	}
	remoteSock, err := net.DialUDP("udp4", nil, raddr)
	if err != nil {
		_ = localSock.Close()
		return nil, fmt.Errorf("mihoyo native bridge: dial remote %s: %w", raddr, err)
	}

	b := &nativeUDPBridge{
		sessionID:  sessionID,
		localSock:  localSock,
		remoteSock: remoteSock,
		localPort:  localSock.LocalAddr().(*net.UDPAddr).Port,
		onVideoRTP: onVideoRTP,
		onAudioRTP: onAudioRTP,
		videoPTs: map[uint8]bool{
			98: true, 100: true, 102: true, 104: true, 106: true, 108: true, 112: true, 127: true,
		},
		audioPTs: map[uint8]bool{
			111: true,
		},
	}
	b.localICEPwd.Store("")

	b.wg.Add(2)
	go b.pumpLocalToRemote()
	go b.pumpRemoteToLocal()
	return b, nil
}

func (b *nativeUDPBridge) LocalHost() string { return "127.0.0.1" }
func (b *nativeUDPBridge) LocalPort() int    { return b.localPort }

func (b *nativeUDPBridge) SetLocalICEPwd(pwd string) {
	b.localICEPwd.Store(strings.TrimSpace(pwd))
}

// ConfigureFromAnswerSDP extracts negotiated H.264 / Opus payload types and local ice-pwd from Pion's SDP Answer.
func (b *nativeUDPBridge) ConfigureFromAnswerSDP(sdp string) {
	lines := strings.Split(strings.ReplaceAll(sdp, "\r\n", "\n"), "\n")
	vPTs := map[uint8]bool{}
	aPTs := map[uint8]bool{}
	mediaKind := ""
	for _, raw := range lines {
		line := strings.TrimSpace(raw)
		if strings.HasPrefix(line, "m=video ") {
			mediaKind = "video"
		} else if strings.HasPrefix(line, "m=audio ") {
			mediaKind = "audio"
		} else if strings.HasPrefix(line, "m=") {
			mediaKind = ""
		} else if strings.HasPrefix(line, "a=ice-pwd:") {
			if pwd := strings.TrimSpace(strings.TrimPrefix(line, "a=ice-pwd:")); pwd != "" {
				b.SetLocalICEPwd(pwd)
			}
		} else if strings.HasPrefix(line, "a=rtpmap:") {
			rest := strings.TrimPrefix(line, "a=rtpmap:")
			parts := strings.SplitN(rest, " ", 2)
			if len(parts) != 2 {
				continue
			}
			ptNum, err := strconv.Atoi(parts[0])
			if err != nil || ptNum < 0 || ptNum > 127 {
				continue
			}
			codecLower := strings.ToLower(parts[1])
			if mediaKind == "video" && strings.HasPrefix(codecLower, "h264/") {
				vPTs[uint8(ptNum)] = true
			} else if mediaKind == "audio" && strings.HasPrefix(codecLower, "opus/") {
				aPTs[uint8(ptNum)] = true
			}
		}
	}
	b.ptMu.Lock()
	if len(vPTs) > 0 {
		b.videoPTs = vPTs
	}
	if len(aPTs) > 0 {
		b.audioPTs = aPTs
	}
	b.ptMu.Unlock()
}

func (b *nativeUDPBridge) isVideoPT(pt uint8) bool {
	b.ptMu.RLock()
	defer b.ptMu.RUnlock()
	return b.videoPTs[pt]
}

func (b *nativeUDPBridge) isAudioPT(pt uint8) bool {
	b.ptMu.RLock()
	defer b.ptMu.RUnlock()
	return b.audioPTs[pt]
}

func (b *nativeUDPBridge) pumpLocalToRemote() {
	defer b.wg.Done()
	buf := make([]byte, 4096)
	for {
		n, addr, err := b.localSock.ReadFromUDP(buf)
		if err != nil {
			return
		}
		if n <= 0 {
			continue
		}
		b.pionAddr.Store(addr)
		_, _ = b.remoteSock.Write(buf[:n])
	}
}

func (b *nativeUDPBridge) pumpRemoteToLocal() {
	defer b.wg.Done()
	buf := make([]byte, 4096)
	for {
		n, err := b.remoteSock.Read(buf)
		if err != nil {
			return
		}
		if n <= 0 {
			continue
		}
		pkt := buf[:n]
		b0 := pkt[0]

		// RFC 7983 demux:
		//   0..3     STUN
		//   20..63   DTLS (including SCTP DataChannel)
		//   128..191 RTP / RTCP
		if b0 <= 3 {
			fwd := pkt
			if pwd, _ := b.localICEPwd.Load().(string); pwd != "" {
				if rewritten, ok := injectSTUNUseCandidate(pkt, pwd); ok {
					fwd = rewritten
				}
			}
			b.sendToPion(fwd)
			continue
		}

		if b0 >= 128 && b0 <= 191 && n >= 12 {
			if b.handleMediaPacket(pkt) {
				continue
			}
		}

		b.sendToPion(pkt)
	}
}

func (b *nativeUDPBridge) sendToPion(pkt []byte) {
	if v := b.pionAddr.Load(); v != nil {
		_, _ = b.localSock.WriteToUDP(pkt, v.(*net.UDPAddr))
	}
}

// handleMediaPacket returns true if pkt was handled as plaintext RTP/RTCP and should NOT be forwarded to Pion SRTP.
func (b *nativeUDPBridge) handleMediaPacket(pkt []byte) bool {
	if b.plaintextMode.Load() == 2 {
		return false
	}

	b1 := pkt[1]
	// RTCP packet types (SR=200, RR=201, SDES=202, BYE=203, APP=204, RTPFB=205, PSFB=206)
	if b1 >= 192 && b1 <= 223 {
		if b.plaintextMode.Load() == 1 {
			return true
		}
		// Plaintext RTCP compound length header matches packet size without an SRTP auth tag.
		if isPlaintextRTCP(pkt) {
			return true
		}
		return false
	}

	var rp rtp.Packet
	if err := rp.Unmarshal(pkt); err != nil {
		return false
	}

	pt := rp.PayloadType
	mode := b.plaintextMode.Load()
	if mode == 0 {
		if b.isVideoPT(pt) {
			if isPlaintextH264Payload(rp.Payload) {
				if b.plaintextMode.CompareAndSwap(0, 1) {
					log.Printf("[mihoyo:%s] native UDP bridge: plaintext H.264 RTP detected (pt=%d ssrc=%d)", b.sessionID, pt, rp.SSRC)
				}
				mode = 1
			} else {
				// Non-plaintext H.264 NAL => encrypted SRTP; fall back to Pion transparently.
				if b.plaintextMode.CompareAndSwap(0, 2) {
					log.Printf("[mihoyo:%s] native UDP bridge: encrypted SRTP detected (pt=%d), forwarding to Pion", b.sessionID, pt)
				}
				return false
			}
		} else if b.isAudioPT(pt) {
			if isPlaintextOpusSilence(rp.Payload) {
				if b.plaintextMode.CompareAndSwap(0, 1) {
					log.Printf("[mihoyo:%s] native UDP bridge: plaintext Opus RTP detected (pt=%d ssrc=%d)", b.sessionID, pt, rp.SSRC)
				}
				mode = 1
			} else {
				// Wait until video NAL or Opus silence confirms mode; don't prematurely lock to SRTP on first active audio frame.
				return false
			}
		} else {
			return false
		}
	}

	if mode != 1 {
		return false
	}

	if b.isVideoPT(pt) {
		if b.onVideoRTP != nil {
			b.onVideoRTP(&rp)
		}
		return true
	}
	if b.isAudioPT(pt) {
		if b.onAudioRTP != nil {
			b.onAudioRTP(&rp)
		}
		return true
	}
	// Consume other plaintext RTP (e.g. RTX/FEC/RED) so Pion SRTP doesn't log auth tag failures.
	return true
}

func (b *nativeUDPBridge) Close() {
	b.closeOnce.Do(func() {
		b.closed.Store(true)
		if b.localSock != nil {
			_ = b.localSock.Close()
		}
		if b.remoteSock != nil {
			_ = b.remoteSock.Close()
		}
		b.wg.Wait()
	})
}

// injectSTUNUseCandidate rewrites an incoming STUN Binding Request that omits USE-CANDIDATE
// by adding USE-CANDIDATE and recalculating MESSAGE-INTEGRITY (with localICEPwd) and FINGERPRINT.
func injectSTUNUseCandidate(raw []byte, localPwd string) ([]byte, bool) {
	if localPwd == "" || len(raw) < 20 || raw[0] != 0x00 || raw[1] != 0x01 || binary.BigEndian.Uint32(raw[4:8]) != 0x2112A442 {
		return raw, false
	}
	var m stun.Message
	m.Raw = append([]byte(nil), raw...)
	if err := m.Decode(); err != nil || m.Contains(stun.AttrUseCandidate) {
		return raw, false
	}
	out := stun.New()
	out.Type = m.Type
	out.TransactionID = m.TransactionID
	out.WriteHeader()
	for _, a := range m.Attributes {
		if a.Type == stun.AttrMessageIntegrity || a.Type == stun.AttrFingerprint {
			continue
		}
		out.Add(a.Type, a.Value)
	}
	out.Add(stun.AttrUseCandidate, nil)
	if err := stun.NewShortTermIntegrity(localPwd).AddTo(out); err != nil {
		return raw, false
	}
	if err := stun.Fingerprint.AddTo(out); err != nil {
		return raw, false
	}
	out.Encode()
	return out.Raw, true
}

// isPlaintextH264Payload heuristically verifies whether an RTP payload is unencrypted RFC 6184 H.264.
func isPlaintextH264Payload(payload []byte) bool {
	if len(payload) < 2 {
		return false
	}
	// Forbidden zero bit MUST be 0 in valid H.264 NAL headers.
	if (payload[0] & 0x80) != 0 {
		return false
	}
	nalType := payload[0] & 0x1f
	switch {
	case nalType == 24: // STAP-A (e.g. SPS+PPS): validate exact nested NAL framing
		off := 1
		count := 0
		for off+2 <= len(payload) {
			sz := int(binary.BigEndian.Uint16(payload[off : off+2]))
			off += 2
			if sz <= 0 || off+sz > len(payload) {
				return false
			}
			innerHdr := payload[off]
			if (innerHdr & 0x80) != 0 {
				return false
			}
			innerType := innerHdr & 0x1f
			if innerType == 0 || innerType > 23 {
				return false
			}
			off += sz
			count++
		}
		return count > 0 && off == len(payload)

	case nalType == 28: // FU-A: check start/end flags not both set, reserved bit 0, valid inner NAL type
		fuHdr := payload[1]
		if (fuHdr & 0x20) != 0 {
			return false
		}
		if (fuHdr&0x80) != 0 && (fuHdr&0x40) != 0 {
			return false
		}
		innerType := fuHdr & 0x1f
		return innerType >= 1 && innerType <= 23

	case nalType >= 1 && nalType <= 12: // Single NAL (slice/IDR/SEI/SPS/PPS/AUD)
		return true

	default:
		return false
	}
}

var opusSilenceFrame = []byte{0xfc, 0xff, 0xfe}

func isPlaintextOpusSilence(payload []byte) bool {
	return bytes.Equal(payload, opusSilenceFrame)
}

func isPlaintextRTCP(pkt []byte) bool {
	if len(pkt) < 8 || (pkt[0]>>6) != 2 {
		return false
	}
	off := 0
	for off+4 <= len(pkt) {
		if (pkt[off] >> 6) != 2 {
			return false
		}
		words := int(binary.BigEndian.Uint16(pkt[off+2 : off+4]))
		next := off + (words+1)*4
		if next > len(pkt) {
			return false
		}
		off = next
	}
	return off == len(pkt)
}
