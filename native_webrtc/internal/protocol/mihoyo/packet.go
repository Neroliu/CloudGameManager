package mihoyo

import (
	"encoding/binary"
	"errors"
	"fmt"

	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/proto"
)

// miHoYo Packet framing magic bytes.
const (
	PacketHeadMagic0 byte = 0x45
	PacketHeadMagic1 byte = 0x67
	PacketTailMagic0 byte = 0x89
	PacketTailMagic1 byte = 0xAB
	PacketMinSize         = 12 // 2 head magic + 2 cmdId + 2 headLen + 4 msgLen + 2 tail magic
)

// Signaling WS message types (8-byte BE header: [uint32 type][uint32 len][payload]).
const (
	WSTypeWebRTC    uint32 = 1
	WSTypeProxy     uint32 = 2
	WSTypeHandshake uint32 = 3
	WSTypeKeepalive uint32 = 4
)

// miHoYo Cloud PaaS CmdIds.
const (
	CmdReliableMessageQueueData uint16 = 1900
	CmdStartGameReq             uint16 = 20001
	CmdStartGameRsp             uint16 = 20002
	CmdStopGameReq              uint16 = 20004
	CmdRtcDataChannel           uint16 = 20010
	CmdRtcNotPlayingTips        uint16 = 20014
	CmdRtcKeepPlaying           uint16 = 20015
	CmdHeartbeat                uint16 = 20029
)

// RtcDataChannel DataType enum (CmdId=20010 field 1).
const (
	DataTypeKeyboardDown     uint32 = 1
	DataTypeKeyboardUp       uint32 = 2
	DataTypeMouseMove        uint32 = 3
	DataTypeMouseLButtonDown uint32 = 4
	DataTypeMouseLButtonUp   uint32 = 5
	DataTypeMouseRButtonDown uint32 = 6
	DataTypeMouseRButtonUp   uint32 = 7
	DataTypeMouseMButtonDown uint32 = 8
	DataTypeMouseMButtonUp   uint32 = 9
	DataTypeMouseZDelta      uint32 = 10
	DataTypeIMEClipboard     uint32 = 14
	DataTypeGamepadKey       uint32 = 17
	DataTypeTouchEventList   uint32 = 21
)

var (
	ErrBadPacketMagic  = errors.New("mihoyo: invalid packet magic")
	ErrTruncatedPacket = errors.New("mihoyo: truncated packet")
)

// Packet represents a framed miHoYo Packet:
// [0x45 0x67][uint16 BE cmdId][uint16 BE headLen][uint32 BE msgLen][head][msg][0x89 0xAB].
type Packet struct {
	CmdID uint16
	Head  []byte
	Msg   []byte
}

// Marshal serializes Packet into exact framed bytes.
func (p *Packet) Marshal() []byte {
	headLen := len(p.Head)
	msgLen := len(p.Msg)
	buf := make([]byte, PacketMinSize+headLen+msgLen)
	buf[0] = PacketHeadMagic0
	buf[1] = PacketHeadMagic1
	binary.BigEndian.PutUint16(buf[2:4], p.CmdID)
	binary.BigEndian.PutUint16(buf[4:6], uint16(headLen))
	binary.BigEndian.PutUint32(buf[6:10], uint32(msgLen))
	copy(buf[10:10+headLen], p.Head)
	copy(buf[10+headLen:10+headLen+msgLen], p.Msg)
	buf[10+headLen+msgLen] = PacketTailMagic0
	buf[11+headLen+msgLen] = PacketTailMagic1
	return buf
}

// UnmarshalPacket parses a framed miHoYo Packet.
func UnmarshalPacket(raw []byte) (Packet, error) {
	var p Packet
	if len(raw) < PacketMinSize {
		return p, ErrTruncatedPacket
	}
	if raw[0] != PacketHeadMagic0 || raw[1] != PacketHeadMagic1 {
		return p, ErrBadPacketMagic
	}
	cmdID := binary.BigEndian.Uint16(raw[2:4])
	headLen := int(binary.BigEndian.Uint16(raw[4:6]))
	msgLen := int(binary.BigEndian.Uint32(raw[6:10]))
	total := PacketMinSize + headLen + msgLen
	if len(raw) < total {
		return p, ErrTruncatedPacket
	}
	if raw[total-2] != PacketTailMagic0 || raw[total-1] != PacketTailMagic1 {
		return p, ErrBadPacketMagic
	}
	p.CmdID = cmdID
	if headLen > 0 {
		p.Head = append([]byte(nil), raw[10:10+headLen]...)
	}
	if msgLen > 0 {
		p.Msg = append([]byte(nil), raw[10+headLen:10+headLen+msgLen]...)
	}
	return p, nil
}

