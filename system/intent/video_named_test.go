package intent

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestNamedVideoSearch(t *testing.T) {
	var query string
	calls := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		if r.Method != http.MethodPost || r.URL.Path != "/display/video/play" {
			t.Errorf("unexpected request: %s %s", r.Method, r.URL.Path)
		}
		var body struct {
			Query string `json:"query"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Errorf("decode: %v", err)
		}
		query = body.Query
		w.WriteHeader(http.StatusAccepted)
	}))
	defer server.Close()
	previous := videoHALBaseURL
	videoHALBaseURL = server.URL
	defer func() { videoHALBaseURL = previous }()

	for _, tc := range []struct{ text, want string }{
		{"Lampy, play the Gangnam Style video.", "gangnam style"},
		{"Hey Lampy, show me the Gangnam Style music video!", "gangnam style"},
		{"Speaker - PJ: play the Gangnam Style video", "gangnam style"},
		{"[voice-instruction] play the Gangnam Style video\n[transcript] noisy words", "gangnam style"},
		{"show me a youtube video about woodworking", "woodworking"},
		{"please play the youtube video of cats please", "cats"},
		{"play Gangnam Style on YouTube", "gangnam style"},
		{"Hey Lampy, play Gangham Style on YouTube!", "gangham style"},
		{"Lampy, show me the cats on you tube please", "cats"},
		{"[voice-instruction] play Gangnam Style on YouTube\n[transcript] noisy words", "gangnam style"},
		{"play the video\" \\\\ cats video", "video\" \\\\ cats"},
	} {
		result := matchNamedVideo(tc.text)
		if result == nil || result.Rule != "named_video" || query != tc.want {
			t.Errorf("%q: query %q, result %#v, want %q", tc.text, query, result, tc.want)
		}
	}
	before := calls
	for _, phrase := range []string{
		"play a video", "play a youtube video", "play the video", "show me a video",
		"don't play the Gangnam Style video", "did you play the Gangnam Style video",
		"stop the video", "turn off the lights", "play Gangnam Style music",
		"show me video on my phone", "the Gangnam Style video is good",
		"play a video on youtube", "play videos on youtube", "play music videos on youtube",
		"don't play Gangnam Style on YouTube", "did you play Gangnam Style on YouTube",
		"play Gangnam Style on YouTube on my phone", "turn youtube on", "play on youtube",
		"play it on YouTube", "play that on YouTube", "play this on YouTube", "show me something on YouTube",
		"play that video on youtube", "show me this video on youtube",
		"play https://www.youtube.com/watch?v=AbCdEf12345 on YouTube", "play www.youtube.com/watch?v=AbCdEf12345 on YouTube",
	} {
		if got := matchNamedVideo(phrase); got != nil {
			t.Errorf("unrelated request %q = %#v", phrase, got)
		}
	}
	if calls != before {
		t.Fatal("unrelated request invoked playback")
	}
}

func TestNamedVideoFailureIsNotReportedAsSuccess(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "offline", http.StatusServiceUnavailable)
	}))
	defer server.Close()
	previous := videoHALBaseURL
	videoHALBaseURL = server.URL
	defer func() { videoHALBaseURL = previous }()
	result := matchNamedVideo("play the Gangnam Style video")
	if result == nil || result.TTSText == "" || len(result.Actions) != 0 {
		t.Fatalf("failure response = %#v", result)
	}
}

func TestNamedVideoThroughCommandMatcher(t *testing.T) {
	var query string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/display/video/play" {
			t.Errorf("unexpected request: %s %s", r.Method, r.URL.Path)
		}
		var body struct{ Query string `json:"query"` }
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Errorf("decode: %v", err)
		}
		query = body.Query
		w.WriteHeader(http.StatusAccepted)
	}))
	defer server.Close()
	previous := videoHALBaseURL
	videoHALBaseURL = server.URL
	defer func() { videoHALBaseURL = previous }()
	result := MatchCommands("hey lampy, play Gangnam Style on YouTube")
	if result == nil || result.Rule != "named_video" || query != "gangnam style" {
		t.Fatalf("command routing returned %#v, query %q", result, query)
	}
}
