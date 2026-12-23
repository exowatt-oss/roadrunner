// SPDX-License-Identifier: Apache-2.0

package interlock

import (
	"bytes"
	"context"
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"sort"
	"strings"
	"time"
)

// DefaultAPI is the public GitHub REST API. GitHub Enterprise Server users
// pass their own (https://HOST/api/v3).
const DefaultAPI = "https://api.github.com"

// Client is the REST implementation of GitHub. It needs exactly three
// permissions on the repo: actions:read, contents:read and statuses:write.
// With GitHub App credentials (NewAppClient) the installation token is
// down-scoped to those three and to the one repo.
type Client struct {
	API   string // https://api.github.com
	Owner string
	Repo  string
	// Workflows are the repo's GitHub Actions deploy workflow files (for
	// example deploy.yml). The interlock yields to a run of any of them.
	Workflows []string
	Branch    string // deploy branch, for example main
	// Context is the commit status context of the lane's ledger
	// (DefaultStatusContext when empty).
	Context string
	HTTP    *http.Client
	token   string
}

// IgnoredEvents never count as deploys: a deploy workflow that also runs on
// pull requests (for example a synth or plan job on PRs) is validating a PR
// head, not deploying the branch.
var IgnoredEvents = map[string]bool{
	"pull_request": true, "pull_request_target": true, "pull_request_review": true,
	"pull_request_review_comment": true, "merge_group": true,
}

// Options are the repo-level settings shared by both constructors.
type Options struct {
	API       string   // GitHub REST API base; DefaultAPI when empty
	Repo      string   // "owner/name"
	Workflows []string // --deploy-workflows values (see NormalizeWorkflows)
	Branch    string   // deploy branch; "main" when empty
	Context   string   // ledger status context; DefaultStatusContext when empty
}

func newClient(o Options) (*Client, error) {
	owner, repo, ok := strings.Cut(o.Repo, "/")
	if !ok || owner == "" || repo == "" || strings.Contains(repo, "/") {
		return nil, fmt.Errorf("github repo %q is not owner/name", o.Repo)
	}
	wfs, err := NormalizeWorkflows(o.Workflows)
	if err != nil {
		return nil, err
	}
	api := o.API
	if api == "" {
		api = DefaultAPI
	}
	branch := o.Branch
	if branch == "" {
		branch = "main"
	}
	sc := strings.TrimSpace(o.Context)
	if sc == "" {
		sc = DefaultStatusContext
	}
	return &Client{API: strings.TrimRight(api, "/"), Owner: owner, Repo: repo, Workflows: wfs, Branch: branch,
		Context: sc, HTTP: &http.Client{Timeout: 20 * time.Second}}, nil
}

// NewTokenClient returns a client that authenticates with a plain token (a
// fine-grained personal access token, or any installation token) that has
// actions:read, contents:read and statuses:write on the repo.
func NewTokenClient(o Options, token string) (*Client, error) {
	token = strings.TrimSpace(token)
	if token == "" {
		return nil, errors.New("empty GitHub token")
	}
	c, err := newClient(o)
	if err != nil {
		return nil, err
	}
	c.token = token
	return c, nil
}

// NewAppClient mints an installation token for a GitHub App and returns a
// client. installationID may be empty: it is then looked up for the repo
// (GET /repos/{owner}/{repo}/installation), so one app key serves every org
// the app is installed on. The token is down-scoped to the repo and to
// actions:read, contents:read and statuses:write.
func NewAppClient(ctx context.Context, o Options, appID, installationID string, privateKeyPEM []byte) (*Client, error) {
	c, err := newClient(o)
	if err != nil {
		return nil, err
	}
	if strings.TrimSpace(appID) == "" {
		return nil, errors.New("github app id is empty")
	}
	jwt, err := AppJWT(appID, privateKeyPEM, time.Now())
	if err != nil {
		return nil, err
	}
	if installationID == "" {
		var inst struct {
			ID int64 `json:"id"`
		}
		if err := c.do(ctx, http.MethodGet, c.repoPath()+"/installation", jwt, nil, &inst); err != nil {
			return nil, fmt.Errorf("find app installation for %s (is the app installed on it?): %w", o.Repo, err)
		}
		if inst.ID == 0 {
			return nil, fmt.Errorf("find app installation for %s: empty id", o.Repo)
		}
		installationID = fmt.Sprint(inst.ID)
	}
	body, _ := json.Marshal(map[string]any{
		"repositories": []string{c.Repo},
		"permissions":  map[string]string{"actions": "read", "contents": "read", "statuses": "write"},
	})
	var out struct {
		Token string `json:"token"`
	}
	if err := c.do(ctx, http.MethodPost, "/app/installations/"+url.PathEscape(installationID)+"/access_tokens", jwt, body, &out); err != nil {
		return nil, fmt.Errorf("mint installation token: %w", err)
	}
	if out.Token == "" {
		return nil, errors.New("mint installation token: empty token")
	}
	c.token = out.Token
	return c, nil
}

