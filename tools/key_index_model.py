"""Exhaustive interleaving check of the key index ownership rules.

One cache key is modelled as three things: the file on disk, the cache node
that NGINX keeps for it, and the entry of the key index. Purges (indexed,
exact, Vary walk), stores, the cache manager, reconciliation passes and index
rebuilds run as small step programs, and every interleaving of them is
explored, with a budget of failed unlinks and killed purge workers.

A key is lost when an entry is removed while the file is on disk and the index
is not being emptied. Rule sets:

  f1ce216   the code of that commit: an indexed purge marks entries when it
            collects a batch, exact and Vary purges just before the cache lock
  take      a purge takes the entry and clears the cache node in one step
  final     take, a build owns files that the node does not account for,
            reconciliation releases an entry once its node does, and an exact
            purge takes an owned entry that no node tells of and deletes
            its file
  restore   final, and a purge restores the node after a failed unlink

Usage: key_index_model.py [--traces] [rule set ...]    (default: final)
Exits 1 if a checked rule set loses a key.

State: G = (file, node, counted, entry, idx, gen, faults)
  node  = None | (exists, count, deleting)
  entry = None | owner   (0 = unowned, >0 = token of the purge that holds it)
  idx   = 'READY' | 'RESET' | 'BUILDING'

Assumed away, because NGINX itself does it with no purge involved: a store
that completes inside the cache manager's deletion of the same file, and a
cache manager whose unlink fails.
"""
import sys
from collections import deque

def evicted(node):
    return node is None or (not node[0] and node[1] == 0)

def accounted(node):
    return node is not None and node[0] and not node[2]

def free_if_unused(node):
    return None if (node is not None and not node[0] and node[1] == 0 and not node[2]) else node

def clear(node, counted):
    """cache_node_clear: returns (node, counted, proceed)"""
    if node is None:
        return node, counted, True
    ex, cnt, dl = node
    if dl:
        return (0, cnt, dl), counted, False
    return (0, cnt, dl), (False if ex else counted), True

def records(idx):
    return idx != 'RESET'

BAD = []

def drop_entry(g, who):
    f, node, counted, entry, idx, gen, faults = g
    bad = f and who != 'reset'
    return (f, node, counted, None, idx, gen, faults), bad

def unlink(g, tok_failed_allowed=True):
    """returns list of (g, result) with result in ok/enoent/fail"""
    f, node, counted, entry, idx, gen, faults = g
    if not f:
        return [(g, 'enoent')]
    out = [((False, node, counted, entry, idx, gen, faults), 'ok')]
    if faults > 0 and tok_failed_allowed:
        out.append(((f, node, counted, entry, idx, gen, faults - 1), 'fail'))
    return out

# each actor: step(V, g, l, tok) -> list of (g, l, label, bad)

def store(V, g, l, tok):
    f, node, counted, entry, idx, gen, faults = g
    pc = l[0]
    if pc == 0:
        if V['core_race_excluded'] and node is not None and node[2]:
            return []
        if node is not None and node[0] and f:
            return [(g, ('done',), 'S hit', False)]
        node = (0, 1, 0) if node is None else (node[0], node[1] + 1, node[2])
        return [((f, node, counted, entry, idx, gen, faults), (1,), 'S open (miss)', False)]
    if pc == 1:
        if records(idx) and entry is None:
            entry = 0
        return [((f, node, counted, entry, idx, gen, faults), (2,), 'S header: record', False)]
    if pc == 2:
        return [((True, node, counted, entry, idx, gen, faults), (3,), 'S body: file renamed in', False),
                (g, (4,), 'S body fails', False)]
    if pc == 3:
        node = (1, node[1], node[2])
        return [((f, node, True, entry, idx, gen, faults), (4,), 'S update node', False)]
    if pc == 4:
        node = free_if_unused((node[0], node[1] - 1, node[2]))
        return [((f, node, counted, entry, idx, gen, faults), (5,), 'S free', False)]
    if pc == 5:
        if idx == 'READY' and evicted(node):
            if entry == 0:
                g2, bad = drop_entry(g, 'forget')
                return [(g2, ('done',), 'S settle: forget', bad)]
            return [(g, ('done',), 'S settle: keep owned', False)]
        if records(idx) and entry is None:
            entry = 0
        return [((f, node, counted, entry, idx, gen, faults), ('done',), 'S settle: record', False)]

