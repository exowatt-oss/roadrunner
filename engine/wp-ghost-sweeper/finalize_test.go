// SPDX-License-Identifier: Apache-2.0

package main

import (
	"context"
	"database/sql"
	"fmt"
	"math/rand"
	"net"
	"os"
	"strings"
	"sync"
	"testing"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"

	"go.woodpecker-ci.org/woodpecker/v3/rpc/proto"
)

// fakeServer records what a Woodpecker server would receive from this tool.
type fakeServer struct {
	proto.UnimplementedWoodpeckerServer
	proto.UnimplementedWoodpeckerAuthServer
	secret      string
	grpcVersion int32
	failUpdate  bool

	mu     sync.Mutex
	calls  []string
	authed []int64
	meta   []metadata.MD
}

func (s *fakeServer) Auth(_ context.Context, r *proto.AuthRequest) (*proto.AuthResponse, error) {
	if r.AgentToken != s.secret {
		return nil, status.Error(codes.Unauthenticated, "bad secret")
	}
	s.mu.Lock()
	s.authed = append(s.authed, r.AgentId)
	s.mu.Unlock()
	return &proto.AuthResponse{Status: "ok", AgentId: r.AgentId, AccessToken: fmt.Sprintf("jwt-%d", r.AgentId)}, nil
}

func (s *fakeServer) record(ctx context.Context, call string) {
	md, _ := metadata.FromIncomingContext(ctx)
	s.mu.Lock()
	defer s.mu.Unlock()
	s.calls = append(s.calls, call)
	s.meta = append(s.meta, md)
}

func (s *fakeServer) Version(ctx context.Context, _ *proto.Empty) (*proto.VersionResponse, error) {
	s.record(ctx, "version")
	return &proto.VersionResponse{GrpcVersion: s.grpcVersion, ServerVersion: "3.20.1"}, nil
}

func (s *fakeServer) Update(ctx context.Context, r *proto.UpdateRequest) (*proto.Empty, error) {
	s.record(ctx, fmt.Sprintf("update %s %s exited=%t canceled=%t exit=%d", r.Id, r.State.StepUuid, r.State.Exited, r.State.Canceled, r.State.ExitCode))
	if s.failUpdate {
		return nil, status.Error(codes.FailedPrecondition, "nope")
	}
	return &proto.Empty{}, nil
}

func (s *fakeServer) Done(ctx context.Context, r *proto.DoneRequest) (*proto.Empty, error) {
	s.record(ctx, fmt.Sprintf("done %s started=%d canceled=%t error=%s", r.Id, r.State.Started, r.State.Canceled, r.State.Error))
	return &proto.Empty{}, nil
}

func startFake(t *testing.T, s *fakeServer) string {
	t.Helper()
	lis, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	g := grpc.NewServer()
	proto.RegisterWoodpeckerServer(g, s)
	proto.RegisterWoodpeckerAuthServer(g, s)
	go g.Serve(lis) //nolint:errcheck
	t.Cleanup(g.Stop)
	return lis.Addr().String()
}

func TestRPCFinalizeOrderAndMetadata(t *testing.T) {
	s := &fakeServer{secret: "agent-secret", grpcVersion: proto.Version}
	f := &RPCFinalizer{Addr: startFake(t, s), Secret: "agent-secret"}
	defer f.Close()
	w := ghostRow()
	n, err := f.Finalize(context.Background(), w, t0)
	if err != nil || n != 1 {
		t.Fatalf("finalize: n=%d err=%v", n, err)
	}
	want := []string{
		"version",
		"update 28625 u-test-serial exited=true canceled=true exit=137",
		fmt.Sprintf("done 28625 started=%d canceled=true error=%s", w.Started, AgentLostMsg),
	}
	if strings.Join(s.calls, "\n") != strings.Join(want, "\n") {
		t.Fatalf("calls:\n%s\nwant:\n%s", strings.Join(s.calls, "\n"), strings.Join(want, "\n"))
	}
	if len(s.authed) != 1 || s.authed[0] != 1 {
		t.Fatalf("authenticated as %v, want the workflow's agent 1", s.authed)
	}
	for i, md := range s.meta {
		if got := md.Get("token"); len(got) != 1 || got[0] != "jwt-1" {
			t.Errorf("call %d token %v", i, got)
		}
		if got := md.Get("hostname"); len(got) != 1 || got[0] != Hostname {
			t.Errorf("call %d hostname %v", i, got)
		}
		if got := md.Get("proto-version"); len(got) != 1 || got[0] != fmt.Sprint(proto.Version) {
			t.Errorf("call %d proto-version %v", i, got)
		}
	}
	// A second workflow of the same agent reuses the connection (one Auth).
	w2 := ghostRow()
	w2.ID = 28626
	if _, err := f.Finalize(context.Background(), w2, t0); err != nil {
		t.Fatal(err)
	}
	if len(s.authed) != 1 {
		t.Fatalf("re-authenticated: %v", s.authed)
	}
}

