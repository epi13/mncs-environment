"""Recoverable session-selection projection; never session authority.

The Store metadata publication snapshot identifies changed session records.
Only those records are decoded again after the projection has established a
Store-generation cursor. A missing, stale, or malformed cursor rebuilds from
the canonical Store index. Candidates are validated against their current
snapshot before entry.
"""
from __future__ import annotations

from .identity import digest_hex
from . import projection_store
from .store_backend import SCHEMA_SNAPSHOT

SCHEMA = 'mncs.environment.session-selection-index/2'
MAX_SESSIONS = 4096
MAX_REPLAY_GENERATIONS = 4096
# Periodically persist a newer cursor even when unrelated Store records were
# the only additions. The index's own publication leaves the cursor one
# generation behind, so a clean subsequent read does not cause a write loop.
REFRESH_CURSOR_AFTER = 1024


def _add_session_heads(heads, bindings):
    for schema, identity in bindings:
        if schema != SCHEMA_SNAPSHOT:
            continue
        text = identity.decode('utf-8')
        session, separator, ordinal = text.partition(':snap:')
        if separator:
            sequence = int(ordinal)
            if sequence > heads.get(session, -1):
                heads[session] = sequence


def _heads(store, generation=None):
    if generation is None:
        generation = store.generation()
    found = {}
    _add_session_heads(found, store.domain_bindings_at(generation))
    return found


def _valid_cache(cached, selector):
    return (
        isinstance(cached, dict)
        and cached.get('schema_version') == SCHEMA
        and cached.get('selector') == selector
        and 'generation' in cached
        and (cached.get('generation') is None
             or (type(cached.get('generation')) is int
                 and cached['generation'] >= 0))
        and isinstance(cached.get('heads'), dict)
        and isinstance(cached.get('matches'), list)
        and all(isinstance(key, str) and type(value) is int and value >= 0
                for key, value in cached['heads'].items())
        and all(isinstance(value, str) for value in cached['matches'])
        and set(cached['matches']).issubset(cached['heads'])
        and cached.get('identity') == digest_hex(
            {key: value for key, value in cached.items() if key != 'identity'},
            length=64,
        )
    )


def _campaign_keys_valid(cached):
    keys = cached.get('campaign_keys')
    return (isinstance(keys, dict) and set(keys) == set(cached['matches'])
            and all(isinstance(key, str) and len(key) == 64
                    and all(c in '0123456789abcdef' for c in key)
                    for key in keys.values()))


def read_only_campaign_candidates(store, heads, campaign_id):
    """Narrow a verified inventory without publishing or granting authority.

    Only unchanged immutable heads can be excluded. The caller must still
    check each candidate's current snapshot, principal, claims and checkout.
    None means use the complete inventory.
    """
    if (not isinstance(campaign_id, str) or not campaign_id
            or not isinstance(heads, dict) or len(heads) > MAX_SESSIONS):
        return None
    selector = {'live_campaigns': 'by-identity/1'}
    identity = 'entry:index/' + digest_hex(selector, length=64)
    try:
        cached = projection_store.read_row(store, identity).get('selection')
        if not _valid_cache(cached, selector) or not _campaign_keys_valid(cached):
            return None
        generation = store.generation()
        if (type(generation) is not int or cached['generation'] is None
                or cached['generation'] > generation):
            return None
    except (projection_store.SharedStoreUnavailable, AttributeError, OSError, TypeError, ValueError):
        return None
    old = cached['heads']
    if (any(not isinstance(sid, str) or type(rev) is not int or rev < 0
            for sid, rev in heads.items())
            or any(heads.get(sid, -1) < rev for sid, rev in old.items())):
        return None
    key = digest_hex(campaign_id, length=64)
    return sorted(sid for sid, rev in heads.items()
                  if old.get(sid) != rev or cached['campaign_keys'].get(sid) == key)


def campaign_sessions(store, campaign_id, *, refine=None):
    """Reuse one live set. Recheck campaign and caller constraints on every read."""
    return select(
        store, {'live_campaigns': 'by-identity/1'},
        lambda snapshot: snapshot.get('lifecycle') not in ('completed', 'failed'),
        campaign_key=digest_hex(campaign_id, length=64),
        refine=lambda snapshot: (
            (snapshot.get('campaign') or {}).get('identity') == campaign_id
            and (refine is None or refine(snapshot))
        ),
    )


