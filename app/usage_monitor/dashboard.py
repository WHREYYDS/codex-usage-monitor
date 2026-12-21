"""Single-snapshot dashboard with a bounded first read and optional completion."""
import collections
import math
import threading
import time
from datetime import datetime, timedelta

from .aggregation import Accumulator
from .common import digest, timestamp
from .pricing import estimate_kind
from .query_cache import QueryCancelled, check_cancelled, interruptible, request_scope
from .query_versions import BUCKET, UNKNOWN_DAY

# A previously warm page can repair a small invalidated time slice
# without waiting for a second refresh. Count raw rows, before joins or pricing.
REFRESH_ROW_LIMIT = 8192


def _ranges(now, zone, filters, all_time):
    today = datetime.fromtimestamp(now, zone).replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    monday = today - timedelta(days=today.weekday())
    first = today.replace(day=1)
    following = (first + timedelta(days=32)).replace(day=1)
    periods = {
        'today': (today.timestamp(), (today + timedelta(days=1)).timestamp()),
        'week': (monday.timestamp(), (monday + timedelta(days=7)).timestamp()),
        'month': (first.timestamp(), following.timestamp()),
    }
    start, end = timestamp(filters.pop('from', None)), timestamp(filters.pop('to', None))
    if start is not None and end is not None and end <= start:
        raise ValueError('to must be after from')
    current = (start, end) if start is not None or end is not None else periods['today']
    return {**periods, 'usage': (None, None) if all_time else current}


def _days(store, ranges, zone):
    """Seek to each populated local date, skipping empty years and disjoint gaps."""
    windows = sorted(ranges.values(), key=lambda w: -math.inf if w[0] is None else w[0])
    through = -math.inf
    for start, end in windows:
        cursor = max(through, start if start is not None else -math.inf)
        stop = end if end is not None else math.inf
        while cursor < stop:
            check_cancelled()
            row = store.one('SELECT at FROM usage WHERE at>=? AND at<? ORDER BY at LIMIT 1',
                            (cursor, stop))
            if not row:
                break
            midnight = datetime.fromtimestamp(row['at'], zone).replace(hour=0,minute=0,second=0,microsecond=0,fold=0)
            lo = midnight.timestamp()
            cursor = (midnight + timedelta(days=1)).timestamp()
            pieces = collections.defaultdict(list)
            for name, (a,b) in ranges.items():
                left = lo if a is None else max(lo,a)
                right = cursor if b is None else min(cursor,b)
                if left < right:
                    pieces[left,right].append(name)
            yield lo, cursor, pieces
        through = max(through, stop, cursor)


def _combine(parts, pricing):
    total = Accumulator()
    sources = collections.Counter()
    for data, counts in parts:
        check_cancelled()
        total.merge(data)
        sources.update(counts)
    result = total.result(pricing)
    return {k: result[k] for k in ('response_count', 'tokens', 'cost')} | {'external_sources': dict(sources)}