// NoWorkflows is the --deploy-workflows value for a repo without any GitHub
// Actions deploy workflow.
const NoWorkflows = "none"

// NormalizeWorkflows turns --deploy-workflows values into the list of the
// repo's workflow files. Each value may itself be a list separated by commas,
// '|' or whitespace; a ".github/workflows/" (or "./") prefix is dropped;
// duplicates are removed, order kept. Every entry must be a .yml or .yaml
// file name in the repo's own .github/workflows. A reusable workflow
// reference ("owner/repo/.github/workflows/deploy.yml@main") is an error:
// GitHub records runs under the caller's workflow file, so naming the
// reusable one would make the interlock read the wrong runs, or none. An
// empty result is an error (fail closed).
//
// The single value "none" means the repo has no GitHub Actions deploy
// workflow at all: the result is empty and the interlock never reads the
// Actions API (rules 1 and 2 are vacuous); the ledger, the branch checks and
// the lock still apply. "none" with anything else is an error.
func NormalizeWorkflows(values []string) ([]string, error) {
	var out []string
	seen := map[string]bool{}
	none := false
	for _, v := range values {
		for _, w := range strings.FieldsFunc(v, func(r rune) bool {
			return r == ',' || r == '|' || r == ' ' || r == '\t' || r == '\n' || r == '\r'
		}) {
			if strings.EqualFold(w, NoWorkflows) {
				none = true
				continue
			}
			w = strings.TrimPrefix(w, "./")
			w = strings.TrimPrefix(w, ".github/workflows/")
			if strings.ContainsAny(w, "/@") {
				return nil, fmt.Errorf("deploy workflow %q must be a workflow file of the repo itself (e.g. deploy.yml), "+
					"not a reusable-workflow reference: GitHub records the runs under the caller's file", w)
			}
			if !strings.HasSuffix(w, ".yml") && !strings.HasSuffix(w, ".yaml") {
				return nil, fmt.Errorf("deploy workflow %q is not a .yml/.yaml workflow file name", w)
			}
			if !seen[w] {
				seen[w] = true
				out = append(out, w)
			}
		}
	}
	if none {
		if len(out) > 0 {
			return nil, fmt.Errorf("--deploy-workflows=%s cannot be combined with workflow files (%s)", NoWorkflows, strings.Join(out, ", "))
		}
		return []string{}, nil
	}
	if len(out) == 0 {
		return nil, errors.New("no GitHub Actions deploy workflow given for the interlock (pass \"none\" if the repo has none)")
	}
	return out, nil
}

// AppJWT signs a GitHub App JWT (RS256) valid from 60 s ago for 10 minutes.
func AppJWT(appID string, privateKeyPEM []byte, now time.Time) (string, error) {
	block, _ := pem.Decode(privateKeyPEM)
	if block == nil {
		return "", errors.New("github app key: not PEM")
	}
	var key *rsa.PrivateKey
	if k, err := x509.ParsePKCS1PrivateKey(block.Bytes); err == nil {
		key = k
	} else if k8, err8 := x509.ParsePKCS8PrivateKey(block.Bytes); err8 == nil {
		rk, ok := k8.(*rsa.PrivateKey)
		if !ok {
			return "", errors.New("github app key: not RSA")
		}
		key = rk
	} else {
		return "", errors.New("github app key: unparseable")
	}
	enc := base64.RawURLEncoding
	h := enc.EncodeToString([]byte(`{"alg":"RS256","typ":"JWT"}`))
	p, _ := json.Marshal(map[string]any{"iat": now.Add(-60 * time.Second).Unix(), "exp": now.Add(540 * time.Second).Unix(), "iss": appID})
	signing := h + "." + enc.EncodeToString(p)
	sum := sha256.Sum256([]byte(signing))
	sig, err := rsa.SignPKCS1v15(rand.Reader, key, crypto.SHA256, sum[:])
	if err != nil {
		return "", err
	}
	return signing + "." + enc.EncodeToString(sig), nil
}

