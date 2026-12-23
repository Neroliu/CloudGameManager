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
	CmdKcpConnectSync           uint16 = 1250
	CmdKcpConnectSyncAck        uint16 = 1251
	CmdKcpConnectAck            uint16 = 1252
	CmdKcpPing                  uint16 = 1253
	CmdKcpPong                  uint16 = 1254
	CmdReliableMessageQueueData uint16 = 1900
	CmdStartGameReq             uint16 = 20001
	CmdStartGameRsp             uint16 = 20002
	CmdStopGameReq              uint16 = 20004
	CmdStopGameRsp              uint16 = 20005
	CmdRtcResumeReq             uint16 = 20008
	CmdRtcDataChannel           uint16 = 20010
	CmdRtcNotPlayingTips        uint16 = 20014
	CmdRtcKeepPlaying           uint16 = 20015
	CmdSdkDeviceInfo            uint16 = 20017
	CmdRtcKeepaliveCfg          uint16 = 20021
	CmdHeartbeat                uint16 = 20029
	CmdKeyFrameReq              uint16 = 20032
	CmdRtcSetGraphicsMode       uint16 = 20036
	CmdRtcSetBitrateMultiplier  uint16 = 20039
)

// Default StartGameReq parameters matching live cg-sdk (CTT_WEB_PC = 5)
// and live ResultCode.RtcSucc = 1 (RtcNone = 0 is NOT success!).
const (
	DefaultSDKVersion         = "6.2.0.25"
	DefaultTerminalType int32 = 5
	ResultCodeRtcNone   int32 = 0
	ResultCodeRtcSucc   int32 = 1
)