func TestRPCFinalizeFailedUpdateSkipsDone(t *testing.T) {
	s := &fakeServer{secret: "x", grpcVersion: proto.Version, failUpdate: true}
	f := &RPCFinalizer{Addr: startFake(t, s), Secret: "x"}
	defer f.Close()
	if _, err := f.Finalize(context.Background(), ghostRow(), t0); err == nil {
		t.Fatal("expected an error")
	}
	for _, c := range s.calls {
		if strings.HasPrefix(c, "done") {
			t.Fatal("Done sent after a failed step update (Done would mark the step success)")
		}
	}
}

func TestRPCFinalizeRefusesOtherProtoVersion(t *testing.T) {
	s := &fakeServer{secret: "x", grpcVersion: proto.Version + 1}
	f := &RPCFinalizer{Addr: startFake(t, s), Secret: "x"}
	defer f.Close()
	if _, err := f.Finalize(context.Background(), ghostRow(), t0); err == nil || !strings.Contains(err.Error(), "proto") {
		t.Fatalf("expected a proto version error, got %v", err)
	}
	if len(s.calls) != 1 {
		t.Fatalf("calls after a version mismatch: %v", s.calls)
	}
}

func TestRPCFinalizeRefusesAgentMinusOne(t *testing.T) {
	f := &RPCFinalizer{Addr: "127.0.0.1:1", Secret: "x"}
	w := ghostRow()
	w.AgentID = -1 // Auth with -1 would create a new system agent
	if _, err := f.Finalize(context.Background(), w, t0); err == nil {
		t.Fatal("agent id -1 accepted")
	}
}

