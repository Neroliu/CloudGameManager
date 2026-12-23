package welink

import (
	"fmt"
	"strconv"
	"strings"

	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/proto"
)

// WeLink InputOPData constants (proto.CG.PROTO).
const (
	OpMouseButtonLeft   int32 = 512
	OpMouseButtonMiddle int32 = 513
	OpMouseButtonRight  int32 = 514
	OpMouseWheel        int32 = 515
	OpMouseMov          int32 = 516
	OpMouseXButton1     int32 = 518
	OpMouseXButton2     int32 = 519

	StateDefault     int32 = 1
	StateDown        int32 = 2
	StateUp          int32 = 3
	StateVKUntoggled int32 = 4
	StateVKToggled   int32 = 5

	DeviceKeyboard  int32 = 1
	DeviceMouse     int32 = 2
	DeviceXInput    int32 = 3
	DeviceKeepAlive int32 = 999
)

// SimpleCmd maps to proto.WLCGV2.SimpleCmd.
type SimpleCmd struct {
	Cmd  string // field 1
	Arg  string // field 2
	Data []byte // field 3
	Arg1 string // field 4
	Arg2 string // field 5
}

// Marshal serializes SimpleCmd to exact protobuf wire format.
func (m *SimpleCmd) Marshal() []byte {
	var b []byte
	b = proto.AppendStringField(b, 1, m.Cmd)
	b = proto.AppendStringField(b, 2, m.Arg)
	b = proto.AppendBytesField(b, 3, m.Data)
	b = proto.AppendStringField(b, 4, m.Arg1)
	b = proto.AppendStringField(b, 5, m.Arg2)
	return b
}

// UnmarshalSimpleCmd parses protobuf wire bytes into SimpleCmd.
func UnmarshalSimpleCmd(b []byte) (SimpleCmd, error) {
	var m SimpleCmd
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return m, err
		}
		rem = rem[n:]
		switch num {
		case 1:
			if wt != proto.WireBytes {
				return m, proto.ErrInvalidWire
			}
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.Cmd = string(v)
			rem = rem[k:]
		case 2:
			if wt != proto.WireBytes {
				return m, proto.ErrInvalidWire
			}
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.Arg = string(v)
			rem = rem[k:]
		case 3:
			if wt != proto.WireBytes {
				return m, proto.ErrInvalidWire
			}
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.Data = append([]byte(nil), v...)
			rem = rem[k:]
		case 4:
			if wt != proto.WireBytes {
				return m, proto.ErrInvalidWire
			}
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.Arg1 = string(v)
			rem = rem[k:]
		case 5:
			if wt != proto.WireBytes {
				return m, proto.ErrInvalidWire
			}
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.Arg2 = string(v)
			rem = rem[k:]
		default:
			k, err := proto.SkipField(rem, wt)
			if err != nil {
				return m, err
			}
			rem = rem[k:]
		}
	}
	return m, nil
}

// CoordinatePos maps to proto.CG.PROTO.CoordinatePos { 1: x, 2: y }.
type CoordinatePos struct {
	X int32 // field 1
	Y int32 // field 2
}

// Marshal serializes CoordinatePos.
func (c *CoordinatePos) Marshal() []byte {
	var b []byte
	b = proto.AppendInt32Field(b, 1, c.X)
	b = proto.AppendInt32Field(b, 2, c.Y)
	return b
}

// UnmarshalCoordinatePos parses protobuf wire bytes into CoordinatePos.
func UnmarshalCoordinatePos(b []byte) (CoordinatePos, error) {
	var c CoordinatePos
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return c, err
		}
		rem = rem[n:]
		switch num {
		case 1:
			if wt != proto.WireVarint {
				return c, proto.ErrInvalidWire
			}
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return c, err
			}
			c.X = int32(v)
			rem = rem[k:]
		case 2:
			if wt != proto.WireVarint {
				return c, proto.ErrInvalidWire
			}
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return c, err
			}
			c.Y = int32(v)
			rem = rem[k:]
		default:
			k, err := proto.SkipField(rem, wt)
			if err != nil {
				return c, err
			}
			rem = rem[k:]
		}
	}
	return c, nil
}