// RMQ message types (proto.common.ReliableMessageQueueData.msg_type).
const (
	RMQMsgTypeNormal     uint32 = 1
	RMQMsgTypeReTransmit uint32 = 2
	RMQMsgTypeRebuilt    uint32 = 3
	RMQMsgTypeAck        uint32 = 4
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

// RtcMouseButton enum (proto.msg.RtcMouse.button_type).
const (
	RtcMouseButtonLeft   uint32 = 1
	RtcMouseButtonRight  uint32 = 2
	RtcMouseButtonMiddle uint32 = 3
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
// Supports both standard layout ([headLen:2][msgLen:4][head][msg]) and cg-sdk parsePacket
// layout when headLen > 0 ([headLen:2][head][msgLen:4][msg]).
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

	// Layout A: [0..1]=0x4567 [2..3]=cmdId [4..5]=headLen [6..9]=msgLen [10..10+headLen]=head [10+headLen..]=msg [tail]
	msgLenA := int(binary.BigEndian.Uint32(raw[6:10]))
	totalA := PacketMinSize + headLen + msgLenA
	if msgLenA >= 0 && totalA >= PacketMinSize && totalA <= len(raw) &&
		raw[totalA-2] == PacketTailMagic0 && raw[totalA-1] == PacketTailMagic1 {
		p.CmdID = cmdID
		if headLen > 0 {
			p.Head = append([]byte(nil), raw[10:10+headLen]...)
		}
		if msgLenA > 0 {
			p.Msg = append([]byte(nil), raw[10+headLen:10+headLen+msgLenA]...)
		}
		return p, nil
	}

	// Layout B (cg-sdk parsePacket when headLen > 0):
	// [0..1]=0x4567 [2..3]=cmdId [4..5]=headLen [6..6+headLen]=head [6+headLen..10+headLen]=msgLen [10+headLen..]=msg [tail]
	if headLen > 0 && 6+headLen+4 <= len(raw) {
		msgLenB := int(binary.BigEndian.Uint32(raw[6+headLen : 10+headLen]))
		totalB := PacketMinSize + headLen + msgLenB
		if msgLenB >= 0 && totalB >= PacketMinSize && totalB <= len(raw) &&
			raw[totalB-2] == PacketTailMagic0 && raw[totalB-1] == PacketTailMagic1 {
			p.CmdID = cmdID
			p.Head = append([]byte(nil), raw[6:6+headLen]...)
			if msgLenB > 0 {
				p.Msg = append([]byte(nil), raw[10+headLen:10+headLen+msgLenB]...)
			}
			return p, nil
		}
	}

	if totalA > len(raw) {
		return p, ErrTruncatedPacket
	}
	return p, ErrBadPacketMagic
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
// Matches live cg-sdk SignalingChannel.onmessage: reads msgType from bytes 0..3 and falls back
// to raw[8:] when header bytes 4..7 hold 0, totalLen (len(raw)), or any non-payload length value.
func UnmarshalWSFrame(raw []byte) (uint32, []byte, error) {
	if len(raw) < 8 {
		return 0, nil, fmt.Errorf("mihoyo: ws frame too short (%d bytes)", len(raw))
	}
	msgType := binary.BigEndian.Uint32(raw[0:4])
	msgLen := int(binary.BigEndian.Uint32(raw[4:8]))
	if msgLen > 0 && 8+msgLen <= len(raw) {
		payload := append([]byte(nil), raw[8:8+msgLen]...)
		return msgType, payload, nil
	}
	payload := append([]byte(nil), raw[8:]...)
	return msgType, payload, nil
}

// KcpSessionMsg encodes/decodes KcpConnectSync(1250), KcpConnectSyncAck(1251), KcpConnectAck(1252),
// KcpPing(1253), and KcpPong(1254), all of which have field 1 = session_id (uint32).
type KcpSessionMsg struct {
	SessionID uint32 // field 1
}

func (m *KcpSessionMsg) Marshal() []byte {
	var b []byte
	return proto.AppendUint32Field(b, 1, m.SessionID)
}

func UnmarshalKcpSessionMsg(b []byte) (KcpSessionMsg, error) {
	var m KcpSessionMsg
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return m, err
		}
		rem = rem[n:]
		if num == 1 && wt == proto.WireVarint {
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return m, err
			}
			m.SessionID = uint32(v)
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

// StartGameReq maps to live proto.msg.StartGameReq (CmdId=20001).
type StartGameReq struct {
	GameToken       string // field 1
	AID             string // field 2
	SDKVersion      string // field 3 (default "6.2.0.25")
	TerminalType    int32  // field 4 (default 16)
	OfflineMockInfo string // field 5
	SID             string // field 6
	PodID           string // field 7
	HasRTCConnected bool   // field 8
	SinceStartSec   uint32 // field 9
	LinkTasksMs     uint32 // field 10
	GameConfig      []byte // field 12 (optional SdkGameConfig bytes; non-nil always emitted like google-protobuf)
}

func (m *StartGameReq) Marshal() []byte {
	var b []byte
	b = proto.AppendStringField(b, 1, m.GameToken)
	b = proto.AppendStringField(b, 2, m.AID)
	b = proto.AppendStringField(b, 3, m.SDKVersion)
	b = proto.AppendInt32Field(b, 4, m.TerminalType)
	b = proto.AppendStringField(b, 5, m.OfflineMockInfo)
	b = proto.AppendStringField(b, 6, m.SID)
	b = proto.AppendStringField(b, 7, m.PodID)
	b = proto.AppendBoolField(b, 8, m.HasRTCConnected)
	b = proto.AppendUint32Field(b, 9, m.SinceStartSec)
	b = proto.AppendUint32Field(b, 10, m.LinkTasksMs)
	if m.GameConfig != nil {
		b = proto.AppendBytesFieldAlways(b, 12, m.GameConfig)
	}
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
			m.AID = string(v)
			rem = rem[k:]
		case 3:
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.SDKVersion = string(v)
			rem = rem[k:]
		case 4:
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return m, err
			}
			m.TerminalType = int32(v)
			rem = rem[k:]
		case 5:
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.OfflineMockInfo = string(v)
			rem = rem[k:]
		case 6:
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.SID = string(v)
			rem = rem[k:]
		case 7:
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.PodID = string(v)
			rem = rem[k:]
		case 8:
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return m, err
			}
			m.HasRTCConnected = v != 0
			rem = rem[k:]
		case 9:
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return m, err
			}
			m.SinceStartSec = uint32(v)
			rem = rem[k:]
		case 10:
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return m, err
			}
			m.LinkTasksMs = uint32(v)
			rem = rem[k:]
		case 12:
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.GameConfig = append([]byte(nil), v...)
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