// MarshalWSFrame encodes a signaling WebSocket binary frame: [uint32 BE type][uint32 BE len][payload].
func MarshalWSFrame(msgType uint32, payload []byte) []byte {
	out := make([]byte, 8+len(payload))
	binary.BigEndian.PutUint32(out[0:4], msgType)
	binary.BigEndian.PutUint32(out[4:8], uint32(len(payload)))
	copy(out[8:], payload)
	return out
}

// UnmarshalWSFrame decodes a signaling WebSocket binary frame.
func UnmarshalWSFrame(raw []byte) (uint32, []byte, error) {
	if len(raw) < 8 {
		return 0, nil, fmt.Errorf("mihoyo: ws frame too short (%d bytes)", len(raw))
	}
	msgType := binary.BigEndian.Uint32(raw[0:4])
	msgLen := int(binary.BigEndian.Uint32(raw[4:8]))
	if len(raw) < 8+msgLen {
		return 0, nil, fmt.Errorf("mihoyo: ws frame truncated (need %d, have %d)", 8+msgLen, len(raw))
	}
	payload := append([]byte(nil), raw[8:8+msgLen]...)
	return msgType, payload, nil
}

// StartGameReq (CmdId=20001).
type StartGameReq struct {
	GameToken string // field 1
	SID       string // field 2
	PodID     string // field 3
}

func (m *StartGameReq) Marshal() []byte {
	var b []byte
	b = proto.AppendStringField(b, 1, m.GameToken)
	b = proto.AppendStringField(b, 2, m.SID)
	b = proto.AppendStringField(b, 3, m.PodID)
	return b
}

func UnmarshalStartGameReq(b []byte) (StartGameReq, error) {
	var m StartGameReq
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return m, err
		}
		rem = rem[n:]
		switch num {
		case 1:
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.GameToken = string(v)
			rem = rem[k:]
		case 2:
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.SID = string(v)
			rem = rem[k:]
		case 3:
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.PodID = string(v)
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

// StartGameRsp (CmdId=20002).
type StartGameRsp struct {
	Retcode               int32  // field 1
	Msg                   string // field 2
	WebControlChannelType uint32 // field 3
}

func (m *StartGameRsp) Marshal() []byte {
	var b []byte
	b = proto.AppendInt32Field(b, 1, m.Retcode)
	b = proto.AppendStringField(b, 2, m.Msg)
	b = proto.AppendUint32Field(b, 3, m.WebControlChannelType)
	return b
}

func UnmarshalStartGameRsp(b []byte) (StartGameRsp, error) {
	var m StartGameRsp
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return m, err
		}
		rem = rem[n:]
		switch num {
		case 1:
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return m, err
			}
			m.Retcode = int32(v)
			rem = rem[k:]
		case 2:
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.Msg = string(v)
			rem = rem[k:]
		case 3:
			if wt == proto.WireVarint {
				v, k, err := proto.ConsumeVarint(rem)
				if err != nil {
					return m, err
				}
				m.WebControlChannelType = uint32(v)
				rem = rem[k:]
			} else {
				k, err := proto.SkipField(rem, wt)
				if err != nil {
					return m, err
				}
				rem = rem[k:]
			}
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

// StopGameReq (CmdId=20004).
type StopGameReq struct {
	GameToken string // field 1
	Reason    uint32 // field 2
}

func (m *StopGameReq) Marshal() []byte {
	var b []byte
	b = proto.AppendStringField(b, 1, m.GameToken)
	b = proto.AppendUint32Field(b, 2, m.Reason)
	return b
}

func UnmarshalStopGameReq(b []byte) (StopGameReq, error) {
	var m StopGameReq
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return m, err
		}
		rem = rem[n:]
		switch num {
		case 1:
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.GameToken = string(v)
			rem = rem[k:]
		case 2:
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return m, err
			}
			m.Reason = uint32(v)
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

// RtcKeepPlaying (CmdId=20015).
type RtcKeepPlaying struct {
	GameToken string // field 1
}

func (m *RtcKeepPlaying) Marshal() []byte {
	var b []byte
	return proto.AppendStringField(b, 1, m.GameToken)
}

func UnmarshalRtcKeepPlaying(b []byte) (RtcKeepPlaying, error) {
	var m RtcKeepPlaying
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return m, err
		}
		rem = rem[n:]
		if num == 1 && wt == proto.WireBytes {
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.GameToken = string(v)
			rem = rem[k:]
		} else {
			k, err := proto.SkipField(rem, wt)
			if err != nil {
				return m, err
			}
			rem = rem[k:]
		}
	}
	return m, nil
}

// Heartbeat (CmdId=20029).
type Heartbeat struct {
	SendTime int64  // field 1
	Seq      uint32 // field 2
}

func (m *Heartbeat) Marshal() []byte {
	var b []byte
	b = proto.AppendInt64Field(b, 1, m.SendTime)
	b = proto.AppendUint32Field(b, 2, m.Seq)
	return b
}

