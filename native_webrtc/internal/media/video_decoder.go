package media

/*
#cgo pkg-config: libavcodec libavutil libswscale
#include <stdlib.h>
#include <string.h>
#include <libavcodec/avcodec.h>
#include <libavutil/avutil.h>
#include <libavutil/pixfmt.h>
#include <libavutil/imgutils.h>
#include <libswscale/swscale.h>

typedef struct {
    AVCodecContext *ctx;
    AVFrame        *frame;
    AVPacket       *pkt;
    struct SwsContext *sws;
    int sws_w;
    int sws_h;
    int sws_fmt;
    int sws_cs;
    int sws_range;
} cgm_h264_dec;

static int cgm_h264_init(cgm_h264_dec *d) {
    memset(d, 0, sizeof(*d));
    const AVCodec *codec = avcodec_find_decoder(AV_CODEC_ID_H264);
    if (!codec) {
        return -1;
    }
    d->ctx = avcodec_alloc_context3(codec);
    if (!d->ctx) {
        return -2;
    }
    d->ctx->flags |= AV_CODEC_FLAG_LOW_DELAY;
    d->ctx->thread_count = 2;
    d->ctx->thread_type = FF_THREAD_SLICE;

    if (avcodec_open2(d->ctx, codec, NULL) < 0) {
        avcodec_free_context(&d->ctx);
        return -3;
    }
    d->frame = av_frame_alloc();
    d->pkt = av_packet_alloc();
    if (!d->frame || !d->pkt) {
        if (d->frame) av_frame_free(&d->frame);
        if (d->pkt) av_packet_free(&d->pkt);
        avcodec_free_context(&d->ctx);
        return -4;
    }
    return 0;
}

static void cgm_h264_close(cgm_h264_dec *d) {
    if (!d) return;
    if (d->sws) {
        sws_freeContext(d->sws);
        d->sws = NULL;
    }
    if (d->frame) {
        av_frame_free(&d->frame);
    }
    if (d->pkt) {
        av_packet_free(&d->pkt);
    }
    if (d->ctx) {
        avcodec_free_context(&d->ctx);
    }
}

static int cgm_h264_send(cgm_h264_dec *d, const uint8_t *data, int size) {
    av_packet_unref(d->pkt);
    if (size > 0) {
        if (av_new_packet(d->pkt, size) < 0) {
            return -1;
        }
        memcpy(d->pkt->data, data, (size_t)size);
        return avcodec_send_packet(d->ctx, d->pkt);
    }
    return avcodec_send_packet(d->ctx, NULL);
}

static void cgm_h264_flush(cgm_h264_dec *d) {
    if (d && d->ctx) {
        avcodec_flush_buffers(d->ctx);
    }
}

static int cgm_h264_receive(cgm_h264_dec *d, int *out_w, int *out_h, int *out_cs, int *out_range, int *out_corrupt) {
    int ret = avcodec_receive_frame(d->ctx, d->frame);
    if (ret < 0) {
        return ret;
    }
    *out_w = d->frame->width;
    *out_h = d->frame->height;
    *out_cs = (int)d->frame->colorspace;
    *out_range = (int)d->frame->color_range;
    *out_corrupt = ((d->frame->flags & AV_FRAME_FLAG_CORRUPT) != 0 || d->frame->decode_error_flags != 0) ? 1 : 0;
    return 0;
}

static int cgm_h264_scale_bgr24(cgm_h264_dec *d, uint8_t *dst_bgr, int dst_stride) {
    AVFrame *f = d->frame;
    int w = f->width;
    int h = f->height;
    int src_fmt = f->format;
    int src_range = (f->color_range == AVCOL_RANGE_JPEG) ? 1 : 0;

    // Normalize deprecated YUVJ* formats cleanly for FFmpeg 4.4 / 5.1 / 6.x.
    switch (src_fmt) {
    case AV_PIX_FMT_YUVJ420P:
        src_fmt = AV_PIX_FMT_YUV420P;
        src_range = 1;
        break;
    case AV_PIX_FMT_YUVJ422P:
        src_fmt = AV_PIX_FMT_YUV422P;
        src_range = 1;
        break;
    case AV_PIX_FMT_YUVJ444P:
        src_fmt = AV_PIX_FMT_YUV444P;
        src_range = 1;
        break;
    default:
        break;
    }

    int sws_cs = SWS_CS_ITU601;
    switch (f->colorspace) {
    case AVCOL_SPC_BT709:
        sws_cs = SWS_CS_ITU709;
        break;
    case AVCOL_SPC_SMPTE240M:
        sws_cs = SWS_CS_SMPTE240M;
        break;
    case AVCOL_SPC_BT2020_NCL:
    case AVCOL_SPC_BT2020_CL:
        sws_cs = SWS_CS_BT2020;
        break;
    case AVCOL_SPC_BT470BG:
    case AVCOL_SPC_SMPTE170M:
        sws_cs = SWS_CS_ITU601;
        break;
    case AVCOL_SPC_UNSPECIFIED:
    case AVCOL_SPC_RESERVED:
    default:
        // Match Chromium/WebRTC HD convention: unspecified 720p+/1080p H.264 streams
        // (such as WeLink NVENC) are encoded in BT.709 rather than SD BT.601.
        sws_cs = (w >= 1280 || h >= 720) ? SWS_CS_ITU709 : SWS_CS_ITU601;
        break;
    }

    if (!d->sws || d->sws_w != w || d->sws_h != h || d->sws_fmt != src_fmt ||
        d->sws_cs != sws_cs || d->sws_range != src_range) {
        if (d->sws) {
            sws_freeContext(d->sws);
            d->sws = NULL;
        }
        d->sws = sws_getContext(
            w, h, (enum AVPixelFormat)src_fmt,
            w, h, AV_PIX_FMT_BGR24,
            SWS_BILINEAR, NULL, NULL, NULL
        );
        if (!d->sws) {
            return -1;
        }
        const int *inv_table = sws_getCoefficients(sws_cs);
        const int *table = sws_getCoefficients(SWS_CS_DEFAULT);
        sws_setColorspaceDetails(d->sws, inv_table, src_range, table, 1, 0, 1 << 16, 1 << 16);
        d->sws_w = w;
        d->sws_h = h;
        d->sws_fmt = src_fmt;
        d->sws_cs = sws_cs;
        d->sws_range = src_range;
    }

    uint8_t *dst_planes[4] = { dst_bgr, NULL, NULL, NULL };
    int dst_linesizes[4] = { dst_stride, 0, 0, 0 };
    int scaled_h = sws_scale(
        d->sws,
        (const uint8_t * const *)f->data,
        f->linesize,
        0,
        h,
        dst_planes,
        dst_linesizes
    );
    return (scaled_h == h) ? 0 : -2;
}
*/
import "C"

