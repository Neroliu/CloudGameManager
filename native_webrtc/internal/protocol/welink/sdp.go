package welink

import (
	"strconv"
	"strings"
)

// MungeOfferOpusStereo ensures the Opus fmtp line includes ";stereo=1" (matching WeLink Web SDK).
func MungeOfferOpusStereo(sdp string) string {
	lines := strings.Split(sdp, "\r\n")
	sep := "\r\n"
	if len(lines) == 1 && strings.Contains(sdp, "\n") {
		lines = strings.Split(sdp, "\n")
		sep = "\n"
	}

	opusPT := ""
	for _, line := range lines {
		if strings.HasPrefix(line, "a=rtpmap:") && strings.Contains(strings.ToLower(line), "opus/48000") {
			rest := strings.TrimPrefix(line, "a=rtpmap:")
			parts := strings.SplitN(rest, " ", 2)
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
	modified := false
	for i, line := range lines {
		if strings.HasPrefix(line, prefix) {
			if !strings.Contains(line, "stereo=1") {
				lines[i] = line + ";stereo=1"
			}
			modified = true
			break
		}
	}
	if !modified {
		// Insert fmtp right after rtpmap for opusPT
		rtpmapPrefix := "a=rtpmap:" + opusPT + " "
		out := make([]string, 0, len(lines)+1)
		for _, line := range lines {
			out = append(out, line)
			if strings.HasPrefix(line, rtpmapPrefix) {
				out = append(out, prefix+"minptime=10;useinbandfec=1;stereo=1")
			}
		}
		lines = out
	}
	return strings.Join(lines, sep)
}

// RewriteAnswerCandidates rewrites ICE candidate IP and port in an SDP answer to gsIP:webrtcPort.
func RewriteAnswerCandidates(sdp string, gsIP string, webrtcPort int) string {
	gsIP = strings.TrimSpace(gsIP)
	if gsIP == "" || webrtcPort <= 0 {
		return sdp
	}
	portStr := strconv.Itoa(webrtcPort)

	sep := "\r\n"
	lines := strings.Split(sdp, "\r\n")
	if len(lines) == 1 && strings.Contains(sdp, "\n") {
		lines = strings.Split(sdp, "\n")
		sep = "\n"
	}

	for i, line := range lines {
		if !strings.HasPrefix(line, "a=candidate:") {
			continue
		}
		// RFC 5245: a=candidate:<foundation> <component-id> <transport> <priority> <connection-address> <port> typ <cand-type> ...
		fields := strings.Fields(line)
		if len(fields) >= 6 {
			fields[4] = gsIP
			fields[5] = portStr
			lines[i] = strings.Join(fields, " ")
		}
	}
	return strings.Join(lines, sep)
}