// RtcKeyboard maps to proto.msg.RtcKeyboard.
type RtcKeyboard struct {
	KeyCode         uint32 // field 1
	RttTraceSendMs  int64  // field 2
	KeyboardLayout  uint32 // field 3
	CapslockToggled bool   // field 4
	NumlockToggled  bool   // field 5
}

func (k *RtcKeyboard) Marshal() []byte {
	var b []byte
	b = proto.AppendUint32Field(b, 1, k.KeyCode)
	b = proto.AppendInt64Field(b, 2, k.RttTraceSendMs)
	b = proto.AppendUint32Field(b, 3, k.KeyboardLayout)
	b = proto.AppendBoolField(b, 4, k.CapslockToggled)
	b = proto.AppendBoolField(b, 5, k.NumlockToggled)
	return b
}

func UnmarshalRtcKeyboard(b []byte) (RtcKeyboard, error) {
	var k RtcKeyboard
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return k, err
		}
		rem = rem[n:]
		switch num {
		case 1:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return k, err
			}
			k.KeyCode = uint32(v)
			rem = rem[c:]
		case 2:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return k, err
			}
			k.RttTraceSendMs = int64(v)
			rem = rem[c:]
		case 3:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return k, err
			}
			k.KeyboardLayout = uint32(v)
			rem = rem[c:]
		case 4:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return k, err
			}
			k.CapslockToggled = v != 0
			rem = rem[c:]
		case 5:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return k, err
			}
			k.NumlockToggled = v != 0
			rem = rem[c:]
		default:
			c, err := proto.SkipField(rem, wt)
			if err != nil {
				return k, err
			}
			rem = rem[c:]
		}
	}
	return k, nil
}

// RtcMouse maps to proto.msg.RtcMouse.
type RtcMouse struct {
	CursorX         float64 // field 1 (normalized 0..1)
	CursorY         float64 // field 2 (normalized 0..1)
	CursorZDelta    float64 // field 3
	CursorRelativeX float64 // field 4 (px)
	CursorRelativeY float64 // field 5 (px)
	RttTraceSendMs  int64   // field 6
	ButtonType      uint32  // field 7
}

func (m *RtcMouse) Marshal() []byte {
	var b []byte
	b = proto.AppendFloat64Field(b, 1, m.CursorX)
	b = proto.AppendFloat64Field(b, 2, m.CursorY)
	b = proto.AppendFloat64Field(b, 3, m.CursorZDelta)
	b = proto.AppendFloat64Field(b, 4, m.CursorRelativeX)
	b = proto.AppendFloat64Field(b, 5, m.CursorRelativeY)
	b = proto.AppendInt64Field(b, 6, m.RttTraceSendMs)
	b = proto.AppendUint32Field(b, 7, m.ButtonType)
	return b
}

func UnmarshalRtcMouse(b []byte) (RtcMouse, error) {
	var m RtcMouse
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return m, err
		}
		rem = rem[n:]
		switch num {
		case 1:
			v, c, err := proto.ConsumeFloat64(rem)
			if err != nil {
				return m, err
			}
			m.CursorX = v
			rem = rem[c:]
		case 2:
			v, c, err := proto.ConsumeFloat64(rem)
			if err != nil {
				return m, err
			}
			m.CursorY = v
			rem = rem[c:]
		case 3:
			v, c, err := proto.ConsumeFloat64(rem)
			if err != nil {
				return m, err
			}
			m.CursorZDelta = v
			rem = rem[c:]
		case 4:
			v, c, err := proto.ConsumeFloat64(rem)
			if err != nil {
				return m, err
			}
			m.CursorRelativeX = v
			rem = rem[c:]
		case 5:
			v, c, err := proto.ConsumeFloat64(rem)
			if err != nil {
				return m, err
			}
			m.CursorRelativeY = v
			rem = rem[c:]
		case 6:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return m, err
			}
			m.RttTraceSendMs = int64(v)
			rem = rem[c:]
		case 7:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return m, err
			}
			m.ButtonType = uint32(v)
			rem = rem[c:]
		default:
			c, err := proto.SkipField(rem, wt)
			if err != nil {
				return m, err
			}
			rem = rem[c:]
		}
	}
	return m, nil
}

// RtcDataChannel maps to proto.msg.RtcDataChannel (CmdId=20010).
type RtcDataChannel struct {
	Type     uint32       // field 1
	Keyboard *RtcKeyboard // field 2
	Mouse    *RtcMouse    // field 3
}

func (r *RtcDataChannel) Marshal() []byte {
	var b []byte
	b = proto.AppendUint32Field(b, 1, r.Type)
	if r.Keyboard != nil {
		b = proto.AppendBytesFieldAlways(b, 2, r.Keyboard.Marshal())
	}
	if r.Mouse != nil {
		b = proto.AppendBytesFieldAlways(b, 3, r.Mouse.Marshal())
	}
	return b
}

