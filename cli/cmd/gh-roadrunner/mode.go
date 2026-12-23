// SPDX-License-Identifier: Apache-2.0

package main

// gh rr mode: the deploy-mode switch (POST /api/roadrunner/mode): one repo, or the whole
// fleet, between GitHub Actions ("gha": its deploy workflow enabled, Roadrunner's deploy off) and
// Roadrunner ("roadrunner": Roadrunner-first, GitHub Actions the automatic fallback).

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"net/url"
	"os"
	"sort"
	"strings"
	"time"
)

type modeFleet struct {
	Mode      string `json:"mode"`
	Reason    string `json:"reason"`
	UpdatedBy string `json:"updated_by"`
	UpdatedAt string `json:"updated_at"`
}

type modeProbe struct {
	Down      bool   `json:"down"`
	Detail    string `json:"detail"`
	CheckedAt string `json:"checked_at"`
	BadSince  string `json:"bad_since"`
}

type modeWorkflow struct {
	Workflow      string `json:"workflow"`
	BaselineState string `json:"baseline_state"`
	State         string `json:"state"`
}

type modeRepo struct {
	Repo           string         `json:"repo"`
	Setting        string         `json:"setting"`
	Mode           string         `json:"mode"`
	Why            string         `json:"why"`
	FallbackCause  string         `json:"fallback_cause"`
	FallbackSince  string         `json:"fallback_since"`
	Held           bool           `json:"held"`
	DrillUntil     string         `json:"drill_until"`
	DrillKind      string         `json:"drill_kind"`
	Eligible       *string        `json:"eligible"`
	UpdatedBy      string         `json:"updated_by"`
	UpdatedAt      string         `json:"updated_at"`
	Workflows      []modeWorkflow `json:"workflows"`
	Head           map[string]any `json:"head"`
	FallbackReason string         `json:"fallback_reason"`
}

type modeShow struct {
	Fleet  modeFleet `json:"fleet"`
	Health struct {
		Roadrunner modeProbe `json:"roadrunner"`
		Platform   modeProbe `json:"platform"`
	} `json:"health"`
	Failover struct {
		DownMinutes    float64 `json:"down_minutes"`
		ResumeMinutes  float64 `json:"resume_minutes"`
		PlatformProbed bool    `json:"platform_probed"`
		Active         bool    `json:"active"`
	} `json:"failover"`
	Counts map[string]int `json:"counts"`
	Repos  []modeRepo     `json:"repos"`
	Repo   *modeRepo      `json:"repo"`
	Actor  struct {
		ID    string `json:"id"`
		Admin bool   `json:"admin"`
	} `json:"actor"`
}

type modePlanItem struct {
	Repo   string `json:"repo"`
	Action string `json:"action"`
	Detail string `json:"detail"`
}

type modeChange struct {
	Scope    string         `json:"scope"`
	Mode     string         `json:"mode"`
	DryRun   bool           `json:"dry_run"`
	Changed  bool           `json:"changed"`
	Previous string         `json:"previous"`
	Plan     []modePlanItem `json:"plan"`
	Skipped  []modePlanItem `json:"skipped"`
	Warnings []string       `json:"warnings"`
	Fleet    modeFleet      `json:"fleet"`
	Actor    string         `json:"actor"`
}

const modePath = "/api/roadrunner/mode"

const modeUsage = `  gh rr mode [-R repo | --all]                       the fleet switch, health, a repo's (or every) deploy mode
  gh rr mode gha [-R repo | --all] -m REASON         GitHub Actions deploys (Roadrunner's deploy off)
  gh rr mode roadrunner [-R repo | --all] [-m ...]   Roadrunner deploys; GitHub Actions is the automatic fallback
  gh rr mode drill -R repo [--minutes 10] [--kind outage|deploy] -m REASON   failover drill (0 minutes ends it)
`

// mode is the entry point: run() hands it the parsed options (repo not resolved yet: --all needs none).
func (a *App) mode() int {
	sub := "show"
	if len(a.o.pos) > 0 {
		sub = strings.ToLower(a.o.pos[0])
	}
	switch sub {
	case "show", "status":
		return a.modeShow()
	case "gha", "github-actions", "actions":
		return a.modeSet("gha")
	case "roadrunner", "rr":
		return a.modeSet("roadrunner")
	case "drill":
		return a.modeDrill()
	}
	fmt.Fprintf(a.err, "gh rr mode: unknown subcommand %q\n\n%s", sub, modeUsage)
	return exitError
}

func (a *App) modeShow() int {
	q := url.Values{}
	if !a.o.all && a.repo != "" {
		q.Set("repo", a.repo)
	}
	var raw json.RawMessage
	if err := a.c.doPath("GET", modePath, q, nil, &raw); err != nil {
		return a.fail("mode", Target{}, err)
	}
	if a.o.json {
		fmt.Fprintln(a.out, string(raw))
		return exitOK
	}
	var m modeShow
	if err := json.Unmarshal(raw, &m); err != nil {
		fmt.Fprintf(a.err, "gh rr mode: unexpected answer: %v\n", err)
		return exitError
	}
	renderModeShow(a.out, &m, a.o.all)
	return exitOK
}

