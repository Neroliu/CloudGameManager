package media

import (
	"bytes"
	"context"
	"image/jpeg"
	"math"
	"strings"
	"testing"
	"time"

	"github.com/pion/rtp"
	"github.com/pion/rtp/codecs"
	"github.com/pion/webrtc/v4"
)

func absInt(x int) int {
	if x < 0 {
		return -x
	}
	return x
}

func TestVideoDecoder_H264_BT709_RedFidelity(t *testing.T) {
	fb := NewFrameBuffer()
	defer fb.Close()

	dec, err := NewVideoDecoder(fb)
	if err != nil {
		t.Fatalf("NewVideoDecoder: %v", err)
	}
	defer func() {
		if err := dec.Close(); err != nil {
			t.Errorf("dec.Close: %v", err)
		}
		// Idempotent Close
		if err := dec.Close(); err != nil {
			t.Errorf("dec.Close (second): %v", err)
		}
	}()

	const (
		w, h            = 64, 64
		wantR, wantG, wantB = 220, 40, 40
	)

	// Encode real Annex-B H.264 BT.709 (matrix_coefficients=1, limited range) frame and packetize over RTP (STAP-A + FU-A).
	annexB := BuildTestH264IPCMFrame(w, h, wantR, wantG, wantB, 1, false, 0)

	var payloader codecs.H264Payloader
	// Use small MTU (400 bytes) to exercise both STAP-A (SPS+PPS) and FU-A fragmentation!
	payloads := payloader.Payload(400, annexB)
	if len(payloads) < 3 {
		t.Fatalf("expected fragmented RTP payloads (STAP-A + FU-A), got %d", len(payloads))
	}

	var decoded int
	for i, pl := range payloads {
		pkt := &rtp.Packet{
			Header: rtp.Header{
				Version:        2,
				PayloadType:    96,
				SequenceNumber: uint16(100 + i),
				Timestamp:      90000,
				SSRC:           0x12345678,
				Marker:         i == len(payloads)-1,
			},
			Payload: pl,
		}
		n, err := dec.ProcessRTP(pkt)
		if err != nil {
			t.Fatalf("ProcessRTP[%d]: %v", i, err)
		}
		decoded += n
	}
	if decoded != 1 {
		t.Fatalf("decoded=%d frames, want 1", decoded)
	}

	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	snap, err := fb.WaitFrame(ctx, 0, true)
	if err != nil {
		t.Fatalf("WaitFrame: %v", err)
	}
	if snap.Width != w || snap.Height != h || snap.Seq != 1 {
		t.Fatalf("unexpected frame meta: %dx%d seq=%d", snap.Width, snap.Height, snap.Seq)
	}
	if snap.ColorSpace != "bt709" {
		t.Fatalf("ColorSpace = %q, want %q", snap.ColorSpace, "bt709")
	}

	// Verify center pixel BGR24 fidelity: RGB(220, 40, 40) stays within ±3 (zero BT.601 shift!).
	idx := ((h/2)*w + (w / 2)) * 3
	gotB := int(snap.Data[idx+0])
	gotG := int(snap.Data[idx+1])
	gotR := int(snap.Data[idx+2])
	t.Logf("BT.709 decoded RGB=(%d, %d, %d) want=(%d, %d, %d)", gotR, gotG, gotB, wantR, wantG, wantB)

	if absInt(gotR-wantR) > 3 || absInt(gotG-wantG) > 3 || absInt(gotB-wantB) > 3 {
		t.Fatalf("BT.709 color shift detected! got RGB(%d,%d,%d), want RGB(%d,%d,%d) ±3",
			gotR, gotG, gotB, wantR, wantG, wantB)
	}

	// Verify on-demand JPEG encoding & downscaling works cleanly.
	jpgBytes, jpgSnap, err := fb.EncodeJPEG(ctx, 85, 32)
	if err != nil {
		t.Fatalf("EncodeJPEG: %v", err)
	}
	if jpgSnap.Seq != 1 {
		t.Fatalf("jpgSnap.Seq = %d, want 1", jpgSnap.Seq)
	}
	img, err := jpeg.Decode(bytes.NewReader(jpgBytes))
	if err != nil {
		t.Fatalf("jpeg.Decode: %v", err)
	}
	if img.Bounds().Dx() != 32 || img.Bounds().Dy() != 32 {
		t.Fatalf("scaled JPEG bounds = %v, want 32x32", img.Bounds())
	}

	// Also verify BT.709 FULL range (AVCOL_RANGE_JPEG) decodes accurately without clipping/crushing.
	annexBFull := BuildTestH264IPCMFrame(w, h, wantR, wantG, wantB, 1, true, 1)
	if n, err := dec.DecodeAnnexB(annexBFull); err != nil || n != 1 {
		t.Fatalf("DecodeAnnexB full-range: n=%d err=%v", n, err)
	}
	snap2, err := fb.WaitFrame(ctx, 1, true)
	if err != nil {
		t.Fatalf("WaitFrame seq>1: %v", err)
	}
	if snap2.ColorSpace != "bt709_full" {
		t.Fatalf("ColorSpace = %q, want bt709_full", snap2.ColorSpace)
	}
	gotB2 := int(snap2.Data[idx+0])
	gotG2 := int(snap2.Data[idx+1])
	gotR2 := int(snap2.Data[idx+2])
	t.Logf("BT.709 full-range decoded RGB=(%d, %d, %d)", gotR2, gotG2, gotB2)
	if absInt(gotR2-wantR) > 3 || absInt(gotG2-wantG) > 3 || absInt(gotB2-wantB) > 3 {
		t.Fatalf("BT.709 full-range color shift! got RGB(%d,%d,%d), want RGB(%d,%d,%d) ±3",
			gotR2, gotG2, gotB2, wantR, wantG, wantB)
	}
}