func (c *Client) repoPath() string {
	return "/repos/" + url.PathEscape(c.Owner) + "/" + url.PathEscape(c.Repo)
}

func (c *Client) statusContext() string {
	if c.Context == "" {
		return DefaultStatusContext
	}
	return c.Context
}

// retryBase is the back-off unit between attempts. Tests shorten it.
var retryBase = 2 * time.Second

// do performs one API call with up to 3 attempts on transport errors and 5xx.
// 4xx is returned immediately. Never logs the token.
func (c *Client) do(ctx context.Context, method, path, bearer string, body []byte, out any) error {
	if bearer == "" {
		bearer = c.token
	}
	var last error
	for attempt := 0; attempt < 3; attempt++ {
		if attempt > 0 {
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(time.Duration(attempt) * retryBase):
			}
		}
		var rd io.Reader
		if body != nil {
			rd = bytes.NewReader(body)
		}
		req, err := http.NewRequestWithContext(ctx, method, c.API+path, rd)
		if err != nil {
			return err
		}
		req.Header.Set("Authorization", "Bearer "+bearer)
		req.Header.Set("Accept", "application/vnd.github+json")
		req.Header.Set("X-GitHub-Api-Version", "2022-11-28")
		req.Header.Set("User-Agent", "roadrunner-interlock")
		if body != nil {
			req.Header.Set("Content-Type", "application/json")
		}
		resp, err := c.HTTP.Do(req)
		if err != nil {
			last = err
			continue
		}
		data, _ := io.ReadAll(io.LimitReader(resp.Body, 16<<20))
		resp.Body.Close()
		if resp.StatusCode >= 500 {
			last = fmt.Errorf("%s %s: HTTP %d", method, path, resp.StatusCode)
			continue
		}
		if resp.StatusCode >= 300 {
			return fmt.Errorf("%s %s: HTTP %d: %s", method, path, resp.StatusCode, truncate(string(data), 200))
		}
		if out == nil {
			return nil
		}
		if err := json.Unmarshal(data, out); err != nil {
			return fmt.Errorf("%s %s: decode: %w", method, path, err)
		}
		return nil
	}
	return last
}

// DeployRuns implements GitHub: the newest runs of every deploy workflow,
// merged and sorted newest first, without pull-request runs.
func (c *Client) DeployRuns(ctx context.Context) ([]Run, error) {
	if len(c.Workflows) == 0 { // --deploy-workflows=none: no Actions API call at all
		return nil, nil
	}
	var all []Run
	for _, wf := range c.Workflows {
		runs, err := c.workflowRuns(ctx, wf)
		if err != nil {
			return nil, err
		}
		all = append(all, runs...)
	}
	sort.SliceStable(all, func(i, j int) bool { return all[i].CreatedAt.After(all[j].CreatedAt) })
	return all, nil
}

func (c *Client) workflowRuns(ctx context.Context, workflow string) ([]Run, error) {
	var out struct {
		WorkflowRuns []struct {
			ID         int64     `json:"id"`
			HeadSHA    string    `json:"head_sha"`
			Status     string    `json:"status"`
			Conclusion *string   `json:"conclusion"`
			Event      string    `json:"event"`
			RunAttempt int       `json:"run_attempt"`
			CreatedAt  time.Time `json:"created_at"`
			HTMLURL    string    `json:"html_url"`
		} `json:"workflow_runs"`
	}
	path := c.repoPath() + "/actions/workflows/" + url.PathEscape(workflow) + "/runs?per_page=100"
	if err := c.do(ctx, http.MethodGet, path, "", nil, &out); err != nil {
		return nil, fmt.Errorf("deploy workflow %s: %w", workflow, err)
	}
	runs := make([]Run, 0, len(out.WorkflowRuns))
	for _, r := range out.WorkflowRuns {
		if IgnoredEvents[r.Event] {
			continue
		}
		concl := ""
		if r.Conclusion != nil {
			concl = *r.Conclusion
		}
		run := Run{ID: r.ID, HeadSHA: r.HeadSHA, Status: r.Status, Conclusion: concl, Event: r.Event,
			RunAttempt: r.RunAttempt, CreatedAt: r.CreatedAt, URL: r.HTMLURL, Workflow: workflow}
		// Only an old queued run can be a ghost: read its job count (one call;
		// an error fails the whole read closed, like any other API error).
		if run.Status == "queued" && Clock().Sub(run.CreatedAt) >= GhostQueued {
			n, err := c.jobCount(ctx, run.ID)
			if err != nil {
				return nil, fmt.Errorf("deploy workflow %s run %d jobs: %w", workflow, run.ID, err)
			}
			run.JobsRead, run.Jobs = true, n
		}
		runs = append(runs, run)
	}
	return runs, nil
}

