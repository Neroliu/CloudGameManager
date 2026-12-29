package welink

import (
	"bytes"
	"crypto/aes"
	"crypto/cipher"
	"encoding/json"
	"errors"
	"fmt"
	"strings"

	"github.com/neroliu/cloudgame-manager/native-webrtc/internal/session"
)

const (
	DefaultOneSDKAESKey = "mrdyqnlcx2n87iy9"
	DefaultOneSDKAESIV  = "PwrdCloudGame000"
)

// EncryptAES128CBC encrypts plaintext with AES-128-CBC + PKCS7 padding and returns raw ciphertext bytes.
func EncryptAES128CBC(plaintext []byte, keyStr, ivStr string) ([]byte, error) {
	key := []byte(keyStr)
	iv := []byte(ivStr)
	if len(key) != 16 {
		return nil, fmt.Errorf("aes-128 key must be 16 bytes, got %d", len(key))
	}
	if len(iv) != aes.BlockSize {
		return nil, fmt.Errorf("aes iv must be 16 bytes, got %d", len(iv))
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	padded := pkcs7Pad(plaintext, aes.BlockSize)
	ciphertext := make([]byte, len(padded))
	mode := cipher.NewCBCEncrypter(block, iv)
	mode.CryptBlocks(ciphertext, padded)
	return ciphertext, nil
}

// DecryptAES128CBC decrypts raw AES-128-CBC + PKCS7 ciphertext bytes (no Base64, no trimming).
func DecryptAES128CBC(ciphertext []byte, keyStr, ivStr string) ([]byte, error) {
	key := []byte(keyStr)
	iv := []byte(ivStr)
	if len(key) != 16 {
		return nil, fmt.Errorf("aes-128 key must be 16 bytes, got %d", len(key))
	}
	if len(iv) != aes.BlockSize {
		return nil, fmt.Errorf("aes iv must be 16 bytes, got %d", len(iv))
	}
	if len(ciphertext) == 0 || len(ciphertext)%aes.BlockSize != 0 {
		return nil, errors.New("invalid ciphertext block length")
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	plaintext := make([]byte, len(ciphertext))
	mode := cipher.NewCBCDecrypter(block, iv)
	mode.CryptBlocks(plaintext, ciphertext)
	return pkcs7Unpad(plaintext, aes.BlockSize)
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

// OneSDKResponder automatically responds to NTE's raw AES-128-CBC encrypted BusinessData RPCs.
type OneSDKResponder struct {
	key        string
	iv         string
	token      string
	userID     string
	userIP     string
	deviceInfo map[string]any
}

// NewOneSDKResponder builds a responder from OneSDKLoginConfig.
func NewOneSDKResponder(cfg *session.OneSDKLoginConfig) *OneSDKResponder {
	if cfg == nil {
		return nil
	}
	key := cfg.AESKey
	if key == "" {
		key = DefaultOneSDKAESKey
	}
	iv := cfg.AESIV
	if iv == "" {
		iv = DefaultOneSDKAESIV
	}

	devInfo := map[string]any{
		"deviceId":        "yhweb_cgm_native",
		"deviceModel":     "Chrome",
		"deviceSys":       6,
		"platformOS":      22,
		"deviceRAM":       "8192",
		"channelMediaId":  "9_6800",
		"channelPlatform": "laohu_9",
		"gameDeviceModel": "Chrome",
	}
	if strings.TrimSpace(cfg.DeviceID) != "" {
		devInfo["deviceId"] = strings.TrimSpace(cfg.DeviceID)
	}
	if len(cfg.DeviceInfo) > 0 {
		var custom map[string]any
		if json.Unmarshal(cfg.DeviceInfo, &custom) == nil {
			for k, v := range custom {
				devInfo[k] = v
			}
		}
	}

	return &OneSDKResponder{
		key:        key,
		iv:         iv,
		token:      cfg.Token,
		userID:     cfg.UserID,
		userIP:     cfg.UserIP,
		deviceInfo: devInfo,
	}
}

// NewOneSDKResponderFromWeLink constructs a OneSDKResponder from either nested OneSDKLogin
// or flat onesdk_* fields on WeLinkConfig.
func NewOneSDKResponderFromWeLink(cfg *session.WeLinkConfig) *OneSDKResponder {
	if cfg == nil {
		return nil
	}
	if cfg.OneSDKLogin != nil {
		merged := *cfg.OneSDKLogin
		if merged.DeviceID == "" {
			merged.DeviceID = cfg.DeviceID
		}
		if len(merged.DeviceInfo) == 0 && len(cfg.OneSDKDeviceInfo) > 0 {
			merged.DeviceInfo = cfg.OneSDKDeviceInfo
		}
		if merged.Token == "" {
			merged.Token = cfg.OneSDKToken
		}
		if merged.UserID == "" {
			merged.UserID = cfg.OneSDKUID
		}
		if merged.UserIP == "" {
			merged.UserIP = cfg.OneSDKIP
		}
		return NewOneSDKResponder(&merged)
	}
	if cfg.OneSDKCrypto || cfg.OneSDKToken != "" || cfg.OneSDKUID != "" {
		return NewOneSDKResponder(&session.OneSDKLoginConfig{
			AESKey:     DefaultOneSDKAESKey,
			AESIV:      DefaultOneSDKAESIV,
			Token:      cfg.OneSDKToken,
			UserID:     cfg.OneSDKUID,
			UserIP:     cfg.OneSDKIP,
			DeviceID:   cfg.DeviceID,
			DeviceInfo: cfg.OneSDKDeviceInfo,
		})
	}
	return nil
}

// BuildDeviceInfoReply builds a synthetic onesdkGetDeviceInfo response payload
// (AES-128-CBC encrypted when encrypted=true, matching live NTE OneSDK wire format).
// Used to proactively re-deliver PC deviceInfo (platformOS=22) when NTE hot-update
// restarts skip requesting onesdkGetDeviceInfo and otherwise fall back to Touch HUD.
func (r *OneSDKResponder) BuildDeviceInfoReply(encrypted bool) ([]byte, error) {
	if r == nil {
		return nil, errors.New("onesdk: nil responder")
	}
	result := make(map[string]any, len(r.deviceInfo))
	for k, v := range r.deviceInfo {
		result[k] = v
	}
	envelope := map[string]any{
		"type":   "onesdkGetDeviceInfo",
		"result": result,
	}
	replyJSON, err := json.Marshal(envelope)
	if err != nil {
		return nil, err
	}
	if !encrypted {
		return replyJSON, nil
	}
	return EncryptAES128CBC(replyJSON, r.key, r.iv)
}

// HandleGameData decrypts an incoming raw AES-128-CBC BusinessData payload and produces a raw AES-128-CBC
// encrypted RPC reply using the live {"type": ..., "result": ...} wire schema.
func (r *OneSDKResponder) HandleGameData(raw []byte) (reply []byte, handled bool, decoded map[string]any, err error) {
	if r == nil || len(raw) == 0 {
		return nil, false, nil, nil
	}

	var (
		req       map[string]any
		encrypted bool
	)

	// Try raw AES-128-CBC decryption first (never TrimSpace on raw ciphertext!).
	if len(raw)%aes.BlockSize == 0 {
		if dec, derr := DecryptAES128CBC(raw, r.key, r.iv); derr == nil {
			if jerr := json.Unmarshal(dec, &req); jerr == nil {
				encrypted = true
			}
		}
	}

	// Fallback to plain JSON only if raw ciphertext decryption did not produce a valid JSON object.
	if !encrypted {
		trimmed := bytes.TrimSpace(raw)
		if len(trimmed) == 0 || trimmed[0] != '{' {
			return nil, false, nil, errors.New("onesdk: failed to decrypt raw AES-128-CBC payload")
		}
		if jerr := json.Unmarshal(trimmed, &req); jerr != nil {
			return nil, false, nil, jerr
		}
	}

	reqType := firstStringField(req, "type", "method", "func", "function", "cmd", "action", "name")
	if reqType == "" {
		return nil, false, req, nil
	}

	var result map[string]any
	switch reqType {
	case "onesdkLogin":
		result = map[string]any{
			"status": "success",
			"token":  r.token,
			"userId": r.userID,
			"userIp": r.userIP,
		}
	case "onesdkGetUserIP":
		result = map[string]any{
			"userIp": r.userIP,
		}
	case "onesdkGetDeviceInfo":
		result = make(map[string]any, len(r.deviceInfo))
		for k, v := range r.deviceInfo {
			result[k] = v
		}
	case "activitySDK_setupSDK":
		result = map[string]any{}
	case "commonGetSafeZoneInfo":
		result = map[string]any{}
	default:
		return nil, false, req, nil
	}

	envelope := map[string]any{
		"type":   reqType,
		"result": result,
	}

	replyJSON, err := json.Marshal(envelope)
	if err != nil {
		return nil, false, req, err
	}
	if !encrypted {
		return replyJSON, true, req, nil
	}
	encReply, err := EncryptAES128CBC(replyJSON, r.key, r.iv)
	if err != nil {
		return nil, false, req, err
	}
	return encReply, true, req, nil
}

func firstStringField(m map[string]any, keys ...string) string {
	for _, k := range keys {
		if v, ok := m[k]; ok {
			if s, ok := v.(string); ok && strings.TrimSpace(s) != "" {
				return strings.TrimSpace(s)
			}
		}
	}
	return ""
}