import (
	"bytes"
	"errors"
	"fmt"
	"sync"
	"time"
	"unsafe"

	"github.com/pion/rtp"
	"github.com/pion/rtp/codecs"
)

var annexBStartCode = []byte{0x00, 0x00, 0x00, 0x01}

const (
	maxAwaitingIDRDrops  = 240
	maxCorruptFrameDrops = 60
	maxAwaitingIDRWait   = 4 * time.Second
	reorderBufSize       = 512
	reorderBufMask       = reorderBufSize - 1
	reorderDefaultHold   = 150 * time.Millisecond
	reorderMaxSpan       = 256
	reorderResetJump     = 1000
)

type rtpReorderSlot struct {
	pkt      *rtp.Packet
	seq      uint16
	arrived  time.Time
	occupied bool
}

func seqLess(a, b uint16) bool {
	return int16(a-b) < 0
}

func cloneRTPPacket(pkt *rtp.Packet) *rtp.Packet {
	cp := *pkt
	if len(pkt.Payload) > 0 {
		buf := make([]byte, len(pkt.Payload))
		copy(buf, pkt.Payload)
		cp.Payload = buf
	} else {
		cp.Payload = nil
	}
	return &cp
}

// VideoDecoder depacketizes RTP H.264 packets and decodes them into a FrameBuffer as BGR24.
type VideoDecoder struct {
	mu               sync.Mutex
	dec              *C.cgm_h264_dec
	closed           bool
	frames           *FrameBuffer
	depack           codecs.H264Packet
	hasLastTS        bool
	lastTS           uint32
	hasLastSeq       bool
	lastSeq          uint16
	auBuf            []byte
	sps              []byte
	pps              []byte
	auHasSPS         bool
	auHasPPS         bool
	auHasIDR         bool
	auHasVCL         bool
	auCorrupted      bool
	awaitingIDR        bool
	awaitingIDRDrops   int
	awaitingIDRSince   time.Time
	needDecoderFlush   bool
	consecutiveCorrupt int
	gotKeyFrame        bool
	needPLI            bool

	// Sequence-ordered RTP jitter/reorder buffer so UDP packet reordering and
	// RTCP NACK retransmissions are reassembled cleanly before H.264 depacketization.
	reorderInit    bool
	reorderNextSeq uint16
	reorderCount   int
	reorderGapAt   time.Time
	reorderMaxHold time.Duration
	reorderSlots   [reorderBufSize]rtpReorderSlot
}

