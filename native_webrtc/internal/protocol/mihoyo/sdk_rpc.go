package mihoyo

import (
	"crypto/aes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"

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

// SDKRPCResponder handles miHoYo's in-band RMQ 1900 SdkGameData(name="SDK") AES-256-ECB JSON-RPC calls,
// matching live combo-web (Mt/zt/Ho/Vn/ct) and web.js (class H / class le).
type SDKRPCResponder struct {
	mu                  sync.Mutex
	comboLoginResult    any
	deviceID            string
	deviceFP            string
	appID               string
	channelID           string
	openID              string
	aid                 string
	comboToken          string
	autoAcceptAgreement bool
	cloudData           map[string]any
}

// SDKRPCResult holds full secret-free metadata and encrypted reply for one SDK RPC message.
type SDKRPCResult struct {
	Invoker  string
	Method   string
	Index    int64
	Handled  bool
	Fallback bool
	ReplyEnc []byte
	Plain    []byte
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
		return &SDKRPCResponder{
			comboLoginResult: map[string]any{},
			cloudData:        map[string]any{},
		}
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
	r := &SDKRPCResponder{
		comboLoginResult:    parsed,
		deviceID:            strings.TrimSpace(cfg.DeviceID),
		appID:               strings.TrimSpace(cfg.AppID),
		channelID:           strings.TrimSpace(cfg.ChannelID),
		openID:              strings.TrimSpace(cfg.OpenID),
		aid:                 strings.TrimSpace(cfg.AID),
		comboToken:          strings.TrimSpace(cfg.ComboToken),
		autoAcceptAgreement: cfg.AutoAcceptAgreement,
		cloudData:           map[string]any{},
	}
	// Backfill missing fields from combo_login_result so info_* / cloud_get_data work even when only combo_login_result was passed.
	if m, ok := parsed.(map[string]any); ok {
		strField := func(k string) string {
			if v, exists := m[k]; exists && v != nil {
				switch tv := v.(type) {
				case string:
					return strings.TrimSpace(tv)
				case float64:
					return fmt.Sprintf("%.0f", tv)
				}
			}
			return ""
		}
		if r.deviceID == "" {
			r.deviceID = strField("device_id")
		}
		if r.deviceFP == "" {
			r.deviceFP = strField("device_fp")
		}
		if r.appID == "" {
			r.appID = strField("app_id")
		}
		if r.channelID == "" {
			r.channelID = strField("channel_id")
		}
		if r.openID == "" {
			r.openID = strField("open_id")
		}
		if r.aid == "" {
			r.aid = strField("aid")
		}
		if r.comboToken == "" {
			r.comboToken = strField("combo_token")
		}
	}
	if r.aid == "" {
		r.aid = r.openID
	}
	return r
}

func parseParamValue(raw json.RawMessage) any {
	if len(raw) == 0 {
		return nil
	}
	var s string
	if err := json.Unmarshal(raw, &s); err == nil {
		if s == "" {
			return ""
		}
		var inner any
		if json.Unmarshal([]byte(s), &inner) == nil {
			return inner
		}
		return s
	}
	var v any
	if json.Unmarshal(raw, &v) == nil {
		return v
	}
	return nil
}

func normalizeMethodKey(name string) string {
	var b strings.Builder
	for _, ch := range strings.TrimSpace(name) {
		if ch == '_' || ch == '-' {
			continue
		}
		if ch >= 'A' && ch <= 'Z' {
			ch = ch + ('a' - 'A')
		}
		b.WriteRune(ch)
	}
	return b.String()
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
	res, err := r.HandleSDKMessageDetail(raw)
	return res.ReplyEnc, res.Handled, res.Method, res.Plain, err
}

// HandleSDKMessageDetail decrypts an incoming Base64 AES-256-ECB SDK JSON-RPC message and returns
// full structured metadata and optional encrypted callback payload.
func (r *SDKRPCResponder) HandleSDKMessageDetail(raw []byte) (SDKRPCResult, error) {
	var out SDKRPCResult
	if len(raw) == 0 {
		return out, nil
	}

	plain, err := DecryptSDKPayload(raw)
	if err != nil {
		return out, err
	}
	out.Plain = plain

	var outer rpcEnvelope
	if err := json.Unmarshal(plain, &outer); err != nil {
		return out, err
	}

	outerMethod := outer.effectiveMethod()
	invokeID := outer.effectiveIndex()
	invoker := "_custom_"
	method := outerMethod
	paramsVal := parseParamValue(outer.P)

	// Unwrap nested "p" (either JSON-encoded string or JSON object) for live combo-web invokers:
	// Nt = {invoke: "invoke", invokeReturn: "invoke_return", webview: "webview"} (plus legacy "get_invoke").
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
		if strings.EqualFold(outerMethod, "invoke") ||
			strings.EqualFold(outerMethod, "invoke_return") ||
			strings.EqualFold(outerMethod, "webview") ||
			strings.EqualFold(outerMethod, "get_invoke") {
			invoker = strings.ToLower(outerMethod)
			if m := inner.effectiveMethod(); m != "" {
				method = m
			}
			paramsVal = parseParamValue(inner.P)
		}
		if invokeID == 0 {
			invokeID = inner.effectiveIndex()
		}
	}

	out.Invoker = invoker
	out.Method = method
	out.Index = invokeID

	if method == "" {
		return out, nil
	}

	replyFunc := "on_get_invoke_response"
	var (
		resultPayload any
		hasResult     bool
	)

	switch normalizeMethodKey(method) {
	case "init":
		// Live Ho.init(): returns new ct(null, "mihoyo web sdk init success") via "on_init_response".
		replyFunc = "on_init_response"
		resultPayload = map[string]any{
			"ret":     0,
			"retcode": 0,
			"msg":     "mihoyo web sdk init success",
		}
		hasResult = true

	case "loginbycloudgame", "loginloginbycloudgame", "login", "loginlogin":
		// Live io.loginByCloudGame() / io.login(): returns new Vn(loginData) where Vn extends ct {ret, msg, data}.
		resultPayload = map[string]any{
			"ret":  0,
			"msg":  "成功",
			"data": r.buildComboLoginSuccResult(),
		}
		hasResult = true

	case "launchshowuseragreementwithparameters", "launchshowuseragreementwithparameterscompliance",
		"showuseragreementwithparameters", "showuseragreementwithparameterscompliance":
		if !r.autoAcceptAgreement {
			return out, nil
		}
		// Live On.showUserAgreementWithParameters(): returns new ct({is_show: false, protocol: ...}, "成功", 0).
		resultPayload = map[string]any{
			"ret":      0,
			"retcode":  0,
			"msg":      "成功",
			"accepted": true,
			"data": map[string]any{
				"is_show":  false,
				"accepted": true,
			},
		}
		hasResult = true

	case "loginwillentergame", "willentergame", "loginentergame", "entergame",
		"loginswitchrole", "switchrole", "loginsetserverid", "logincreaterole", "loginlevelup",
		"logincloselogin", "logincloselogoutdialog", "logingetbindstate",
		"launchopenurl", "openurl", "launchcloseallui", "closeallui",
		"launchcloseuseragreementdialog", "noticeclosenotice", "noticeshownotice",
		"infosetgameparameters", "allsetlanguage", "allsetvolume", "allsetclienttype":
		// Standard SdkResponse (new ct()): {ret: 0, msg: "成功"}
		resultPayload = map[string]any{
			"ret": 0,
			"msg": "成功",
		}
		hasResult = true

	case "logingetasteriskname", "getasteriskname":
		// Live io.getAsteriskName(): returns masked mobile/email/accountName or "".
		resultPayload = r.lookupAsteriskName()
		hasResult = true

	case "loginhasusercenter", "hasusercenter", "loginhasscanfunc", "hasscanfunc":
		resultPayload = false
		hasResult = true

	case "logingetuid", "getuid":
		uid := r.openID
		if uid == "" {
			uid = r.aid
		}
		resultPayload = uid
		hasResult = true

	case "logingetuserinfo", "getuserinfo":
		resultPayload = map[string]any{"aid": r.aid}
		hasResult = true

	case "infogetcps", "getcps":
		// Live web.js beforeInvoke[U$.getCps] -> "pc_mihoyo"
		resultPayload = "pc_mihoyo"
		hasResult = true

	case "infogetuapc", "getuapc":
		resultPayload = ""
		hasResult = true

	case "infogetdeviceid", "getdeviceid":
		resultPayload = r.deviceID
		hasResult = true

	case "infogetchannelid", "getchannelid":
		ch := r.channelID
		if ch == "" {
			ch = "1"
		}
		resultPayload = ch
		hasResult = true

	case "infogetsubchannelid", "getsubchannelid":
		resultPayload = "1"
		hasResult = true

	case "infogetdevicefingerprint", "getdevicefingerprint":
		resultPayload = r.deviceFP
		hasResult = true

	case "infogetdeferreddeeplink", "getdeferreddeeplink":
		resultPayload = map[string]any{}
		hasResult = true

	case "launchgetdiskfreespace", "getdiskfreespace":
		// Live On.getDiskFreeSpace()
		resultPayload = "9223372036854775807"
		hasResult = true

	case "launchgetuseragreementurl", "getuseragreementurl":
		resultPayload = ""
		hasResult = true

	case "getglobaluseragent", "webviewgetglobaluseragent", "sdkwebviewgetglobaluseragent":
		// Live sdkWebview.getGlobalUserAgent() -> navigator.userAgent
		resultPayload = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
		hasResult = true

	case "getruntimeconfig", "getstaticconfig":
		keyStr, _ := paramsVal.(string)
		resultPayload = r.lookupConfigValue(keyStr)
		hasResult = true

	case "cloudgetdata":
		// Live web.js class le.cloudGetData(key): "account_id" -> {account_id: aid}
		keyStr, _ := paramsVal.(string)
		if keyStr == "account_id" {
			resultPayload = map[string]any{"account_id": r.aid}
		} else {
			r.mu.Lock()
			v, ok := r.cloudData[keyStr]
			r.mu.Unlock()
			if ok && v != nil {
				resultPayload = v
			} else {
				resultPayload = ""
			}
		}
		hasResult = true

	case "cloudsetdata":
		if m, ok := paramsVal.(map[string]any); ok {
			r.mu.Lock()
			for k, v := range m {
				r.cloudData[k] = v
			}
			r.mu.Unlock()
		}
		out.Handled = true
		if invokeID <= 0 {
			return out, nil
		}
		resultPayload = ""
		hasResult = true

	case "cloudkeepalive":
		out.Handled = true
		if invokeID <= 0 {
			return out, nil
		}
		resultPayload = map[string]any{
			"ret":     0,
			"retcode": 0,
			"msg":     "成功",
			"alive":   true,
		}
		hasResult = true

	case "cloudgetclipboarddata":
		keyStr, _ := paramsVal.(string)
		resultPayload = map[string]any{
			"ret":     0,
			"key":     keyStr,
			"content": "",
		}
		hasResult = true

	case "cloudtransmitdata":
		part := 0
		if m, ok := paramsVal.(map[string]any); ok {
			if f, ok := m["part"].(float64); ok {
				part = int(f)
			}
		}
		resultPayload = part
		hasResult = true

	default:
		// Safety net: never deadlock the game's main thread waiting on any unrecognized SDK RPC
		// with an explicit callback index > 0 (invoke_return, webview, _custom_, or invoke).
		if invokeID > 0 {
			switch invoker {
			case "invoke_return", "webview", "_custom_":
				resultPayload = ""
				hasResult = true
				out.Fallback = true
			case "invoke", "get_invoke":
				resultPayload = map[string]any{"ret": 0, "msg": "ok"}
				hasResult = true
				out.Fallback = true
			default:
				resultPayload = ""
				hasResult = true
				out.Fallback = true
			}
		} else {
			return out, nil
		}
	}

	out.Handled = true

	// Match live Mt.invokeCallback: send callback ONLY when replyFunc == "on_init_response" || index > 0.
	if !hasResult || (replyFunc != "on_init_response" && invokeID <= 0) {
		return out, nil
	}

	// Match live Mt.invokeCallback: object/map values are JSON.stringify'd into p.data; primitives stay raw.
	var dataField any = resultPayload
	switch resultPayload.(type) {
	case map[string]any, []any:
		dataBytes, err := json.Marshal(resultPayload)
		if err != nil {
			return out, err
		}
		dataField = string(dataBytes)
	}

	pBytes, err := json.Marshal(map[string]any{
		"index": invokeID,
		"data":  dataField,
	})
	if err != nil {
		return out, err
	}
	replyEnv := map[string]any{
		"f": replyFunc,
		"p": string(pBytes),
	}
	replyPlain, err := json.Marshal(replyEnv)
	if err != nil {
		return out, err
	}
	replyEnc, err := EncryptSDKPayload(replyPlain)
	if err != nil {
		return out, err
	}
	out.ReplyEnc = replyEnc
	return out, nil
}

func (r *SDKRPCResponder) lookupAsteriskName() string {
	if m, ok := r.comboLoginResult.(map[string]any); ok {
		for _, k := range []string{"asterisk_name", "mobile", "email", "account_name", "accountName"} {
			if s, ok := m[k].(string); ok && strings.TrimSpace(s) != "" {
				return strings.TrimSpace(s)
			}
		}
	}
	return ""
}

func (r *SDKRPCResponder) lookupConfigValue(key string) string {
	switch strings.TrimSpace(key) {
	case "device_id":
		return r.deviceID
	case "device_fp":
		return r.deviceFP
	case "app_id":
		return r.appID
	case "channel_id":
		if r.channelID != "" {
			return r.channelID
		}
		return "1"
	case "lang":
		return "zh-cn"
	case "env":
		return "2"
	default:
		return ""
	}
}

// buildComboLoginSuccResult constructs the live combo-web _createComboLoginSuccResult inner data object:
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
			if k == "heartbeat" || k == "fatigue_remind" {
				continue
			}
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
