package media

/*
#cgo pkg-config: opus
#include <opus.h>
*/
import "C"

import (
	"fmt"
	"math"
	"unsafe"
)

// bitWriter writes ITU-T H.264 bitstream syntax elements (bits, Exp-Golomb ue/se).
type bitWriter struct {
	buf    []byte
	cur    byte
	nbits  uint8
}

func (w *bitWriter) writeBit(b uint32) {
	w.cur = (w.cur << 1) | byte(b&1)
	w.nbits++
	if w.nbits == 8 {
		w.buf = append(w.buf, w.cur)
		w.cur = 0
		w.nbits = 0
	}
}

func (w *bitWriter) writeBits(v uint32, n int) {
	for i := n - 1; i >= 0; i-- {
		w.writeBit((v >> uint(i)) & 1)
	}
}

func (w *bitWriter) writeUE(v uint32) {
	codeNum := v + 1
	bits := 0
	for tmp := codeNum; tmp > 0; tmp >>= 1 {
		bits++
	}
	leadingZeros := bits - 1
	for i := 0; i < leadingZeros; i++ {
		w.writeBit(0)
	}
	w.writeBits(codeNum, bits)
}

func (w *bitWriter) writeSE(v int32) {
	if v <= 0 {
		w.writeUE(uint32(-2 * v))
	} else {
		w.writeUE(uint32(2*v - 1))
	}
}

func (w *bitWriter) alignZero() {
	for w.nbits != 0 {
		w.writeBit(0)
	}
}

func (w *bitWriter) writeByteAligned(b byte) {
	if w.nbits == 0 {
		w.buf = append(w.buf, b)
		return
	}
	w.writeBits(uint32(b), 8)
}

func (w *bitWriter) finishRBSP() []byte {
	w.writeBit(1)
	w.alignZero()
	return w.buf
}

func addEmulationPrevention(rbsp []byte) []byte {
	out := make([]byte, 0, len(rbsp)+16)
	zeros := 0
	for _, b := range rbsp {
		if zeros == 2 && b <= 3 {
			out = append(out, 0x03)
			zeros = 0
		}
		out = append(out, b)
		if b == 0 {
			zeros++
		} else {
			zeros = 0
		}
	}
	return out
}

func makeNALU(header byte, rbsp []byte) []byte {
	epb := addEmulationPrevention(rbsp)
	out := make([]byte, 0, 5+len(epb))
	out = append(out, 0x00, 0x00, 0x00, 0x01, header)
	out = append(out, epb...)
	return out
}

// rgbToYUV converts RGB (0..255) to 8-bit Y, Cb, Cr using exact BT.709 (matrixCoeff=1) or BT.601 (matrixCoeff=6).
func rgbToYUV(r, g, b uint8, matrixCoeff int, fullRange bool) (uint8, uint8, uint8) {
	rf := float64(r) / 255.0
	gf := float64(g) / 255.0
	bf := float64(b) / 255.0

	var kr, kb float64
	if matrixCoeff == 1 { // BT.709
		kr, kb = 0.2126, 0.0722
	} else { // BT.601
		kr, kb = 0.299, 0.114
	}
	kg := 1.0 - kr - kb

	y := kr*rf + kg*gf + kb*bf
	cb := 0.5 * (bf - y) / (1.0 - kb)
	cr := 0.5 * (rf - y) / (1.0 - kr)

	var yi, cbi, cri float64
	if fullRange {
		yi = y * 255.0
		cbi = cb*255.0 + 128.0
		cri = cr*255.0 + 128.0
	} else {
		yi = 16.0 + y*219.0
		cbi = 128.0 + cb*224.0
		cri = 128.0 + cr*224.0
	}
	return clampByte(math.Round(yi)), clampByte(math.Round(cbi)), clampByte(math.Round(cri))
}