// SetReorderMaxHold overrides the maximum time an out-of-order RTP gap is held
// waiting for late or NACK-retransmitted packets (0 disables hold delay).
func (v *VideoDecoder) SetReorderMaxHold(d time.Duration) {
	v.mu.Lock()
	defer v.mu.Unlock()
	if d < 0 {
		d = 0
	}
	v.reorderMaxHold = d
}

// ConsumeNeedPLI returns true (and clears the flag) if packet loss or a decode error
// occurred since the last check, indicating the caller should send an RTCP PLI.
func (v *VideoDecoder) ConsumeNeedPLI() bool {
	v.mu.Lock()
	defer v.mu.Unlock()
	need := v.needPLI
	v.needPLI = false
	return need
}

// NewVideoDecoder creates a CGO FFmpeg H.264 decoder bound to frames.
func NewVideoDecoder(frames *FrameBuffer) (*VideoDecoder, error) {
	if frames == nil {
		frames = NewFrameBuffer()
	}
	dec := (*C.cgm_h264_dec)(C.malloc(C.sizeof_cgm_h264_dec))
	if dec == nil {
		return nil, errors.New("video decoder: out of memory")
	}
	if rc := C.cgm_h264_init(dec); rc != 0 {
		C.free(unsafe.Pointer(dec))
		return nil, fmt.Errorf("video decoder: avcodec H.264 init failed (code=%d)", int(rc))
	}
	return &VideoDecoder{
		dec:            dec,
		frames:         frames,
		auBuf:          make([]byte, 0, 64*1024),
		reorderMaxHold: reorderDefaultHold,
	}, nil
}

// FrameBuffer returns the decoder's FrameBuffer.
func (v *VideoDecoder) FrameBuffer() *FrameBuffer {
	return v.frames
}

