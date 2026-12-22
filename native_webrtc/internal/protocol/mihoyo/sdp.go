package mihoyo

import (
	"strconv"
	"strings"
)

// MungeAnswerSDP ensures Opus stereo=1 is enabled in our SDP Answer.
func MungeAnswerSDP(sdp string) string {
	sep := "\r\n"
	lines := strings.Split(sdp, "\r\n")
	if len(lines) == 1 && strings.Contains(sdp, "\n") {
		lines = strings.Split(sdp, "\n")
		sep = "\n"
	}

	opusPT := ""
	for _, line := range lines {
		if strings.HasPrefix(line, "a=rtpmap:") && strings.Contains(strings.ToLower(line), "opus/48000") {
			parts := strings.SplitN(strings.TrimPrefix(line, "a=rtpmap:"), " ", 2)
			if len(parts) > 0 {
				opusPT = parts[0]
				break
			}
		}
	}
	if opusPT == "" {
		return sdp
	}
	prefix := "a=fmtp:" + opusPT + " "
	for i, line := range lines {
		if strings.HasPrefix(line, prefix) {
			if !strings.Contains(line, "stereo=1") {
				lines[i] = line + ";stereo=1"
			}
			break
		}
	}
	return strings.Join(lines, sep)
}

// RewriteCandidate rewrites a single ICE candidate string's IP and port to gameSvrAddr:rtcUDPPort.
func RewriteCandidate(cand string, gameSvrAddr string, rtcUDPPort int) string {
	gameSvrAddr = strings.TrimSpace(gameSvrAddr)
	if gameSvrAddr == "" || rtcUDPPort <= 0 {
		return cand
	}
	hasPrefix := strings.HasPrefix(cand, "a=")
	body := strings.TrimPrefix(cand, "a=")
	if !strings.HasPrefix(body, "candidate:") {
		return cand
	}
	fields := strings.Fields(body)
	if len(fields) >= 6 {
		fields[4] = gameSvrAddr
		fields[5] = strconv.Itoa(rtcUDPPort)
		rebuilt := strings.Join(fields, " ")
		if hasPrefix {
			return "a=" + rebuilt
		}
		return rebuilt
	}
	return cand
}

// RewriteSDPCandidates rewrites all a=candidate lines in an SDP offer to gameSvrAddr:rtcUDPPort.
func RewriteSDPCandidates(sdp string, gameSvrAddr string, rtcUDPPort int) string {
	gameSvrAddr = strings.TrimSpace(gameSvrAddr)
	if gameSvrAddr == "" || rtcUDPPort <= 0 {
		return sdp
	}
	sep := "\r\n"
	lines := strings.Split(sdp, "\r\n")
	if len(lines) == 1 && strings.Contains(sdp, "\n") {
		lines = strings.Split(sdp, "\n")
		sep = "\n"
	}
	for i, line := range lines {
		if strings.HasPrefix(line, "a=candidate:") {
			lines[i] = RewriteCandidate(line, gameSvrAddr, rtcUDPPort)
		}
	}
	return strings.Join(lines, sep)
}