func UnmarshalRtcDataChannel(b []byte) (RtcDataChannel, error) {
	var r RtcDataChannel
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return r, err
		}
		rem = rem[n:]
		switch num {
		case 1:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return r, err
			}
			r.Type = uint32(v)
			rem = rem[c:]
		case 2:
			raw, c, err := proto.ConsumeBytes(rem)
			if err != nil {
				return r, err
			}
			kb, err := UnmarshalRtcKeyboard(raw)
			if err != nil {
				return r, err
			}
			r.Keyboard = &kb
			rem = rem[c:]
		case 3:
			raw, c, err := proto.ConsumeBytes(rem)
			if err != nil {
				return r, err
			}
			ms, err := UnmarshalRtcMouse(raw)
			if err != nil {
				return r, err
			}
			r.Mouse = &ms
			rem = rem[c:]
		default:
			c, err := proto.SkipField(rem, wt)
			if err != nil {
				return r, err
			}
			rem = rem[c:]
		}
	}
	return r, nil
}

// SdkGameData is carried inside ReliableMessageQueueData (CmdId=1900).
type SdkGameData struct {
	Name string // field 1 (e.g., "SDK")
	Data []byte // field 2 (UTF-8 JSON)
}

func (s *SdkGameData) Marshal() []byte {
	var b []byte
	b = proto.AppendStringField(b, 1, s.Name)
	b = proto.AppendBytesField(b, 2, s.Data)
	return b
}

func UnmarshalSdkGameData(b []byte) (SdkGameData, error) {
	var s SdkGameData
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return s, err
		}
		rem = rem[n:]
		switch num {
		case 1:
			if wt != proto.WireBytes {
				return s, proto.ErrInvalidWire
			}
			v, c, err := proto.ConsumeBytes(rem)
			if err != nil {
				return s, err
			}
			s.Name = string(v)
			rem = rem[c:]
		case 2:
			if wt != proto.WireBytes {
				return s, proto.ErrInvalidWire
			}
			v, c, err := proto.ConsumeBytes(rem)
			if err != nil {
				return s, err
			}
			s.Data = append([]byte(nil), v...)
			rem = rem[c:]
		default:
			c, err := proto.SkipField(rem, wt)
			if err != nil {
				return s, err
			}
			rem = rem[c:]
		}
	}
	return s, nil
}

// ReliableMessageQueueData (CmdId=1900) wraps SdkGameData with RMQ seq/ack metadata.
type ReliableMessageQueueData struct {
	Seq     uint64       // field 1
	Ack     uint64       // field 2
	SdkData *SdkGameData // field 3 (bytes containing SdkGameData)
}

func (r *ReliableMessageQueueData) Marshal() []byte {
	var b []byte
	b = proto.AppendUint64Field(b, 1, r.Seq)
	b = proto.AppendUint64Field(b, 2, r.Ack)
	if r.SdkData != nil {
		b = proto.AppendBytesFieldAlways(b, 3, r.SdkData.Marshal())
	}
	return b
}

// UnmarshalRMQData decodes CmdId=1900 supporting both wrapped ReliableMessageQueueData (1:seq, 2:ack, 3:SdkGameData)
// and direct SdkGameData (1:name, 2:data).
func UnmarshalRMQData(b []byte) (ReliableMessageQueueData, error) {
	var r ReliableMessageQueueData
	rem := b
	isDirectSdk := false
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return r, err
		}
		rem = rem[n:]
		switch num {
		case 1:
			if wt == proto.WireBytes {
				isDirectSdk = true
				break
			}
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return r, err
			}
			r.Seq = v
			rem = rem[c:]
		case 2:
			if wt == proto.WireBytes {
				isDirectSdk = true
				break
			}
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return r, err
			}
			r.Ack = v
			rem = rem[c:]
		case 3:
			if wt == proto.WireBytes {
				raw, c, err := proto.ConsumeBytes(rem)
				if err != nil {
					return r, err
				}
				sdk, err := UnmarshalSdkGameData(raw)
				if err != nil {
					return r, err
				}
				r.SdkData = &sdk
				rem = rem[c:]
			} else {
				c, err := proto.SkipField(rem, wt)
				if err != nil {
					return r, err
				}
				rem = rem[c:]
			}
		default:
			c, err := proto.SkipField(rem, wt)
			if err != nil {
				return r, err
			}
			rem = rem[c:]
		}
		if isDirectSdk {
			break
		}
	}
	if isDirectSdk {
		sdk, err := UnmarshalSdkGameData(b)
		if err != nil {
			return r, err
		}
		r.SdkData = &sdk
	}
	return r, nil
}