def indexed(V, g, l, tok):
    f, node, counted, entry, idx, gen, faults = g
    pc = l[0]
    if pc == 0:                                   # collect
        if idx != 'READY':
            return [(g, ('walk',), 'P index not ready: walk', False)]
        if entry is None:
            return [(g, ('done',), 'P no hit', False)]
        if not V['acquire_at_act']:
            entry = tok
        return [((f, node, counted, entry, idx, gen, faults), (1, gen), 'P collect', False)]
    if pc == 'walk':                              # directory walk: unlink, node untouched
        return [(g2, ('done',), 'P walk unlink ' + r, False) for g2, r in unlink(g)]
    if pc == 1:                                   # act: clear the node
        if V['acquire_at_act']:
            if entry is None:
                if idx != 'READY' or gen != l[1]:
                    return [(g, ('walk',), 'P index emptied: walk', False)]
                return [(g, ('done',), 'P entry gone: skip', False)]
            entry = tok
        node, counted, go = clear(node, counted)
        g2 = (f, node, counted, entry, idx, gen, faults)
        if not go:
            return [(g2, ('done',), 'P act: manager is deleting, skip', False)]
        return [(g2, (2, l[1]), 'P act: acquire+clear' if V['acquire_at_act'] else 'P act: clear', False)]
    if pc == 2:
        out = []
        for g2, r in unlink(g):
            nxt = 3 if (r == 'fail' and V['restore']) else 4
            out.append((g2, (nxt, l[1], r != 'fail'), 'P unlink ' + r, False))
        return out
    if pc == 3:                                   # restore after a failed unlink
        if gen == l[1] and entry == tok and node is not None and not node[0] and not node[2]:
            node = (1, node[1], node[2]); counted = True
            return [((f, node, counted, entry, idx, gen, faults), (4, l[1], False), 'P restore node', False)]
        return [(g, (4, l[1], False), 'P no restore (not owner or node changed)', False)]
    if pc == 4:                                   # drop
        if l[2] and gen == l[1] and evicted(node) and entry is not None and entry == tok:
            g2, bad = drop_entry(g, 'purge')
            return [(g2, ('done',), 'P drop entry', bad)]
        return [(g, ('done',), 'P no drop', False)]

def exact(V, g, l, tok):
    f, node, counted, entry, idx, gen, faults = g
    pc = l[0]
    if pc == 0:
        if node is None or not node[0] or not f:
            if V['retry'] and entry:
                return [(g, ('left',), 'X no file by the node, entry owned', False)]
            return [(g, ('done',), 'X not cached', False)]
        node = (node[0], node[1] + 1, node[2])
        return [((f, node, counted, entry, idx, gen, faults), (2 if V['acquire_at_act'] else 1,), 'X open', False)]
    if pc == 'left':                              # take the owned entry, clear the node
        if not entry:
            return [(g, ('done',), 'X entry no longer owned', False)]
        node, counted, go = clear(node, counted)
        g2 = (f, node, counted, tok, idx, gen, faults)
        return [(g2, ('unlink-left',) if go else ('done',),
                 'X acquire+clear left file' if go else 'X manager is deleting, skip', False)]
    if pc == 'unlink-left':
        return [(g2, ('done',), 'X unlink left file ' + r, False) for g2, r in unlink(g)]
    if pc == 1:
        if records(idx):
            entry = tok
        return [((f, node, counted, entry, idx, gen, faults), (2,), 'X mark', False)]
    if pc == 2:
        label = 'X clear'
        if V['acquire_at_act']:
            label = 'X acquire+clear'
            if records(idx):
                entry = tok
        if not node[0]:
            return [((f, node, counted, entry, idx, gen, faults), (4,), label + ': node already cleared', False)]
        node, counted, go = clear(node, counted)
        return [((f, node, counted, entry, idx, gen, faults), (3 if go else 4,), label, False)]
    if pc == 3:
        return [(g2, (4,), 'X unlink ' + r, False) for g2, r in unlink(g)]
    if pc == 4:
        node = free_if_unused((node[0], node[1] - 1, node[2]))
        return [((f, node, counted, entry, idx, gen, faults), ('done',), 'X free', False)]

