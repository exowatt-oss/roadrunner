// SPDX-License-Identifier: Apache-2.0

package main

import (
	"errors"
	"os"
	"os/exec"
	"regexp"
	"strconv"
	"strings"
)

var (
	shaRe   = regexp.MustCompile(`^[0-9a-fA-F]{7,40}$`)
	prRe    = regexp.MustCompile(`^#?([0-9]{1,6})$`)
	remotes = []*regexp.Regexp{
		regexp.MustCompile(`^git@github\.com:([^/]+/[^/]+?)(\.git)?/?$`),
		regexp.MustCompile(`^(?:https|ssh|git)://(?:[^@/]+@)?github\.com(?::\d+)?/([^/]+/[^/]+?)(\.git)?/?$`),
	}
)

// parseRef: "#123"/"123" → PR, 7-40 hex → commit, anything else → branch.
// (All-digit strings of 7+ characters are treated as a commit.)
func parseRef(s string) Target {
	s = strings.TrimSpace(s)
	if s == "" {
		return Target{}
	}
	if m := prRe.FindStringSubmatch(s); m != nil && (strings.HasPrefix(s, "#") || len(s) < 7) {
		n, _ := strconv.Atoi(m[1])
		return Target{PR: n}
	}
	if shaRe.MatchString(s) {
		return Target{SHA: strings.ToLower(s)}
	}
	return Target{Branch: s}
}

func repoFromRemoteURL(u string) string {
	u = strings.TrimSpace(u)
	for _, re := range remotes {
		if m := re.FindStringSubmatch(u); m != nil {
			return m[1]
		}
	}
	return ""
}

func git(args ...string) (string, error) {
	out, err := exec.Command("git", args...).Output()
	return strings.TrimSpace(string(out)), err
}

// currentRepo: -R flag, then GH_REPO, then the checkout's origin (or upstream) GitHub remote.
func currentRepo(flag string) (string, error) {
	if flag != "" {
		return strings.TrimSuffix(strings.TrimPrefix(flag, "https://github.com/"), ".git"), nil
	}
	if v := os.Getenv("GH_REPO"); v != "" {
		return v, nil
	}
	for _, r := range []string{"origin", "upstream"} {
		if u, err := git("remote", "get-url", r); err == nil {
			if repo := repoFromRemoteURL(u); repo != "" {
				return repo, nil
			}
		}
	}
	out, err := git("remote", "-v")
	if err == nil {
		for _, line := range strings.Split(out, "\n") {
			f := strings.Fields(line)
			if len(f) >= 2 {
				if repo := repoFromRemoteURL(f[1]); repo != "" {
					return repo, nil
				}
			}
		}
	}
	return "", errors.New("not in a GitHub checkout: pass -R Owner/name")
}

// defaultTarget: the checkout's HEAD commit (what you just pushed); without a checkout
// (or with -R for another repo) the server's default: the default branch's HEAD.
func defaultTarget(repoFlag string) Target {
	if repoFlag != "" {
		return Target{}
	}
	if sha, err := git("rev-parse", "HEAD"); err == nil && shaRe.MatchString(sha) {
		return Target{SHA: sha}
	}
	return Target{}
}

func (t Target) String() string {
	switch {
	case t.PR > 0:
		return "PR #" + strconv.Itoa(t.PR)
	case t.SHA != "":
		return short(t.SHA)
	case t.Branch != "":
		return t.Branch
	}
	return "default branch"
}

func short(sha string) string {
	if len(sha) > 7 {
		return sha[:7]
	}
	return sha
}
