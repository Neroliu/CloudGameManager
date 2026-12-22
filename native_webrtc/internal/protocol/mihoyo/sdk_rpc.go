package mihoyo

import (
	"crypto/aes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"strings"

	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/session"
)

// DefaultSDKRPCAESKey is the live 32-byte AES-256-ECB key used by sr_web & ys_web for SdkGameDataMessage(name="SDK").
const DefaultSDKRPCAESKey = "OK20kydiRu47rOH7HNXzA12xxtlYVOUx"

// EncryptSDKPayload encrypts plaintext with AES-256-ECB-PKCS7 using DefaultSDKRPCAESKey and returns Base64 UTF-8 bytes.
func EncryptSDKPayload(plaintext []byte) ([]byte, error) {
	return encryptAES256ECBBase64(plaintext, DefaultSDKRPCAESKey)
}

// DecryptSDKPayload Base64-decodes and decrypts AES-256-ECB-PKCS7 using DefaultSDKRPCAESKey.
func DecryptSDKPayload(encoded []byte) ([]byte, error) {
	return decryptAES256ECBBase64(encoded, DefaultSDKRPCAESKey)
}

func encryptAES256ECBBase64(plaintext []byte, keyStr string) ([]byte, error) {
	key := []byte(keyStr)
	if len(key) != 32 {
		return nil, fmt.Errorf("aes-256 key must be 32 bytes, got %d", len(key))
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	padded := pkcs7Pad(plaintext, aes.BlockSize)
	ct := make([]byte, len(padded))
	for off := 0; off < len(padded); off += aes.BlockSize {
		block.Encrypt(ct[off:off+aes.BlockSize], padded[off:off+aes.BlockSize])
	}
	out := make([]byte, base64.StdEncoding.EncodedLen(len(ct)))
	base64.StdEncoding.Encode(out, ct)
	return out, nil
}

func decryptAES256ECBBase64(encoded []byte, keyStr string) ([]byte, error) {
	key := []byte(keyStr)
	if len(key) != 32 {
		return nil, fmt.Errorf("aes-256 key must be 32 bytes, got %d", len(key))
	}
	cleaned := strings.TrimSpace(string(encoded))
	if cleaned == "" {
		return nil, errors.New("empty sdk rpc payload")
	}
	ct, err := base64.StdEncoding.DecodeString(cleaned)
	if err != nil {
		return nil, fmt.Errorf("sdk rpc base64 decode: %w", err)
	}
	if len(ct) == 0 || len(ct)%aes.BlockSize != 0 {
		return nil, errors.New("sdk rpc invalid aes block length")
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	plain := make([]byte, len(ct))
	for off := 0; off < len(ct); off += aes.BlockSize {
		block.Decrypt(plain[off:off+aes.BlockSize], ct[off:off+aes.BlockSize])
	}
	return pkcs7Unpad(plain, aes.BlockSize)
}

func pkcs7Pad(data []byte, blockSize int) []byte {
	padLen := blockSize - (len(data) % blockSize)
	out := make([]byte, len(data)+padLen)
	copy(out, data)
	for i := len(data); i < len(out); i++ {
		out[i] = byte(padLen)
	}
	return out
}

func pkcs7Unpad(data []byte, blockSize int) ([]byte, error) {
	if len(data) == 0 || len(data)%blockSize != 0 {
		return nil, errors.New("invalid pkcs7 data length")
	}
	padLen := int(data[len(data)-1])
	if padLen <= 0 || padLen > blockSize || padLen > len(data) {
		return nil, errors.New("invalid pkcs7 padding")
	}
	for i := len(data) - padLen; i < len(data); i++ {
		if int(data[i]) != padLen {
			return nil, errors.New("corrupt pkcs7 padding")
		}
	}
	return data[:len(data)-padLen], nil
}

// SDKRPCResponder handles miHoYo's in-band RMQ 1900 SdkGameData(name="SDK") AES-256-ECB JSON-RPC calls:
// Init, loginByCloudGame/login, launch_show_user_agreement_with_parameters (when auto_accept_agreement=true),
// and cloud_keep_alive.
type SDKRPCResponder struct {
	comboLoginResult    any
	deviceID            string
	appID               string
	channelID           string
	openID              string
	comboToken          string
	autoAcceptAgreement bool
}

// NewSDKRPCResponder creates a responder with cached combo_login_result and agreement preference.
func NewSDKRPCResponder(comboLoginRaw json.RawMessage, autoAcceptAgreement bool) *SDKRPCResponder {
	return NewSDKRPCResponderFromConfig(&session.MiHoYoConfig{
		ComboLoginResult:    comboLoginRaw,
		AutoAcceptAgreement: autoAcceptAgreement,
	})
}

// NewSDKRPCResponderFromConfig creates a responder from full MiHoYoConfig.
func NewSDKRPCResponderFromConfig(cfg *session.MiHoYoConfig) *SDKRPCResponder {
	if cfg == nil {
		return &SDKRPCResponder{comboLoginResult: map[string]any{}}
	}
	var parsed any = map[string]any{}
	if len(cfg.ComboLoginResult) > 0 {
		trimmed := strings.TrimSpace(string(cfg.ComboLoginResult))
		if trimmed != "" && trimmed != "null" {
			var v any
			if err := json.Unmarshal(cfg.ComboLoginResult, &v); err == nil {
				if s, ok := v.(string); ok {
					var inner any
					if err2 := json.Unmarshal([]byte(s), &inner); err2 == nil {
						parsed = inner
					} else {
						parsed = s
					}
				} else {
					parsed = v
				}
			}
		}
	}
	return &SDKRPCResponder{
		comboLoginResult:    parsed,
		deviceID:            strings.TrimSpace(cfg.DeviceID),
		appID:               strings.TrimSpace(cfg.AppID),
		channelID:           strings.TrimSpace(cfg.ChannelID),
		openID:              strings.TrimSpace(cfg.OpenID),
		comboToken:          strings.TrimSpace(cfg.ComboToken),
		autoAcceptAgreement: cfg.AutoAcceptAgreement,
	}
}

type rpcEnvelope struct {
	F      string          `json:"f"`
	Method string          `json:"method"`
	Func   string          `json:"func"`
	P      json.RawMessage `json:"p"`
	I      int64           `json:"i"`
	Index  int64           `json:"index"`
}

func (e rpcEnvelope) effectiveMethod() string {
	if e.F != "" {
		return e.F
	}
	if e.Method != "" {
		return e.Method
	}
	return e.Func
}

func (e rpcEnvelope) effectiveIndex() int64 {
	if e.I != 0 {
		return e.I
	}
	return e.Index
}

// HandleSDKMessage decrypts an incoming Base64 AES-256-ECB SDK JSON-RPC message and returns
// (encryptedReply, handled, methodName, decryptedPlain, err).
func (r *SDKRPCResponder) HandleSDKMessage(raw []byte) ([]byte, bool, string, []byte, error) {
	if len(raw) == 0 {
		return nil, false, "", nil, nil
	}

	plain, err := DecryptSDKPayload(raw)
	if err != nil {
		return nil, false, "", nil, err
	}

	var outer rpcEnvelope
	if err := json.Unmarshal(plain, &outer); err != nil {
		return nil, false, "", plain, err
	}

	method := outer.effectiveMethod()
	invokeID := outer.effectiveIndex()

	// Unwrap nested "p" (either JSON-encoded string or JSON object) to extract inner method / index.
	var inner rpcEnvelope
	hasInner := false
	if len(outer.P) > 0 {
		var innerStr string
		if err := json.Unmarshal(outer.P, &innerStr); err == nil && innerStr != "" {
			if json.Unmarshal([]byte(innerStr), &inner) == nil {
				hasInner = true
			}
		} else if json.Unmarshal(outer.P, &inner) == nil {
			hasInner = true
		}
	}

	if hasInner {
		if strings.EqualFold(method, "invoke") || strings.EqualFold(method, "get_invoke") {
			if m := inner.effectiveMethod(); m != "" {
				method = m
			}
		}
		if invokeID == 0 {
			invokeID = inner.effectiveIndex()
		}
	}

	if method == "" {
		return nil, false, "", plain, nil
	}

	var (
		replyFunc     string
		resultPayload any
	)

	switch method {
	case "Init", "init":
		replyFunc = "on_init_response"
		resultPayload = map[string]any{
			"retcode": 0,
			"code":    0,
			"msg":     "ok",
		}

	case "loginByCloudGame", "login":
		replyFunc = "on_get_invoke_response"
		resultPayload = r.buildComboLoginSuccResult()

	case "launch_show_user_agreement_with_parameters":
		if !r.autoAcceptAgreement {
			return nil, false, method, plain, nil
		}
		replyFunc = "on_get_invoke_response"
		resultPayload = map[string]any{
			"retcode":  0,
			"code":     0,
			"accepted": true,
			"agree":    true,
		}

	case "cloud_keep_alive":
		replyFunc = "on_get_invoke_response"
		resultPayload = map[string]any{
			"retcode": 0,
			"code":    0,
			"alive":   true,
		}

	default:
		return nil, false, method, plain, nil
	}

	dataBytes, err := json.Marshal(resultPayload)
	if err != nil {
		return nil, false, method, plain, err
	}
	pBytes, err := json.Marshal(map[string]any{
		"index": invokeID,
		"data":  string(dataBytes),
	})
	if err != nil {
		return nil, false, method, plain, err
	}
	replyEnv := map[string]any{
		"f": replyFunc,
		"p": string(pBytes),
	}
	replyPlain, err := json.Marshal(replyEnv)
	if err != nil {
		return nil, false, method, plain, err
	}
	replyEnc, err := EncryptSDKPayload(replyPlain)
	if err != nil {
		return nil, false, method, plain, err
	}
	return replyEnc, true, method, plain, nil
}

// buildComboLoginSuccResult constructs the live combo-web _createComboLoginSuccResult shape:
// {device_id, app_id, channel_id, channel_token, ...combo_login_result, ...JSON.parse(combo_login_result.data)}
// plus open_id / combo_token.
func (r *SDKRPCResponder) buildComboLoginSuccResult() map[string]any {
	res := map[string]any{
		"device_id":     r.deviceID,
		"app_id":        r.appID,
		"channel_id":    r.channelID,
		"channel_token": "",
	}
	if r.openID != "" {
		res["open_id"] = r.openID
	}
	if r.comboToken != "" {
		res["combo_token"] = r.comboToken
		res["channel_token"] = r.comboToken
	}

	if m, ok := r.comboLoginResult.(map[string]any); ok {
		for k, v := range m {
			res[k] = v
		}
		// Spread parsed JSON inside combo_login_result.data (matching live combo-web _createComboLoginSuccResult).
		if dataStr, ok := m["data"].(string); ok && strings.TrimSpace(dataStr) != "" {
			var parsedData map[string]any
			if json.Unmarshal([]byte(dataStr), &parsedData) == nil {
				for k, v := range parsedData {
					if _, exists := res[k]; !exists {
						res[k] = v
					}
				}
			}
		} else if dataMap, ok := m["data"].(map[string]any); ok {
			for k, v := range dataMap {
				if _, exists := res[k]; !exists {
					res[k] = v
				}
			}
		}
	}

	if ct, _ := res["channel_token"].(string); ct == "" {
		if comboTok, _ := res["combo_token"].(string); comboTok != "" {
			res["channel_token"] = comboTok
		}
	}
	if r.openID != "" {
		if oi, _ := res["open_id"].(string); oi == "" {
			res["open_id"] = r.openID
		}
	}
	if r.comboToken != "" {
		if ct, _ := res["combo_token"].(string); ct == "" {
			res["combo_token"] = r.comboToken
		}
	}
	return res
}
