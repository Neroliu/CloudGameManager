package welink

import (
	"bytes"
	"crypto/aes"
	"crypto/cipher"
	"encoding/base64"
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

// EncryptAES128CBCBase64 encrypts plaintext with AES-128-CBC + PKCS7 padding and returns standard Base64.
func EncryptAES128CBCBase64(plaintext []byte, keyStr, ivStr string) (string, error) {
	key := []byte(keyStr)
	iv := []byte(ivStr)
	if len(key) != 16 {
		return "", fmt.Errorf("aes-128 key must be 16 bytes, got %d", len(key))
	}
	if len(iv) != aes.BlockSize {
		return "", fmt.Errorf("aes iv must be 16 bytes, got %d", len(iv))
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return "", err
	}
	padded := pkcs7Pad(plaintext, aes.BlockSize)
	ciphertext := make([]byte, len(padded))
	mode := cipher.NewCBCEncrypter(block, iv)
	mode.CryptBlocks(ciphertext, padded)
	return base64.StdEncoding.EncodeToString(ciphertext), nil
}

// DecryptAES128CBCBase64 decodes standard Base64 and decrypts AES-128-CBC + PKCS7 padding.
func DecryptAES128CBCBase64(encoded string, keyStr, ivStr string) ([]byte, error) {
	key := []byte(keyStr)
	iv := []byte(ivStr)
	if len(key) != 16 {
		return nil, fmt.Errorf("aes-128 key must be 16 bytes, got %d", len(key))
	}
	if len(iv) != aes.BlockSize {
		return nil, fmt.Errorf("aes iv must be 16 bytes, got %d", len(iv))
	}
	cleaned := strings.TrimSpace(encoded)
	ciphertext, err := base64.StdEncoding.DecodeString(cleaned)
	if err != nil {
		return nil, fmt.Errorf("base64 decode: %w", err)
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

// OneSDKResponder automatically responds to NTE's AES-128-CBC encrypted onGameData RPCs.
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
	var devInfo map[string]any
	if len(cfg.DeviceInfo) > 0 {
		_ = json.Unmarshal(cfg.DeviceInfo, &devInfo)
	}
	if devInfo == nil {
		devInfo = map[string]any{
			"platform": "web",
			"os":       "Windows",
			"deviceId": "cgm-native-web",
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

// HandleGameData decrypts (if encrypted) an incoming onGameData payload and produces an encrypted RPC reply
// if the RPC method is one of NTE's OneSDK methods.
func (r *OneSDKResponder) HandleGameData(raw []byte) (reply []byte, handled bool, decoded map[string]any, err error) {
	if r == nil || len(raw) == 0 {
		return nil, false, nil, nil
	}

	trimmed := bytes.TrimSpace(raw)
	encrypted := true
	plain := trimmed
	if len(trimmed) > 0 && trimmed[0] == '{' {
		encrypted = false
	} else {
		dec, derr := DecryptAES128CBCBase64(string(trimmed), r.key, r.iv)
		if derr != nil {
			return nil, false, nil, derr
		}
		plain = dec
	}

	var req map[string]any
	if err := json.Unmarshal(plain, &req); err != nil {
		return nil, false, nil, err
	}

	method := firstStringField(req, "method", "func", "function", "cmd", "action", "type", "name")
	if method == "" {
		return nil, false, req, nil
	}

	var respData map[string]any
	switch method {
	case "onesdkLogin":
		respData = map[string]any{
			"code":   0,
			"msg":    "success",
			"token":  r.token,
			"userId": r.userID,
			"userIp": r.userIP,
		}
	case "onesdkGetUserIP":
		respData = map[string]any{
			"code":   0,
			"userIp": r.userIP,
			"ip":     r.userIP,
		}
	case "onesdkGetDeviceInfo":
		respData = map[string]any{
			"code": 0,
		}
		for k, v := range r.deviceInfo {
			respData[k] = v
		}
	case "activitySDK_setupSDK":
		respData = map[string]any{
			"code": 0,
			"ok":   true,
		}
	case "commonGetSafeZoneInfo":
		respData = map[string]any{
			"code":   0,
			"top":    0,
			"bottom": 0,
			"left":   0,
			"right":  0,
		}
	default:
		return nil, false, req, nil
	}

	envelope := map[string]any{
		"method": method,
		"code":   0,
		"data":   respData,
	}
	for k, v := range respData {
		if _, exists := envelope[k]; !exists {
			envelope[k] = v
		}
	}
	for _, idKey := range []string{"callbackId", "cbId", "id", "seq", "reqId"} {
		if v, ok := req[idKey]; ok {
			envelope[idKey] = v
		}
	}

	replyJSON, err := json.Marshal(envelope)
	if err != nil {
		return nil, false, req, err
	}
	if !encrypted {
		return replyJSON, true, req, nil
	}
	encReply, err := EncryptAES128CBCBase64(replyJSON, r.key, r.iv)
	if err != nil {
		return nil, false, req, err
	}
	return []byte(encReply), true, req, nil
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
