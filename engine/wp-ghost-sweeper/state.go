// SPDX-License-Identifier: Apache-2.0

package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strconv"
)

// State is persisted between runs (STATE_FILE): one Watch per running workflow
// that was absent from the queue in the last sample.
type State struct {
	Version int               `json:"version"`
	LastRun int64             `json:"last_run"`
	Watches map[string]*Watch `json:"watches"`
}

func NewState() *State { return &State{Version: 1, Watches: map[string]*Watch{}} }

// LoadState reads the state file; a missing file is an empty state. A corrupt
// file is an error (never silently reset: that would restart every confirmation).
func LoadState(path string) (*State, error) {
	b, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		return NewState(), nil
	}
	if err != nil {
		return nil, err
	}
	s := NewState()
	if err := json.Unmarshal(b, s); err != nil {
		return nil, fmt.Errorf("state %s: %w", path, err)
	}
	if s.Watches == nil {
		s.Watches = map[string]*Watch{}
	}
	return s, nil
}

func (s *State) Get(id int64) *Watch { return s.Watches[strconv.FormatInt(id, 10)] }

func (s *State) Set(id int64, w *Watch) {
	k := strconv.FormatInt(id, 10)
	if w == nil {
		delete(s.Watches, k)
		return
	}
	s.Watches[k] = w
}

// Retain drops every watch whose workflow is no longer running.
func (s *State) Retain(running map[int64]bool) {
	for k := range s.Watches {
		id, err := strconv.ParseInt(k, 10, 64)
		if err != nil || !running[id] {
			delete(s.Watches, k)
		}
	}
}

// Save writes the state atomically (temp file + rename in the same directory).
func (s *State) Save(path string) error {
	b, err := json.MarshalIndent(s, "", " ")
	if err != nil {
		return err
	}
	return writeAtomic(path, append(b, '\n'), 0o600)
}

func writeAtomic(path string, data []byte, mode os.FileMode) error {
	tmp, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+".*")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Chmod(mode); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), path)
}