func TestVideoDecoder_H264_HD_UnspecifiedDefaultsToBT709(t *testing.T) {
	fb := NewFrameBuffer()
	defer fb.Close()

	dec, err := NewVideoDecoder(fb)
	if err != nil {
		t.Fatalf("NewVideoDecoder: %v", err)
	}
	defer dec.Close()

	// Simulate WeLink 720p+/1080p NVENC H.264 stream with VUI matrix_coefficients=2 (AVCOL_SPC_UNSPECIFIED)
	// carrying BT.709 YUV of NTE CinemaDate green phone button RGB(60, 190, 165).
	const (
		w, h            = 1280, 720
		wantR, wantG, wantB = 60, 190, 165
	)
	annexB := BuildTestH264IPCMFrame(w, h, wantR, wantG, wantB, 2, false, 0)
	if n, err := dec.DecodeAnnexB(annexB); err != nil || n != 1 {
		t.Fatalf("DecodeAnnexB HD unspecified: n=%d err=%v", n, err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	snap, err := fb.WaitFrame(ctx, 0, true)
	if err != nil {
		t.Fatalf("WaitFrame: %v", err)
	}
	if snap.ColorSpace != "bt709" {
		t.Fatalf("HD unspecified ColorSpace = %q, want %q", snap.ColorSpace, "bt709")
	}

	idx := ((h/2)*w + (w / 2)) * 3
	gotB := int(snap.Data[idx+0])
	gotG := int(snap.Data[idx+1])
	gotR := int(snap.Data[idx+2])
	t.Logf("HD unspecified decoded RGB=(%d, %d, %d) want=(%d, %d, %d)", gotR, gotG, gotB, wantR, wantG, wantB)
	if absInt(gotR-wantR) > 3 || absInt(gotG-wantG) > 3 || absInt(gotB-wantB) > 3 {
		t.Fatalf("HD unspecified BT.709 fidelity failed! got RGB(%d,%d,%d), want RGB(%d,%d,%d) ±3",
			gotR, gotG, gotB, wantR, wantG, wantB)
	}

	// SD unspecified frames (e.g. 64x64) continue defaulting to BT.601.
	sdAnnexB := BuildTestH264IPCMFrame(64, 64, wantR, wantG, wantB, 2, false, 1)
	if n, err := dec.DecodeAnnexB(sdAnnexB); err != nil || n != 1 {
		t.Fatalf("DecodeAnnexB SD unspecified: n=%d err=%v", n, err)
	}
	sdSnap, err := fb.WaitFrame(ctx, 1, true)
	if err != nil {
		t.Fatalf("WaitFrame SD: %v", err)
	}
	if sdSnap.ColorSpace != "bt601" {
		t.Fatalf("SD unspecified ColorSpace = %q, want %q", sdSnap.ColorSpace, "bt601")
	}
}

func TestAudioDecoder_Opus_StereoToMono_AndLazyGating(t *testing.T) {
	dec, err := NewAudioDecoder()
	if err != nil {
		t.Fatalf("NewAudioDecoder: %v", err)
	}
	defer func() {
		if err := dec.Close(); err != nil {
			t.Errorf("dec.Close: %v", err)
		}
		// Idempotent Close
		if err := dec.Close(); err != nil {
			t.Errorf("dec.Close (second): %v", err)
		}
	}()

	// Synthesize 4 sequential 20ms (960 samples/ch) 48kHz stereo 1kHz sine frames (continuous phase).
	const samplesPerCh = 960
	rawFrames := make([][]float32, 4)
	for f := 0; f < len(rawFrames); f++ {
		stereo := make([]float32, samplesPerCh*2)
		for i := 0; i < samplesPerCh; i++ {
			sampleIdx := f*samplesPerCh + i
			v := float32(0.5 * math.Sin(2*math.Pi*1000.0*float64(sampleIdx)/48000.0))
			stereo[2*i] = v
			stereo[2*i+1] = v
		}
		rawFrames[f] = stereo
	}

	opusPayloads, err := EncodeTestOpusStereoFrames(rawFrames)
	if err != nil {
		t.Fatalf("EncodeTestOpusStereoFrames: %v", err)
	}

	rtpPkt := &rtp.Packet{
		Header: rtp.Header{
			Version:        2,
			PayloadType:    111,
			SequenceNumber: 1,
			Timestamp:      960,
		},
		Payload: opusPayloads[0],
	}

	// 1. Lazy gating: with 0 subscribers, ProcessRTP must NOT decode anything.
	if dec.HasSubscribers() {
		t.Fatal("expected HasSubscribers() == false")
	}
	if err := dec.ProcessRTP(rtpPkt); err != nil {
		t.Fatalf("ProcessRTP (gated): %v", err)
	}
	if dec.DecodedCount() != 0 {
		t.Fatalf("DecodedCount = %d, want 0 when no subscribers", dec.DecodedCount())
	}

	// 2. Subscribe -> ProcessRTP decodes sequential stereo frames -> mono float32 @ 48kHz.
	ch, unsub := dec.Subscribe()
	if !dec.HasSubscribers() {
		t.Fatal("expected HasSubscribers() == true")
	}

	var lastChunk []float32
	for i, pl := range opusPayloads {
		pkt := &rtp.Packet{
			Header: rtp.Header{
				Version:        2,
				PayloadType:    111,
				SequenceNumber: uint16(i + 2),
				Timestamp:      uint32((i + 1) * samplesPerCh),
			},
			Payload: pl,
		}
		if err := dec.ProcessRTP(pkt); err != nil {
			t.Fatalf("ProcessRTP[%d]: %v", i, err)
		}
		select {
		case chunk := <-ch:
			if chunk.SampleRate != 48000 {
				t.Fatalf("SampleRate = %d, want 48000", chunk.SampleRate)
			}
			if len(chunk.Samples) != samplesPerCh {
				t.Fatalf("len(Samples) = %d, want %d", len(chunk.Samples), samplesPerCh)
			}
			lastChunk = chunk.Samples
		case <-time.After(time.Second):
			t.Fatal("timed out waiting for decoded audio chunk")
		}
	}

	// Verify non-zero RMS energy matching our 1kHz 0.5-amplitude sine wave.
	var sumSq float64
	for _, s := range lastChunk {
		sumSq += float64(s) * float64(s)
	}
	rms := math.Sqrt(sumSq / float64(len(lastChunk)))
	t.Logf("Decoded mono float32 RMS=%.4f (expected ~0.35)", rms)
	if rms < 0.15 || rms > 0.50 {
		t.Fatalf("unexpected decoded audio RMS=%.4f", rms)
	}

	// 3. Unsubscribe -> back to 0% decode CPU!
	unsub()
	if dec.HasSubscribers() {
		t.Fatal("expected HasSubscribers() == false after unsubscribe")
	}
	before := dec.DecodedCount()
	if err := dec.ProcessRTP(rtpPkt); err != nil {
		t.Fatalf("ProcessRTP after unsub: %v", err)
	}
	if dec.DecodedCount() != before {
		t.Fatalf("DecodedCount changed after unsubscribe (%d -> %d)", before, dec.DecodedCount())
	}
}

func TestRegisterSupportedCodecs_H264OpusOnly(t *testing.T) {
	if err := RegisterSupportedCodecs(nil); err == nil {
		t.Fatal("expected error for nil MediaEngine")
	}

	me := &webrtc.MediaEngine{}
	if err := RegisterSupportedCodecs(me); err != nil {
		t.Fatalf("RegisterSupportedCodecs: %v", err)
	}
	api := webrtc.NewAPI(webrtc.WithMediaEngine(me))
	pc, err := api.NewPeerConnection(webrtc.Configuration{})
	if err != nil {
		t.Fatalf("NewPeerConnection: %v", err)
	}
	defer pc.Close()

	if _, err := pc.AddTransceiverFromKind(webrtc.RTPCodecTypeVideo, webrtc.RTPTransceiverInit{
		Direction: webrtc.RTPTransceiverDirectionRecvonly,
	}); err != nil {
		t.Fatalf("AddTransceiverFromKind video: %v", err)
	}
	if _, err := pc.AddTransceiverFromKind(webrtc.RTPCodecTypeAudio, webrtc.RTPTransceiverInit{
		Direction: webrtc.RTPTransceiverDirectionRecvonly,
	}); err != nil {
		t.Fatalf("AddTransceiverFromKind audio: %v", err)
	}

	offer, err := pc.CreateOffer(nil)
	if err != nil {
		t.Fatalf("CreateOffer: %v", err)
	}

	for _, forbidden := range []string{"VP8/90000", "VP9/90000", "AV1/90000", "H265/90000", "G722/", "PCMU/", "PCMA/"} {
		if strings.Contains(offer.SDP, forbidden) {
			t.Fatalf("SDP unexpectedly advertises %q:\n%s", forbidden, offer.SDP)
		}
	}
	for _, wantFmtp := range []string{
		"a=fmtp:111 minptime=10;useinbandfec=1",
		"level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42001f",
		"level-asymmetry-allowed=1;packetization-mode=0;profile-level-id=42001f",
		"level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f",
		"level-asymmetry-allowed=1;packetization-mode=0;profile-level-id=42e01f",
		"level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=4d001f",
		"level-asymmetry-allowed=1;packetization-mode=0;profile-level-id=4d001f",
		"level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=64001f",
		"level-asymmetry-allowed=1;packetization-mode=0;profile-level-id=64001f",
	} {
		if !strings.Contains(offer.SDP, wantFmtp) {
			t.Fatalf("SDP missing expected fmtp %q:\n%s", wantFmtp, offer.SDP)
		}
	}
}

func TestVideoDecoder_DropsCorruptedAUAndRequestsPLI(t *testing.T) {
	fb := NewFrameBuffer()
	defer fb.Close()

	dec, err := NewVideoDecoder(fb)
	if err != nil {
		t.Fatalf("NewVideoDecoder: %v", err)
	}
	defer dec.Close()
	dec.SetReorderMaxHold(0)

	annexB := BuildTestH264IPCMFrame(64, 64, 40, 180, 60, 1, false, 0)
	var payloader codecs.H264Payloader
	payloads := payloader.Payload(400, annexB)
	if len(payloads) < 4 {
		t.Fatalf("expected >=4 fragmented RTP payloads, got %d", len(payloads))
	}

	// Frame 1: drop middle RTP packet (index 1) to simulate UDP packet loss mid-AU.
	seq := uint16(500)
	decodedCorrupt := 0
	for i, pl := range payloads {
		s := seq
		seq++
		if i == 1 {
			continue // drop mid-AU fragment
		}
		n, err := dec.ProcessRTP(&rtp.Packet{
			Header: rtp.Header{
				Version:        2,
				PayloadType:    96,
				SequenceNumber: s,
				Timestamp:      90000,
				SSRC:           0x22334455,
				Marker:         i == len(payloads)-1,
			},
			Payload: pl,
		})
		if err != nil {
			t.Fatalf("ProcessRTP corrupt[%d]: %v", i, err)
		}
		decodedCorrupt += n
	}
	if decodedCorrupt != 0 {
		t.Fatalf("expected corrupted AU to be dropped (decoded=0), got %d", decodedCorrupt)
	}
	if !dec.ConsumeNeedPLI() {
		t.Fatal("expected ConsumeNeedPLI() == true after mid-AU RTP packet loss")
	}

	// Frame 2: clean IDR arrives -> recovers immediately and decodes cleanly without stale corruption flag.
	decodedClean := 0
	for i, pl := range payloads {
		s := seq
		seq++
		n, err := dec.ProcessRTP(&rtp.Packet{
			Header: rtp.Header{
				Version:        2,
				PayloadType:    96,
				SequenceNumber: s,
				Timestamp:      93000,
				SSRC:           0x22334455,
				Marker:         i == len(payloads)-1,
			},
			Payload: pl,
		})
		if err != nil {
			t.Fatalf("ProcessRTP clean[%d]: %v", i, err)
		}
		decodedClean += n
	}
	if decodedClean != 1 {
		t.Fatalf("expected clean recovery IDR to decode 1 frame, got %d", decodedClean)
	}
	if dec.ConsumeNeedPLI() {
		t.Fatal("expected ConsumeNeedPLI() == false after clean IDR decode")
	}
}

func TestVideoDecoder_AwaitingIDRGate_DropsNonIDRsUntilCleanIDR(t *testing.T) {
	fb := NewFrameBuffer()
	defer fb.Close()

	dec, err := NewVideoDecoder(fb)
	if err != nil {
		t.Fatalf("NewVideoDecoder: %v", err)
	}
	defer dec.Close()
	dec.SetReorderMaxHold(0)

	const w, h = 64, 64
	redIDR := BuildTestH264IPCMFrame(w, h, 220, 40, 40, 1, false, 0)
	blueNonIDR := BuildTestH264NonIDRSlice(w, h, 40, 40, 220, 1, false, 1)
	yellowNonIDR := BuildTestH264NonIDRSlice(w, h, 220, 220, 40, 1, false, 1)
	greenIDR := BuildTestH264IPCMFrame(w, h, 40, 220, 40, 1, false, 1)

	// Extract SPS+PPS and bare IDR slice from greenIDR to also verify SPS/PPS-only AU
	// and cached SPS/PPS prepending during recovery.
	var spsPpsOnly, greenBareIDR []byte
	splitAnnexB(greenIDR, func(nalu []byte) {
		switch nalu[0] & 0x1F {
		case 7, 8:
			spsPpsOnly = append(spsPpsOnly, annexBStartCode...)
			spsPpsOnly = append(spsPpsOnly, nalu...)
		case 5:
			greenBareIDR = append(greenBareIDR, annexBStartCode...)
			greenBareIDR = append(greenBareIDR, nalu...)
		}
	})

	var payloader codecs.H264Payloader
	seq := uint16(1000)
	ts := uint32(90000)
	sendAU := func(annexB []byte, dropIdx int) int {
		payloads := payloader.Payload(400, annexB)
		if dropIdx >= 0 && len(payloads) <= dropIdx+1 {
			t.Fatalf("expected >%d RTP payloads for drop test, got %d", dropIdx+1, len(payloads))
		}
		decoded := 0
		for i, pl := range payloads {
			s := seq
			seq++
			if i == dropIdx {
				continue
			}
			n, err := dec.ProcessRTP(&rtp.Packet{
				Header: rtp.Header{
					Version:        2,
					PayloadType:    96,
					SequenceNumber: s,
					Timestamp:      ts,
					SSRC:           0x33445566,
					Marker:         i == len(payloads)-1,
				},
				Payload: pl,
			})
			if err != nil {
				t.Fatalf("ProcessRTP(ts=%d, idx=%d): %v", ts, i, err)
			}
			decoded += n
		}
		ts += 3000
		return decoded
	}

	centerRGB := func() (uint32, int, int, int) {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		snap, err := fb.WaitFrame(ctx, 0, true)
		if err != nil {
			t.Fatalf("WaitFrame: %v", err)
		}
		idx := ((h/2)*w + (w / 2)) * 3
		return snap.Seq, int(snap.Data[idx+2]), int(snap.Data[idx+1]), int(snap.Data[idx+0])
	}

	// 1. Clean IDR (Red) + clean non-IDR (Blue) both decode normally when awaitingIDR == false.
	if n := sendAU(redIDR, -1); n != 1 {
		t.Fatalf("initial IDR decoded=%d, want 1", n)
	}
	if n := sendAU(blueNonIDR, -1); n != 1 {
		t.Fatalf("initial non-IDR decoded=%d, want 1", n)
	}
	seqBeforeLoss, rBefore, gBefore, bBefore := centerRGB()
	if seqBeforeLoss != 2 || absInt(rBefore-40) > 3 || absInt(gBefore-40) > 3 || absInt(bBefore-220) > 3 {
		t.Fatalf("unexpected clean blue frame before loss: seq=%d rgb=(%d,%d,%d)", seqBeforeLoss, rBefore, gBefore, bBefore)
	}

	// 2. Corrupted RTP AU (sequence gap mid-AU): dropped and arms awaitingIDR + needPLI.
	if n := sendAU(yellowNonIDR, 1); n != 0 {
		t.Fatalf("corrupted AU decoded=%d, want 0", n)
	}
	if !dec.ConsumeNeedPLI() {
		t.Fatal("expected ConsumeNeedPLI() == true after corrupted AU")
	}

	// 3. Subsequent clean non-IDR P-frame AUs must be dropped, holding last clean frame (Blue)
	// and keeping needPLI == true.
	for attempt := 1; attempt <= 3; attempt++ {
		if n := sendAU(yellowNonIDR, -1); n != 0 {
			t.Fatalf("non-IDR[%d] while awaitingIDR decoded=%d, want 0", attempt, n)
		}
		if !dec.ConsumeNeedPLI() {
			t.Fatalf("expected ConsumeNeedPLI() == true on dropped non-IDR[%d]", attempt)
		}
		gotSeq, r, g, b := centerRGB()
		if gotSeq != seqBeforeLoss || r != rBefore || g != gBefore || b != bBefore {
			t.Fatalf("FrameBuffer changed while awaitingIDR: got seq=%d rgb=(%d,%d,%d), want seq=%d rgb=(%d,%d,%d)",
				gotSeq, r, g, b, seqBeforeLoss, rBefore, gBefore, bBefore)
		}
	}

	// 4. Non-VCL AU (SPS/PPS only) while awaitingIDR caches parameter sets without decoding or clearing gate.
	if n := sendAU(spsPpsOnly, -1); n != 0 {
		t.Fatalf("SPS/PPS-only AU decoded=%d, want 0", n)
	}
	if dec.awaitingIDRDrops != 3 || !dec.awaitingIDR {
		t.Fatalf("SPS/PPS-only AU perturbed awaitingIDR state: awaitingIDR=%v drops=%d", dec.awaitingIDR, dec.awaitingIDRDrops)
	}

	// 5. Clean IDR arrives (even without inline SPS/PPS) -> prepends cached SPS/PPS, decodes Green,
	// clears awaitingIDR & needPLI.
	if n := sendAU(greenBareIDR, -1); n != 1 {
		t.Fatalf("recovery IDR decoded=%d, want 1", n)
	}
	if dec.ConsumeNeedPLI() {
		t.Fatal("expected ConsumeNeedPLI() == false after clean recovery IDR")
	}
	if dec.awaitingIDR || dec.awaitingIDRDrops != 0 {
		t.Fatalf("expected awaitingIDR cleared after recovery IDR, got awaitingIDR=%v drops=%d", dec.awaitingIDR, dec.awaitingIDRDrops)
	}
	seqAfterIDR, rAfter, gAfter, bAfter := centerRGB()
	if seqAfterIDR != 3 || absInt(rAfter-40) > 3 || absInt(gAfter-220) > 3 || absInt(bAfter-40) > 3 {
		t.Fatalf("unexpected frame after recovery IDR: seq=%d rgb=(%d,%d,%d)", seqAfterIDR, rAfter, gAfter, bAfter)
	}

	// 6. Non-IDR frames decode normally again once awaitingIDR is cleared.
	if n := sendAU(blueNonIDR, -1); n != 1 {
		t.Fatalf("post-recovery non-IDR decoded=%d, want 1", n)
	}

	// 7. Safety valve: after 90 dropped non-IDR frames without an IDR, the 91st resumes decoding.
	if n := sendAU(yellowNonIDR, 1); n != 0 {
		t.Fatalf("second corrupted AU decoded=%d, want 0", n)
	}
	_ = dec.ConsumeNeedPLI()
	for i := 0; i < maxAwaitingIDRDrops; i++ {
		if n := sendAU(yellowNonIDR, -1); n != 0 {
			t.Fatalf("safety-valve drop[%d] decoded=%d, want 0", i, n)
		}
		if !dec.ConsumeNeedPLI() {
			t.Fatalf("expected needPLI == true during drop[%d]", i)
		}
	}
	if n := sendAU(yellowNonIDR, -1); n != 1 {
		t.Fatalf("expected safety valve to resume decoding after %d drops, got decoded=%d", maxAwaitingIDRDrops, n)
	}
	if dec.awaitingIDR {
		t.Fatal("expected awaitingIDR == false after safety valve triggered")
	}
}

func TestVideoDecoder_ReordersOutOfOrderUDPPacketsAndWraparound(t *testing.T) {
	fb := NewFrameBuffer()
	defer fb.Close()

	dec, err := NewVideoDecoder(fb)
	if err != nil {
		t.Fatalf("NewVideoDecoder: %v", err)
	}
	defer dec.Close()

	const w, h = 64, 64
	redIDR := BuildTestH264IPCMFrame(w, h, 220, 40, 40, 1, false, 0)
	greenNonIDR := BuildTestH264NonIDRSlice(w, h, 40, 220, 40, 1, false, 1)
	blueIDR := BuildTestH264IPCMFrame(w, h, 40, 40, 220, 1, false, 1)

	var payloader codecs.H264Payloader
	// Start right before uint16 wraparound (65534 -> 65535 -> 0 -> 1...) to test modular sequence order too.
	seq := uint16(65534)
	ts := uint32(90000)

	makePkts := func(annexB []byte) []*rtp.Packet {
		pls := payloader.Payload(400, annexB)
		out := make([]*rtp.Packet, len(pls))
		for i, pl := range pls {
			out[i] = &rtp.Packet{
				Header: rtp.Header{
					Version:        2,
					PayloadType:    96,
					SequenceNumber: seq,
					Timestamp:      ts,
					SSRC:           0x44556677,
					Marker:         i == len(pls)-1,
				},
				Payload: pl,
			}
			seq++
		}
		ts += 3000
		return out
	}

	// Build 3 multi-packet AUs and scramble adjacent pairs + delayed NACK retransmits.
	allPkts := append(makePkts(redIDR), makePkts(greenNonIDR)...)
	allPkts = append(allPkts, makePkts(blueIDR)...)
	if len(allPkts) < 12 {
		t.Fatalf("expected >=12 RTP packets across 3 frames, got %d", len(allPkts))
	}

	// Keep packet 0 first so reorderInit anchors on 65534, then scramble the rest heavily
	// (adjacent swaps + reversing a 4-packet burst + injecting duplicate packets).
	scrambled := []*rtp.Packet{allPkts[0]}
	rest := append([]*rtp.Packet(nil), allPkts[1:]...)
	for i := 0; i+1 < len(rest); i += 2 {
		rest[i], rest[i+1] = rest[i+1], rest[i]
	}
	if len(rest) >= 6 {
		rest[2], rest[5] = rest[5], rest[2]
	}
	scrambled = append(scrambled, rest...)
	// Also append duplicate of an earlier packet to verify safe dedup.
	scrambled = append(scrambled, allPkts[2])

	totalDecoded := 0
	for _, pkt := range scrambled {
		n, err := dec.ProcessRTP(pkt)
		if err != nil {
			t.Fatalf("ProcessRTP(seq=%d): %v", pkt.SequenceNumber, err)
		}
		totalDecoded += n
	}

	if totalDecoded != 3 {
		t.Fatalf("expected all 3 scrambled frames to decode cleanly, got %d", totalDecoded)
	}
	if dec.ConsumeNeedPLI() {
		t.Fatal("expected ConsumeNeedPLI() == false when all out-of-order packets arrived within hold window")
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	snap, err := fb.WaitFrame(ctx, 0, true)
	if err != nil {
		t.Fatalf("WaitFrame: %v", err)
	}
	idx := ((h/2)*w + (w / 2)) * 3
	gotB, gotG, gotR := int(snap.Data[idx+0]), int(snap.Data[idx+1]), int(snap.Data[idx+2])
	if snap.Seq != 3 || absInt(gotR-40) > 3 || absInt(gotG-40) > 3 || absInt(gotB-220) > 3 {
		t.Fatalf("unexpected final blue frame after reordering: seq=%d rgb=(%d,%d,%d)", snap.Seq, gotR, gotG, gotB)
	}
}

func TestVideoDecoder_SafetyValveDoesNotResetOnRepeatedLoss(t *testing.T) {
	fb := NewFrameBuffer()
	defer fb.Close()

	dec, err := NewVideoDecoder(fb)
	if err != nil {
		t.Fatalf("NewVideoDecoder: %v", err)
	}
	defer dec.Close()
	dec.SetReorderMaxHold(0)

	const w, h = 64, 64
	redIDR := BuildTestH264IPCMFrame(w, h, 220, 40, 40, 1, false, 0)
	blueNonIDR := BuildTestH264NonIDRSlice(w, h, 40, 40, 220, 1, false, 1)

	var payloader codecs.H264Payloader
	seq := uint16(100)
	ts := uint32(90000)
	sendAU := func(annexB []byte, dropIdx int) int {
		pls := payloader.Payload(400, annexB)
		decoded := 0
		for i, pl := range pls {
			s := seq
			seq++
			if i == dropIdx {
				continue
			}
			n, err := dec.ProcessRTP(&rtp.Packet{
				Header: rtp.Header{
					Version:        2,
					PayloadType:    96,
					SequenceNumber: s,
					Timestamp:      ts,
					SSRC:           0x55667788,
					Marker:         i == len(pls)-1,
				},
				Payload: pl,
			})
			if err != nil {
				t.Fatalf("ProcessRTP: %v", err)
			}
			decoded += n
		}
		ts += 3000
		return decoded
	}

	if n := sendAU(redIDR, -1); n != 1 {
		t.Fatalf("initial IDR decoded=%d, want 1", n)
	}
	// First loss arms awaitingIDR.
	if n := sendAU(blueNonIDR, 1); n != 0 {
		t.Fatalf("first corrupted AU decoded=%d, want 0", n)
	}
	// Drop 50 clean non-IDR frames, then hit ANOTHER corrupted AU:
	// awaitingIDRDrops must NOT reset to 0!
	for i := 0; i < 50; i++ {
		if n := sendAU(blueNonIDR, -1); n != 0 {
			t.Fatalf("drop[%d] decoded=%d, want 0", i, n)
		}
	}
	if n := sendAU(blueNonIDR, 1); n != 0 {
		t.Fatalf("second corrupted AU decoded=%d, want 0", n)
	}
	if dec.awaitingIDRDrops < 50 {
		t.Fatalf("repeated loss reset awaitingIDRDrops to %d (want >=50)", dec.awaitingIDRDrops)
	}
	// Remaining drops + 1 clean frame must trigger safety valve and resume decoding!
	for i := 0; i < maxAwaitingIDRDrops-50; i++ {
		_ = sendAU(blueNonIDR, -1)
	}
	if n := sendAU(blueNonIDR, -1); n != 1 {
		t.Fatalf("expected safety valve to resume decoding despite intermittent loss, got decoded=%d", n)
	}
}

func TestVideoDecoder_FlushesDecoderOnRecoveryIDRAfterLoss(t *testing.T) {
	fb := NewFrameBuffer()
	defer fb.Close()

	dec, err := NewVideoDecoder(fb)
	if err != nil {
		t.Fatalf("NewVideoDecoder: %v", err)
	}
	defer dec.Close()
	dec.SetReorderMaxHold(0)

	const w, h = 64, 64
	redIDR := BuildTestH264IPCMFrame(w, h, 220, 40, 40, 1, false, 0)
	greenIDR := BuildTestH264IPCMFrame(w, h, 40, 220, 40, 1, false, 0)
	blueNonIDR := BuildTestH264NonIDRSlice(w, h, 40, 40, 220, 1, false, 1)

	var payloader codecs.H264Payloader
	seq := uint16(100)
	ts := uint32(90000)
	sendAU := func(annexB []byte, dropIdx int) int {
		pls := payloader.Payload(400, annexB)
		decoded := 0
		for i, pl := range pls {
			s := seq
			seq++
			if i == dropIdx {
				continue
			}
			n, _ := dec.ProcessRTP(&rtp.Packet{
				Header: rtp.Header{
					Version:        2,
					PayloadType:    102,
					SequenceNumber: s,
					Timestamp:      ts,
					SSRC:           777,
					Marker:         i == len(pls)-1,
				},
				Payload: pl,
			})
			decoded += n
		}
		ts += 3000
		return decoded
	}

	if n := sendAU(redIDR, -1); n != 1 {
		t.Fatalf("initial IDR decoded=%d, want 1", n)
	}
	if dec.needDecoderFlush {
		t.Fatal("needDecoderFlush should be false after clean IDR")
	}

	// Simulate unrecovered packet loss -> must arm awaitingIDR and needDecoderFlush.
	if n := sendAU(blueNonIDR, 1); n != 0 {
		t.Fatalf("corrupted AU decoded=%d, want 0", n)
	}
	if !dec.needDecoderFlush || !dec.awaitingIDR {
		t.Fatalf("expected needDecoderFlush=true and awaitingIDR=true after loss, got flush=%v awaiting=%v",
			dec.needDecoderFlush, dec.awaitingIDR)
	}

	// Recovery IDR must flush stale DPB, clear needDecoderFlush, and decode clean Green frame.
	if n := sendAU(greenIDR, -1); n != 1 {
		t.Fatalf("recovery IDR decoded=%d, want 1", n)
	}
	if dec.needDecoderFlush || dec.awaitingIDR {
		t.Fatalf("expected needDecoderFlush=false and awaitingIDR=false after recovery IDR, got flush=%v awaiting=%v",
			dec.needDecoderFlush, dec.awaitingIDR)
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	snap, err := fb.WaitFrame(ctx, 0, true)
	if err != nil {
		t.Fatalf("WaitFrame: %v", err)
	}
	idx := ((h/2)*w + (w / 2)) * 3
	gotB, gotG, gotR := int(snap.Data[idx+0]), int(snap.Data[idx+1]), int(snap.Data[idx+2])
	if absInt(gotR-40) > 3 || absInt(gotG-220) > 3 || absInt(gotB-40) > 3 {
		t.Fatalf("unexpected Green frame after flushed recovery IDR: rgb=(%d,%d,%d)", gotR, gotG, gotB)
	}
}
