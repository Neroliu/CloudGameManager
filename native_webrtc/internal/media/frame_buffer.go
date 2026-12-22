package media

import (
	"bytes"
	"context"
	"errors"
	"image"
	"image/jpeg"
	"sync"
	"time"

	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/session"
)

var (
	ErrBufferClosed = errors.New("frame buffer closed")
	ErrNoFrame      = errors.New("no frame available")
)

// FrameBuffer is a thread-safe double-buffered BGR24 frame store with broadcast wait_seq notification.
type FrameBuffer struct {
	mu          sync.Mutex
	bufs        [2][]byte
	activeIdx   int
	width       int
	height      int
	seq         uint32
	colorSpace  string
	fps         float64
	lastFrameAt time.Time
	updatedCh   chan struct{}
	closed      bool
}

// NewFrameBuffer creates a new double-buffered FrameBuffer.
func NewFrameBuffer() *FrameBuffer {
	return &FrameBuffer{
		colorSpace: "unknown",
		updatedCh:  make(chan struct{}),
	}
}

// AcquireWriteBuffer returns the inactive write buffer sized for width*height*3 bytes.
// Caller must invoke CommitWriteBuffer after filling it (single writer expected: video decoder).
func (fb *FrameBuffer) AcquireWriteBuffer(width, height int) []byte {
	need := width * height * 3
	fb.mu.Lock()
	writeIdx := 1 - fb.activeIdx
	if cap(fb.bufs[writeIdx]) < need {
		fb.bufs[writeIdx] = make([]byte, need)
	} else {
		fb.bufs[writeIdx] = fb.bufs[writeIdx][:need]
	}
	buf := fb.bufs[writeIdx]
	fb.mu.Unlock()
	return buf
}

// CommitWriteBuffer swaps the written buffer into active position, increments seq, updates FPS, and wakes waiters.
func (fb *FrameBuffer) CommitWriteBuffer(width, height int, colorSpace string) uint32 {
	now := time.Now()
	fb.mu.Lock()
	if fb.closed {
		fb.mu.Unlock()
		return fb.seq
	}
	fb.activeIdx = 1 - fb.activeIdx
	fb.width = width
	fb.height = height
	if colorSpace != "" {
		fb.colorSpace = colorSpace
	}
	fb.seq++
	seq := fb.seq
	if !fb.lastFrameAt.IsZero() {
		dt := now.Sub(fb.lastFrameAt).Seconds()
		if dt > 0.0005 && dt < 5.0 {
			inst := 1.0 / dt
			if fb.fps == 0 {
				fb.fps = inst
			} else {
				fb.fps = fb.fps*0.8 + inst*0.2
			}
		}
	}
	fb.lastFrameAt = now

	close(fb.updatedCh)
	fb.updatedCh = make(chan struct{})
	fb.mu.Unlock()
	return seq
}

// Update copies a BGR24 byte slice into the double buffer and commits it.
func (fb *FrameBuffer) Update(width, height int, bgr []byte, colorSpace string) uint32 {
	need := width * height * 3
	if need <= 0 || len(bgr) < need {
		return 0
	}
	dst := fb.AcquireWriteBuffer(width, height)
	copy(dst, bgr[:need])
	return fb.CommitWriteBuffer(width, height, colorSpace)
}

// Stats returns current frame buffer metadata without copying pixel data.
func (fb *FrameBuffer) Stats() (width, height int, seq uint32, colorSpace string, fps float64) {
	fb.mu.Lock()
	width = fb.width
	height = fb.height
	seq = fb.seq
	colorSpace = fb.colorSpace
	fps = fb.fps
	fb.mu.Unlock()
	return
}

// Latest returns a copy of the latest frame if available, or nil if none has arrived yet.
func (fb *FrameBuffer) Latest() *session.FrameSnapshot {
	fb.mu.Lock()
	defer fb.mu.Unlock()
	if fb.seq == 0 || fb.width <= 0 || fb.height <= 0 {
		return nil
	}
	return fb.snapshotLocked()
}

func (fb *FrameBuffer) snapshotLocked() *session.FrameSnapshot {
	src := fb.bufs[fb.activeIdx]
	out := make([]byte, len(src))
	copy(out, src)
	return &session.FrameSnapshot{
		Width:      fb.width,
		Height:     fb.height,
		Seq:        fb.seq,
		ColorSpace: fb.colorSpace,
		Data:       out,
	}
}

