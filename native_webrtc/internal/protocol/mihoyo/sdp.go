package mihoyo

import (
	"net"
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

// ExtractCandidateHost strips any ":port" suffix (and IPv6 brackets) from gameSvrAddr,
// matching live cg-sdk AddressIpv4.fromString(t.getGameSvrAddr()).ip.
func ExtractCandidateHost(gameSvrAddr string) string {
	s := strings.TrimSpace(gameSvrAddr)
	if s == "" {
		return ""
	}
	if host, _, err := net.SplitHostPort(s); err == nil && host != "" {
		return strings.Trim(host, "[]")
	}
	return strings.Trim(s, "[]")
}

// RewriteCandidate rewrites a single ICE candidate string's IP and port to host(gameSvrAddr):rtcUDPPort.
func RewriteCandidate(cand string, gameSvrAddr string, rtcUDPPort int) string {
	host := ExtractCandidateHost(gameSvrAddr)
	if host == "" || rtcUDPPort <= 0 {
		return cand
	}
	hasPrefix := strings.HasPrefix(cand, "a=")
	body := strings.TrimPrefix(cand, "a=")
	if !strings.HasPrefix(body, "candidate:") {
		return cand
	}
	fields := strings.Fields(body)
	if len(fields) >= 6 {
		fields[4] = host
		fields[5] = strconv.Itoa(rtcUDPPort)
		rebuilt := strings.Join(fields, " ")
		if hasPrefix {
			return "a=" + rebuilt
		}
		return rebuilt
	}
	return cand
}

// RewriteSDPCandidates rewrites all a=candidate lines in an SDP offer to host(gameSvrAddr):rtcUDPPort.
func RewriteSDPCandidates(sdp string, gameSvrAddr string, rtcUDPPort int) string {
	host := ExtractCandidateHost(gameSvrAddr)
	if host == "" || rtcUDPPort <= 0 {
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
			lines[i] = RewriteCandidate(line, host, rtcUDPPort)
		}
	}
	return strings.Join(lines, sep)
}

// NormalizeOfferSDPForUnifiedPlan strips secondary SSRCs and non-FID ssrc-groups (such as FEC-FR
// or extra tracks) within each m=audio/m=video section so Pion v4 treats the offer as UnifiedPlan
// with at most one primary SSRC (+ optional FID RTX repair SSRC) per mid, avoiding Pion v4.0.10's
// Plan-B multi-track RTPReceiver nil rtpInterceptor panic.
func NormalizeOfferSDPForUnifiedPlan(sdp string) string {
	sep := "\r\n"
	lines := strings.Split(sdp, "\r\n")
	if len(lines) == 1 && strings.Contains(sdp, "\n") {
		lines = strings.Split(sdp, "\n")
		sep = "\n"
	}

	// Split into [session header] + [media sections starting with "m="].
	var sections [][]string
	cur := make([]string, 0, len(lines))
	for _, line := range lines {
		if strings.HasPrefix(line, "m=") {
			sections = append(sections, cur)
			cur = []string{line}
		} else {
			cur = append(cur, line)
		}
	}
	sections = append(sections, cur)

	out := make([]string, 0, len(lines))
	for idx, sec := range sections {
		if idx == 0 || len(sec) == 0 || (!strings.HasPrefix(sec[0], "m=audio ") && !strings.HasPrefix(sec[0], "m=video ")) {
			out = append(out, sec...)
			continue
		}

		var primarySSRC, rtxSSRC string
		for _, line := range sec {
			if !strings.HasPrefix(line, "a=ssrc-group:") {
				continue
			}
			fields := strings.Fields(strings.TrimPrefix(line, "a=ssrc-group:"))
			if len(fields) >= 3 && strings.EqualFold(fields[0], "FID") {
				primarySSRC = fields[1]
				rtxSSRC = fields[2]
				break
			}
		}
		if primarySSRC == "" {
			for _, line := range sec {
				if !strings.HasPrefix(line, "a=ssrc:") {
					continue
				}
				fields := strings.Fields(strings.TrimPrefix(line, "a=ssrc:"))
				if len(fields) >= 1 && fields[0] != "" {
					primarySSRC = fields[0]
					break
				}
			}
		}

		if primarySSRC == "" {
			out = append(out, sec...)
			continue
		}

		keptFID := false
		for _, line := range sec {
			if strings.HasPrefix(line, "a=ssrc-group:") {
				fields := strings.Fields(strings.TrimPrefix(line, "a=ssrc-group:"))
				if !keptFID && rtxSSRC != "" && len(fields) >= 3 &&
					strings.EqualFold(fields[0], "FID") &&
					fields[1] == primarySSRC && fields[2] == rtxSSRC {
					keptFID = true
					out = append(out, line)
				}
				continue
			}
			if strings.HasPrefix(line, "a=ssrc:") {
				fields := strings.Fields(strings.TrimPrefix(line, "a=ssrc:"))
				if len(fields) >= 1 && (fields[0] == primarySSRC || (rtxSSRC != "" && fields[0] == rtxSSRC)) {
					out = append(out, line)
				}
				continue
			}
			out = append(out, line)
		}
	}

	return strings.Join(out, sep)
}

// SummarizeOfferSDP returns a compact, secret-free 1-line summary of media sections, mids,
// ssrc-groups, and distinct SSRC counts for diagnostics.
func SummarizeOfferSDP(sdp string) string {
	lines := strings.Split(strings.ReplaceAll(sdp, "\r\n", "\n"), "\n")
	type secInfo struct {
		media  string
		mid    string
		groups []string
		ssrcs  map[string]struct{}
	}
	var secs []*secInfo
	var cur *secInfo
	for _, raw := range lines {
		line := strings.TrimSpace(raw)
		if strings.HasPrefix(line, "m=") {
			fields := strings.Fields(line)
			cur = &secInfo{media: strings.TrimPrefix(fields[0], "m="), ssrcs: map[string]struct{}{}}
			secs = append(secs, cur)
			continue
		}
		if cur == nil {
			continue
		}
		if strings.HasPrefix(line, "a=mid:") {
			cur.mid = strings.TrimPrefix(line, "a=mid:")
		} else if strings.HasPrefix(line, "a=ssrc-group:") {
			fields := strings.Fields(strings.TrimPrefix(line, "a=ssrc-group:"))
			if len(fields) > 0 {
				cur.groups = append(cur.groups, fields[0])
			}
		} else if strings.HasPrefix(line, "a=ssrc:") {
			fields := strings.Fields(strings.TrimPrefix(line, "a=ssrc:"))
			if len(fields) > 0 && fields[0] != "" {
				cur.ssrcs[fields[0]] = struct{}{}
			}
		}
	}
	parts := make([]string, 0, len(secs))
	for _, sc := range secs {
		grp := "-"
		if len(sc.groups) > 0 {
			grp = strings.Join(sc.groups, ",")
		}
		parts = append(parts, sc.media+"(mid="+sc.mid+",ssrcs="+strconv.Itoa(len(sc.ssrcs))+",groups="+grp+")")
	}
	return strings.Join(parts, " ")
}
