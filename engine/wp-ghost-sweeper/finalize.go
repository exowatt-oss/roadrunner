// SPDX-License-Identifier: Apache-2.0

package main

// Finalizing a ghost.
//
// gRPC path (preferred): act as the workflow's own system agent through
// Woodpecker's agent RPC client (go.woodpecker-ci.org/woodpecker/v3/agent/rpc).
// Auth with the global agent secret and the workflow's agent_id, then Update
// every still-running step (exited, canceled) and finally Done(canceled). The
// server runs its own finish logic: steps and workflow killed, pipeline status
// recalculated, the forge (GitHub) commit status updated, log streams closed,
// dependent workflows released.
//
// DB path (fallback, only when the agent row is gone or not a system agent):
// the same end state in one transaction. No forge status, no pubsub event.

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"strconv"
	"sync"
	"time"

	"google.golang.org/grpc/metadata"

	agentrpc "go.woodpecker-ci.org/woodpecker/v3/agent/rpc"
	"go.woodpecker-ci.org/woodpecker/v3/rpc"
)

// Hostname is sent as gRPC metadata so the server's logs name this tool.
const Hostname = "ghost-sweeper"

// RPCFinalizer holds one authenticated agent connection per agent id.
type RPCFinalizer struct {
	Addr   string
	Secret string

	mu    sync.Mutex
	peers map[int64]*rpcPeer
}

type rpcPeer struct {
	conn   *agentrpc.AgentConn
	client rpc.Peer
	cancel context.CancelFunc
}

func (f *RPCFinalizer) peer(ctx context.Context, agentID int64) (*rpcPeer, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if p := f.peers[agentID]; p != nil {
		return p, nil
	}
	if agentID <= 0 {
		// -1 would make the server CREATE a new system agent (auth_server.go).
		return nil, fmt.Errorf("refusing to authenticate as agent id %d", agentID)
	}
	pctx, cancel := context.WithCancel(context.Background())
	conn, err := agentrpc.Dial(pctx, agentrpc.DialConfig{
		ServerAddr:       f.Addr,
		AgentToken:       f.Secret,
		AgentID:          agentID,
		KeepaliveTimeout: 20 * time.Second,
		AuthRefreshEvery: 30 * time.Minute,
	})
	if err != nil {
		cancel()
		return nil, fmt.Errorf("auth as agent %d: %w", agentID, err)
	}
	if conn.AgentID != agentID {
		conn.Close()
		cancel()
		return nil, fmt.Errorf("server authenticated agent %d, wanted %d", conn.AgentID, agentID)
	}
	client := agentrpc.NewGrpcClient(pctx, conn.MainConn, agentrpc.SetConnectionRetryTimeout(30*time.Second))
	p := &rpcPeer{conn: conn, client: client, cancel: cancel}
	vctx, vcancel := context.WithTimeout(rpcMeta(ctx), 15*time.Second)
	defer vcancel()
	v, err := client.Version(vctx)
	if err != nil {
		p.close()
		return nil, fmt.Errorf("version: %w", err)
	}
	if v.GrpcVersion != agentrpc.ClientGrpcVersion {
		p.close()
		return nil, fmt.Errorf("server %s speaks gRPC proto %d, this build %d", v.ServerVersion, v.GrpcVersion, agentrpc.ClientGrpcVersion)
	}
	if f.peers == nil {
		f.peers = map[int64]*rpcPeer{}
	}
	f.peers[agentID] = p
	return p, nil
}

func (p *rpcPeer) close() {
	p.conn.Close()
	p.cancel()
}

// Close closes every agent connection.
func (f *RPCFinalizer) Close() {
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, p := range f.peers {
		p.close()
	}
	f.peers = nil
}

// rpcMeta is the outgoing metadata a real agent sends (cmd/agent/core/agent.go).
func rpcMeta(ctx context.Context) context.Context {
	return metadata.NewOutgoingContext(ctx, metadata.Pairs(
		"hostname", Hostname,
		"proto-version", strconv.Itoa(int(agentrpc.ClientGrpcVersion)),
	))
}