// WaitFrame waits until a frame satisfies the sequence condition:
// - strictlyGreater=true:  frame.Seq > targetSeq (when targetSeq==0, returns any frame with Seq>=1)
// - strictlyGreater=false: frame.Seq >= targetSeq && frame.Seq > 0
func (fb *FrameBuffer) WaitFrame(ctx context.Context, targetSeq uint32, strictlyGreater bool) (*session.FrameSnapshot, error) {
	for {
		fb.mu.Lock()
		ready := false
		if fb.seq > 0 {
			if strictlyGreater {
				ready = fb.seq > targetSeq
			} else {
				ready = fb.seq >= targetSeq
			}
		}
		if ready {
			snap := fb.snapshotLocked()
			fb.mu.Unlock()
			return snap, nil
		}
		if fb.closed {
			fb.mu.Unlock()
			return nil, ErrBufferClosed
		}
		ch := fb.updatedCh
		fb.mu.Unlock()

		select {
		case <-ch:
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
}

// EncodeJPEG encodes the latest BGR24 frame to JPEG, optionally downscaling to maxWidth.
func (fb *FrameBuffer) EncodeJPEG(ctx context.Context, quality int, maxWidth int) ([]byte, *session.FrameSnapshot, error) {
	snap := fb.Latest()
	if snap == nil {
		var err error
		snap, err = fb.WaitFrame(ctx, 0, true)
		if err != nil {
			return nil, nil, err
		}
	}
	if quality <= 0 {
		quality = 75
	}
	if quality > 100 {
		quality = 100
	}

	rgba := bgrToRGBA(snap.Data, snap.Width, snap.Height, maxWidth)
	var out bytes.Buffer
	if err := jpeg.Encode(&out, rgba, &jpeg.Options{Quality: quality}); err != nil {
		return nil, nil, err
	}
	return out.Bytes(), snap, nil
}

// bgrToRGBA converts BGR24 bytes to *image.RGBA, optionally downscaling cleanly to maxWidth.
func bgrToRGBA(bgr []byte, srcW, srcH, maxWidth int) *image.RGBA {
	dstW := srcW
	dstH := srcH
	if maxWidth > 0 && maxWidth < srcW {
		dstW = maxWidth
		dstH = (srcH * dstW) / srcW
		if dstH < 1 {
			dstH = 1
		}
	}

	img := image.NewRGBA(image.Rect(0, 0, dstW, dstH))
	pix := img.Pix

	if dstW == srcW && dstH == srcH {
		di := 0
		si := 0
		total := srcW * srcH
		for i := 0; i < total; i++ {
			pix[di+0] = bgr[si+2] // R
			pix[di+1] = bgr[si+1] // G
			pix[di+2] = bgr[si+0] // B
			pix[di+3] = 255       // A
			di += 4
			si += 3
		}
		return img
	}

	// Bilinear downscale directly from BGR24 -> RGBA.
	scaleX := float64(srcW) / float64(dstW)
	scaleY := float64(srcH) / float64(dstH)
	for y := 0; y < dstH; y++ {
		sy := (float64(y)+0.5)*scaleY - 0.5
		if sy < 0 {
			sy = 0
		}
		y0 := int(sy)
		y1 := y0 + 1
		if y1 >= srcH {
			y1 = srcH - 1
		}
		wy := sy - float64(y0)
		wy0 := 1.0 - wy

		row0 := y0 * srcW * 3
		row1 := y1 * srcW * 3
		dstRow := y * img.Stride

		for x := 0; x < dstW; x++ {
			sx := (float64(x)+0.5)*scaleX - 0.5
			if sx < 0 {
				sx = 0
			}
			x0 := int(sx)
			x1 := x0 + 1
			if x1 >= srcW {
				x1 = srcW - 1
			}
			wx := sx - float64(x0)
			wx0 := 1.0 - wx

			w00 := wx0 * wy0
			w01 := wx * wy0
			w10 := wx0 * wy
			w11 := wx * wy

			i00 := row0 + x0*3
			i01 := row0 + x1*3
			i10 := row1 + x0*3
			i11 := row1 + x1*3

			b := w00*float64(bgr[i00+0]) + w01*float64(bgr[i01+0]) + w10*float64(bgr[i10+0]) + w11*float64(bgr[i11+0])
			g := w00*float64(bgr[i00+1]) + w01*float64(bgr[i01+1]) + w10*float64(bgr[i10+1]) + w11*float64(bgr[i11+1])
			r := w00*float64(bgr[i00+2]) + w01*float64(bgr[i01+2]) + w10*float64(bgr[i10+2]) + w11*float64(bgr[i11+2])

			di := dstRow + x*4
			pix[di+0] = clampByte(r + 0.5)
			pix[di+1] = clampByte(g + 0.5)
			pix[di+2] = clampByte(b + 0.5)
			pix[di+3] = 255
		}
	}
	return img
}

func clampByte(v float64) uint8 {
	if v <= 0 {
		return 0
	}
	if v >= 255 {
		return 255
	}
	return uint8(v)
}

// Close marks the buffer closed and wakes any blocked WaitFrame callers.
func (fb *FrameBuffer) Close() {
	fb.mu.Lock()
	if !fb.closed {
		fb.closed = true
		close(fb.updatedCh)
	}
	fb.mu.Unlock()
}