// BuildTestH264IPCMFrame builds a standards-compliant Annex-B H.264 SPS+PPS+IDR I_PCM bitstream
// of a solid RGB color with exact VUI color matrix (1=BT.709, 6=BT.601) and range flag.
// Width and height must be positive multiples of 16.
func BuildTestH264IPCMFrame(width, height int, r, g, b uint8, matrixCoeff int, fullRange bool, idrPicID uint32) []byte {
	mbW := uint32(width / 16)
	mbH := uint32(height / 16)

	// 1. SPS (NAL header 0x67)
	var sps bitWriter
	sps.writeBits(66, 8)   // profile_idc = Baseline
	sps.writeBits(0x80, 8) // constraint_set0_flag = 1
	sps.writeBits(31, 8)   // level_idc = 3.1
	sps.writeUE(0)         // seq_parameter_set_id
	sps.writeUE(0)         // log2_max_frame_num_minus4 (frame_num = 4 bits)
	sps.writeUE(2)         // pic_order_cnt_type = 2
	sps.writeUE(0)         // max_num_ref_frames
	sps.writeBit(0)        // gaps_in_frame_num_value_allowed_flag
	sps.writeUE(mbW - 1)   // pic_width_in_mbs_minus1
	sps.writeUE(mbH - 1)   // pic_height_in_map_units_minus1
	sps.writeBit(1)        // frame_mbs_only_flag
	sps.writeBit(0)        // direct_8x8_inference_flag
	sps.writeBit(0)        // frame_cropping_flag
	sps.writeBit(1)        // vui_parameters_present_flag
	sps.writeBit(0)        // aspect_ratio_info_present_flag
	sps.writeBit(0)        // overscan_info_present_flag
	sps.writeBit(1)        // video_signal_type_present_flag
	sps.writeBits(5, 3)    // video_format = unspecified
	if fullRange {
		sps.writeBit(1) // video_full_range_flag
	} else {
		sps.writeBit(0)
	}
	sps.writeBit(1) // colour_description_present_flag
	prim := uint32(6)
	if matrixCoeff == 1 {
		prim = 1
	} else if matrixCoeff == 2 {
		prim = 2
	}
	sps.writeBits(prim, 8)                // colour_primaries
	sps.writeBits(prim, 8)                // transfer_characteristics
	sps.writeBits(uint32(matrixCoeff), 8) // matrix_coefficients
	sps.writeBit(0)                       // chroma_loc_info_present_flag
	sps.writeBit(0)                       // timing_info_present_flag
	sps.writeBit(0)                       // nal_hrd_parameters_present_flag
	sps.writeBit(0)                       // vcl_hrd_parameters_present_flag
	sps.writeBit(0)                       // pic_struct_present_flag
	sps.writeBit(0)                       // bitstream_restriction_flag
	spsNAL := makeNALU(0x67, sps.finishRBSP())

	// 2. PPS (NAL header 0x68)
	var pps bitWriter
	pps.writeUE(0)  // pic_parameter_set_id
	pps.writeUE(0)  // seq_parameter_set_id
	pps.writeBit(0) // entropy_coding_mode_flag = CAVLC
	pps.writeBit(0) // bottom_field_pic_order_in_frame_present_flag
	pps.writeUE(0)  // num_slice_groups_minus1
	pps.writeUE(0)  // num_ref_idx_l0_default_active_minus1
	pps.writeUE(0)  // num_ref_idx_l1_default_active_minus1
	pps.writeBit(0) // weighted_pred_flag
	pps.writeBits(0, 2)
	pps.writeSE(0)  // pic_init_qp_minus26
	pps.writeSE(0)  // pic_init_qs_minus26
	pps.writeSE(0)  // chroma_qp_index_offset
	pps.writeBit(0) // deblocking_filter_control_present_flag
	pps.writeBit(0) // constrained_intra_pred_flag
	pps.writeBit(0) // redundant_pic_cnt_present_flag
	ppsNAL := makeNALU(0x68, pps.finishRBSP())

	// 3. IDR Slice with I_PCM macroblocks (NAL header 0x65)
	// When matrixCoeff == 2 (unspecified), encode HD frames using BT.709 YUV to simulate NVENC 1080p/720p streams.
	encodeMatrix := matrixCoeff
	if encodeMatrix == 2 && (width >= 1280 || height >= 720) {
		encodeMatrix = 1
	}
	yVal, cbVal, crVal := rgbToYUV(r, g, b, encodeMatrix, fullRange)
	var idr bitWriter
	idr.writeUE(0)              // first_mb_in_slice
	idr.writeUE(7)              // slice_type = I (all I)
	idr.writeUE(0)              // pic_parameter_set_id
	idr.writeBits(0, 4)         // frame_num
	idr.writeUE(idrPicID & 0xF) // idr_pic_id
	idr.writeBit(0)             // no_output_of_prior_pics_flag
	idr.writeBit(0)             // long_term_reference_flag
	idr.writeSE(0)              // slice_qp_delta

	totalMBs := int(mbW * mbH)
	for mb := 0; mb < totalMBs; mb++ {
		idr.writeUE(25) // I_PCM
		idr.alignZero()
		for i := 0; i < 256; i++ {
			idr.writeByteAligned(yVal)
		}
		for i := 0; i < 64; i++ {
			idr.writeByteAligned(cbVal)
		}
		for i := 0; i < 64; i++ {
			idr.writeByteAligned(crVal)
		}
	}
	idrNAL := makeNALU(0x65, idr.finishRBSP())

	out := make([]byte, 0, len(spsNAL)+len(ppsNAL)+len(idrNAL))
	out = append(out, spsNAL...)
	out = append(out, ppsNAL...)
	out = append(out, idrNAL...)
	return out
}

