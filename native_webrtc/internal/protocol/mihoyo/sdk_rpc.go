package mihoyo

import (
	"encoding/json"
	"strings"
)

// SDKRPCResponder handles miHoYo's in-band GameDataChannel (RMQ 1900 SdkGameData name="SDK") JSON-RPC calls:
// Init, login (using combo_login_result), launch_show_user_agreement_with_parameters (when auto_accept_agreement=true),
// and cloud_keep_alive.
type SDKRPCResponder struct {
	comboLoginResult    any
	autoAcceptAgreement bool
}

// NewSDKRPCResponder creates a responder with cached combo_login_result and agreement preference.
func NewSDKRPCResponder(comboLoginRaw json.RawMessage, autoAcceptAgreement bool) *SDKRPCResponder {
	var parsed any = map[string]any{}
	if len(comboLoginRaw) > 0 {
		trimmed := strings.TrimSpace(string(comboLoginRaw))
		if trimmed != "" && trimmed != "null" {
			var v any
			if err := json.Unmarshal(comboLoginRaw, &v); err == nil {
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
		autoAcceptAgreement: autoAcceptAgreement,
	}
}

type rpcEnvelope struct {
	F string          `json:"f"`
	P json.RawMessage `json:"p"`
	I int64           `json:"i"`
}

// HandleSDKMessage parses an incoming SDK JSON-RPC message and returns (replyJSON, handled, methodName, err).
func (r *SDKRPCResponder) HandleSDKMessage(raw []byte) ([]byte, bool, string, error) {
	if len(raw) == 0 {
		return nil, false, "", nil
	}
	var outer rpcEnvelope
	if err := json.Unmarshal(raw, &outer); err != nil {
		return nil, false, "", err
	}

	method := outer.F
	invokeID := outer.I

	// Standard miHoYo combo-web format: {"f":"invoke","p":"{\"f\":\"login\",\"p\":\"{}\"}","i":N}
	if strings.EqualFold(outer.F, "invoke") && len(outer.P) > 0 {
		var innerStr string
		if err := json.Unmarshal(outer.P, &innerStr); err == nil && innerStr != "" {
			var inner rpcEnvelope
			if err := json.Unmarshal([]byte(innerStr), &inner); err == nil && inner.F != "" {
				method = inner.F
				if invokeID == 0 && inner.I != 0 {
					invokeID = inner.I
				}
			}
		} else {
			var inner rpcEnvelope
			if err := json.Unmarshal(outer.P, &inner); err == nil && inner.F != "" {
				method = inner.F
				if invokeID == 0 && inner.I != 0 {
					invokeID = inner.I
				}
			}
		}
	}

	if method == "" {
		return nil, false, "", nil
	}

	var resultPayload any
	switch method {
	case "Init", "init":
		resultPayload = map[string]any{
			"retcode": 0,
			"code":    0,
			"msg":     "ok",
		}
	case "login":
		resultPayload = map[string]any{
			"retcode": 0,
			"code":    0,
			"msg":     "ok",
			"data":    r.comboLoginResult,
		}
		if m, ok := r.comboLoginResult.(map[string]any); ok {
			// If combo_login_result already looks like a complete login result object, merge its top-level fields too.
			for k, v := range m {
				if _, exists := resultPayload.(map[string]any)[k]; !exists {
					resultPayload.(map[string]any)[k] = v
				}
			}
		}
	case "launch_show_user_agreement_with_parameters":
		if !r.autoAcceptAgreement {
			return nil, false, method, nil
		}
		resultPayload = map[string]any{
			"retcode":  0,
			"code":     0,
			"accepted": true,
			"agree":    true,
		}
	case "cloud_keep_alive":
		resultPayload = map[string]any{
			"retcode": 0,
			"code":    0,
			"alive":   true,
		}
	default:
		return nil, false, method, nil
	}

	innerBytes, err := json.Marshal(resultPayload)
	if err != nil {
		return nil, false, method, err
	}
	replyEnv := map[string]any{
		"f": "callback",
		"i": invokeID,
		"p": string(innerBytes),
	}
	replyBytes, err := json.Marshal(replyEnv)
	if err != nil {
		return nil, false, method, err
	}
	return replyBytes, true, method, nil
}
