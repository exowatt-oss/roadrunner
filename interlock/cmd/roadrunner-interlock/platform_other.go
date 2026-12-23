// SPDX-License-Identifier: Apache-2.0

//go:build !unix

package main

import (
	"errors"
	"os"
	"os/exec"
)

// tryLock has no portable implementation here: hold a lock around the call
// yourself and pass --lock-held.
func tryLock(*os.File) (bool, error) {
	return false, errors.New("file locks are not supported on this platform; hold a lock yourself and pass --lock-held")
}

func unlock(*os.File) error { return nil }

func gracefulCancel(*exec.Cmd) {}