// CaGameConfig maps to live proto.msg.CaGameConfig inside StartGameRsp field 3.
type CaGameConfig struct {
	WebControlChannelType int32 // field 8
}

func (c *CaGameConfig) Marshal() []byte {
	var b []byte
	return proto.AppendInt32Field(b, 8, c.WebControlChannelType)
}

func UnmarshalCaGameConfig(b []byte) (CaGameConfig, error) {
	var c CaGameConfig
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return c, err
		}
		rem = rem[n:]
		if num == 8 && wt == proto.WireVarint {
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return c, err
			}
			c.WebControlChannelType = int32(v)
			rem = rem[k:]
		} else {
			k, err := proto.SkipField(rem, wt)
			if err != nil {
				return c, err
			}
			rem = rem[k:]
		}
	}
	return c, nil
}

// StartGameRsp maps to live proto.msg.StartGameRsp (CmdId=20002).
type StartGameRsp struct {
	Retcode    int32         // field 1
	GameAppID  uint32        // field 2
	GameConfig *CaGameConfig // field 3
}

// WebControlChannelType returns GameConfig.WebControlChannelType (or 0 if absent).
func (m *StartGameRsp) WebControlChannelType() int32 {
	if m == nil || m.GameConfig == nil {
		return 0
	}
	return m.GameConfig.WebControlChannelType
}