// OneInputOPData maps to proto.CG.PROTO.OneInputOPData.
type OneInputOPData struct {
	InputOP         int32          // field 1
	InputState      int32          // field 2
	Value           int32          // field 3
	CursorPos       *CoordinatePos // field 4
	MousePos        *CoordinatePos // field 5
	OPDevice        int32          // field 6
	XInputUserIndex int32          // field 7
}

// Marshal serializes OneInputOPData.
func (o *OneInputOPData) Marshal() []byte {
	var b []byte
	b = proto.AppendInt32Field(b, 1, o.InputOP)
	b = proto.AppendInt32Field(b, 2, o.InputState)
	b = proto.AppendInt32Field(b, 3, o.Value)
	if o.CursorPos != nil {
		b = proto.AppendBytesFieldAlways(b, 4, o.CursorPos.Marshal())
	}
	if o.MousePos != nil {
		b = proto.AppendBytesFieldAlways(b, 5, o.MousePos.Marshal())
	}
	b = proto.AppendInt32Field(b, 6, o.OPDevice)
	b = proto.AppendInt32Field(b, 7, o.XInputUserIndex)
	return b
}

// UnmarshalOneInputOPData parses protobuf wire bytes into OneInputOPData.
func UnmarshalOneInputOPData(b []byte) (OneInputOPData, error) {
	var o OneInputOPData
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return o, err
		}
		rem = rem[n:]
		switch num {
		case 1:
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return o, err
			}
			o.InputOP = int32(v)
			rem = rem[k:]
		case 2:
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return o, err
			}
			o.InputState = int32(v)
			rem = rem[k:]
		case 3:
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return o, err
			}
			o.Value = int32(v)
			rem = rem[k:]
		case 4:
			raw, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return o, err
			}
			pos, err := UnmarshalCoordinatePos(raw)
			if err != nil {
				return o, err
			}
			o.CursorPos = &pos
			rem = rem[k:]
		case 5:
			raw, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return o, err
			}
			pos, err := UnmarshalCoordinatePos(raw)
			if err != nil {
				return o, err
			}
			o.MousePos = &pos
			rem = rem[k:]
		case 6:
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return o, err
			}
			o.OPDevice = int32(v)
			rem = rem[k:]
		case 7:
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return o, err
			}
			o.XInputUserIndex = int32(v)
			rem = rem[k:]
		default:
			k, err := proto.SkipField(rem, wt)
			if err != nil {
				return o, err
			}
			rem = rem[k:]
		}
	}
	return o, nil
}

// InputOPData maps to proto.CG.PROTO.InputOPData { 1: repeated OneInputOPData }.
type InputOPData struct {
	Ops []OneInputOPData
}

// Marshal serializes InputOPData.
func (d *InputOPData) Marshal() []byte {
	var b []byte
	for i := range d.Ops {
		sub := d.Ops[i].Marshal()
		b = proto.AppendBytesFieldAlways(b, 1, sub)
	}
	return b
}

// UnmarshalInputOPData parses protobuf wire bytes into InputOPData.
func UnmarshalInputOPData(b []byte) (InputOPData, error) {
	var d InputOPData
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return d, err
		}
		rem = rem[n:]
		if num == 1 && wt == proto.WireBytes {
			raw, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return d, err
			}
			op, err := UnmarshalOneInputOPData(raw)
			if err != nil {
				return d, err
			}
			d.Ops = append(d.Ops, op)
			rem = rem[k:]
		} else {
			k, err := proto.SkipField(rem, wt)
			if err != nil {
				return d, err
			}
			rem = rem[k:]
		}
	}
	return d, nil
}

// NewCtrlMsg wraps one or more OneInputOPData entries in a SimpleCmd{Cmd: "CtrlMsg"}.
func NewCtrlMsg(ops ...OneInputOPData) SimpleCmd {
	payload := (&InputOPData{Ops: ops}).Marshal()
	return SimpleCmd{
		Cmd:  "CtrlMsg",
		Data: payload,
	}
}

// NewLocalImCmd builds SimpleCmd{Cmd: "LocalIm", Arg: "1"}.
func NewLocalImCmd() SimpleCmd {
	return SimpleCmd{
		Cmd: "LocalIm",
		Arg: "1",
	}
}