// jobCount is the number of jobs of a run, over every attempt.
func (c *Client) jobCount(ctx context.Context, runID int64) (int, error) {
	var out struct {
		TotalCount *int `json:"total_count"`
	}
	path := fmt.Sprintf("%s/actions/runs/%d/jobs?filter=all&per_page=1", c.repoPath(), runID)
	if err := c.do(ctx, http.MethodGet, path, "", nil, &out); err != nil {
		return 0, err
	}
	if out.TotalCount == nil {
		return 0, errors.New("no total_count in the jobs response")
	}
	return *out.TotalCount, nil
}

// Newer implements GitHub (compare sha...branch).
func (c *Client) Newer(ctx context.Context, sha string) ([]string, bool, bool, error) {
	var out struct {
		Status  string `json:"status"` // ahead | identical | behind | diverged
		AheadBy int    `json:"ahead_by"`
		Commits []struct {
			SHA string `json:"sha"`
		} `json:"commits"`
	}
	path := c.repoPath() + "/compare/" + url.PathEscape(sha) + "..." + url.PathEscape(c.Branch) + "?per_page=100"
	if err := c.do(ctx, http.MethodGet, path, "", nil, &out); err != nil {
		return nil, false, false, err
	}
	onBranch := out.Status == "ahead" || out.Status == "identical"
	newer := make([]string, 0, len(out.Commits))
	for _, cm := range out.Commits {
		newer = append(newer, cm.SHA)
	}
	return newer, onBranch, out.AheadBy > len(newer), nil
}

// maxStatusPages bounds how many pages of commit statuses DeployStatuses
// reads (GitHub keeps at most 1000 statuses per commit and context).
const maxStatusPages = 10

// DeployStatuses implements GitHub: the statuses with the lane's context on
// sha, newest first. It pages until it has seen a terminal entry (success,
// failure, error), which is all Check needs; running out of pages before
// that is an error (fail closed).
func (c *Client) DeployStatuses(ctx context.Context, sha string) ([]DeployStatus, error) {
	var res []DeployStatus
	for page := 1; page <= maxStatusPages; page++ {
		var out []struct {
			ID          int64     `json:"id"`
			State       string    `json:"state"`
			Description string    `json:"description"`
			Context     string    `json:"context"`
			UpdatedAt   time.Time `json:"updated_at"`
		}
		path := fmt.Sprintf("%s/commits/%s/statuses?per_page=100&page=%d", c.repoPath(), url.PathEscape(sha), page)
		if err := c.do(ctx, http.MethodGet, path, "", nil, &out); err != nil {
			return nil, err
		}
		// GitHub returns statuses in reverse chronological order.
		for _, s := range out {
			if s.Context != c.statusContext() {
				continue
			}
			res = append(res, DeployStatus{ID: s.ID, State: s.State, Description: s.Description, UpdatedAt: s.UpdatedAt})
			if s.State != "pending" {
				return res, nil
			}
		}
		if len(out) < 100 {
			return res, nil
		}
	}
	return nil, fmt.Errorf("more than %d statuses on %s; cannot read the ledger completely", maxStatusPages*100, Short(sha))
}

// SetDeployStatus implements GitHub. A target URL is sent only if it is https.
func (c *Client) SetDeployStatus(ctx context.Context, sha, state, description, targetURL string) error {
	payload := map[string]string{"state": state, "context": c.statusContext(), "description": truncate(description, 140)}
	if strings.HasPrefix(targetURL, "https://") {
		payload["target_url"] = targetURL
	}
	body, _ := json.Marshal(payload)
	return c.do(ctx, http.MethodPost, c.repoPath()+"/statuses/"+url.PathEscape(sha), "", body, nil)
}
