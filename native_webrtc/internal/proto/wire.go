package proto

import (
	"encoding/binary"
	"errors"
	"math"
)

// Protobuf wire types.
const (
	WireVarint  = 0
	WireFixed64 = 1
	WireBytes   = 2
	WireFixed32 = 5
)

var (
	ErrTruncated   = errors.New("proto: truncated message")
	ErrVarintOver  = errors.New("proto: varint overflow")
	ErrInvalidWire = errors.New("proto: invalid wire type")
)

// AppendTag appends a protobuf field tag (fieldNumber << 3 | wireType).
func AppendTag(b []byte, fieldNum uint32, wireType uint32) []byte {
	return AppendVarint(b, uint64(fieldNum)<<3|uint64(wireType))
}

// AppendVarint appends an unsigned base-128 varint.
func AppendVarint(b []byte, v uint64) []byte {
	for v >= 0x80 {
		b = append(b, byte(v)|0x80)
		v >>= 7
	}
	return append(b, byte(v))
}

// AppendInt32Field appends a proto3 int32 field if v != 0 (or always with AppendInt32FieldAlways).
func AppendInt32Field(b []byte, fieldNum uint32, v int32) []byte {
	if v == 0 {
		return b
	}
	return AppendInt32FieldAlways(b, fieldNum, v)
}

// AppendInt32FieldAlways appends a protobuf int32 field unconditionally (sign-extended to uint64 per proto spec).
func AppendInt32FieldAlways(b []byte, fieldNum uint32, v int32) []byte {
	b = AppendTag(b, fieldNum, WireVarint)
	return AppendVarint(b, uint64(int64(v)))
}

// AppendUint32Field appends a proto3 uint32 field if v != 0.
func AppendUint32Field(b []byte, fieldNum uint32, v uint32) []byte {
	if v == 0 {
		return b
	}
	b = AppendTag(b, fieldNum, WireVarint)
	return AppendVarint(b, uint64(v))
}

// AppendInt64Field appends a proto3 int64 field if v != 0.
func AppendInt64Field(b []byte, fieldNum uint32, v int64) []byte {
	if v == 0 {
		return b
	}
	b = AppendTag(b, fieldNum, WireVarint)
	return AppendVarint(b, uint64(v))
}

// AppendUint64Field appends a proto3 uint64 field if v != 0.
func AppendUint64Field(b []byte, fieldNum uint32, v uint64) []byte {
	if v == 0 {
		return b
	}
	b = AppendTag(b, fieldNum, WireVarint)
	return AppendVarint(b, v)
}

// AppendBoolField appends a proto3 bool field if v is true.
func AppendBoolField(b []byte, fieldNum uint32, v bool) []byte {
	if !v {
		return b
	}
	b = AppendTag(b, fieldNum, WireVarint)
	return append(b, 1)
}

// AppendFloat64Field appends a proto3 double (wire type 1, 64-bit LE IEEE 754) field if v != 0.
func AppendFloat64Field(b []byte, fieldNum uint32, v float64) []byte {
	if v == 0 {
		return b
	}
	return AppendFloat64FieldAlways(b, fieldNum, v)
}

// AppendFloat64FieldAlways appends a double field unconditionally.
func AppendFloat64FieldAlways(b []byte, fieldNum uint32, v float64) []byte {
	b = AppendTag(b, fieldNum, WireFixed64)
	var buf [8]byte
	binary.LittleEndian.PutUint64(buf[:], math.Float64bits(v))
	return append(b, buf[:]...)
}

// AppendFloat32Field appends a proto3 float (wire type 5, 32-bit LE IEEE 754) field if v != 0.
func AppendFloat32Field(b []byte, fieldNum uint32, v float32) []byte {
	if v == 0 {
		return b
	}
	b = AppendTag(b, fieldNum, WireFixed32)
	var buf [4]byte
	binary.LittleEndian.PutUint32(buf[:], math.Float32bits(v))
	return append(b, buf[:]...)
}

