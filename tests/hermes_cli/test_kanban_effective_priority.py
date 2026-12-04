"""Differential tests: effective-priority propagation vs an independent oracle.

The oracle restates the propagation contract directly, without sharing code
with ``_propagate_effective_priorities``:

    E(t) = max(0, priority(t), stored_effective(t), E(c) for every OPEN child c
               linked to OPEN t)

``done``/``archived`` tasks neither contribute nor relay, and their stored
value is never rewritten. The scenarios mirror the raise-chain cases the
feature was designed against: linear chains, diamonds, fan-in/fan-out,
terminal boundaries in the middle of a chain, negatives, and repeated passes.
"""

from __future__ import annotations

import random
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

TERMINAL = ("done", "archived")


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _snapshot(conn):
    tasks = {
        r["id"]: (r["status"], int(r["priority"] or 0), int(r["effective_priority"]))
        for r in conn.execute("SELECT id, status, priority, effective_priority FROM tasks")
    }
    edges = [(r["parent_id"], r["child_id"]) for r in conn.execute(
        "SELECT parent_id, child_id FROM task_links"
    )]
    return tasks, edges


def _oracle(tasks, edges):
    """Naive fixed-point over the open subgraph; independent of the worklist."""
    expected = {
        tid: (eff if status in TERMINAL else max(0, prio, eff))
        for tid, (status, prio, eff) in tasks.items()
    }
    open_edges = [
        (p, c) for p, c in edges
        if tasks[p][0] not in TERMINAL and tasks[c][0] not in TERMINAL
    ]
    changed = True
    while changed:
        changed = False
        for parent, child in open_edges:
            if expected[child] > expected[parent]:
                expected[parent] = expected[child]
                changed = True
    return expected


def _effective(conn):
    return {
        r["id"]: int(r["effective_priority"])
        for r in conn.execute("SELECT id, effective_priority FROM tasks")
    }


def _assert_matches_oracle(conn):
    before = _snapshot(conn)
    expected = _oracle(*before)
    kb.recompute_ready(conn)
    actual = _effective(conn)
    assert actual == expected
    # Never lowered, never negative.
    for tid, (_, _, prior) in before[0].items():
        assert actual[tid] >= prior
        assert actual[tid] >= 0
    return actual


def _set_status(conn, task_id, status):
    conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))
    conn.commit()


def test_diamond_and_fan_in_take_max_of_all_open_paths(kanban_home):
    with kbc.connect() as conn:
        root = kb.create_task(conn, title="root", priority=5)
        left = kb.create_task(conn, title="left", priority=10, parents=[root])
        right = kb.create_task(conn, title="right", priority=3, parents=[root])
        join = kb.create_task(conn, title="join", priority=1, parents=[left, right])
        hot = kb.create_task(conn, title="hot", priority=70, parents=[right])

        actual = _assert_matches_oracle(conn)
        assert actual[root] == 70 and actual[right] == 70
        assert actual[left] == 10 and actual[join] == 1 and actual[hot] == 70


def test_terminal_middle_link_cuts_chain_and_keeps_own_value(kanban_home):
    with kbc.connect() as conn:
        top = kb.create_task(conn, title="top", priority=2)
        mid = kb.create_task(conn, title="mid", priority=4, parents=[top])
        leaf = kb.create_task(conn, title="leaf", priority=60, parents=[mid])
        _set_status(conn, mid, "archived")

        actual = _assert_matches_oracle(conn)
        assert actual[top] == 2  # path through archived mid is cut
        assert actual[mid] == 4  # terminal value untouched
        assert actual[leaf] == 60


def test_completion_does_not_lower_previously_inherited_value(kanban_home):
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="parent", priority=1)
        child = kb.create_task(conn, title="child", priority=88, parents=[parent])
        assert _assert_matches_oracle(conn)[parent] == 88

        _set_status(conn, child, "done")
        conn.execute("UPDATE tasks SET priority = 0 WHERE id = ?", (parent,))
        conn.commit()
        # High-water mark: the parent keeps 88 even with no open hot child left.
        assert _assert_matches_oracle(conn)[parent] == 88


