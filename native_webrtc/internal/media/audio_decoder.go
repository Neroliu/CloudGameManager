package media

/*
#cgo pkg-config: opus
#include <opus.h>
*/
import "C"

import (
	"errors"
	"fmt"
	"sync"
	"sync/atomic"
	"unsafe"

	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/session"
	"github.com/pion/rtp"
)

const (
	OpusSampleRate    = 48000
	OpusChannels      = 2
	opusMaxFrameSizes = 5760 // 120 ms @ 48 kHz per channel
)

// AudioDecoder lazily decodes RTP Opus 48kHz stereo payloads to mono float32 PCM via CGO libopus.
// Decoding is completely gated: 0% CPU is spent decoding when HasSubscribers() is false.
type AudioDecoder struct {
	decMu     sync.Mutex
	dec       *C.OpusDecoder
	closed    atomic.Bool
	stereoBuf []float32

	subMu        sync.RWMutex
	subs         map[chan session.AudioChunk]struct{}
	subCount     atomic.Int32
	decodedCount atomic.Uint64
}

// NewAudioDecoder creates a 48kHz stereo Opus decoder using libopus.
func NewAudioDecoder() (*AudioDecoder, error) {
	var opusErr C.int
	dec := C.opus_decoder_create(C.opus_int32(OpusSampleRate), C.int(OpusChannels), &opusErr)
	if dec == nil || opusErr != C.OPUS_OK {
		return nil, fmt.Errorf("opus_decoder_create failed: %d", int(opusErr))
	}
	return &AudioDecoder{
		dec:       dec,
		stereoBuf: make([]float32, opusMaxFrameSizes*OpusChannels),
		subs:      make(map[chan session.AudioChunk]struct{}),
	}, nil
}

// HasSubscribers returns true if at least one /audio WebSocket subscriber is attached.
func (a *AudioDecoder) HasSubscribers() bool {
	return a.subCount.Load() > 0 && !a.closed.Load()
}

// DecodedCount returns how many Opus packets have actually been decoded.
func (a *AudioDecoder) DecodedCount() uint64 {
	return a.decodedCount.Load()
}

// Subscribe attaches an audio PCM consumer and returns (channel, unsubscribeFunc).
func (a *AudioDecoder) Subscribe() (<-chan session.AudioChunk, func()) {
	ch := make(chan session.AudioChunk, 64)
	a.subMu.Lock()
	if a.closed.Load() {
		close(ch)
		a.subMu.Unlock()
		return ch, func() {}
	}
	a.subs[ch] = struct{}{}
	a.subCount.Store(int32(len(a.subs)))
	a.subMu.Unlock()

	var once sync.Once
	return ch, func() {
		once.Do(func() {
			a.subMu.Lock()
			if _, ok := a.subs[ch]; ok {
				delete(a.subs, ch)
				a.subCount.Store(int32(len(a.subs)))
				close(ch)
			}
			a.subMu.Unlock()
		})
	}
}

// ProcessRTP handles an incoming RTP Opus packet. Returns immediately without decoding when no subscriber is connected.
func (a *AudioDecoder) ProcessRTP(pkt *rtp.Packet) error {
	if pkt == nil || len(pkt.Payload) == 0 {
		return nil
	}
	return a.DecodeOpus(pkt.Payload)
}

// DecodeOpus decodes a single Opus payload to mono float32 @ 48kHz and fans out to subscribers.
// When HasSubscribers() is false, it is a fast no-op.
func (a *AudioDecoder) DecodeOpus(payload []byte) error {
	if len(payload) == 0 || !a.HasSubscribers() {
		return nil
	}

	a.decMu.Lock()
	if a.closed.Load() || a.dec == nil {
		a.decMu.Unlock()
		return errors.New("audio decoder closed")
	}

	n := C.opus_decode_float(
		a.dec,
		(*C.uchar)(unsafe.Pointer(&payload[0])),
		C.opus_int32(len(payload)),
		(*C.float)(unsafe.Pointer(&a.stereoBuf[0])),
		C.int(opusMaxFrameSizes),
		0,
	)
	if n < 0 {
		a.decMu.Unlock()
		return fmt.Errorf("opus_decode_float failed: %d", int(n))
	}
	samplesPerCh := int(n)
	mono := make([]float32, samplesPerCh)
	for i := 0; i < samplesPerCh; i++ {
		mono[i] = 0.5 * (a.stereoBuf[2*i] + a.stereoBuf[2*i+1])
	}
	a.decMu.Unlock()

	a.decodedCount.Add(1)
	chunk := session.AudioChunk{
		SampleRate: OpusSampleRate,
		Samples:    mono,
	}

	a.subMu.RLock()
	for ch := range a.subs {
		select {
		case ch <- chunk:
		default:
			// Drop oldest or skip if consumer is lagging so RTP loop never stalls.
		}
	}
	a.subMu.RUnlock()
	return nil
}

// Close destroys the libopus decoder and closes all subscriber channels.
func (a *AudioDecoder) Close() error {
	if !a.closed.CompareAndSwap(false, true) {
		return nil
	}

	a.subMu.Lock()
	for ch := range a.subs {
		delete(a.subs, ch)
		close(ch)
	}
	a.subCount.Store(0)
	a.subMu.Unlock()

	a.decMu.Lock()
	if a.dec != nil {
		C.opus_decoder_destroy(a.dec)
		a.dec = nil
	}
	a.decMu.Unlock()
	return nil
}
