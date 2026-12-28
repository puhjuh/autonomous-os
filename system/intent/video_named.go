package intent

import (
	"bytes"
	"encoding/json"
	"regexp"
	"strings"
)

// Match only complete, explicit requests to display a named video. Topic-free
// requests and the user's Celery Man shortcut are handled earlier in match.
var namedVideoTitleFirst = regexp.MustCompile(`^(please )?(play|show)( me)? (the |a |an )?(youtube )?(.+?) (music )?video( please)?$`)
var namedVideoSubjectAfter = regexp.MustCompile(`^(please )?(play|show)( me)? (the |a |an )?(youtube )?video (about|of) (.+?)( please)?$`)
var namedVideoOnYouTube = regexp.MustCompile(`^(please )?(play|show)( me)? (the |a |an )?(.+?) on (youtube|you tube)( please)?$`)

func namedVideoQuery(text string) string {
	text = strings.TrimSpace(strings.ToLower(text))
	const instruction = "[voice-instruction]"
	if pos := strings.Index(text, instruction); pos >= 0 && stripChitchatPrefixes(text[:pos]) == "" {
		text = strings.SplitN(text[pos+len(instruction):], "\n", 2)[0]
	} else {
		text = stripChitchatPrefixes(text)
	}
	text = strings.TrimSpace(strings.Trim(text, " \t\r\n.,!?:"))
	for _, prefix := range []string{"hello lampy", "hey lampy", "hi lampy", "okay lampy", "ok lampy", "lampy"} {
		if strings.HasPrefix(text, prefix) && len(text) > len(prefix) && strings.ContainsAny(text[len(prefix):len(prefix)+1], " ,:!") {
			text = strings.TrimSpace(strings.Trim(text[len(prefix):], " \t\r\n.,!?:"))
			break
		}
	}
	for i, pattern := range []*regexp.Regexp{namedVideoTitleFirst, namedVideoSubjectAfter, namedVideoOnYouTube} {
		matches := pattern.FindStringSubmatch(text)
		if len(matches) == 0 {
			continue
		}
		queryIndex := []int{6, 7, 5}[i]
		query := strings.TrimSpace(strings.Trim(matches[queryIndex], " \t\r\n.,!?:\""))
		if query == "" || query == "a" || query == "an" || query == "the" || query == "youtube" ||
			query == "it" || query == "that" || query == "this" || query == "something" ||
			query == "that video" || query == "this video" ||
			query == "video" || query == "videos" || query == "music video" || query == "music videos" ||
			strings.Contains(query, "://") || strings.HasPrefix(query, "www.") || len(query) > 300 {
			return ""
		}
		return query
	}
	return ""
}

func matchNamedVideo(text string) *Result {
	query := namedVideoQuery(text)
	if query == "" {
		return nil
	}
	body, err := json.Marshal(struct {
		Query string `json:"query"`
	}{Query: query})
	if err != nil {
		return &Result{Rule: "named_video", TTSText: "I couldn't start the video."}
	}
	resp, err := celeryVideoClient.Post(videoHALBaseURL+"/display/video/play", "application/json", bytes.NewReader(body))
	if err != nil {
		return &Result{Rule: "named_video", TTSText: "I couldn't start the video."}
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return &Result{Rule: "named_video", TTSText: "I couldn't start the video."}
	}
	return &Result{Rule: "named_video", Actions: []string{"POST /display/video/play"}}
}