// ProcessRTP buffers out-of-order RTP H.264 packets into sequence order,
// depacketizes them (single NALU, STAP-A, FU-A), and decodes complete access units.
func (v *VideoDecoder) ProcessRTP(pkt *rtp.Packet) (int, error) {
	if pkt == nil {
		return 0, nil
	}

	v.mu.Lock()
	defer v.mu.Unlock()
	if v.closed {
		return 0, ErrBufferClosed
	}

	now := time.Now()
	seq := pkt.SequenceNumber

	// First packet initializes sequence tracking and processes immediately.
	if !v.reorderInit {
		v.reorderInit = true
		v.reorderNextSeq = seq + 1
		return v.processOrderedPacketLocked(pkt, now)
	}

	// Fast path: exact in-order packet with empty reorder buffer (zero copy, zero delay).
	if seq == v.reorderNextSeq && v.reorderCount == 0 {
		v.reorderNextSeq = seq + 1
		return v.processOrderedPacketLocked(pkt, now)
	}

	// Handle old/duplicate packets or large stream sequence resets.
	if seqLess(seq, v.reorderNextSeq) {
		behind := uint16(v.reorderNextSeq - seq)
		if behind < reorderResetJump {
			// Duplicate or genuinely too-late packet already skipped past.
			return 0, nil
		}
		// Large backward jump -> treat as RTP stream restart.
		decoded, _ := v.drainAllReorderLocked(now)
		v.reorderNextSeq = seq + 1
		n, err := v.processOrderedPacketLocked(pkt, now)
		return decoded + n, err
	}

	ahead := uint16(seq - v.reorderNextSeq)
	if ahead >= reorderResetJump {
		// Large forward jump -> treat as RTP stream restart.
		decoded, _ := v.drainAllReorderLocked(now)
		v.reorderNextSeq = seq + 1
		n, err := v.processOrderedPacketLocked(pkt, now)
		return decoded + n, err
	}

	decodedTotal := 0
	var lastErr error

	// If exact expected packet arrived while later packets are buffered, process it and drain.
	if seq == v.reorderNextSeq {
		v.reorderNextSeq = seq + 1
		if n, err := v.processOrderedPacketLocked(pkt, now); err != nil {
			lastErr = err
		} else {
			decodedTotal += n
		}
		n, err := v.drainContiguousReorderLocked(now)
		decodedTotal += n
		if err != nil {
			lastErr = err
		}
		v.refreshReorderGapTimerLocked()
	} else {
		// Out-of-order future packet (seq > reorderNextSeq).
		// If hold delay is 0, skip missing packets immediately (synchronous test/low-latency mode).
		if v.reorderMaxHold <= 0 {
			n, err := v.skipReorderGapAndDrainLocked(seq, now)
			decodedTotal += n
			if err != nil {
				lastErr = err
			}
			v.reorderNextSeq = seq + 1
			n2, err2 := v.processOrderedPacketLocked(pkt, now)
			decodedTotal += n2
			if err2 != nil {
				lastErr = err2
			}
			n3, err3 := v.drainContiguousReorderLocked(now)
			decodedTotal += n3
			if err3 != nil {
				lastErr = err3
			}
			v.refreshReorderGapTimerLocked()
			return decodedTotal, lastErr
		}

		// Force-advance if buffered sequence span would exceed reorderMaxSpan.
		for v.reorderCount > 0 && uint16(seq-v.reorderNextSeq) >= reorderMaxSpan {
			n, err := v.advancePastSingleGapLocked(now)
			decodedTotal += n
			if err != nil {
				lastErr = err
			}
		}
		if uint16(seq-v.reorderNextSeq) >= reorderMaxSpan {
			v.reorderNextSeq = seq - reorderMaxSpan + 1
		}

		// Insert into ring buffer slot if not already present.
		idx := seq & reorderBufMask
		slot := &v.reorderSlots[idx]
		if !slot.occupied || slot.seq != seq {
			if slot.occupied {
				// Evict colliding stale slot (should not happen with reorderMaxSpan < reorderBufSize).
				v.reorderCount--
			}
			*slot = rtpReorderSlot{
				pkt:      cloneRTPPacket(pkt),
				seq:      seq,
				arrived:  now,
				occupied: true,
			}
			v.reorderCount++
		}
		if v.reorderGapAt.IsZero() {
			v.reorderGapAt = now
		}
	}

	// Expire any gap that has waited longer than reorderMaxHold (genuine unrecovered packet loss).
	for v.reorderCount > 0 && !v.reorderGapAt.IsZero() && now.Sub(v.reorderGapAt) >= v.reorderMaxHold {
		n, err := v.advancePastSingleGapLocked(now)
		decodedTotal += n
		if err != nil {
			lastErr = err
		}
	}

	return decodedTotal, lastErr
}

func (v *VideoDecoder) drainContiguousReorderLocked(now time.Time) (int, error) {
	decoded := 0
	var lastErr error
	for v.reorderCount > 0 {
		idx := v.reorderNextSeq & reorderBufMask
		slot := &v.reorderSlots[idx]
		if !slot.occupied || slot.seq != v.reorderNextSeq {
			break
		}
		p := slot.pkt
		*slot = rtpReorderSlot{}
		v.reorderCount--
		v.reorderNextSeq++
		n, err := v.processOrderedPacketLocked(p, now)
		decoded += n
		if err != nil {
			lastErr = err
		}
	}
	return decoded, lastErr
}

func (v *VideoDecoder) advancePastSingleGapLocked(now time.Time) (int, error) {
	if v.reorderCount == 0 {
		v.reorderGapAt = time.Time{}
		return 0, nil
	}
	// Find the smallest buffered sequence number >= reorderNextSeq.
	found := false
	var minSeq uint16
	for i := 0; i < reorderBufSize; i++ {
		s := &v.reorderSlots[i]
		if !s.occupied {
			continue
		}
		if !found || seqLess(s.seq, minSeq) {
			minSeq = s.seq
			found = true
		}
	}
	if !found {
		v.reorderCount = 0
		v.reorderGapAt = time.Time{}
		return 0, nil
	}
	v.reorderNextSeq = minSeq
	n, err := v.drainContiguousReorderLocked(now)
	v.refreshReorderGapTimerLocked()
	return n, err
}

