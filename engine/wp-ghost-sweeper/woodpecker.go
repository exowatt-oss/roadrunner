// SPDX-License-Identifier: Apache-2.0

package main

// Read-only views of the Woodpecker server: its queue (HTTP API), its process
// start time (Prometheus endpoint), its database and its step log files.

import (
	"bufio"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/lib/pq"
)

var httpClient = &http.Client{Timeout: 20 * time.Second}

// QueueIDs fetches GET /api/queue/info (admin) and returns every task id
// (= workflow id) the server's in-memory queue holds: running, pending and
// waiting_on_deps.
func QueueIDs(ctx context.Context, baseURL, token string) (map[int64]bool, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, strings.TrimRight(baseURL, "/")+"/api/queue/info", nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("queue info: %w", err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 32<<20))
	if err != nil {
		return nil, fmt.Errorf("queue info: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("queue info: HTTP %d", resp.StatusCode)
	}
	return ParseQueueIDs(body)
}

// ParseQueueIDs extracts the task ids of a /api/queue/info body. The three
// lists must all be present (null or an array): a body without them is not a
// queue snapshot and must never read as "nothing is queued".
func ParseQueueIDs(body []byte) (map[int64]bool, error) {
	var q map[string]json.RawMessage
	if err := json.Unmarshal(body, &q); err != nil {
		return nil, fmt.Errorf("queue info: %w", err)
	}
	ids := map[int64]bool{}
	for _, key := range []string{"running", "pending", "waiting_on_deps"} {
		raw, ok := q[key]
		if !ok {
			return nil, fmt.Errorf("queue info: no %q list", key)
		}
		var tasks []struct {
			ID string `json:"id"`
		}
		if err := json.Unmarshal(raw, &tasks); err != nil {
			return nil, fmt.Errorf("queue info %s: %w", key, err)
		}
		for _, t := range tasks {
			id, err := strconv.ParseInt(t.ID, 10, 64)
			if err != nil {
				return nil, fmt.Errorf("queue info %s: task id %q", key, t.ID)
			}
			ids[id] = true
		}
	}
	return ids, nil
}

// ServerStart reads process_start_time_seconds from the server's Prometheus
// endpoint (WOODPECKER_METRICS_SERVER_ADDR). 0 when unavailable.
func ServerStart(ctx context.Context, metricsURL string) (int64, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, metricsURL, nil)
	if err != nil {
		return 0, err
	}
	resp, err := httpClient.Do(req)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return 0, fmt.Errorf("metrics: HTTP %d", resp.StatusCode)
	}
	return ParseProcessStart(resp.Body)
}

func ParseProcessStart(r io.Reader) (int64, error) {
	sc := bufio.NewScanner(r)
	sc.Buffer(make([]byte, 1<<20), 1<<20)
	for sc.Scan() {
		f := strings.Fields(sc.Text())
		if len(f) == 2 && f[0] == "process_start_time_seconds" {
			v, err := strconv.ParseFloat(f[1], 64)
			if err != nil || v <= 0 || math.IsInf(v, 0) || math.IsNaN(v) {
				return 0, fmt.Errorf("metrics: bad process_start_time_seconds %q", f[1])
			}
			return int64(v), nil
		}
	}
	if err := sc.Err(); err != nil {
		return 0, err
	}
	return 0, errors.New("metrics: no process_start_time_seconds")
}

// LastLogWrite returns the newest mtime of the workflow's step log files
// (file log store: <dir>/<step id>.json, server/services/log/file). A missing
// file is a step that never logged; any other error makes the result unknown.
func LastLogWrite(dir string, steps []StepRow) (int64, error) {
	if dir == "" {
		return 0, errors.New("LOG_DIR not set")
	}
	if st, err := os.Stat(dir); err != nil || !st.IsDir() {
		return 0, fmt.Errorf("log dir %s unreadable", dir)
	}
	var newest int64
	for _, s := range steps {
		st, err := os.Stat(filepath.Join(dir, strconv.FormatInt(s.ID, 10)+".json"))
		if errors.Is(err, fs.ErrNotExist) {
			continue
		}
		if err != nil {
			return 0, fmt.Errorf("step %d log: %w", s.ID, err)
		}
		if m := st.ModTime().Unix(); m > newest {
			newest = m
		}
	}
	return newest, nil
}

// OpenDB opens the Woodpecker database with the server's own DSN. It works behind
// PgBouncer in transaction pooling mode (add binary_parameters=yes to the DSN): no
// session state is ever set.
func OpenDB(dsn string) (*sql.DB, error) {
	db, err := sql.Open("postgres", dsn)
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(2)
	db.SetMaxIdleConns(1)
	db.SetConnMaxLifetime(2 * time.Minute)
	return db, nil
}