// TestFinalizeDB runs the fallback against a real PostgreSQL (native, never a
// container): WPGS_TEST_PG_DSN=postgres://.../wp_ghost_sweeper_test?sslmode=disable.
// It creates and drops its own schema.
func TestFinalizeDB(t *testing.T) {
	dsn := os.Getenv("WPGS_TEST_PG_DSN")
	if dsn == "" {
		t.Skip("WPGS_TEST_PG_DSN not set")
	}
	db, err := sql.Open("postgres", dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	db.SetMaxOpenConns(1) // one session: the search_path below sticks
	schema := fmt.Sprintf("wpgs_%d", rand.Int63())
	mustExec(t, db, "CREATE SCHEMA "+schema)
	defer mustExec(t, db, "DROP SCHEMA "+schema+" CASCADE")
	mustExec(t, db, "SET search_path TO "+schema)
	mustExec(t, db, `
CREATE TABLE pipelines (id bigint PRIMARY KEY, repo_id bigint, number bigint, status varchar(255), started bigint, finished bigint);
CREATE TABLE workflows (id bigint PRIMARY KEY, pipeline_id bigint, pid int, name varchar(255), state varchar(255), error text, started bigint, finished bigint, agent_id bigint);
CREATE TABLE steps (id bigint PRIMARY KEY, uuid varchar(255), pipeline_id bigint, pid int, ppid int, name varchar(255), state varchar(255), error text, failure varchar(255), exit_code int, started bigint, finished bigint, type varchar(255));
CREATE TABLE tasks (id varchar(255) PRIMARY KEY);
-- pipeline 1: running, only the ghost left; pipeline 2: killed already; pipeline 3: running with a live sibling
INSERT INTO pipelines VALUES (1, 9, 10, 'running', 100, 0), (2, 9, 11, 'killed', 100, 500), (3, 9, 12, 'running', 100, 0);
INSERT INTO workflows VALUES
 (11, 1, 1, 'ci', 'running', '', 100, 0, 37), (12, 1, 2, 'docs', 'success', '', 100, 200, 1),
 (21, 2, 1, 'ci', 'running', '', 100, 0, 37),
 (31, 3, 1, 'ci', 'running', '', 100, 0, 37), (32, 3, 2, 'deploy', 'running', '', 100, 0, 2);
INSERT INTO steps VALUES
 (111, 'a', 1, 2, 1, 'test', 'running', '', 'fail', 0, 101, 0, 'commands'),
 (112, 'b', 1, 3, 1, 'build', 'pending', '', 'fail', 0, 0, 0, 'commands'),
 (113, 'c', 1, 4, 1, 'clone', 'success', '', 'fail', 0, 100, 101, 'clone'),
 (121, 'd', 1, 5, 2, 'docs', 'success', '', 'fail', 0, 100, 200, 'commands'),
 (211, 'e', 2, 2, 1, 'test', 'running', '', 'fail', 0, 101, 0, 'commands'),
 (311, 'f', 3, 2, 1, 'test', 'running', '', 'fail', 0, 101, 0, 'commands'),
 (321, 'g', 3, 3, 2, 'ship', 'running', '', 'fail', 0, 101, 0, 'commands');
INSERT INTO tasks VALUES ('11'), ('32');`)

	ctx := context.Background()
	row := func(id, pipeline, pid int64) WorkflowRow {
		return WorkflowRow{ID: id, PipelineID: pipeline, PID: pid, State: "running", Started: 100, AgentID: 37}
	}
	n, pk, err := FinalizeDB(ctx, db, row(11, 1, 1), 1000)
	if err != nil || n != 2 || !pk {
		t.Fatalf("pipeline 1: steps=%d pipeline_killed=%t err=%v", n, pk, err)
	}
	expectRows(t, db, `SELECT id, state, finished, exit_code, error FROM steps WHERE pipeline_id = 1 ORDER BY id`,
		"111 killed 1000 137 "+AgentLostMsg, "112 killed 0 0 ", "113 success 101 0 ", "121 success 200 0 ")
	expectRows(t, db, `SELECT id, state, finished, error FROM workflows WHERE pipeline_id = 1 ORDER BY id`,
		"11 killed 1000 "+AgentLostMsg, "12 success 200 ")
	expectRows(t, db, `SELECT status, finished FROM pipelines WHERE id = 1`, "killed 1000")
	expectRows(t, db, `SELECT id FROM tasks ORDER BY id`, "32") // leftover row of 11 deleted, live 32 kept

	// Already-killed pipeline: the ghost is finished, the pipeline row is not touched.
	if _, pk, err := FinalizeDB(ctx, db, row(21, 2, 1), 1000); err != nil || pk {
		t.Fatalf("pipeline 2: pipeline_killed=%t err=%v", pk, err)
	}
	expectRows(t, db, `SELECT status, finished FROM pipelines WHERE id = 2`, "killed 500")

	// A live sibling keeps the pipeline running, and its steps are untouched.
	if _, pk, err := FinalizeDB(ctx, db, row(31, 3, 1), 1000); err != nil || pk {
		t.Fatalf("pipeline 3: pipeline_killed=%t err=%v", pk, err)
	}
	expectRows(t, db, `SELECT status FROM pipelines WHERE id = 3`, "running")
	expectRows(t, db, `SELECT id, state FROM steps WHERE pipeline_id = 3 ORDER BY id`, "311 killed", "321 running")

	// A workflow that is no longer running is left alone.
	if _, _, err := FinalizeDB(ctx, db, row(11, 1, 1), 2000); err != ErrChanged {
		t.Fatalf("second finalize: %v", err)
	}
	expectRows(t, db, `SELECT finished FROM workflows WHERE id = 11`, "1000")
}

func mustExec(t *testing.T, db *sql.DB, q string) {
	t.Helper()
	if _, err := db.Exec(q); err != nil {
		t.Fatalf("%s: %v", q, err)
	}
}

func expectRows(t *testing.T, db *sql.DB, q string, want ...string) {
	t.Helper()
	rows, err := db.Query(q)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	cols, _ := rows.Columns()
	var got []string
	for rows.Next() {
		vals := make([]sql.NullString, len(cols))
		ptrs := make([]any, len(cols))
		for i := range vals {
			ptrs[i] = &vals[i]
		}
		if err := rows.Scan(ptrs...); err != nil {
			t.Fatal(err)
		}
		parts := make([]string, len(vals))
		for i, v := range vals {
			parts[i] = v.String
		}
		got = append(got, strings.Join(parts, " "))
	}
	if strings.Join(got, "|") != strings.Join(want, "|") {
		t.Fatalf("%s\n got: %q\nwant: %q", q, got, want)
	}
}