func (v *VideoDecoder) skipReorderGapAndDrainLocked(targetSeq uint16, now time.Time) (int, error) {
	decoded := 0
	var lastErr error
	for v.reorderCount > 0 {
		found := false
		var minSeq uint16
		for i := 0; i < reorderBufSize; i++ {
			s := &v.reorderSlots[i]
			if !s.occupied || !seqLess(s.seq, targetSeq) {
				continue
			}
			if !found || seqLess(s.seq, minSeq) {
				minSeq = s.seq
				found = true
			}
		}
		if !found {
			break
		}
		v.reorderNextSeq = minSeq
		n, err := v.drainContiguousReorderLocked(now)
		decoded += n
		if err != nil {
			lastErr = err
		}
	}
	return decoded, lastErr
}

func (v *VideoDecoder) drainAllReorderLocked(now time.Time) (int, error) {
	decoded := 0
	var lastErr error
	for v.reorderCount > 0 {
		n, err := v.advancePastSingleGapLocked(now)
		decoded += n
		if err != nil {
			lastErr = err
		}
	}
	v.reorderGapAt = time.Time{}
	return decoded, lastErr
}

func (v *VideoDecoder) refreshReorderGapTimerLocked() {
	if v.reorderCount == 0 {
		v.reorderGapAt = time.Time{}
		return
	}
	var earliest time.Time
	for i := 0; i < reorderBufSize; i++ {
		s := &v.reorderSlots[i]
		if !s.occupied {
			continue
		}
		if earliest.IsZero() || s.arrived.Before(earliest) {
			earliest = s.arrived
		}
	}
	v.reorderGapAt = earliest
}

func (v *VideoDecoder) armAwaitingIDRLocked(now time.Time) {
	v.needPLI = true
	v.needDecoderFlush = true
	if !v.awaitingIDR {
		v.awaitingIDR = true
		v.awaitingIDRDrops = 0
		v.awaitingIDRSince = now
	}
}

func (v *VideoDecoder) processOrderedPacketLocked(pkt *rtp.Packet, now time.Time) (int, error) {
	if len(pkt.Payload) == 0 {
		// Advance sequence tracking on consecutive padding-only RTP packets so WebRTC
		// bandwidth probing does not trigger false sequence gaps on the next video packet.
		if v.hasLastSeq && pkt.SequenceNumber-v.lastSeq == 1 {
			v.lastSeq = pkt.SequenceNumber
		}
		return 0, nil
	}

	decodedTotal := 0

	// Detect genuine unrecovered RTP sequence gaps after the reorder buffer.
	seqGap := false
	if v.hasLastSeq {
		delta := pkt.SequenceNumber - v.lastSeq
		if delta == 0 || delta > 0x8000 {
			return 0, nil
		}
		if delta > 1 {
			seqGap = true
			v.armAwaitingIDRLocked(now)
			if v.hasLastTS && pkt.Timestamp == v.lastTS && len(v.auBuf) > 0 {
				v.auCorrupted = true
			}
		}
	}
	v.hasLastSeq = true
	v.lastSeq = pkt.SequenceNumber

	// If RTP timestamp changed while previous access unit was buffered (lost marker packet),
	// drop the incomplete previous AU and request a keyframe instead of decoding garbage.
	if v.hasLastTS && pkt.Timestamp != v.lastTS && len(v.auBuf) > 0 {
		v.auCorrupted = true
		v.armAwaitingIDRLocked(now)
		n, err := v.flushAULocked(now)
		decodedTotal += n
		if err != nil {
			_ = err
		}
	}
	v.hasLastTS = true
	v.lastTS = pkt.Timestamp

	// Reset FU-A accumulation on FU-A Start bit to cleanly recover from mid-fragment packet loss.
	naluType := pkt.Payload[0] & 0x1F
	if naluType == 28 && len(pkt.Payload) >= 2 && (pkt.Payload[1]&0x80) != 0 {
		v.depack = codecs.H264Packet{}
	} else if naluType == 28 && seqGap {
		// Continuation fragment arrived after a sequence gap: this AU is missing FU-A start/middle packets.
		v.depack = codecs.H264Packet{}
		v.auCorrupted = true
		v.armAwaitingIDRLocked(now)
		if pkt.Marker {
			_, _ = v.flushAULocked(now)
		}
		return decodedTotal, nil
	} else if naluType != 28 {
		v.depack = codecs.H264Packet{}
	}

	annexB, err := v.depack.Unmarshal(pkt.Payload)
	if err != nil {
		v.auCorrupted = true
		v.armAwaitingIDRLocked(now)
		if pkt.Marker {
			_, _ = v.flushAULocked(now)
		}
		return decodedTotal, err
	}
	if len(annexB) > 0 {
		v.appendNALUsLocked(annexB)
	}

	if pkt.Marker && (len(v.auBuf) > 0 || v.auCorrupted) {
		n, err := v.flushAULocked(now)
		decodedTotal += n
		return decodedTotal, err
	}
	return decodedTotal, nil
}