// Finalize kills the workflow's running steps, then reports it done (canceled),
// both as finished at `finished` (FinishTime). It returns how many step updates
// were sent. A failed step update aborts before Done (Done would otherwise mark
// the step success).
func (f *RPCFinalizer) Finalize(ctx context.Context, w WorkflowRow, finished int64) (int, error) {
	updates, err := PlanStepUpdates(w, finished)
	if err != nil {
		return 0, err
	}
	p, err := f.peer(ctx, w.AgentID)
	if err != nil {
		return 0, err
	}
	id := strconv.FormatInt(w.ID, 10)
	for i, st := range updates {
		cctx, cancel := context.WithTimeout(rpcMeta(ctx), 45*time.Second)
		err := p.client.Update(cctx, id, st)
		cancel()
		if err != nil {
			return i, fmt.Errorf("update step %s: %w", st.StepUUID, err)
		}
	}
	cctx, cancel := context.WithTimeout(rpcMeta(ctx), 60*time.Second)
	defer cancel()
	if err := p.client.Done(cctx, id, DoneState(w, finished)); err != nil {
		return len(updates), fmt.Errorf("done: %w", err)
	}
	return len(updates), nil
}

// ErrChanged means the database row no longer matched what was classified.
var ErrChanged = errors.New("workflow changed since it was classified")

// FinalizeDB is the fallback: the server's finish logic reproduced in one
// transaction. Every statement is guarded by the state it expects, so a
// workflow that moved on in the meantime is left alone (ErrChanged).
//   - running steps   -> killed, finished, exit 137, error = AgentLostMsg
//   - pending steps   -> killed (as Done's completeChildrenIfParentCompleted)
//   - the workflow    -> killed, finished, error = AgentLostMsg
//   - its pipeline    -> killed, finished, only if it is still running /
//     pending and no workflow of it is live any more
//   - a leftover persisted queue row (`tasks`) for the workflow is deleted.
//
// `finished` is FinishTime's value.
func FinalizeDB(ctx context.Context, db *sql.DB, w WorkflowRow, finished int64) (steps int, pipelineKilled bool, err error) {
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return 0, false, err
	}
	defer tx.Rollback() //nolint:errcheck

	res, err := tx.ExecContext(ctx, `
UPDATE workflows SET state = 'killed', finished = $2, error = $3
 WHERE id = $1 AND state = 'running' AND pipeline_id = $4 AND pid = $5`,
		w.ID, finished, AgentLostMsg, w.PipelineID, w.PID)
	if err != nil {
		return 0, false, fmt.Errorf("workflow: %w", err)
	}
	if n, _ := res.RowsAffected(); n != 1 {
		return 0, false, ErrChanged
	}
	res, err = tx.ExecContext(ctx, `
UPDATE steps SET state = 'killed', finished = $3, exit_code = 137, error = $4
 WHERE pipeline_id = $1 AND ppid = $2 AND state = 'running'`,
		w.PipelineID, w.PID, finished, AgentLostMsg)
	if err != nil {
		return 0, false, fmt.Errorf("running steps: %w", err)
	}
	n1, _ := res.RowsAffected()
	res, err = tx.ExecContext(ctx, `
UPDATE steps SET state = 'killed'
 WHERE pipeline_id = $1 AND ppid = $2 AND state = 'pending'`,
		w.PipelineID, w.PID)
	if err != nil {
		return 0, false, fmt.Errorf("pending steps: %w", err)
	}
	n2, _ := res.RowsAffected()
	res, err = tx.ExecContext(ctx, `
UPDATE pipelines SET status = 'killed', finished = $2
 WHERE id = $1 AND status IN ('running', 'pending')
   AND NOT EXISTS (SELECT 1 FROM workflows WHERE pipeline_id = $1 AND state IN ('running', 'pending', 'created'))`,
		w.PipelineID, finished)
	if err != nil {
		return 0, false, fmt.Errorf("pipeline: %w", err)
	}
	np, _ := res.RowsAffected()
	if _, err := tx.ExecContext(ctx, `DELETE FROM tasks WHERE id = $1`, strconv.FormatInt(w.ID, 10)); err != nil {
		return 0, false, fmt.Errorf("task row: %w", err)
	}
	if err := tx.Commit(); err != nil {
		return 0, false, err
	}
	return int(n1 + n2), np == 1, nil
}