def select(store, selector, matches, *, refine=None, attempt=0, campaign_key=None):
    """Cache only stable membership. Re-evaluate caller-specific facts every time."""
    def selected(snapshot):
        return refine is None or refine(snapshot)

    if not callable(getattr(store, 'domain_bindings_at', None)):
        return [sid for sid in store.list_sessions()
                if matches(snapshot := store.load_snapshot(sid) or {}) and selected(snapshot)]

    identity = 'entry:index/' + digest_hex(selector, length=64)
    row = projection_store.read_row(store, identity)
    cached = row.get('selection')
    valid = _valid_cache(cached, selector)

    if valid and campaign_key is not None:
        # This projection contains only revision-bound routing hints. The
        # selected snapshot must still pass the exact caller predicate.
        valid = _campaign_keys_valid(cached)

    generation_at = getattr(store, 'generation', None)
    delta_at = getattr(store, 'domain_bindings_since', None)
    incremental = callable(generation_at) and callable(delta_at)
    try:
        observed_generation = generation_at() if callable(generation_at) else None
        if type(observed_generation) is not int or observed_generation < 0:
            incremental = False
            observed_generation = None
    except Exception:
        incremental = False
        observed_generation = None

    if valid and incremental and (
        cached['generation'] is None or cached['generation'] > observed_generation
    ):
        # A cursor from another generation history cannot exclude candidates.
        valid = False
    old = cached.get('heads', {}) if valid else {}
    # Reading the projection row normally populated this exact directory.
    # Avoid comparing two full Store generations for each selector when
    # the verified snapshot revisions are already available in memory.
    cached_heads = getattr(store, 'cached_session_heads', None)
    heads = (cached_heads(observed_generation)
             if callable(cached_heads) and observed_generation is not None else None)
    rebuilt = not valid
    if heads is None and valid and incremental:
        if cached['generation'] == observed_generation:
            heads = dict(old)
            rebuilt = False
        else:
            try:
                changes = delta_at(
                    cached['generation'], max_generations=MAX_REPLAY_GENERATIONS,
                )
                heads = dict(old)
                _add_session_heads(
                    heads,
                    ((schema, identity) for _, schema, identity in changes),
                )
                rebuilt = False
            except Exception:
                # A gap outside the Store replay bound or an unavailable delta
                # is explicit pressure for a one-time canonical reindex.
                heads = None
                rebuilt = True

    if heads is None:
        heads = _heads(store, observed_generation)

    if len(heads) > MAX_SESSIONS:
        raise ValueError('session selection exceeds bounded index')

    candidates = set(cached.get('matches', [])) & set(heads) if valid else set()
    keys = {sid: cached['campaign_keys'][sid] for sid in candidates} if campaign_key is not None else {}
    result = []
    for sid, sequence in heads.items():
        possible = sid in candidates and (campaign_key is None or keys[sid] == campaign_key)
        if not valid or old.get(sid) != sequence or possible:
            snapshot = store.load_snapshot(sid) or {}
            if matches(snapshot):
                candidates.add(sid)
                if campaign_key is not None:
                    keys[sid] = digest_hex((snapshot.get('campaign') or {}).get('identity'), length=64)
                if selected(snapshot):
                    result.append(sid)
            else:
                candidates.discard(sid)
                keys.pop(sid, None)

    if incremental:
        cache_generation = observed_generation
    else:
        # Providers without a bounded delta feed keep a useful head cache but
        # do not rewrite it on every call just to track unrelated generations.
        cache_generation = None

    material = {
        'schema_version': SCHEMA,
        'selector': selector,
        'generation': cache_generation,
        'heads': heads,
        'matches': sorted(candidates),
    }
    if campaign_key is not None:
        material['campaign_keys'] = keys
    current = dict(material, identity=digest_hex(material, length=64))

    selection_changed = (
        not valid
        or heads != old
        or (campaign_key is not None and keys != cached.get('campaign_keys'))
        or sorted(candidates) != cached.get('matches', [])
    )
    cursor_refresh_due = (
        incremental
        and valid
        and cached['generation'] is not None
        and observed_generation - cached['generation'] >= REFRESH_CURSOR_AFTER
    )
    should_write = selection_changed or rebuilt or cursor_refresh_due
    if should_write:
        row['selection'] = current
        try:
            projection_store.write_row(store, row, expected_version=row['version'])
        except projection_store.ProjectionConflict:
            if attempt >= 3:
                raise ValueError('session selection index advanced repeatedly; retry entry')
            return select(store, selector, matches, refine=refine, attempt=attempt + 1,
                          campaign_key=campaign_key)
    return sorted(result)