// DecodeAnnexB directly decodes an Annex-B H.264 byte stream (one or more NALUs).
func (v *VideoDecoder) DecodeAnnexB(annexB []byte) (int, error) {
	if len(annexB) == 0 {
		return 0, nil
	}
	v.mu.Lock()
	defer v.mu.Unlock()
	if v.closed {
		return 0, ErrBufferClosed
	}
	v.appendNALUsLocked(annexB)
	return v.flushAULocked(time.Now())
}

func (v *VideoDecoder) appendNALUsLocked(annexB []byte) {
	splitAnnexB(annexB, func(nalu []byte) {
		if len(nalu) == 0 {
			return
		}
		t := nalu[0] & 0x1F
		switch t {
		case 7: // SPS
			v.sps = append(v.sps[:0], nalu...)
			v.auHasSPS = true
		case 8: // PPS
			v.pps = append(v.pps[:0], nalu...)
			v.auHasPPS = true
		case 5: // IDR slice
			v.auHasIDR = true
			v.auHasVCL = true
		case 1, 2, 3, 4: // Non-IDR VCL slice
			v.auHasVCL = true
		}
		v.auBuf = append(v.auBuf, annexBStartCode...)
		v.auBuf = append(v.auBuf, nalu...)
	})
}

func (v *VideoDecoder) flushAULocked(now time.Time) (int, error) {
	defer func() {
		v.auBuf = v.auBuf[:0]
		v.auHasSPS = false
		v.auHasPPS = false
		v.auHasIDR = false
		v.auHasVCL = false
		v.auCorrupted = false
	}()
	if v.auCorrupted {
		v.armAwaitingIDRLocked(now)
		return 0, nil
	}
	if len(v.auBuf) == 0 {
		return 0, nil
	}

	if v.awaitingIDR && !v.auHasIDR {
		if !v.auHasVCL {
			// SPS/PPS/SEI only: keep cached parameter sets cleanly without decoding VCL.
			return 0, nil
		}
		timedOut := !v.awaitingIDRSince.IsZero() && now.Sub(v.awaitingIDRSince) >= maxAwaitingIDRWait
		if v.awaitingIDRDrops < maxAwaitingIDRDrops && !timedOut {
			v.awaitingIDRDrops++
			v.needPLI = true
			return 0, nil
		}
		// Safety valve for intra-refresh streams or servers ignoring PLI: resume decoding.
		v.awaitingIDR = false
		v.awaitingIDRDrops = 0
		v.awaitingIDRSince = time.Time{}
	}

	payload := v.auBuf
	if v.auHasIDR && (!v.auHasSPS || !v.auHasPPS) && len(v.sps) > 0 && len(v.pps) > 0 {
		// Prepend cached SPS/PPS ahead of IDR so decoder always has active parameter sets.
		prep := make([]byte, 0, len(v.sps)+len(v.pps)+len(v.auBuf)+8)
		if !v.auHasSPS {
			prep = append(prep, annexBStartCode...)
			prep = append(prep, v.sps...)
		}
		if !v.auHasPPS {
			prep = append(prep, annexBStartCode...)
			prep = append(prep, v.pps...)
		}
		prep = append(prep, v.auBuf...)
		payload = prep
	}

	if v.auHasIDR {
		if v.needDecoderFlush && v.dec != nil {
			C.cgm_h264_flush(v.dec)
			v.needDecoderFlush = false
		}
		v.awaitingIDR = false
		v.awaitingIDRDrops = 0
		v.awaitingIDRSince = time.Time{}
		v.consecutiveCorrupt = 0
		v.gotKeyFrame = true
	}

	n, corrupt, err := v.decodePacketLocked(payload)
	if err != nil {
		v.armAwaitingIDRLocked(now)
	} else if corrupt {
		v.needPLI = true
		if n == 0 {
			v.armAwaitingIDRLocked(now)
		}
	} else if v.auHasVCL && n == 0 {
		v.needPLI = true
	} else if v.auHasIDR && n > 0 {
		v.needPLI = false
	}
	return n, err
}