func (m *StartGameRsp) Marshal() []byte {
	var b []byte
	b = proto.AppendInt32Field(b, 1, m.Retcode)
	b = proto.AppendUint32Field(b, 2, m.GameAppID)
	if m.GameConfig != nil {
		b = proto.AppendBytesFieldAlways(b, 3, m.GameConfig.Marshal())
	}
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
			if wt != proto.WireVarint {
				return m, proto.ErrInvalidWire
			}
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return m, err
			}
			m.Retcode = int32(v)
			rem = rem[k:]
		case 2:
			if wt == proto.WireVarint {
				v, k, err := proto.ConsumeVarint(rem)
				if err != nil {
					return m, err
				}
				m.GameAppID = uint32(v)
				rem = rem[k:]
			} else {
				k, err := proto.SkipField(rem, wt)
				if err != nil {
					return m, err
				}
				rem = rem[k:]
			}
		case 3:
			if wt == proto.WireBytes {
				raw, k, err := proto.ConsumeBytes(rem)
				if err != nil {
					return m, err
				}
				cfg, err := UnmarshalCaGameConfig(raw)
				if err != nil {
					return m, err
				}
				m.GameConfig = &cfg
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

// StopGameReq maps to live proto.msg.StopGameReq (CmdId=20004): field 1 = game_token only.
type StopGameReq struct {
	GameToken string // field 1
}

func (m *StopGameReq) Marshal() []byte {
	var b []byte
	return proto.AppendStringField(b, 1, m.GameToken)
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

// StopGameRsp maps to live proto.msg.StopGameRsp (CmdId=20005): 1=event(int32), 2=msg(string).
type StopGameRsp struct {
	Event int32  // field 1
	Msg   string // field 2
}

func (m *StopGameRsp) Marshal() []byte {
	var b []byte
	b = proto.AppendInt32Field(b, 1, m.Event)
	b = proto.AppendStringField(b, 2, m.Msg)
	return b
}

func UnmarshalStopGameRsp(b []byte) (StopGameRsp, error) {
	var m StopGameRsp
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return m, err
		}
		rem = rem[n:]
		switch num {
		case 1:
			if wt != proto.WireVarint {
				return m, proto.ErrInvalidWire
			}
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return m, err
			}
			m.Event = int32(v)
			rem = rem[k:]
		case 2:
			if wt != proto.WireBytes {
				return m, proto.ErrInvalidWire
			}
			v, k, err := proto.ConsumeBytes(rem)
			if err != nil {
				return m, err
			}
			m.Msg = string(v)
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

// Heartbeat maps to live proto.msg.Heartbeat (CmdId=20029): 1=heartbeat_id, 2=send_timestamp.
type Heartbeat struct {
	HeartbeatID   int64 // field 1
	SendTimestamp int64 // field 2
}

func (m *Heartbeat) Marshal() []byte {
	var b []byte
	b = proto.AppendInt64Field(b, 1, m.HeartbeatID)
	b = proto.AppendInt64Field(b, 2, m.SendTimestamp)
	return b
}

func UnmarshalHeartbeat(b []byte) (Heartbeat, error) {
	var m Heartbeat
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
			m.HeartbeatID = int64(v)
			rem = rem[k:]
		case 2:
			v, k, err := proto.ConsumeVarint(rem)
			if err != nil {
				return m, err
			}
			m.SendTimestamp = int64(v)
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
	ButtonType      uint32  // field 7 (LEFT=1, RIGHT=2, MIDDLE=3)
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

// SdkGameData is carried inside ReliableMessageQueueData (CmdId=1900) field 7 when msg_type is Normal/ReTransmit/Rebuilt.
type SdkGameData struct {
	Name string // field 1 (e.g., "SDK")
	Data []byte // field 2 (UTF-8 Base64 AES-256-ECB ciphertext for "SDK")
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

// ReliableMessageQueueAck is carried in ReliableMessageQueueData.data when msg_type == RMQMsgTypeAck (4).
type ReliableMessageQueueAck struct {
	MsgID uint32 // field 1
	SeqID uint32 // field 2
}

func (a *ReliableMessageQueueAck) Marshal() []byte {
	var b []byte
	b = proto.AppendUint32Field(b, 1, a.MsgID)
	b = proto.AppendUint32Field(b, 2, a.SeqID)
	return b
}

func UnmarshalRMQAck(b []byte) (ReliableMessageQueueAck, error) {
	var a ReliableMessageQueueAck
	rem := b
	for len(rem) > 0 {
		num, wt, n, err := proto.ConsumeTag(rem)
		if err != nil {
			return a, err
		}
		rem = rem[n:]
		switch num {
		case 1:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return a, err
			}
			a.MsgID = uint32(v)
			rem = rem[c:]
		case 2:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return a, err
			}
			a.SeqID = uint32(v)
			rem = rem[c:]
		default:
			c, err := proto.SkipField(rem, wt)
			if err != nil {
				return a, err
			}
			rem = rem[c:]
		}
	}
	return a, nil
}

// ReliableMessageQueueData maps to live proto.common.ReliableMessageQueueData (CmdId=1900).
type ReliableMessageQueueData struct {
	MsgID    uint32 // field 1
	MsgType  uint32 // field 2 (1=Normal, 2=ReTransmit, 3=Rebuilt, 4=Ack)
	SeqID    uint32 // field 3
	SeqCnt   uint32 // field 4
	TotalLen uint32 // field 5
	DataLen  uint32 // field 6
	Data     []byte // field 7 (SdkGameData bytes when msg_type=1/2/3, ReliableMessageQueueAck when msg_type=4)
	Tag      string // field 8
}

func (r *ReliableMessageQueueData) Marshal() []byte {
	var b []byte
	b = proto.AppendUint32Field(b, 1, r.MsgID)
	b = proto.AppendUint32Field(b, 2, r.MsgType)
	b = proto.AppendUint32Field(b, 3, r.SeqID)
	b = proto.AppendUint32Field(b, 4, r.SeqCnt)
	b = proto.AppendUint32Field(b, 5, r.TotalLen)
	b = proto.AppendUint32Field(b, 6, r.DataLen)
	b = proto.AppendBytesField(b, 7, r.Data)
	b = proto.AppendStringField(b, 8, r.Tag)
	return b
}

// UnmarshalRMQData parses live proto.common.ReliableMessageQueueData (CmdId=1900).
func UnmarshalRMQData(b []byte) (ReliableMessageQueueData, error) {
	var r ReliableMessageQueueData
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
			r.MsgID = uint32(v)
			rem = rem[c:]
		case 2:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return r, err
			}
			r.MsgType = uint32(v)
			rem = rem[c:]
		case 3:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return r, err
			}
			r.SeqID = uint32(v)
			rem = rem[c:]
		case 4:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return r, err
			}
			r.SeqCnt = uint32(v)
			rem = rem[c:]
		case 5:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return r, err
			}
			r.TotalLen = uint32(v)
			rem = rem[c:]
		case 6:
			v, c, err := proto.ConsumeVarint(rem)
			if err != nil {
				return r, err
			}
			r.DataLen = uint32(v)
			rem = rem[c:]
		case 7:
			v, c, err := proto.ConsumeBytes(rem)
			if err != nil {
				return r, err
			}
			r.Data = append([]byte(nil), v...)
			rem = rem[c:]
		case 8:
			v, c, err := proto.ConsumeBytes(rem)
			if err != nil {
				return r, err
			}
			r.Tag = string(v)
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