def keyed_walk(V, g, l, tok):
    """Vary walk: finds the file on disk, then mark, clear node, unlink."""
    f, node, counted, entry, idx, gen, faults = g
    pc = l[0]
    if pc == 0:
        if not f:
            return [(g, ('done',), 'W no file', False)]
        return [(g, (2 if V['acquire_at_act'] else 1,), 'W found file', False)]
    if pc == 1:
        if records(idx):
            entry = tok
        return [((f, node, counted, entry, idx, gen, faults), (2,), 'W mark', False)]
    if pc == 2:
        label = 'W clear'
        if V['acquire_at_act']:
            label = 'W acquire+clear'
            if records(idx):
                entry = tok
        node, counted, go = clear(node, counted)
        return [((f, node, counted, entry, idx, gen, faults), (3,) if go else ('done',), label, False)]
    if pc == 3:
        return [(g2, ('done',), 'W unlink ' + r, False) for g2, r in unlink(g)]

def manager(V, g, l, tok):
    f, node, counted, entry, idx, gen, faults = g
    pc = l[0]
    if pc == 0:
        if node is None or node[1] > 0:
            return [(g, ('done',), 'M nothing to do', False)]
        if node[0]:
            return [((f, (1, 1, 1), False, entry, idx, gen, faults), (1,), 'M begin delete', False)]
        return [((f, None, counted, entry, idx, gen, faults), ('done',), 'M free cleared node', False)]
    if pc == 1:
        return [((False, node, counted, entry, idx, gen, faults), (2,), 'M unlink', False)]
    if pc == 2:
        node = (node[0], node[1] - 1, 0)
        if node[1] == 0:
            node = None
        return [((f, node, counted, entry, idx, gen, faults), ('done',), 'M end delete', False)]

def reconcile(V, g, l, tok):
    f, node, counted, entry, idx, gen, faults = g
    pc = l[0]
    if pc == 0:
        if V['release'] and idx == 'READY' and entry and accounted(node):
            return [((f, node, counted, 0, idx, gen, faults), ('done',), 'G release: node accounts for the file', False)]
        if idx != 'READY' or entry is None or not evicted(node):
            return [(g, ('done',), 'G nothing', False)]
        if entry == 0:
            g2, bad = drop_entry(g, 'gc')
            return [(g2, ('done',), 'G drop unowned evicted entry', bad)]
        return [(g, (1, entry, gen), 'G capture owned entry', False)]
    if pc == 1:
        return [(g, (2, l[1], l[2], not f), 'G lstat: ' + ('gone' if not f else 'exists'), False)]
    if pc == 2:
        if l[3] and gen == l[2] and evicted(node) and entry == l[1]:
            g2, bad = drop_entry(g, 'reconcile')
            return [(g2, ('done',), 'G drop confirmed entry', bad)]
        return [(g, ('done',), 'G keep', False)]

def rebuild(V, g, l, tok):
    f, node, counted, entry, idx, gen, faults = g
    pc = l[0]
    if pc == 0:
        return [((f, node, counted, entry, 'RESET', gen + 1, faults), (1, gen + 1), 'R discard index', False)]
    if gen != l[1]:                                # a later reset owns the index now
        return [(g, ('done',), 'R superseded by a later reset', False)]
    if pc == 1:
        return [((f, node, counted, None, 'BUILDING', gen, faults), (2, gen), 'R emptied, build begins', False)]
    if pc == 2:
        if f and V['build_owns'] and not accounted(node):
            if not entry:
                entry = tok
        elif f and entry is None:
            entry = 0
        return [((f, node, counted, entry, idx, gen, faults), (3, gen), 'R build visits directory', False)]
    if pc == 3:
        return [((f, node, counted, entry, 'READY', gen, faults), ('done',), 'R index ready', False)]

ACT = {'S': store, 'P': indexed, 'X': exact, 'W': keyed_walk, 'M': manager, 'G': reconcile, 'R': rebuild}

