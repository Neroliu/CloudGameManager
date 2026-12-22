package proto

import (
	"bytes"
	"math"
	"testing"
)

func TestWireRoundTrip(t *testing.T) {
	var b []byte
	b = AppendInt32Field(b, 1, -120)
	b = AppendUint32Field(b, 2, 516)
	b = AppendInt64Field(b, 3, 1734859200123)
	b = AppendBoolField(b, 4, true)
	b = AppendFloat64Field(b, 5, 0.75)
	b = AppendFloat32Field(b, 6, -12.5)
	b = AppendStringField(b, 7, "hello-世界")
	b = AppendBytesField(b, 8, []byte{0x01, 0x02, 0xFE, 0xFF})

	var (
		f1 int32
		f2 uint32
		f3 int64
		f4 bool
		f5 float64
		f6 float32
		f7 string
		f8 []byte
	)

	rem := b
	for len(rem) > 0 {
		num, wt, n, err := ConsumeTag(rem)
		if err != nil {
			t.Fatalf("ConsumeTag: %v", err)
		}
		rem = rem[n:]
		switch num {
		case 1:
			v, m, err := ConsumeVarint(rem)
			if err != nil {
				t.Fatalf("f1: %v", err)
			}
			f1 = int32(v)
			rem = rem[m:]
		case 2:
			v, m, err := ConsumeVarint(rem)
			if err != nil {
				t.Fatalf("f2: %v", err)
			}
			f2 = uint32(v)
			rem = rem[m:]
		case 3:
			v, m, err := ConsumeVarint(rem)
			if err != nil {
				t.Fatalf("f3: %v", err)
			}
			f3 = int64(v)
			rem = rem[m:]
		case 4:
			v, m, err := ConsumeVarint(rem)
			if err != nil {
				t.Fatalf("f4: %v", err)
			}
			f4 = v != 0
			rem = rem[m:]
		case 5:
			v, m, err := ConsumeFloat64(rem)
			if err != nil {
				t.Fatalf("f5: %v", err)
			}
			f5 = v
			rem = rem[m:]
		case 6:
			v, m, err := ConsumeFloat32(rem)
			if err != nil {
				t.Fatalf("f6: %v", err)
			}
			f6 = v
			rem = rem[m:]
		case 7:
			v, m, err := ConsumeBytes(rem)
			if err != nil {
				t.Fatalf("f7: %v", err)
			}
			f7 = string(v)
			rem = rem[m:]
		case 8:
			v, m, err := ConsumeBytes(rem)
			if err != nil {
				t.Fatalf("f8: %v", err)
			}
			f8 = append([]byte(nil), v...)
			rem = rem[m:]
		default:
			m, err := SkipField(rem, wt)
			if err != nil {
				t.Fatalf("skip: %v", err)
			}
			rem = rem[m:]
		}
	}

	if f1 != -120 || f2 != 516 || f3 != 1734859200123 || !f4 ||
		math.Abs(f5-0.75) > 1e-9 || f6 != -12.5 || f7 != "hello-世界" ||
		!bytes.Equal(f8, []byte{0x01, 0x02, 0xFE, 0xFF}) {
		t.Fatalf("mismatch: f1=%d f2=%d f3=%d f4=%v f5=%v f6=%v f7=%q f8=%x", f1, f2, f3, f4, f5, f6, f7, f8)
	}
}