// RtcResumeReq maps to proto.msg.RtcResumeReq (CmdId=20008).
type RtcResumeReq struct {
	GameToken string // field 1
}

func (m *RtcResumeReq) Marshal() []byte {
	var b []byte
	return proto.AppendStringField(b, 1, m.GameToken)
}

// RtcKeepaliveCfg maps to proto.msg.RtcKeepaliveCfg (CmdId=20021).
type RtcKeepaliveCfg struct {
	KickoutDuration uint32 // field 1 (ms, default 300000)
	TipsDuration    uint32 // field 2 (ms, default 20000)
}

func (m *RtcKeepaliveCfg) Marshal() []byte {
	var b []byte
	b = proto.AppendUint32Field(b, 1, m.KickoutDuration)
	b = proto.AppendUint32Field(b, 2, m.TipsDuration)
	return b
}

// RtcSetGraphicsMode maps to proto.msg.RtcSetGraphicsMode (CmdId=20036).
type RtcSetGraphicsMode struct {
	Mode uint32 // field 1
}

func (m *RtcSetGraphicsMode) Marshal() []byte {
	var b []byte
	return proto.AppendUint32Field(b, 1, m.Mode)
}

// RtcSetBitrateMultiplier maps to proto.msg.RtcSetBitrateMultiplier (CmdId=20039).
type RtcSetBitrateMultiplier struct {
	Multiplier float32 // field 1
}

func (m *RtcSetBitrateMultiplier) Marshal() []byte {
	var b []byte
	return proto.AppendFloat32Field(b, 1, m.Multiplier)
}

// SdkDeviceInfo maps to proto.msg.SdkDeviceInfo (CmdId=20017).
type SdkDeviceInfo struct {
	GameToken         string // field 1
	SDKVersion        string // field 2
	TerminalType      int32  // field 3
	DeviceID          string // field 4
	DeviceName        string // field 6
	GPUModel          string // field 8
	OSVersion         string // field 9
	ScreenWidth       uint32 // field 11
	ScreenHeight      uint32 // field 12
	CandidateIP       string // field 17
	TransportProtocol string // field 20 ("udp")
}

func (m *SdkDeviceInfo) Marshal() []byte {
	var b []byte
	b = proto.AppendStringField(b, 1, m.GameToken)
	b = proto.AppendStringField(b, 2, m.SDKVersion)
	b = proto.AppendInt32Field(b, 3, m.TerminalType)
	b = proto.AppendStringField(b, 4, m.DeviceID)
	b = proto.AppendStringField(b, 6, m.DeviceName)
	b = proto.AppendStringField(b, 8, m.GPUModel)
	b = proto.AppendStringField(b, 9, m.OSVersion)
	b = proto.AppendUint32Field(b, 11, m.ScreenWidth)
	b = proto.AppendUint32Field(b, 12, m.ScreenHeight)
	b = proto.AppendStringField(b, 17, m.CandidateIP)
	b = proto.AppendStringField(b, 20, m.TransportProtocol)
	return b
}