class Dashboard:
    def __init__(self, store, queries, throughput):
        self.store = store
        self.queries = queries
        self.throughput = throughput
        self.cache = queries.cache
        self.zone = queries.timezone
        self._lock = threading.Lock()
        self._worker = self._job = self._active = None
        self._closed = False
        self._error = None
        # Retain one long plan across persistent eviction. A new revision
        # replaces the old one for the same date and filters.
        self._ready = {}

    def _plan(self, filters, ranges):
        epoch = self.cache.clear_epoch if self.cache else 0
        if self.cache:
            shared = self.cache.fragment_revision('pricing_rules', 'assignments')
            global_stamp = self.store.one('SELECT revision FROM query_buckets WHERE bucket=?',(UNKNOWN_DAY,))
            shared = digest([shared, global_stamp])
        else:
            shared = digest(self.store.rows('SELECT name,revision FROM data_revisions ORDER BY name'))

        def part(bounds, revision, targets):
            params = [str(self.zone), {**filters, **bounds}]
            return (digest([epoch, params]), revision), params, revision, targets

        days = _days(self.store, ranges, self.zone)
        for lo, hi, pieces in sorted(days, key=lambda day: day[0] != ranges['today'][0]):
            revision = shared
            if self.cache:
                stamp = self.store.one('SELECT sum(revision) AS n FROM query_buckets WHERE bucket>=? AND bucket<?',
                                       (math.floor(lo/BUCKET), math.ceil(hi/BUCKET)))
                revision = digest([shared, stamp['n']])
            # Only usage can cut a local date. Calculate its partial selection
            # first so a missing full day can reuse it and fill just the tails.
            for (a,b), targets in sorted(pieces.items(), key=lambda x:x[0][1]-x[0][0]):
                yield part({'from':a,'to':b}, revision, targets)
        if ranges['usage'] == (None,None) and self.store.one('SELECT 1 FROM usage WHERE at IS NULL LIMIT 1'):
            yield part({'_undated':True}, shared, ['usage'])

    def _lookup(self, plan):
        ready = {}
        for key, params, revision, _ in plan:
            check_cancelled()
            with self._lock:
                cached = self._ready.get(key[0])
            data = cached[1] if cached and cached[0] == revision else None
            if data is None and self.cache:
                data = self.cache.fragment('dashboard_day', params, revision)
            if data is not None:
                ready[key] = data
        return ready

    def _refresh_short(self, filters, ranges, plan, ready):
        if not self.cache or len(ready) == len(plan):
            return
        custom = ranges['usage'] not in (ranges['today'],(None,None))
        missing = [p for p in plan if p[0] not in ready and
                   ('today' in p[3] or custom and 'usage' in p[3])]
        if not missing:
            return
        if not ready:
            # A one-day ledger may lose every hit at once. An older cache key
            # proves prior use of this scope, never the validity of its values.
            with self._lock:
                known = set(self._ready)
            if not any(key[0] in known or self.cache.has_fragment('dashboard_day', params)
                       for key, params, _, _ in missing):
                return
        budget = REFRESH_ROW_LIMIT
        selected = []
        # Today plus two custom edges. Thousands of sparse dates are not
        # a short read, even if their row counts would fit the budget.
        for part in missing[:3]:
            check_cancelled()
            bounds = part[1][1]
            count = self.store.one("""SELECT count(*) AS n FROM (
                SELECT 1 FROM usage WHERE at>=? AND at<? LIMIT ?)""",
                (bounds['from'], bounds['to'], budget+1))['n']
            if count > budget:
                break
            budget -= count
            selected.append(part)
        if selected:
            self._fill(filters, selected, ready)

    def report(self, filters=None, limit=5, offset=0, *, all_time=False, complete=False):
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError('invalid pagination')
        filters = dict(filters or {})
        pricing = filters.get('pricing', 'official')
        estimate_kind(pricing)
        if complete:
            self._wait_for_warmup(filters, all_time)
        with self.store.read_snapshot(), interruptible(self.store.read_context.connection):
            now = time.time()
            ranges = _ranges(now, self.zone, filters, all_time)
            window = dict(zip(('from','to'), ranges['usage']))
            plan = list(self._plan(filters, ranges))
            ready = self._lookup(plan)
            if complete and len(ready) != len(plan):
                self._fill(filters, plan, ready)
            elif not complete:
                self._refresh_short(filters, ranges, plan, ready)
            page = self.throughput.recent({**filters, **window}, limit, offset)
            page = self.throughput._refresh_open({**page, 'scope': 'turn'})
            recent = {k: page[k] for k in ('items','limit','offset','has_more')}
            check_cancelled()
        values = {}
        for name in ranges:
            parts = [ready.get(key) for key, _, _, targets in plan if name in targets]
            values[name] = None if None in parts else _combine(parts, pricing)
        pending = len(ready) != len(plan)
        if pending:
            self._schedule(filters, ranges, tuple(key for key, *_ in plan))
        elif not complete:
            with self._lock:
                if self._job and self._job[:2] != (filters,ranges):
                    self._job = None
                if self._active and self._active[:2] != (filters,ranges) and not self._waiters:
                    self._stop.set()
        return dict(as_of=now, range=window, recent=recent, usage=values.pop('usage'),
                    periods=values, pending=pending)

    def _wait_for_warmup(self, filters, all_time):
        # Join just the matching job, never a queue of newer revisions. Pin a
        # fresh snapshot afterwards and repair any changes exactly once.
        scope = filters.copy()
        ranges = _ranges(time.time(), self.zone, scope, all_time)
        with self._lock:
            if self._job and self._job[:2] == (scope, ranges):
                # Take an unstarted job directly, without a duplicate worker.
                self._job = None
                if self._active and self._active[:2] != (scope,ranges):
                    self._stop.set()
            if not self._active or self._active[:2] != (scope, ranges):
                return
            done, stop = self._done, self._stop
            self._waiters += 1
        try:
            while not done.is_set():
                check_cancelled()
                done.wait(.025)
        finally:
            with self._lock:
                if not done.is_set():
                    self._waiters -= 1
                    if not self._waiters:
                        stop.set()

    def _schedule(self, filters, ranges, signatures):
        job = (filters, ranges, signatures)
        with self._lock:
            if self._closed:
                return
            if self._error and self._error[0] == job:
                error, self._error = self._error[1], None
                raise RuntimeError('dashboard rollup failed') from error
            if self._job == job or self._active == job and self._job is None and not self._stop.is_set():
                return
            self._job = job
            if self._worker is None:
                self._worker = threading.Thread(target=self._run, name='usage-dashboard', daemon=True)
                self._worker.start()

    def _run(self):
        while True:
            with self._lock:
                if self._closed or self._job is None:
                    self._worker = self._active = None
                    return
                self._active, self._job = self._job, None
                self._done, self._stop = threading.Event(), threading.Event()
                self._waiters = 0
            try:
                with request_scope(lambda: self._closed or self._job is not None or self._stop.is_set()):
                    self._warm(*self._active[:2])
            except QueryCancelled:
                pass
            except Exception as exc:
                with self._lock:
                    self._error = (self._active, exc.with_traceback(None))
            finally:
                self._done.set()

    def _warm(self, filters, ranges):
        with self.store.read_snapshot(), interruptible(self.store.read_context.connection):
            plan = list(self._plan(filters, ranges))
            ready = self._lookup(plan)
            if len(ready) == len(plan):
                return
            self._fill(filters, plan, ready)

    def _fill(self, filters, plan, ready):
        context = self.queries.context(scope=filters, rollup=True)
        calculate = self.queries.pricing.calculator(filters.get('pricing', 'official'))
        with self._lock:
            capacity = max(len(self._ready),len(plan))
        partial = None
        for key, params, revision, targets in plan:
            bounds = params[1]
            if key not in ready:
                check_cancelled()
                total = Accumulator()
                sources = collections.Counter()
                slices = [bounds]
                if partial and not bounds.get('_undated'):
                    a,b,data = partial
                    if bounds['from'] <= a and b <= bounds['to']:
                        total.merge(data[0])
                        sources.update(data[1])
                        slices = [{**bounds,'from':lo,'to':hi} for lo,hi in
                                  ((bounds['from'],a),(b,bounds['to'])) if lo < hi]
                for piece in slices:
                    for _, data, _, counts in self.queries._subtotals(piece, context, False, calculate=calculate):
                        total.merge(data)
                        sources.update(counts)
                ready[key] = [total.data, dict(sources)]
                if self.cache:
                    self.cache.save_fragment('dashboard_day', params, revision, ready[key])
            with self._lock:
                self._ready.pop(key[0],None)
                self._ready[key[0]] = (revision,ready[key])
                while len(self._ready) > capacity:
                    del self._ready[next(iter(self._ready))]
            if targets == ['usage'] and not bounds.get('_undated'):
                partial = bounds['from'],bounds['to'],ready[key]

    def close(self):
        with self._lock:
            self._closed = True
            worker = self._worker
        if worker:
            worker.join()