func (v *VideoDecoder) decodePacketLocked(data []byte) (int, bool, error) {
	if len(data) == 0 {
		return 0, false, nil
	}
	rc := C.cgm_h264_send(v.dec, (*C.uint8_t)(unsafe.Pointer(&data[0])), C.int(len(data)))
	if rc < 0 {
		return 0, false, fmt.Errorf("avcodec_send_packet failed: %d", int(rc))
	}

	decoded := 0
	sawCorrupt := false
	for {
		var cw, ch, ccs, crange, ccorrupt C.int
		r := C.cgm_h264_receive(v.dec, &cw, &ch, &ccs, &crange, &ccorrupt)
		if r < 0 {
			break
		}
		if ccorrupt != 0 {
			sawCorrupt = true
			v.needPLI = true
			v.consecutiveCorrupt++
			_, _, seq, _, _ := v.frames.Stats()
			if seq > 0 && v.consecutiveCorrupt <= maxCorruptFrameDrops {
				continue
			}
		} else {
			v.consecutiveCorrupt = 0
		}
		w := int(cw)
		h := int(ch)
		if w <= 0 || h <= 0 {
			continue
		}
		dst := v.frames.AcquireWriteBuffer(w, h)
		if len(dst) == 0 {
			continue
		}
		if sr := C.cgm_h264_scale_bgr24(v.dec, (*C.uint8_t)(unsafe.Pointer(&dst[0])), C.int(w*3)); sr != 0 {
			return decoded, sawCorrupt, fmt.Errorf("sws_scale failed: %d", int(sr))
		}
		csName := colorSpaceName(int(ccs), int(crange), w, h)
		v.frames.CommitWriteBuffer(w, h, csName)
		decoded++
	}
	return decoded, sawCorrupt, nil
}

func colorSpaceName(avColorSpace int, avColorRange int, w int, h int) string {
	base := "bt601"
	switch avColorSpace {
	case int(C.AVCOL_SPC_BT709):
		base = "bt709"
	case int(C.AVCOL_SPC_SMPTE240M):
		base = "smpte240m"
	case int(C.AVCOL_SPC_BT2020_NCL), int(C.AVCOL_SPC_BT2020_CL):
		base = "bt2020"
	case int(C.AVCOL_SPC_BT470BG), int(C.AVCOL_SPC_SMPTE170M):
		base = "bt601"
	default:
		if w >= 1280 || h >= 720 {
			base = "bt709"
		}
	}
	if avColorRange == int(C.AVCOL_RANGE_JPEG) {
		return base + "_full"
	}
	return base
}

func splitAnnexB(data []byte, emit func(nalu []byte)) {
	i := 0
	n := len(data)
	for i < n {
		// Find next start code (00 00 01 or 00 00 00 01)
		scPos, scLen := findStartCode(data, i)
		if scPos < 0 {
			if i == 0 {
				emit(data)
			}
			return
		}
		start := scPos + scLen
		nextPos, _ := findStartCode(data, start)
		if nextPos < 0 {
			if start < n {
				emit(data[start:n])
			}
			return
		}
		if nextPos > start {
			emit(data[start:nextPos])
		}
		i = nextPos
	}
}

func findStartCode(data []byte, from int) (int, int) {
	if from >= len(data) {
		return -1, 0
	}
	idx := bytes.Index(data[from:], []byte{0x00, 0x00, 0x01})
	if idx < 0 {
		return -1, 0
	}
	pos := from + idx
	if pos > from && data[pos-1] == 0x00 {
		return pos - 1, 4
	}
	return pos, 3
}

// Close releases all FFmpeg C resources cleanly. Safe to call multiple times.
func (v *VideoDecoder) Close() error {
	v.mu.Lock()
	defer v.mu.Unlock()
	if v.closed {
		return nil
	}
	v.closed = true
	if v.dec != nil {
		C.cgm_h264_close(v.dec)
		C.free(unsafe.Pointer(v.dec))
		v.dec = nil
	}
	return nil
}