// AppendStringField appends a proto3 string field if s != "".
func AppendStringField(b []byte, fieldNum uint32, s string) []byte {
	if s == "" {
		return b
	}
	b = AppendTag(b, fieldNum, WireBytes)
	b = AppendVarint(b, uint64(len(s)))
	return append(b, s...)
}

// AppendBytesField appends a proto3 bytes field if len(v) > 0.
func AppendBytesField(b []byte, fieldNum uint32, v []byte) []byte {
	if len(v) == 0 {
		return b
	}
	return AppendBytesFieldAlways(b, fieldNum, v)
}

// AppendBytesFieldAlways appends a length-delimited bytes/submessage field unconditionally.
func AppendBytesFieldAlways(b []byte, fieldNum uint32, v []byte) []byte {
	b = AppendTag(b, fieldNum, WireBytes)
	b = AppendVarint(b, uint64(len(v)))
	return append(b, v...)
}

// ConsumeVarint reads a varint from b and returns (value, bytesRead, error).
func ConsumeVarint(b []byte) (uint64, int, error) {
	var v uint64
	for i := 0; i < len(b) && i < 10; i++ {
		c := b[i]
		v |= uint64(c&0x7f) << (7 * i)
		if c < 0x80 {
			if i == 9 && c > 1 {
				return 0, 0, ErrVarintOver
			}
			return v, i + 1, nil
		}
	}
	if len(b) >= 10 {
		return 0, 0, ErrVarintOver
	}
	return 0, 0, ErrTruncated
}

// ConsumeTag reads a protobuf field tag and returns (fieldNum, wireType, bytesRead, error).
func ConsumeTag(b []byte) (uint32, uint32, int, error) {
	v, n, err := ConsumeVarint(b)
	if err != nil {
		return 0, 0, 0, err
	}
	fieldNum := uint32(v >> 3)
	wireType := uint32(v & 0x7)
	if fieldNum == 0 {
		return 0, 0, 0, ErrInvalidWire
	}
	return fieldNum, wireType, n, nil
}

// ConsumeBytes reads a length-delimited byte slice.
func ConsumeBytes(b []byte) ([]byte, int, error) {
	l, n, err := ConsumeVarint(b)
	if err != nil {
		return nil, 0, err
	}
	if l > uint64(len(b)-n) {
		return nil, 0, ErrTruncated
	}
	end := n + int(l)
	return b[n:end], end, nil
}

// ConsumeFixed64 reads an 8-byte little-endian uint64.
func ConsumeFixed64(b []byte) (uint64, int, error) {
	if len(b) < 8 {
		return 0, 0, ErrTruncated
	}
	return binary.LittleEndian.Uint64(b[:8]), 8, nil
}

// ConsumeFloat64 reads an 8-byte little-endian IEEE 754 float64.
func ConsumeFloat64(b []byte) (float64, int, error) {
	v, n, err := ConsumeFixed64(b)
	if err != nil {
		return 0, 0, err
	}
	return math.Float64frombits(v), n, nil
}

// ConsumeFixed32 reads a 4-byte little-endian uint32.
func ConsumeFixed32(b []byte) (uint32, int, error) {
	if len(b) < 4 {
		return 0, 0, ErrTruncated
	}
	return binary.LittleEndian.Uint32(b[:4]), 4, nil
}

// ConsumeFloat32 reads a 4-byte little-endian IEEE 754 float32.
func ConsumeFloat32(b []byte) (float32, int, error) {
	v, n, err := ConsumeFixed32(b)
	if err != nil {
		return 0, 0, err
	}
	return math.Float32frombits(v), n, nil
}

// SkipField skips the value for the given wireType and returns bytes consumed.
func SkipField(b []byte, wireType uint32) (int, error) {
	switch wireType {
	case WireVarint:
		_, n, err := ConsumeVarint(b)
		return n, err
	case WireFixed64:
		_, n, err := ConsumeFixed64(b)
		return n, err
	case WireBytes:
		_, n, err := ConsumeBytes(b)
		return n, err
	case WireFixed32:
		_, n, err := ConsumeFixed32(b)
		return n, err
	default:
		return 0, ErrInvalidWire
	}
}