func when(s string) string {
	if s == "" {
		return ""
	}
	t, err := time.Parse(time.RFC3339Nano, s)
	if err != nil {
		return s
	}
	return t.Local().Format("2006-01-02 15:04 MST")
}

func renderModeShow(w io.Writer, m *modeShow, all bool) {
	f := m.Fleet
	line := "fleet: " + f.Mode
	if f.Mode == "gha" {
		line += " (every Roadrunner-first repo deploys with GitHub Actions; no auto-resume until `gh rr mode roadrunner --all`)"
	}
	fmt.Fprintln(w, line)
	if f.UpdatedBy != "" {
		fmt.Fprintf(w, "  set by %s %s: %s\n", f.UpdatedBy, when(f.UpdatedAt), f.Reason)
	}
	rr := "up"
	if m.Health.Roadrunner.Down {
		rr = "DOWN (automatic failover active)"
	} else if m.Health.Roadrunner.BadSince != "" {
		rr = "unhealthy since " + when(m.Health.Roadrunner.BadSince) + " (fails over after " +
			fmt.Sprintf("%g", m.Failover.DownMinutes) + " min)"
	}
	fmt.Fprintln(w, "roadrunner: "+withDetail(rr, m.Health.Roadrunner.Detail))
	if m.Failover.PlatformProbed {
		pf := "up"
		if m.Health.Platform.Down {
			pf = "DOWN (alert only: GitHub Actions deploys through it too)"
		}
		fmt.Fprintln(w, "deploy platform: "+withDetail(pf, m.Health.Platform.Detail))
	}
	fmt.Fprintf(w, "failover: after %g min unhealthy; back after %g min healthy\n",
		m.Failover.DownMinutes, m.Failover.ResumeMinutes)
	c := m.Counts
	fmt.Fprintf(w, "lanes: %d Roadrunner-first (%d on Roadrunner, %d on GitHub Actions, %d held) · %d switched to GitHub Actions-first\n",
		c["roadrunner_first"], c["on_roadrunner"], c["on_github_actions"], c["held"], c["gha_first"])
	if m.Repo != nil {
		fmt.Fprintln(w)
		renderModeRepo(w, m.Repo)
	}
	if all {
		fmt.Fprintln(w)
		repos := append([]modeRepo(nil), m.Repos...)
		sort.Slice(repos, func(i, j int) bool { return strings.ToLower(repos[i].Repo) < strings.ToLower(repos[j].Repo) })
		for _, r := range repos {
			extra := ""
			if r.Held {
				extra = " held"
			}
			if r.FallbackCause != "" && r.Mode == "github-actions" && r.Setting == "roadrunner_first" {
				extra += " (" + r.FallbackCause + ")"
			}
			fmt.Fprintf(w, "  %-14s %-17s %s%s\n", r.Mode, r.Setting, r.Repo, extra)
		}
	}
	if !m.Actor.Admin {
		fmt.Fprintf(w, "\n(%s may read; switching is for Roadrunner admins)\n", m.Actor.ID)
	}
}

// withDetail appends a detail in parentheses when there is one.
func withDetail(s, detail string) string {
	if detail == "" {
		return s
	}
	return s + " (" + detail + ")"
}

func renderModeRepo(w io.Writer, r *modeRepo) {
	fmt.Fprintf(w, "%s: %s (%s)\n  %s\n", r.Repo, r.Mode, r.Setting, r.Why)
	if r.UpdatedBy != "" {
		fmt.Fprintf(w, "  last change by %s %s\n", r.UpdatedBy, when(r.UpdatedAt))
	}
	if r.DrillUntil != "" {
		fmt.Fprintf(w, "  %s drill until %s\n", r.DrillKind, when(r.DrillUntil))
	}
	for _, wf := range r.Workflows {
		fmt.Fprintf(w, "  workflow %s: baseline %s, now %s\n", wf.Workflow, wf.BaselineState, wf.State)
	}
	if v, ok := r.Head["verdict"]; ok {
		fmt.Fprintf(w, "  HEAD %s: %v (%v)\n", short(fmt.Sprint(r.Head["sha"])), v, r.Head["detail"])
	}
	if r.Eligible != nil && *r.Eligible != "" && r.Setting != "roadrunner_first" {
		fmt.Fprintf(w, "  cannot be Roadrunner-first: %s\n", *r.Eligible)
	}
}