def test_negative_priorities_clamp_to_zero_and_propagation_is_idempotent(kanban_home):
    with kbc.connect() as conn:
        a = kb.create_task(conn, title="a", priority=-50)
        b = kb.create_task(conn, title="b", priority=-1, parents=[a])
        first = _assert_matches_oracle(conn)
        assert first[a] == 0 and first[b] == 0
        assert kb._propagate_effective_priorities(conn) == 0
        assert _effective(conn) == first


@pytest.mark.parametrize("seed", range(12))
def test_random_dags_match_oracle_across_mutation_rounds(kanban_home, seed):
    rng = random.Random(seed)
    with kbc.connect() as conn:
        ids: list[str] = []
        for i in range(60):
            k = rng.randint(0, min(3, len(ids)))
            parents = rng.sample(ids, k)
            ids.append(kb.create_task(
                conn, title=f"t{i}", priority=rng.randint(-20, 200), parents=parents,
            ))
        for _ in range(4):
            for tid in rng.sample(ids, 6):
                _set_status(conn, tid, rng.choice(["done", "archived", "blocked"]))
            for tid in rng.sample(ids, 6):
                conn.execute(
                    "UPDATE tasks SET priority = ? WHERE id = ?",
                    (rng.randint(-20, 400), tid),
                )
            conn.commit()
            _assert_matches_oracle(conn)


def _bulk_insert(conn, n_tasks, edges):
    conn.executemany(
        "INSERT INTO tasks (id, title, status, priority, effective_priority, created_at) "
        "VALUES (?, ?, 'todo', ?, ?, 0)",
        [(f"p{i}", f"p{i}", i % 7, i % 7) for i in range(n_tasks)],
    )
    conn.executemany(
        "INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)", edges,
    )
    conn.commit()


def _timed_recompute(conn):
    start = time.monotonic()
    kb.recompute_ready(conn)
    return time.monotonic() - start


# Sized to keep the suite fast on a loaded runner. The first pass is dominated
# by one SQLite UPDATE per raised row (linear: ~2s per 2k raised rows measured
# on an I/O-bound host), so its bound is generous. The steady-state pass, with
# nothing to raise, is what every dispatcher tick pays and must stay cheap.
LARGE_N = 3_000


def test_large_deep_chain_propagates_in_bounded_time(kanban_home):
    n = LARGE_N
    with kbc.connect() as conn:
        _bulk_insert(conn, n, [(f"p{i}", f"p{i + 1}") for i in range(n - 1)])
        conn.execute("UPDATE tasks SET priority = 9999 WHERE id = ?", (f"p{n - 1}",))
        conn.commit()

        first = _timed_recompute(conn)
        assert set(_effective(conn).values()) == {9999}
        steady = _timed_recompute(conn)

        assert first < 60.0, f"deep chain first pass took {first:.2f}s"
        assert steady < 5.0, f"deep chain no-op pass took {steady:.2f}s"


def test_large_wide_dag_matches_oracle_in_bounded_time(kanban_home):
    rng = random.Random(7)
    n = LARGE_N
    edges = {
        (f"p{rng.randrange(0, i)}", f"p{i}")
        for i in range(1, n) for _ in range(3)
    }
    with kbc.connect() as conn:
        _bulk_insert(conn, n, sorted(edges))
        for i in rng.sample(range(n), 50):
            conn.execute("UPDATE tasks SET priority = ? WHERE id = ?", (1000 + i, f"p{i}"))
        conn.commit()
        expected = _oracle(*_snapshot(conn))

        first = _timed_recompute(conn)
        assert _effective(conn) == expected
        steady = _timed_recompute(conn)

        assert first < 60.0, f"wide DAG first pass took {first:.2f}s"
        assert steady < 5.0, f"wide DAG no-op pass took {steady:.2f}s"
