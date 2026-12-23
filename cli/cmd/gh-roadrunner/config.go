// SPDX-License-Identifier: Apache-2.0

package main

import (
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"path/filepath"
	"strings"
)

// errNoAPI is returned when no Roadrunner API is configured. There is no
// built-in default: every Roadrunner install has its own host.
var errNoAPI = errors.New("no Roadrunner API configured: set ROADRUNNER_API=https://your-roadrunner-host or run: gh rr config set-api <url>")

// apiEnvVars are read in order; the first non-empty one wins.
var apiEnvVars = []string{"ROADRUNNER_API", "GH_RR_API"}

// configFile is ~/.config/roadrunner/api, or $XDG_CONFIG_HOME/roadrunner/api.
func configFile() (string, error) {
	dir := os.Getenv("XDG_CONFIG_HOME")
	if dir == "" {
		home, err := os.UserHomeDir()
		if err != nil {
			return "", fmt.Errorf("cannot find the home directory: %w", err)
		}
		dir = filepath.Join(home, ".config")
	}
	return filepath.Join(dir, "roadrunner", "api"), nil
}

// resolveAPI returns the Roadrunner API base URL and where it came from.
func resolveAPI() (base, source string, err error) {
	for _, k := range apiEnvVars {
		if v := strings.TrimSpace(os.Getenv(k)); v != "" {
			base, err := normalizeAPI(v)
			if err != nil {
				return "", "", fmt.Errorf("$%s: %w", k, err)
			}
			return base, "$" + k, nil
		}
	}
	path, err := configFile()
	if err != nil {
		return "", "", err
	}
	b, err := os.ReadFile(path)
	switch {
	case errors.Is(err, os.ErrNotExist):
		return "", "", errNoAPI
	case err != nil:
		return "", "", fmt.Errorf("read %s: %w", path, err)
	}
	v := strings.TrimSpace(string(b))
	if v == "" {
		return "", "", errNoAPI
	}
	base, err = normalizeAPI(v)
	if err != nil {
		return "", "", fmt.Errorf("%s: %w", path, err)
	}
	return base, path, nil
}

// normalizeAPI checks that v is an http(s) URL with a host and drops a
// trailing slash.
func normalizeAPI(v string) (string, error) {
	v = strings.TrimRight(strings.TrimSpace(v), "/")
	u, err := url.Parse(v)
	if err != nil || (u.Scheme != "https" && u.Scheme != "http") || u.Host == "" {
		return "", fmt.Errorf("%q is not an http(s) URL like https://your-roadrunner-host", v)
	}
	if u.RawQuery != "" || u.Fragment != "" {
		return "", fmt.Errorf("%q: the API URL takes no query or fragment", v)
	}
	return v, nil
}

// runConfig: `gh rr config` shows the API in use; `gh rr config set-api <url>`
// saves one to the config file.
func runConfig(o *opts, stdout, stderr io.Writer) int {
	sub := ""
	if len(o.pos) > 0 {
		sub = o.pos[0]
	}
	switch sub {
	case "", "show", "get":
		if len(o.pos) > 1 {
			fmt.Fprintln(stderr, "gh rr config: usage: gh rr config [set-api <url>]")
			return exitError
		}
		path, _ := configFile()
		base, source, err := resolveAPI()
		if err != nil {
			fmt.Fprintf(stderr, "gh rr config: %v\n", err)
			return exitError
		}
		fmt.Fprintf(stdout, "api: %s\nsource: %s\nconfig file: %s\n", base, source, path)
		return exitOK
	case "set-api":
		if len(o.pos) != 2 {
			fmt.Fprintln(stderr, "gh rr config set-api: usage: gh rr config set-api https://your-roadrunner-host")
			return exitError
		}
		base, err := normalizeAPI(o.pos[1])
		if err != nil {
			fmt.Fprintf(stderr, "gh rr config set-api: %v\n", err)
			return exitError
		}
		path, err := configFile()
		if err != nil {
			fmt.Fprintf(stderr, "gh rr config set-api: %v\n", err)
			return exitError
		}
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			fmt.Fprintf(stderr, "gh rr config set-api: %v\n", err)
			return exitError
		}
		if err := os.WriteFile(path, []byte(base+"\n"), 0o644); err != nil {
			fmt.Fprintf(stderr, "gh rr config set-api: %v\n", err)
			return exitError
		}
		fmt.Fprintf(stdout, "saved %s to %s\n", base, path)
		for _, k := range apiEnvVars {
			if v := strings.TrimSpace(os.Getenv(k)); v != "" {
				fmt.Fprintf(stdout, "note: $%s=%s is set and takes precedence\n", k, v)
				break
			}
		}
		return exitOK
	default:
		fmt.Fprintf(stderr, "gh rr config: unknown subcommand %q (want set-api, or nothing to show the config)\n", sub)
		return exitError
	}
}