func (a *App) modeSet(mode string) int {
	reason := strings.TrimSpace(a.o.message)
	if mode == "gha" && len(reason) < 3 {
		fmt.Fprintln(a.err, "gh rr mode gha: say why with -m \"…\" (logged with your GitHub login)")
		return exitError
	}
	body := map[string]any{"mode": mode, "reason": reason}
	if a.o.all {
		body["scope"] = "all"
	} else {
		body["scope"] = "repo"
		body["repo"] = a.repo
	}
	if a.o.all && !a.o.dryRun {
		// Preview first, then an explicit confirmation (or --yes).
		var plan modeChange
		pre := copyMap(body)
		pre["dry_run"] = true
		if err := a.c.doPath("POST", modePath, nil, pre, &plan); err != nil {
			return a.fail("mode", Target{}, err)
		}
		renderModeChange(a.out, &plan)
		if !plan.Changed {
			fmt.Fprintf(a.out, "the fleet switch is already %s: nothing to do\n", mode)
			return exitOK
		}
		if !a.o.yes {
			if !a.confirm(fmt.Sprintf("Switch the WHOLE fleet to %s? Type 'all' to confirm: ", mode)) {
				fmt.Fprintln(a.err, "gh rr mode: not confirmed; nothing changed")
				return exitError
			}
		}
		body["confirm"] = true
	}
	if a.o.dryRun {
		body["dry_run"] = true
	}
	var out modeChange
	if err := a.c.doPath("POST", modePath, nil, body, &out); err != nil {
		return a.fail("mode", Target{}, err)
	}
	if a.o.json {
		b, _ := json.Marshal(out)
		fmt.Fprintln(a.out, string(b))
		return exitOK
	}
	if !(a.o.all && !a.o.dryRun) {
		renderModeChange(a.out, &out)
	}
	switch {
	case out.DryRun:
		fmt.Fprintln(a.out, "dry run: nothing changed")
	case !out.Changed:
		fmt.Fprintln(a.out, "already so: nothing changed")
	default:
		target := "-R " + a.repo
		if a.o.all {
			target = "--all"
		}
		fmt.Fprintf(a.out, "done (%s → %s, logged as %s); the watcher applies it within a minute; check: gh rr mode %s\n",
			out.Previous, out.Mode, out.Actor, target)
	}
	return exitOK
}

func copyMap(m map[string]any) map[string]any {
	out := make(map[string]any, len(m))
	for k, v := range m {
		out[k] = v
	}
	return out
}

// confirm reads one line from stdin; only "all" confirms. No terminal = no confirmation (use --yes).
var stdin io.Reader = os.Stdin

func (a *App) confirm(prompt string) bool {
	if f, ok := stdin.(*os.File); ok {
		if st, err := f.Stat(); err != nil || st.Mode()&os.ModeCharDevice == 0 {
			fmt.Fprintln(a.err, "gh rr mode: no terminal to confirm on; pass --yes to switch the whole fleet")
			return false
		}
	}
	fmt.Fprint(a.err, prompt)
	line, _ := bufio.NewReader(stdin).ReadString('\n')
	return strings.TrimSpace(strings.ToLower(line)) == "all"
}

func renderModeChange(w io.Writer, c *modeChange) {
	scope := "fleet"
	if c.Scope == "repo" && len(c.Plan) > 0 {
		scope = c.Plan[0].Repo
	}
	verb := "would switch"
	switch {
	case !c.Changed:
		verb = "unchanged"
	case !c.DryRun:
		verb = "switched"
	}
	fmt.Fprintf(w, "%s: %s → %s (%s)\n", scope, c.Previous, c.Mode, verb)
	counts := map[string]int{}
	for _, p := range c.Plan {
		counts[p.Action]++
	}
	if c.Scope == "all" {
		keys := make([]string, 0, len(counts))
		for k := range counts {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		parts := []string{}
		for _, k := range keys {
			parts = append(parts, fmt.Sprintf("%s %d", k, counts[k]))
		}
		fmt.Fprintf(w, "  %d lanes: %s\n", len(c.Plan), strings.Join(parts, ", "))
		for _, p := range c.Plan {
			if p.Action != "already" {
				fmt.Fprintf(w, "  %-12s %s\n", p.Action, p.Repo)
			}
		}
	} else {
		for _, p := range c.Plan {
			fmt.Fprintf(w, "  %s: %s\n", p.Action, p.Detail)
		}
	}
	for _, s := range c.Skipped {
		fmt.Fprintf(w, "  skipped      %s: %s\n", s.Repo, s.Detail)
	}
	for _, wn := range c.Warnings {
		fmt.Fprintf(w, "  warning: %s\n", wn)
	}
}

func (a *App) modeDrill() int {
	reason := strings.TrimSpace(a.o.message)
	if len(reason) < 3 {
		fmt.Fprintln(a.err, "gh rr mode drill: say why with -m \"…\"")
		return exitError
	}
	if a.o.all {
		fmt.Fprintln(a.err, "gh rr mode drill: one repo at a time (-R Owner/name)")
		return exitError
	}
	kind := a.o.kind
	if kind == "" {
		kind = "outage"
	}
	body := map[string]any{"repo": a.repo, "kind": kind, "minutes": a.o.minutes, "reason": reason}
	var r modeRepo
	if err := a.c.doPath("POST", modePath+"/drill", nil, body, &r); err != nil {
		return a.fail("mode", Target{}, err)
	}
	renderModeRepo(a.out, &r)
	return exitOK
}
