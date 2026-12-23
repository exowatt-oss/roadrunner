// SPDX-License-Identifier: Apache-2.0

package main

import (
	"fmt"
	"io"
	"regexp"
	"strings"
)

var ansiRe = regexp.MustCompile(`\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][0-9A-Za-z]|\r`)

func stripANSI(s string) string { return ansiRe.ReplaceAllString(s, "") }

func icon(state string) string {
	switch state {
	case "success":
		return "✓"
	case "failure", "error", "killed", "declined":
		return "✗"
	case "running":
		return "●"
	case "pending", "blocked":
		return "○"
	case "skipped":
		return "-"
	}
	return "?"
}

func dur(d *float64) string {
	if d == nil {
		return ""
	}
	s := int(*d + 0.5)
	switch {
	case s < 60:
		return fmt.Sprintf("%ds", s)
	case s < 3600:
		return fmt.Sprintf("%dm%02ds", s/60, s%60)
	}
	return fmt.Sprintf("%dh%02dm", s/3600, (s%3600)/60)
}

func failedState(s string) bool {
	switch s {
	case "failure", "error", "killed", "declined":
		return true
	}
	return false
}

// firstFailed: "workflow/step" of the first failed step of a pipeline, or "".
func firstFailed(p Pipeline) string {
	for _, w := range p.Workflows {
		for _, s := range w.Steps {
			if failedState(s.State) {
				return w.Name + "/" + s.Name
			}
		}
	}
	return ""
}

func header(s *Status) string {
	t := s.Target
	var what string
	switch t.Kind {
	case "pr":
		what = fmt.Sprintf("PR #%s", t.Ref)
		if t.PR != nil {
			what = fmt.Sprintf("PR #%d %q (%s)", t.PR.Number, t.PR.Title, t.PR.State)
		}
	case "branch":
		what = "branch " + t.Ref
	default:
		what = "commit"
	}
	return fmt.Sprintf("%s @ %s: %s", s.Repo, short(t.SHA), what)
}

func renderStatus(w io.Writer, s *Status, all bool, repoFlag string) {
	fmt.Fprintln(w, header(s))
	if s.Mode != "" {
		fmt.Fprintln(w, "mode: "+withDetail(s.Mode, s.ModeNote))
	}
	if len(s.Pipelines) == 0 {
		fmt.Fprintf(w, "\n○ none: no Roadrunner pipeline for %s yet (just pushed? `gh rr watch` waits for it)\n", short(s.Target.SHA))
		fmt.Fprintf(w, "  %s\n", s.Links.Console)
		return
	}
	fmt.Fprintf(w, "\n%s %s\n", icon(s.State), strings.ToUpper(s.State))
	shown := s.Pipelines
	if !all && len(shown) > 1 {
		shown = shown[:1]
	}
	for i, p := range shown {
		renderPipeline(w, p)
		if i < len(shown)-1 {
			fmt.Fprintln(w)
		}
	}
	if !all && len(s.Pipelines) > 1 {
		var older []string
		for _, p := range s.Pipelines[1:] {
			older = append(older, fmt.Sprintf("#%d %s", p.Number, p.Status))
		}
		fmt.Fprintf(w, "\nolder pipelines for this commit: %s (--all to show)\n", strings.Join(older, ", "))
	}
	if s.Deploy != nil {
		fmt.Fprintf(w, "\ndeploy status (%s): %s\n", s.Deploy.Context, withDetail(s.Deploy.State, s.Deploy.Description))
	}
	if p := s.Pipelines[0]; failedState(p.Status) {
		if f := firstFailed(p); f != "" {
			r := ""
			if repoFlag != "" {
				r = " -R " + repoFlag
			}
			fmt.Fprintf(w, "\nnext: gh rr logs %s -p %d%s   (tail of the failing step)\n", f, p.Number, r)
		}
	}
}

func renderPipeline(w io.Writer, p Pipeline) {
	what := p.Event
	if p.PRNumber != nil {
		what = fmt.Sprintf("pull_request #%d", *p.PRNumber)
	} else if p.Branch != "" {
		what += " " + p.Branch
	}
	rerun := ""
	if p.Parent != nil {
		rerun = fmt.Sprintf(", rerun of #%d", *p.Parent)
	}
	fmt.Fprintf(w, "pipeline #%d  %s  %s%s  %s\n", p.Number, p.Status, what, rerun, dur(p.Duration))
	if p.Message != "" {
		fmt.Fprintf(w, "  %q\n", truncate(p.Message, 100))
	}
	fmt.Fprintf(w, "  %s\n", p.ConsoleURL)
	for _, e := range p.Errors {
		fmt.Fprintf(w, "  error: %s\n", e)
	}
	width := 0
	for _, wf := range p.Workflows {
		for _, s := range wf.Steps {
			if len(s.Name) > width {
				width = len(s.Name)
			}
		}
	}
	for _, wf := range p.Workflows {
		fmt.Fprintf(w, "  %s %-*s %-8s %s\n", icon(wf.State), width+2, wf.Name, wf.State, dur(wf.Duration))
		for _, s := range wf.Steps {
			extra := ""
			if s.ExitCode != nil && *s.ExitCode != 0 {
				extra = fmt.Sprintf("  exit %d", *s.ExitCode)
			}
			if s.Error != "" {
				extra += "  " + truncate(s.Error, 120)
			}
			fmt.Fprintf(w, "      %s %-*s %-8s %s%s\n", icon(s.State), width, s.Name, s.State, dur(s.Duration), extra)
		}
		if wf.Error != "" {
			fmt.Fprintf(w, "      error: %s\n", truncate(wf.Error, 200))
		}
	}
}

// progressLine: one compact line for `watch`.
func progressLine(s *Status, elapsed string) string {
	if len(s.Pipelines) == 0 {
		return fmt.Sprintf("[%s] %s @ %s: waiting for a Roadrunner pipeline…", elapsed, s.Repo, short(s.Target.SHA))
	}
	p := s.Pipelines[0]
	var parts []string
	for _, wf := range p.Workflows {
		done, total, cur := 0, 0, ""
		for _, st := range wf.Steps {
			total++
			switch {
			case st.State == "success" || st.State == "skipped":
				done++
			case st.State == "running" && cur == "":
				cur = st.Name
			case failedState(st.State) && cur == "":
				cur = st.Name + " ✗"
			}
		}
		part := fmt.Sprintf("%s %s %d/%d", wf.Name, wf.State, done, total)
		if cur != "" && wf.State != "success" {
			part += " (" + cur + ")"
		}
		parts = append(parts, part)
	}
	return fmt.Sprintf("[%s] %s #%d %s: %s", elapsed, icon(s.State), p.Number, s.State, strings.Join(parts, " | "))
}

func truncate(s string, n int) string {
	s = strings.ReplaceAll(strings.TrimSpace(s), "\n", " ")
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n-1]) + "…"
}