def run(V, actors, faults, init=None):
    faults0 = faults
    g0 = init or (True, (1, 0, 0), True, 0, 'READY', 0, faults)
    s0 = (g0, tuple((0,) for _ in actors))
    seen = {s0: None}
    q = deque([s0])
    keylost = None; terminals = {}
    while q:
        s = q.popleft()
        g, ls = s
        live = False
        for i, a in enumerate(actors):
            if ls[i][0] == 'done':
                continue
            live = True
            if V['kill'] and a in 'PW' and ls[i][0] != 0 and g[6] > 0:
                gk = g[:6] + (g[6] - 1,)
                sk = (gk, ls[:i] + (('done',),) + ls[i + 1:])
                if sk not in seen:
                    seen[sk] = (s, '%s%d: worker killed' % (a, i + 1))
                    q.append(sk)
            for g2, l2, label, bad in ACT[a[0]](V, g, ls[i], i + 1):
                s2 = (g2, ls[:i] + (l2,) + ls[i + 1:])
                if s2 not in seen:
                    seen[s2] = (s, '%s%d: %s' % (a, i + 1, label.split(' ', 1)[1] if ' ' in label else label))
                    q.append(s2)
                if bad and keylost is None:
                    keylost = s2
        if not live:
            f, node, counted, entry, idx, gen, fl = g
            kinds = []
            if f and idx == 'READY' and entry is None: kinds.append('file without entry')
            if f and idx == 'READY' and evicted(node) and entry == 0: kinds.append('orphan file, entry unowned (next GC loses the key)')
            if f and not counted and entry: kinds.append('file not counted, entry owned (tracked)')
            if f and not counted and not entry and fl == faults0: kinds.append('file not counted, entry unowned, no fault')
            if not f and counted: kinds.append('node counts a file that is gone')
            for k in kinds:
                terminals.setdefault(k, s)
    return seen, keylost, terminals

def trace(seen, s):
    out = []
    while seen[s] is not None:
        s, label = seen[s][0], seen[s][1]
        out.append(label)
    return out[::-1]

BASE = dict(acquire_at_act=False, restore=False, build_owns=False, release=False, retry=False,
            kill=True, core_race_excluded=True)
RULES = {
    'f1ce216': dict(BASE),
    'take':    dict(BASE, acquire_at_act=True),
    'final':   dict(BASE, acquire_at_act=True, build_owns=True, release=True, retry=True),
    'restore': dict(BASE, acquire_at_act=True, build_owns=True, release=True, retry=True,
                    restore=True),
}
SCENARIOS = [
    ('two indexed purges, two stores, manager, 2 reconcile passes', ['P', 'P', 'S', 'S', 'M', 'G', 'G'], 1),
    ('indexed + exact + Vary walk, store, manager, reconcile',       ['P', 'X', 'W', 'S', 'M', 'G', 'G'], 1),
    ('indexed + exact, store, rebuild, reconcile',                   ['P', 'X', 'S', 'R', 'G', 'G'], 1),
    ('two failures: indexed, exact, walk, store, reconcile',         ['P', 'X', 'W', 'S', 'G', 'G'], 2),
    ('two indexed, walk, store, rebuild, reconcile',                 ['P', 'P', 'W', 'S', 'R', 'G'], 1),
    ('exact, walk, two stores, rebuild, manager, reconcile',         ['X', 'W', 'S', 'S', 'R', 'M', 'G'], 1),
    ('indexed, exact, store, two rebuilds, reconcile x2',            ['P', 'X', 'S', 'R', 'R', 'G', 'G'], 2),
]


def main(argv):
    traces = '--traces' in argv
    names = [a for a in argv if a != '--traces'] or ['final']
    unknown = [n for n in names if n not in RULES]
    if unknown:
        sys.exit('unknown rule set: %s (known: %s)' % (', '.join(unknown), ', '.join(RULES)))
    lost = False
    for name in names:
        print(name)
        for scenario, actors, faults in SCENARIOS:
            seen, keylost, terminals = run(RULES[name], actors, faults)
            lost = lost or keylost is not None
            print('  %-62s states=%-8d key lost: %s'
                  % (scenario, len(seen), 'YES' if keylost else 'no'))
            if keylost:
                steps = trace(seen, keylost)
                print('      shortest trace (%d steps): %s' % (len(steps), ' | '.join(steps)))
            for kind, state in sorted(terminals.items()):
                print('      end state reachable: %s' % kind)
                if traces:
                    print('          ' + ' | '.join(trace(seen, state)))
    return 1 if lost else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