const runningWorkflowsSQL = `
SELECT w.id, w.pipeline_id, w.pid, COALESCE(w.name,''), w.state, COALESCE(w.started,0), COALESCE(w.agent_id,0),
       p.number, COALESCE(p.status,''), COALESCE(p.finished,0), p.repo_id, COALESCE(p.commit,''), COALESCE(p.event,''),
       COALESCE(r.full_name,''), COALESCE(r.timeout,0),
       a.id IS NOT NULL, COALESCE(a.owner_id,0), COALESCE(a.org_id,0), COALESCE(a.name,'')
  FROM workflows w
  JOIN pipelines p ON p.id = w.pipeline_id
  JOIN repos r ON r.id = p.repo_id
  LEFT JOIN agents a ON a.id = w.agent_id
 WHERE w.state = 'running'
 ORDER BY w.started, w.id`

const stepsSQL = `
SELECT id, COALESCE(uuid,''), pipeline_id, COALESCE(ppid,0), COALESCE(name,''), COALESCE(state,''),
       COALESCE(failure,''), COALESCE(exit_code,0), COALESCE(started,0), COALESCE(finished,0), COALESCE(type,'')
  FROM steps
 WHERE pipeline_id = ANY($1)
 ORDER BY id`

// RunningWorkflows reads every workflow in state running with its steps, in one
// read-only transaction.
func RunningWorkflows(ctx context.Context, db *sql.DB) ([]WorkflowRow, error) {
	tx, err := db.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		return nil, err
	}
	defer tx.Rollback() //nolint:errcheck
	rows, err := tx.QueryContext(ctx, runningWorkflowsSQL)
	if err != nil {
		return nil, fmt.Errorf("running workflows: %w", err)
	}
	var out []WorkflowRow
	var pipelineIDs []int64
	seen := map[int64]bool{}
	for rows.Next() {
		var w WorkflowRow
		if err := rows.Scan(&w.ID, &w.PipelineID, &w.PID, &w.Name, &w.State, &w.Started, &w.AgentID,
			&w.PipelineNumber, &w.PipelineStatus, &w.PipelineFinished, &w.RepoID, &w.Commit, &w.Event,
			&w.RepoFullName, &w.RepoTimeoutMin,
			&w.AgentExists, &w.AgentOwnerID, &w.AgentOrgID, &w.AgentName); err != nil {
			rows.Close()
			return nil, err
		}
		out = append(out, w)
		if !seen[w.PipelineID] {
			seen[w.PipelineID] = true
			pipelineIDs = append(pipelineIDs, w.PipelineID)
		}
	}
	if err := rows.Close(); err != nil {
		return nil, err
	}
	if len(out) == 0 {
		return nil, tx.Commit()
	}
	srows, err := tx.QueryContext(ctx, stepsSQL, pq.Array(pipelineIDs))
	if err != nil {
		return nil, fmt.Errorf("steps: %w", err)
	}
	byKey := map[[2]int64][]StepRow{}
	for srows.Next() {
		var s StepRow
		if err := srows.Scan(&s.ID, &s.UUID, &s.PipelineID, &s.PPID, &s.Name, &s.State,
			&s.Failure, &s.ExitCode, &s.Started, &s.Finished, &s.Type); err != nil {
			srows.Close()
			return nil, err
		}
		k := [2]int64{s.PipelineID, s.PPID}
		byKey[k] = append(byKey[k], s)
	}
	if err := srows.Close(); err != nil {
		return nil, err
	}
	for i := range out {
		out[i].Steps = byKey[[2]int64{out[i].PipelineID, out[i].PID}]
	}
	return out, tx.Commit()
}

// WorkflowState re-reads one workflow's state and its running step count.
func WorkflowState(ctx context.Context, db *sql.DB, w WorkflowRow) (state string, runningSteps int, finished int64, err error) {
	err = db.QueryRowContext(ctx, `
SELECT w.state, COALESCE(w.finished,0),
       (SELECT count(*) FROM steps s WHERE s.pipeline_id = w.pipeline_id AND s.ppid = w.pid AND s.state = 'running')
  FROM workflows w WHERE w.id = $1`, w.ID).Scan(&state, &finished, &runningSteps)
	return state, runningSteps, finished, err
}

// TaskRows returns the ids present in the server's persisted queue (`tasks`).
func TaskRows(ctx context.Context, db *sql.DB) (map[int64]bool, error) {
	rows, err := db.QueryContext(ctx, `SELECT id FROM tasks`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[int64]bool{}
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return nil, err
		}
		if n, err := strconv.ParseInt(id, 10, 64); err == nil {
			out[n] = true
		}
	}
	return out, rows.Err()
}