// NewChannelTypeCmd builds SimpleCmd{Cmd: "ChannelType", Arg: "主通道", Data: "501500001", Arg1: "0", Arg2: "23"}.
func NewChannelTypeCmd() SimpleCmd {
	return SimpleCmd{
		Cmd:  "ChannelType",
		Arg:  "主通道",
		Data: []byte("501500001"),
		Arg1: "0",
		Arg2: "23",
	}
}

// NewBusinessDataConfirmCmd builds SimpleCmd{Cmd: "BusinessDataConfirm", Arg: seqArg}.
func NewBusinessDataConfirmCmd(seqArg string) SimpleCmd {
	return SimpleCmd{
		Cmd: "BusinessDataConfirm",
		Arg: seqArg,
	}
}

// NewSendDataToGameCmd builds SimpleCmd{Cmd: "SendDataToGame", Arg: string(data), Arg1: strconv.Itoa(idx)}.
func NewSendDataToGameCmd(data []byte, idx int) SimpleCmd {
	return SimpleCmd{
		Cmd:  "SendDataToGame",
		Arg:  string(data),
		Arg1: strconv.Itoa(idx),
	}
}

// NewSendDataToGameWithKeyCmd builds SimpleCmd{Cmd: "DataToGameWithKey", Arg: strconv.Itoa(idx), Data: data, Arg1: key}.
func NewSendDataToGameWithKeyCmd(data []byte, key string, idx int) SimpleCmd {
	return SimpleCmd{
		Cmd:  "DataToGameWithKey",
		Arg:  strconv.Itoa(idx),
		Data: append([]byte(nil), data...),
		Arg1: key,
	}
}

// NewPackedDataCmd builds SimpleCmd{Cmd: "PackedData", Arg: sdpInfoJSON, Data: []byte(EncodeURI(packedData))}.
// Live WelinkCloudGame JS passes btoa(encodeURI(packedData)) to jspb setData() for protobuf bytes field 3,
// and jspb BinaryWriter.writeBytes Base64-decodes string inputs back into raw bytes. Thus btoa() and writeBytes
// cancel out, and the actual protobuf wire bytes in field 3 are raw []byte(EncodeURI(packedData)).
func NewPackedDataCmd(sdpInfoJSON string, packedData string) SimpleCmd {
	return SimpleCmd{
		Cmd:  "PackedData",
		Arg:  sdpInfoJSON,
		Data: []byte(EncodeURI(packedData)),
	}
}

// NewHeartbeatCmd builds SimpleCmd{Cmd: "测延时", Arg: "<ms>", Arg1: "4"}.
func NewHeartbeatCmd(timestampMs int64) SimpleCmd {
	return SimpleCmd{
		Cmd:  "测延时",
		Arg:  fmt.Sprintf("%d", timestampMs),
		Arg1: "4",
	}
}

// NewKeepAliveCtrlMsg builds the WeLink anti-idle keepAliveForGame CtrlMsg (device=999).
func NewKeepAliveCtrlMsg() SimpleCmd {
	return NewCtrlMsg(OneInputOPData{
		InputOP:    0,
		InputState: StateDefault,
		Value:      1,
		CursorPos:  &CoordinatePos{X: 1, Y: 1},
		OPDevice:   DeviceKeepAlive,
	})
}

// NewExitGameCmd builds SimpleCmd{Cmd: "用户主动退出"}.
func NewExitGameCmd() SimpleCmd {
	return SimpleCmd{
		Cmd: "用户主动退出",
	}
}

// EncodeURI implements JavaScript's encodeURI() percent-encoding.
func EncodeURI(s string) string {
	var sb strings.Builder
	sb.Grow(len(s))
	const hex = "0123456789ABCDEF"
	for i := 0; i < len(s); i++ {
		c := s[i]
		if isEncodeURIUnescaped(c) {
			sb.WriteByte(c)
		} else {
			sb.WriteByte('%')
			sb.WriteByte(hex[c>>4])
			sb.WriteByte(hex[c&0x0F])
		}
	}
	return sb.String()
}

func isEncodeURIUnescaped(c byte) bool {
	if (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') {
		return true
	}
	switch c {
	case ';', ',', '/', '?', ':', '@', '&', '=', '+', '$', '-', '_', '.', '!', '~', '*', '\'', '(', ')', '#':
		return true
	}
	return false
}
