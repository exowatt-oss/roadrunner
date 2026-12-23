// SPDX-License-Identifier: Apache-2.0

package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"strings"
	"time"
)

// APIError is a non-2xx answer from the Roadrunner API (/api/rr): {"detail": {"error": code, "message": ...}}.
type APIError struct {
	Status  int
	Code    string
	Message string
	Steps   []string
}

func (e *APIError) Error() string {
	if e.Message != "" {
		return e.Message
	}
	return fmt.Sprintf("the Roadrunner API answered HTTP %d", e.Status)
}

type Client struct {
	Base  string
	Token string
	HTTP  *http.Client
}

func newClient() (*Client, error) {
	base, _, err := resolveAPI()
	if err != nil {
		return nil, err
	}
	tok, err := githubToken()
	if err != nil {
		return nil, err
	}
	hc := &http.Client{
		Timeout: 40 * time.Second,
		// The edge answers a request without a usable Bearer with an SSO redirect; never follow it.
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	return &Client{Base: base, Token: tok, HTTP: hc}, nil
}

// githubToken: GH_TOKEN / GITHUB_TOKEN if set, else `gh auth token` (the token gh itself uses).
// It is sent only to the Roadrunner API, which checks it against GitHub; it is never printed.
func githubToken() (string, error) {
	for _, k := range []string{"GH_TOKEN", "GITHUB_TOKEN"} {
		if v := strings.TrimSpace(os.Getenv(k)); v != "" {
			return v, nil
		}
	}
	gh := os.Getenv("GH_PATH")
	if gh == "" {
		gh = "gh"
	}
	out, err := exec.Command(gh, "auth", "token", "--hostname", "github.com").Output()
	tok := strings.TrimSpace(string(out))
	if err != nil || tok == "" {
		return "", errors.New("no GitHub token: run `gh auth login` (or set GH_TOKEN)")
	}
	return tok, nil
}

func (c *Client) do(method, path string, q url.Values, body any, out any) error {
	return c.doPath(method, "/api/rr/"+path, q, body, out)
}

// doPath calls any Roadrunner API path (e.g. /api/roadrunner/mode) with the same auth and error shape.
func (c *Client) doPath(method, path string, q url.Values, body any, out any) error {
	u := c.Base + path
	if len(q) > 0 {
		u += "?" + q.Encode()
	}
	var rdr io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return err
		}
		rdr = bytes.NewReader(b)
	}
	req, err := http.NewRequest(method, u, rdr)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+c.Token)
	req.Header.Set("Accept", "application/json")
	req.Header.Set("User-Agent", "gh-roadrunner/"+version)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := c.HTTP.Do(req)
	if err != nil {
		var ue *url.Error
		if errors.As(err, &ue) {
			err = ue.Err // drop the URL (it is ours, but keeps the message short)
		}
		return fmt.Errorf("cannot reach %s (%v): is the Roadrunner API reachable from here? (gh rr config shows the configured URL)", c.Base, err)
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(io.LimitReader(resp.Body, 32<<20))
	if resp.StatusCode >= 300 {
		var e struct {
			Detail json.RawMessage `json:"detail"`
		}
		ae := &APIError{Status: resp.StatusCode}
		if json.Unmarshal(data, &e) == nil && len(e.Detail) > 0 {
			var d struct {
				Error   string   `json:"error"`
				Message string   `json:"message"`
				Steps   []string `json:"steps"`
			}
			if json.Unmarshal(e.Detail, &d) == nil && d.Error != "" {
				ae.Code, ae.Message, ae.Steps = d.Error, d.Message, d.Steps
			} else {
				ae.Message = fmt.Sprintf("the Roadrunner API answered HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(e.Detail)))
			}
		} else if resp.StatusCode == 302 || resp.StatusCode == 401 || resp.StatusCode == 403 {
			ae.Message = fmt.Sprintf("the Roadrunner API answered HTTP %d (sign-in redirect?)", resp.StatusCode)
		}
		return ae
	}
	if raw, ok := out.(*json.RawMessage); ok {
		*raw = append((*raw)[:0], data...)
		return nil
	}
	if s, ok := out.(*string); ok {
		*s = string(data)
		return nil
	}
	if err := json.Unmarshal(data, out); err != nil {
		return fmt.Errorf("unexpected answer from %s: %v", c.Base, err)
	}
	return nil
}

// ---- wire types (the Roadrunner console backend, /api/rr)

type Step struct {
	ID       int      `json:"id"`
	Name     string   `json:"name"`
	State    string   `json:"state"`
	Type     string   `json:"type"`
	ExitCode *int     `json:"exit_code"`
	Error    string   `json:"error"`
	Duration *float64 `json:"duration_s"`
}

type Workflow struct {
	Name     string   `json:"name"`
	State    string   `json:"state"`
	Error    string   `json:"error"`
	Duration *float64 `json:"duration_s"`
	Steps    []Step   `json:"steps"`
}

type Pipeline struct {
	Number     int        `json:"number"`
	Status     string     `json:"status"`
	Event      string     `json:"event"`
	Branch     string     `json:"branch"`
	Ref        string     `json:"ref"`
	PRNumber   *int       `json:"pr_number"`
	Commit     string     `json:"commit"`
	Message    string     `json:"message"`
	Author     string     `json:"author"`
	Parent     *int       `json:"parent"`
	Created    string     `json:"created"`
	Started    string     `json:"started"`
	Finished   string     `json:"finished"`
	Duration   *float64   `json:"duration_s"`
	ConsoleURL string     `json:"cicd_url"`
	WPURL      string     `json:"woodpecker_url"`
	Errors     []string   `json:"errors"`
	Workflows  []Workflow `json:"workflows"`
}

type CommitStatus struct {
	Context     string `json:"context"`
	State       string `json:"state"`
	Description string `json:"description"`
	TargetURL   string `json:"target_url"`
}

type PR struct {
	Number     int    `json:"number"`
	Title      string `json:"title"`
	State      string `json:"state"`
	URL        string `json:"url"`
	HeadBranch string `json:"head_branch"`
	BaseBranch string `json:"base_branch"`
}

type Status struct {
	Repo     string `json:"repo"`
	WPRepoID int    `json:"woodpecker_repo_id"`
	Mode     string `json:"mode"`
	ModeNote string `json:"mode_note"`
	Target   struct {
		Kind string `json:"kind"`
		Ref  string `json:"ref"`
		SHA  string `json:"sha"`
		PR   *PR    `json:"pr"`
	} `json:"target"`
	State     string         `json:"state"`
	Pipelines []Pipeline     `json:"pipelines"`
	Statuses  []CommitStatus `json:"statuses"`
	Deploy    *CommitStatus  `json:"deploy"`
	Links     struct {
		Console    string `json:"cicd"`
		Woodpecker string `json:"woodpecker"`
	} `json:"links"`
}

type Logs struct {
	Repo       string   `json:"repo"`
	Pipeline   int      `json:"pipeline"`
	Status     string   `json:"status"`
	Commit     string   `json:"commit"`
	Workflow   string   `json:"workflow"`
	Step       Step     `json:"step"`
	TotalLines int      `json:"total_lines"`
	Lines      []string `json:"lines"`
	Truncated  bool     `json:"truncated"`
	Errors     []string `json:"errors"`
	ConsoleURL string   `json:"cicd_url"`
	WPURL      string   `json:"woodpecker_url"`
}

type Rerun struct {
	Repo       string `json:"repo"`
	RerunOf    int    `json:"rerun_of"`
	Pipeline   *int   `json:"pipeline"`
	Commit     string `json:"commit"`
	ConsoleURL string `json:"cicd_url"`
	WPURL      string `json:"woodpecker_url"`
}

// Setup is the API's answer to POST /api/rr/setup.
type Setup struct {
	Repo       string          `json:"repo"`
	Pipeline   int             `json:"pipeline"`
	Branch     string          `json:"branch"`
	Commit     json.RawMessage `json:"commit,omitempty"`
	ConsoleURL string          `json:"cicd_url"`
	WPURL      string          `json:"woodpecker_url"`
}

// Cancel is the API's answer to POST /api/rr/cancel.
type Cancel struct {
	Repo      string   `json:"repo"`
	Pipeline  int      `json:"pipeline"`
	Commit    string   `json:"commit"`
	Was       string   `json:"was"`       // running | pending
	Status    string   `json:"status"`    // after the cancel: killed (empty if the API could not re-read it)
	Workflows []string `json:"workflows"` // the running/pending workflows it stopped
	// Workflow rows Woodpecker still says are running: an agent stopping them, or ghosts (rows
	// whose agent dropped them without reporting). The pipeline is killed either way.
	StillMarkedRunning []string `json:"still_marked_running"`
	ConsoleURL         string   `json:"cicd_url"`
	WPURL              string   `json:"woodpecker_url"`
}

// Target is what the user means: one of sha, pr, branch (none = server default: default branch HEAD).
type Target struct {
	SHA    string
	PR     int
	Branch string
}

func (t Target) query(repo string) url.Values {
	q := url.Values{"repo": {repo}}
	switch {
	case t.PR > 0:
		q.Set("pr", fmt.Sprint(t.PR))
	case t.SHA != "":
		q.Set("sha", t.SHA)
	case t.Branch != "":
		q.Set("branch", t.Branch)
	}
	return q
}

func (t Target) body(repo string, pipeline int) map[string]any {
	b := map[string]any{"repo": repo}
	switch {
	case pipeline > 0:
		b["pipeline"] = pipeline
	case t.PR > 0:
		b["pr"] = t.PR
	case t.SHA != "":
		b["sha"] = t.SHA
	case t.Branch != "":
		b["branch"] = t.Branch
	}
	return b
}

func (c *Client) Status(repo string, t Target) (*Status, json.RawMessage, error) {
	var raw json.RawMessage
	if err := c.do("GET", "status", t.query(repo), nil, &raw); err != nil {
		return nil, nil, err
	}
	var s Status
	if err := json.Unmarshal(raw, &s); err != nil {
		return nil, nil, fmt.Errorf("unexpected answer from %s: %v", c.Base, err)
	}
	return &s, raw, nil
}