// BuildTestH264NonIDRSlice builds a valid Annex-B H.264 non-IDR VCL slice (NALU type 1)
// compatible with the SPS/PPS emitted by BuildTestH264IPCMFrame.
func BuildTestH264NonIDRSlice(width, height int, r, g, b uint8, matrixCoeff int, fullRange bool, frameNum uint32) []byte {
	mbW := uint32(width / 16)
	mbH := uint32(height / 16)
	yVal, cbVal, crVal := rgbToYUV(r, g, b, matrixCoeff, fullRange)

	var sl bitWriter
	sl.writeUE(0)               // first_mb_in_slice
	sl.writeUE(7)               // slice_type = I (all I) inside non-IDR NALU
	sl.writeUE(0)               // pic_parameter_set_id
	sl.writeBits(frameNum&0xF, 4) // frame_num
	sl.writeSE(0)               // slice_qp_delta

	totalMBs := int(mbW * mbH)
	for mb := 0; mb < totalMBs; mb++ {
		sl.writeUE(25) // I_PCM
		sl.alignZero()
		for i := 0; i < 256; i++ {
			sl.writeByteAligned(yVal)
		}
		for i := 0; i < 64; i++ {
			sl.writeByteAligned(cbVal)
		}
		for i := 0; i < 64; i++ {
			sl.writeByteAligned(crVal)
		}
	}
	return makeNALU(0x01, sl.finishRBSP())
}

// EncodeTestOpusStereo encodes 960 stereo samples (20ms @ 48kHz, interleaved L/R) using libopus.
func EncodeTestOpusStereo(stereoInterleaved []float32) ([]byte, error) {
	frames, err := EncodeTestOpusStereoFrames([][]float32{stereoInterleaved})
	if err != nil {
		return nil, err
	}
	return frames[0], nil
}

// EncodeTestOpusStereoFrames encodes sequential 20ms stereo frames with a single OpusEncoder instance.
func EncodeTestOpusStereoFrames(stereoFrames [][]float32) ([][]byte, error) {
	if len(stereoFrames) == 0 {
		return nil, fmt.Errorf("no stereo frames provided")
	}
	var opusErr C.int
	enc := C.opus_encoder_create(C.opus_int32(OpusSampleRate), C.int(OpusChannels), C.OPUS_APPLICATION_AUDIO, &opusErr)
	if enc == nil || opusErr != C.OPUS_OK {
		return nil, fmt.Errorf("opus_encoder_create failed: %d", int(opusErr))
	}
	defer C.opus_encoder_destroy(enc)

	packets := make([][]byte, 0, len(stereoFrames))
	for idx, stereoInterleaved := range stereoFrames {
		if len(stereoInterleaved) == 0 || len(stereoInterleaved)%2 != 0 {
			return nil, fmt.Errorf("invalid stereo buffer length %d at frame %d", len(stereoInterleaved), idx)
		}
		frameSize := len(stereoInterleaved) / 2
		out := make([]byte, 4000)
		n := C.opus_encode_float(
			enc,
			(*C.float)(unsafe.Pointer(&stereoInterleaved[0])),
			C.int(frameSize),
			(*C.uchar)(unsafe.Pointer(&out[0])),
			C.opus_int32(len(out)),
		)
		if n < 0 {
			return nil, fmt.Errorf("opus_encode_float[%d] failed: %d", idx, int(n))
		}
		packets = append(packets, out[:int(n)])
	}
	return packets, nil
}
