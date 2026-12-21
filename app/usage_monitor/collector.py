"""Append-only usage ledger; only this component parses original rollouts."""
import codecs
import hashlib
import json
import pathlib
import re
import threading
import time
from contextlib import ExitStack
from itertools import permutations
from .billing import advance_pending, apply_evidence, same_scope
from .metadata import indexed_scopes
from .pricing import funding,billing_record
from .common import FIELDS, digest, normalize_usage, timestamp
from .rollouts import discover,candidates,open_compressed
from .witness import apply_to_usage
from .wait_timing import timing_record,ingest_timing,TIMING_VERSION
from .reply_timing import in_turn,receipt,remember_reply,timing_scope
from . import peer_timing

TYPE = re.compile(rb'^\s*\{\s*"timestamp"\s*:\s*"[^"]*"\s*,\s*(?:"ordinal"\s*:\s*\d+\s*,\s*)?"type"\s*:\s*"([^"]+)"')
KINDS = (b"session_meta", b"turn_context", b"token_usage_record", b"event_msg",b"response_item")
READ_BYTES=65536
BATCH_BYTES=128*READ_BYTES


# TYPE is shared with recovery scripts. Probe large response strings here
# without changing header classification for other record types.
_HEADER_FIELDS=(
    rb'"type"\s*:\s*"response_item"',
    rb'"timestamp"\s*:\s*(?:"[0-9TtZz .:+-]+"|[0-9]+(?:\.[0-9]+)?)',
    rb'"ordinal"\s*:\s*(?:0|[1-9][0-9]*)',
)
_RESPONSE_HEADER=re.compile(
    rb'^\s*\{\s*(?:'+b'|'.join(rb'\s*,\s*'.join(order)
        for fields in (_HEADER_FIELDS[:2],_HEADER_FIELDS) for order in permutations(fields))+
    rb')\s*,\s*"payload"\s*:\s*(?=\{)')


# For reordered headers admit only a single opaque string after known metadata.
# No nested objects or escaped keys can masquerade as this header.
_ID=rb'"[A-Za-z0-9_./:-]{1,240}"'
_CALL=rb'"call_id"\s*:\s*'+_ID
_NAME=rb'"name"\s*:\s*'+_ID
_COMMA=rb'\s*,\s*'
_BODY=re.compile(
    rb'\{\s*"type"\s*:\s*(?:'
    rb'"image_generation_call"\s*,\s*"result"|'
    rb'"(?:custom_tool_call|function_call)_output"'+_COMMA+_CALL+_COMMA+rb'"output"|'
    rb'"(?:custom_tool_call|function_call)"'+_COMMA+
    rb'(?:'+_CALL+_COMMA+_NAME+rb'|'+_NAME+_COMMA+_CALL+rb')'+_COMMA+rb'"(?:input|arguments)"'
    rb')\s*:\s*"')
_END=re.compile(rb'"[ \t]*\}[ \t]*\}[ \t]*\r?\n')


_STRING_FIELD={'image_generation_call':'result','function_call':'arguments',
               'custom_tool_call':'input','function_call_output':'output',
               'custom_tool_call_output':'output'}
_MEMBER=re.compile(r'\s*[{,]\s*"([A-Za-z_]+)"\s*:\s*')


def _ordinary_body(raw):
    """Locate the direct payload string even when scope fields precede it."""
    decoder=json.JSONDecoder()
    text=codecs.getincrementaldecoder('utf-8')().decode(raw)
    pos=0
    payload=False
    kind=None
    while field:=_MEMBER.match(text,pos):
        key=field[1]
        pos=field.end()
        if not payload and key=='payload' and text.startswith('{',pos):
            payload=True
            continue
        if payload and key==_STRING_FIELD.get(kind) and text.startswith('"',pos):
            return len(text[:pos+1].encode())
        value,pos=decoder.raw_decode(text,pos)
        if payload and key=='type':
            if not isinstance(value,str) or value not in _STRING_FIELD:return None
            kind=value
    return None


class _StringProbe:
    """Check a single opaque string, retaining its bounded envelope and suffix."""
    def __init__(self,header,ordinary,simple):
        self.header=header
        self.ordinary=ordinary
        self.simple=simple
        self.tail=None
        self.decoder=None
        self.pending=''

    def feed(self,chunk):
        if self.tail==b'':return
        if self.tail is not None:
            self.tail=self.tail+chunk if len(self.tail)+len(chunk)<=READ_BYTES else b''
            return
        if self.decoder is None and chunk.isascii() and b'\\' not in chunk:
            quote=chunk.find(b'"')
            body=chunk if quote<0 else chunk[:quote]
            if any(c in body for c in range(32)):self.tail=b''
            elif quote>=0:self.tail=chunk[quote:]
            return
        try:
            if self.decoder is None:self.decoder=codecs.getincrementaldecoder('utf-8')()
            text=self.pending+self.decoder.decode(chunk,final=chunk.endswith(b'\n'))
            self.pending=''
            # A split escape is either a lone backslash or an unfinished
            # unicode escape. An even run of backslashes is already complete.
            slash=text.rfind('\\',-5)
            if slash>=0 and (slash==len(text)-1 or text[slash+1]=='u'):
                run=slash+1-len(text[:slash+1].rstrip('\\'))
                if run%2:self.pending,text=text[slash:],text[:slash]
            # Let the JSON scanner validate escapes and controls. Its
            # synthetic terminator is used only if no real quote was seen.
            _,end=json.decoder.scanstring(text+'"',0)
            if end<=len(text):
                self.tail=(text[end-1:]+self.pending).encode()+self.decoder.getstate()[0]
        except ValueError:
            self.tail=b''

    def original_prefix(self):
        # Existing timing projection is safe only after verifying the tail.
        return self.ordinary and self.simple and self.tail and _END.fullmatch(self.tail)

    def complete(self):
        return (self.tail and len(self.header)+len(self.tail)<=READ_BYTES
                and (self.ordinary or _END.fullmatch(self.tail)))

    @property
    def metadata(self):
        return self.header+self.tail


def _read_kind(raw):
    fast=TYPE.match(raw)
    kind=fast[1] if fast else None
    if raw.endswith(b'\n') or (fast and kind!=b'response_item'):return kind,None
    header=_RESPONSE_HEADER.match(raw)
    body=header and _BODY.match(raw,header.end())
    start=body.end() if body else None
    if fast and not start:
        try:start=_ordinary_body(raw)
        except (ValueError,RecursionError):pass
    if start and start<=READ_BYTES-3:
        probe=_StringProbe(raw[:start],bool(fast),bool(body))
        probe.feed(raw[start:])
        if probe.tail is None:return b'response_item',probe
        return None,None
    return kind,None


def _decode(parts,timing):
    if timing:return timing_record(parts[0])
    row=json.loads(b''.join(parts))
    if isinstance(row,dict) and row.get('type')=='response_item':
        p=row.get('payload')
        if isinstance(p,dict) and isinstance(p.get('type'),str) and p['type'] in _STRING_FIELD:
            # Envelope hints can veto a match, just like hints in payload.
            outer=timing_scope(row)
            inner=timing_scope(p)
            if outer is None or inner is None:
                p['_scope_conflict']=True
            else:
                for key,value in outer.items():
                    if value is None:continue
                    if inner[key] not in (None,value):p['_scope_conflict']=True
                    else:p[key]=value
    return row


def _read_exact(stream,size,keep=True):
    """Read a rejected candidate again, preserving every byte for json.loads."""
    parts=[]
    while size:
        chunk=stream.read(min(size,READ_BYTES))
        if not chunk:raise OSError('rollout changed during metadata fallback')
        if keep:parts.append(chunk)
        size-=len(chunk)
    return parts


def counter_signature(tid,turn,usage,total):
    # UI counters in older builds omit cache-write detail. That omission does
    # not make a mirrored counter a second billable response.
    fields=[k for k in FIELDS if k!="cache_write_input_tokens"]
    return digest([tid,turn,{k:usage.get(k) for k in fields},
                   {k:total.get(k) for k in fields} if isinstance(total,dict) else None])


class Collector:
    def __init__(self, store, codex_home, interval=2,on_change=None):
        self.store, self.home, self.interval = store, pathlib.Path(codex_home), interval
        self.on_change=on_change
        self.recent_models=set()
        self.stop = threading.Event()
        self.wake=threading.Event();self.wake.set()
        self.pending_lock=threading.Lock();self.dirty=set();self.full_requested=True
        self.fallback_seconds=None
        self.scan_lock = threading.Lock()
        self.status = {"phase": "not_started", "complete": False, "files": 0,
                       "bytes_read": 0, "inserted": 0, "last_scan_at": None, "error": None}

    def start(self):
        self.thread = threading.Thread(target=self.run, name="usage-collector", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set();self.wake.set()
        if hasattr(self,"thread"):
            self.thread.join()

    def run(self):
        while not self.stop.is_set():
            signaled=self.wake.wait(self.fallback_seconds)
            if self.stop.is_set():break
            self.wake.clear()
            if self.stop.wait(.1):break
            with self.pending_lock:
                full=self.full_requested or not signaled
                dirty=list(self.dirty);self.dirty.clear();self.full_requested=False
            if not full and not dirty:continue
            try:
                result=self.scan(None if full else dirty)
                if self.on_change:self.on_change(result)
            except Exception as exc:
                self.status.update(phase="error", error=str(exc), complete=False)
                self.store.set_state("collector",self.status)

    def request_scan(self,path=None):
        with self.pending_lock:
            if path is None:self.full_requested=True
            else:self.dirty.add(pathlib.Path(path))
        self.wake.set()

    def use_fallback(self):
        self.fallback_seconds=30;self.request_scan()

    def scan(self,changed_paths=None):
        with self.scan_lock:
            start = time.monotonic()
            self.recent_models.clear()
            self._new_threads=False
            self.status.update(phase="scanning", error=None)
            full=changed_paths is None
            if full:paths=discover(self.home)
            else:
                selected=set()
                with self.store.transaction() as db:
                    for path in changed_paths:
                        copies=candidates(self.home,path)
                        preferred=next((p for p in copies if p.is_file()),None)
                        if preferred:selected.add(preferred)
                        for other in copies:
                            if other!=preferred:db.execute('UPDATE sources SET available=0 WHERE path=?',(str(other),))
                paths=list(selected)
            # Fresh tasks are indexed first; long history never blocks HTTP startup.
            paths.sort(key=lambda p:p.stat().st_mtime if p.exists() else 0, reverse=True)
            byte_count = inserted = errors = 0
            for index,path in enumerate(paths):
                if self.stop.is_set():
                    break
                if not path.exists():
                    with self.store.transaction() as db:db.execute("UPDATE sources SET available=0 WHERE path=?",(str(path),))
                    continue
                try:
                    result = self.ingest(path)
                    byte_count += result["bytes_read"]
                    inserted += result["inserted"]
                    errors += bool(result["error"])
                except OSError as exc:
                    errors += 1
                    self.store.issue(str(path), None, "source_read_failed", type(exc).__name__)
                self.status.update(files=index+1, total_files=len(paths), bytes_read=byte_count, inserted=inserted)
            if full:
                with self.store.transaction() as db:
                    existing = {str(p) for p in paths}
                    for row in db.execute("SELECT path FROM sources").fetchall():
                        if row["path"] not in existing:
                            db.execute("UPDATE sources SET available=0 WHERE path=?", (row["path"],))
                    if not self.stop.is_set() and 'indexed_scopes' not in self.status:
                        self.status['indexed_scopes']=indexed_scopes(db,apply=True)
            total=self.store.one("SELECT count(*) n FROM sources WHERE available=1")["n"]
            complete = not self.stop.is_set() and errors == 0
            self.status.update(phase="ready" if complete else "degraded", complete=complete,
                               elapsed_seconds=round(time.monotonic()-start,4),last_scan_at=time.time(),
                               files=total,total_files=total,scanned_files=len(paths),scan_kind="full" if full else "changed_files",
                               scan_count=self.status.get("scan_count",0)+1,
                               error=None if not errors else f"{errors} source(s) need attention")
            self.status.update(bytes_read=byte_count,inserted=inserted)
            self.store.set_state("collector", self.status)
            return dict(self.status,models=list(self.recent_models),new_threads=self._new_threads)

    def _notice_model(self,state,at,model=None,tier=None):
        if self.on_change and at is not None and at>=time.time()-3600:
            model=model or state.get('model')
            tier=tier or state.get('service_tier')
            if isinstance(model,str) and (tier is None or isinstance(tier,str)):
                self.recent_models.add((state['root']['provider'],model,tier))

    def ingest(self, path):
        path = pathlib.Path(path)
        if path.name.endswith('.jsonl.zst'):return self.ingest_compressed(path)
        st = path.stat()
        old = self.store.one("SELECT * FROM sources WHERE path=?", (str(path),))
        state = json.loads(old["state"]) if old else {}
        offset, line_no = (old["offset"],old["line"]) if old else (0,0)
        upgrade=bool(old and state.get('timing_version')!=TIMING_VERSION)
        if old and not upgrade and old["available"] and old["device"]==st.st_dev and old["inode"]==st.st_ino and st.st_size==offset and state.get("mtime_ns")==st.st_mtime_ns:
            return {"bytes_read":0,"inserted":0,"error":old["error"]}
        head_len = state.get("head_len", min(st.st_size,256))
        with path.open("rb") as f:
            head = hashlib.sha256(f.read(head_len)).hexdigest()
            f.seek(max(0,offset-256))
            checkpoint=hashlib.sha256(f.read(min(offset,256))).hexdigest()
        replaced = old and (old["device"]!=st.st_dev or old["inode"]!=st.st_ino or
                            st.st_size<offset or old["head_hash"]!=head or
                            (state.get("checkpoint_hash") and state["checkpoint_hash"]!=checkpoint) or
                            (st.st_size==offset and state.get("mtime_ns") not in (None,st.st_mtime_ns)))
        if replaced or upgrade:
            offset=line_no=0
            state={}
            head_len=min(st.st_size,256)
            with path.open("rb") as f:
                head=hashlib.sha256(f.read(head_len)).hexdigest()
            if replaced:self.store.issue(str(path),0,"source_replayed","File replaced or truncated; history retained, re-indexing by response identity")
        state["head_len"]=head_len
        state['timing_version']=TIMING_VERSION
        start_offset=offset
        inserted=0
        error=None
        with path.open("rb") as f:
            f.seek(offset)
            done=False
            while not done and not self.stop.is_set():
                batch=[];batch_start=f.tell()
                # Read/parse before acquiring the writer lock. Known response
                # items need only leading timing metadata, not image/tool bodies.
                for _ in range(128):
                    if f.tell()>=st.st_size or self.stop.is_set():
                        done=True;break
                    if f.tell()-batch_start>=BATCH_BYTES:break
                    raw=f.readline(min(READ_BYTES,st.st_size-f.tell()))
                    kind,probe=_read_kind(raw)
                    skipped=kind is not None and kind not in KINDS
                    timing=kind==b'response_item'
                    parts=[] if skipped else [raw]
                    while raw and not raw.endswith(b'\n') and f.tell()<st.st_size and not self.stop.is_set():
                        raw=f.readline(min(READ_BYTES,st.st_size-f.tell()))
                        if probe:probe.feed(raw)
                        elif not skipped and not timing:parts.append(raw)
                    if not raw.endswith(b'\n'):
                        done=True;break  # Retain the last complete-line cursor.
                    if probe and not probe.original_prefix():
                        timing=False
                        size=f.tell()-offset
                        if probe.complete():parts=[probe.metadata]
                        elif size==len(parts[0])+len(raw):parts.append(raw)
                        else:
                            f.seek(offset)
                            parts=_read_exact(f,size)
                    offset=f.tell();line_no+=1
                    if skipped:continue
                    try:
                        # Unrecognized header layouts retain the full JSON path.
                        row=_decode(parts,timing)
                        if timing and row is None:continue
                        if not isinstance(row,dict):raise ValueError('record must be an object')
                        batch.append((line_no,row,None))
                    except (ValueError,TypeError,KeyError) as exc:
                        batch.append((line_no,None,str(exc)[:300]))
                raw=parts=None
                position=f.tell()
                f.seek(max(0,offset-256))
                checkpoint=hashlib.sha256(f.read(min(offset,256))).hexdigest()
                f.seek(position)
                with self.store.transaction() as db:
                    for number,row,invalid in batch:
                        try:
                            if invalid:raise ValueError(invalid)
                            inserted+=self.consume(db,row,state,str(path),number)
                        except (ValueError,TypeError,KeyError) as exc:
                            error="invalid_record"
                            state["invalid_records"]=state.get("invalid_records",0)+1
                            self.store.issue(str(path),number,"invalid_record",str(exc)[:300])
                    state["checkpoint_hash"]=checkpoint
                    state["mtime_ns"]=st.st_mtime_ns
                    db.execute("""INSERT INTO sources VALUES (?,?,?,?,?,?,?,?,?,1)
                       ON CONFLICT(path) DO UPDATE SET device=excluded.device,inode=excluded.inode,
                       head_hash=excluded.head_hash,offset=excluded.offset,line=excluded.line,
                       state=excluded.state,last_seen=excluded.last_seen,error=excluded.error,available=1""",
                       (str(path),st.st_dev,st.st_ino,head,offset,line_no,json.dumps(state),time.time(),
                        error or ("invalid_records" if state.get("invalid_records") else None)))
                batch.clear();row=None
        return {"bytes_read":offset-start_offset,"inserted":inserted,
                "error":error or ("invalid_records" if state.get("invalid_records") else None)}

    def ingest_compressed(self,path):
        st=path.stat()
        old=self.store.one('SELECT * FROM sources WHERE path=?',(str(path),))
        previous=json.loads(old['state']) if old else {}
        if (old and old['available'] and previous.get('timing_version')==TIMING_VERSION and previous.get('compressed_complete') and
                old['device']==st.st_dev and old['inode']==st.st_ino and
                previous.get('compressed_size')==st.st_size and previous.get('mtime_ns')==st.st_mtime_ns):
            return {'bytes_read':0,'inserted':0,'error':old['error']}
        # Recompressed/replaced files restart at their header. Response identity
        # handles overlap with the former plain file and interrupted imports.
        state={'compression':'zstd','compressed_size':st.st_size,'mtime_ns':st.st_mtime_ns,
               'compressed_complete':False,'timing_version':TIMING_VERSION}
        with path.open('rb') as raw:head=hashlib.sha256(raw.read(256)).hexdigest()
        offset=line_no=inserted=0;error=None;done=False
        # zstd CLI pipes cannot seek. A lazy second reader advances only
        # forward across rejected candidates, never once per record from zero.
        retry=None;retry_at=0
        with open_compressed(path) as stream, ExitStack() as readers:
            while not done and not self.stop.is_set():
                batch=[];batch_start=offset
                # Decoding large image/tool records must not hold the shared
                # database lock while live threads and HTTP readers are waiting.
                for _ in range(128):
                    if offset-batch_start>=BATCH_BYTES:break
                    raw=stream.readline(READ_BYTES)
                    if not raw:done=True;break
                    size=len(raw);kind,probe=_read_kind(raw)
                    skipped=kind is not None and kind not in KINDS
                    timing=kind==b'response_item'
                    parts=[] if skipped else [raw]
                    while not raw.endswith(b'\n'):
                        raw=stream.readline(READ_BYTES)
                        if not raw:break
                        size+=len(raw)
                        if probe:probe.feed(raw)
                        elif not skipped and not timing:parts.append(raw)
                    if not raw.endswith(b'\n'):
                        error='incomplete_compressed_record';done=True;break
                    if probe and not probe.original_prefix():
                        timing=False
                        if probe.complete():parts=[probe.metadata]
                        elif size==len(parts[0])+len(raw):parts.append(raw)
                        else:
                            if retry is None:retry=readers.enter_context(open_compressed(path))
                            _read_exact(retry,offset-retry_at,keep=False)
                            parts=_read_exact(retry,size)
                            retry_at=offset+size
                            current=path.stat()
                            if (current.st_dev,current.st_ino,current.st_size,current.st_mtime_ns)!=(
                                    st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns):
                                raise OSError('compressed source replaced during metadata fallback')
                    offset+=size;line_no+=1
                    if skipped:continue
                    try:
                        row=_decode(parts,timing)
                        if timing and row is None:continue
                        if not isinstance(row,dict):raise ValueError('record must be an object')
                        if row.get('type')=='event_msg' and isinstance(row.get('payload'),dict) and row['payload'].get('type') not in (
                                'task_started','task_complete','turn_aborted','token_count','thread_settings_applied','model_rerouted',
                                'item_completed'):continue
                        batch.append((line_no,row,None))
                    except (ValueError,TypeError) as exc:batch.append((line_no,None,str(exc)[:300]))
                raw=parts=None
                with self.store.transaction() as db:
                    for number,row,invalid in batch:
                        try:
                            if invalid:raise ValueError(invalid)
                            inserted+=self.consume(db,row,state,str(path),number)
                        except (ValueError,TypeError,KeyError) as exc:
                            error='invalid_record';state['invalid_records']=state.get('invalid_records',0)+1
                            self.store.issue(str(path),number,'invalid_record',str(exc)[:300])
                    self._save_compressed(db,path,st,head,offset,line_no,state,error)
            if retry is not None and not retry.seekable():
                # Let an external decoder finish without a broken output pipe.
                while retry.read(READ_BYTES):pass
        after=path.stat()
        state['compressed_complete']=done and not self.stop.is_set() and error!='incomplete_compressed_record' and (after.st_size,after.st_mtime_ns)==(st.st_size,st.st_mtime_ns)
        if not state['compressed_complete'] and not self.stop.is_set():error=error or 'compressed_source_changed'
        with self.store.transaction() as db:self._save_compressed(db,path,st,head,offset,line_no,state,error)
        return {'bytes_read':offset,'inserted':inserted,'error':error}

    def _save_compressed(self,db,path,st,head,offset,line_no,state,error):
        # Offset is in decompressed bytes; physical compressed size is separate.
        db.execute('''INSERT INTO sources VALUES (?,?,?,?,?,?,?,?,?,1)
            ON CONFLICT(path) DO UPDATE SET device=excluded.device,inode=excluded.inode,
            head_hash=excluded.head_hash,offset=excluded.offset,line=excluded.line,
            state=excluded.state,last_seen=excluded.last_seen,error=excluded.error,available=1''',
            (str(path),st.st_dev,st.st_ino,head,offset,line_no,json.dumps(state),time.time(),error))

    def consume(self, db, row, state, path, line):
        kind=row.get("type")
        p=row.get("payload") or {}
        if not isinstance(p,dict):
            raise ValueError("payload is not an object")
        try:
            at=timestamp(row.get("timestamp"))
        except ValueError:
            at=None
        lifecycle=kind=='event_msg' and p.get('type') in ('task_started','task_complete','turn_aborted')
        if not lifecycle:advance_pending(state,kind,p)
        ordinal=row.get("ordinal",line-1)
        if kind=="session_meta":
            if not state.get("root"):
                source=p.get("source")
                nested=((source.get("subagent") or {}).get("thread_spawn") or {}) if isinstance(source,dict) else {}
                state["root"]={"id":p.get("id") or p.get("thread_id"),
                    "parent_id":p.get("parent_thread_id") or nested.get("parent_thread_id"),
                    "forked_from_id":p.get('forked_from_id'),
                    "boundary":p.get("subagent_history_start_ordinal") or 0,
                    "created_at":timestamp(p.get("timestamp")) if p.get("timestamp") else at,
                    "provider":p.get("model_provider") or "unknown",
                    "account":digest(p.get("creator_account_id") or "local-unknown-account")[:24]}
                root=state["root"]
                if not root["id"]:
                    raise ValueError("session header has no thread id")
                unknown=digest("local-unknown-account")[:24]
                existing=db.execute("SELECT account_scope,provider,parent_id FROM threads WHERE id=?",(root["id"],)).fetchone()
                if existing:
                    for column,field,missing in (('account_scope','account',unknown),('provider','provider','unknown'),
                                                  ('parent_id','parent_id',None)):
                        if existing[column] and existing[column]!=missing and root[field] and root[field]!=missing and existing[column]!=root[field]:
                            self.store.issue(path,line,'conflicting_'+column,'Session identity differs; first known field retained')
                db.execute("""INSERT INTO threads(id,session_id,parent_id,forked_from_id,cwd,provider,
                          account_scope,source,created_at,updated_at,metadata_source) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                          ON CONFLICT(id) DO UPDATE SET parent_id=COALESCE(threads.parent_id,excluded.parent_id),
                          session_id=COALESCE(threads.session_id,excluded.session_id),
                          metadata_source=CASE WHEN threads.metadata_source IS NULL OR threads.metadata_source='state_db'
                            THEN excluded.metadata_source ELSE threads.metadata_source END,
                          forked_from_id=COALESCE(threads.forked_from_id,excluded.forked_from_id),
                          provider=COALESCE(NULLIF(NULLIF(threads.provider,'unknown'),''),excluded.provider),
                          account_scope=COALESCE(NULLIF(NULLIF(threads.account_scope,?),''),excluded.account_scope),
                          source=COALESCE(NULLIF(NULLIF(threads.source,'null'),''),excluded.source),
                          cwd=COALESCE(threads.cwd,excluded.cwd),created_at=COALESCE(threads.created_at,excluded.created_at)""",
                          (root["id"],p.get("session_id"),root["parent_id"],p.get("forked_from_id"),p.get("cwd"),
                           root["provider"],root["account"],json.dumps(source),root["created_at"],at,"rollout",unknown))
                # Desktop assignments may have arrived before the first header.
                if existing is None:self._new_threads=True
            return 0
        root=state.get("root")
        if not root:
            if kind in ("token_usage_record","turn_context"):
                raise ValueError("data before session header")
            return 0
        inherited=ordinal<root["boundary"] or (p.get("thread_id") and p["thread_id"]!=root["id"])
        if not root["boundary"] and root.get("parent_id") and at is not None and root.get("created_at") is not None and at<root["created_at"]:
            inherited=True
        if inherited:
            # Inherited turn context still provides configuration for a child until
            # its own context is emitted, but inherited usage is never charged.
            if kind=="turn_context" and not state.get("model"):
                state["model"]=p.get("model")
            return 0
        tid=root["id"]
        if lifecycle:
            self._lifecycle(db,state,tid,p,at)
            return 0
        fork_history=(root.get('forked_from_id') and at is not None and root.get('created_at') is not None
                      and at<root['created_at'])
        if fork_history and kind=='response_item':return 0
        check=None if fork_history else peer_timing.track(state,tid,state.get('turn_id'),kind,p,at,ordinal)
        if kind=='response_item':
            # The slow path also accepts non-standard JSON field order.
            if p.get('role')=='user':
                p=receipt(p)
                if not p:return 0
            if p.get('type')=='question_reply':
                turn=state.get('turn_id')
                if isinstance(p.get('ids'),tuple) and in_turn(p,tid,turn):
                    for cid in p['ids']:remember_reply(db,tid,turn,cid,at)
                return 0
            ingest_timing(db,tid,state.get('turn_id'),at,p,path,ordinal)
            if check:peer_timing.save(db,check)
        elif kind=="turn_context":
            state.update(model=p.get("model"),turn_id=p.get("turn_id"))
            # An absent context tier must not erase the applied thread setting.
            if p.get('service_tier') is not None:state['service_tier']=p['service_tier']
            self._notice_model(state,at)
        elif kind=="event_msg":
            event=p.get("type")
            if event=="thread_settings_applied":
                settings=p.get("thread_settings") or p.get("settings") or p
                if "model" in settings:
                    state["model"]=settings["model"]
                if "service_tier" in settings:
                    state["service_tier"]=settings["service_tier"]
                self._notice_model(state,at)
            elif event=="model_rerouted":
                state.pop('observed_model',None)
                turn=p.get('turn_id') or p.get('turnId') or state.get('turn_id')
                target=p.get('to_model') or p.get('toModel')
                if turn and target:
                    self._notice_model(state,at,target)
                    self.store.set_state('model_reroute:'+tid+':'+turn,{
                        'thread_id':tid,'turn_id':turn,'from_model':p.get('from_model') or p.get('fromModel'),
                        'to_model':target,'reason':p.get('reason'),'at':at,
                        'source_path':path,'source_ordinal':ordinal,'scope':'turn_notice_not_per_response_confirmation'})
                    # The notice changes routing evidence even if usage is unchanged.
                    db.execute("UPDATE data_revisions SET revision=revision+1 WHERE name='usage'")
            elif event=="token_count":
                apply_evidence(db,state.pop("billing_pending",None),p,at)
                info=p.get("info") or {}
                if p.get("rate_limits"):
                    # History quota is a fallback; the official account client owns
                    # fresh quota snapshots. Never mistake a 2025 row for current.
                    previous=self.store.state("log_quota")
                    if at is not None and (not previous or at>=previous["at"]):
                        self.store.set_state("log_quota",{"at":at,"source":"rollout","data":p["rate_limits"]})
                if not info.get("last_token_usage"):
                    return 0
                if state.get("modern_seen"):
                    # This rollout has switched to the durable per-response
                    # ledger. Its token_count stream is a UI/context projection,
                    # may lag tool execution and exclude compaction, and cannot
                    # add further billable requests. Old-only prefixes remain.
                    state["ui_counter_events"]=state.get("ui_counter_events",0)+1
                    return 0
                last=info["last_token_usage"]
                if last.get("total_tokens",0)>0 and all(last.get(k,0)==0 for k in ("input_tokens","output_tokens","cached_input_tokens","reasoning_output_tokens")):
                    state["context_only_counters_skipped"]=state.get("context_only_counters_skipped",0)+1
                    return 0
                usage=normalize_usage(info["last_token_usage"])
                total=info.get("total_token_usage")
                counter=counter_signature(tid,state.get("turn_id"),usage,total)
                total=normalize_usage(total) if total else None
                if state.get("last_counter")==counter:
                    return 0
                state["last_counter"]=counter
                if state.get("last_modern_counter")==counter:
                    return 0
                modern=state.get("last_modern")
                if modern and at is not None and modern["at"] is not None and abs(at-modern["at"])<=5 and all(
                    usage[k]==modern["usage"].get(k) for k in FIELDS if k!="cache_write_input_tokens"):
                    # UI total counters may omit compaction usage. Match the
                    # adjacent response's own counts, not its cumulative scope.
                    return 0
                return self.add_usage(db,state,p,usage,total,at,path,ordinal,"legacy",counter)
        elif kind=="token_usage_record":
            if not isinstance(p.get("response_id"),str) or not p["response_id"]:
                raise ValueError("response usage has no valid response_id")
            usage=normalize_usage(p.get("usage"))
            total=p.get("thread_token_usage")
            counter=counter_signature(tid,p.get("turn_id") or state.get("turn_id"),usage,total)
            # Validate the whole counter before replacing legacy observations or
            # switching this source to the modern ledger. Keep the original
            # counter signature so replay identities do not change.
            total=normalize_usage(total) if total else None
            state["modern_seen"]=True
            state["last_modern_counter"]=counter
            state["last_counter"]=counter
            state["last_modern"]={"at":at,"usage":usage}
            # Some formats deliver token_count before the richer response event.
            db.execute("DELETE FROM usage WHERE kind='legacy' AND counter_key=?",(counter,))
            if at is not None:
                db.execute("""DELETE FROM usage WHERE kind='legacy' AND thread_id=? AND turn_id IS ?
                           AND ABS(at-?)<=5 AND input_tokens IS ? AND cached_input_tokens IS ?
                           AND output_tokens IS ? AND reasoning_output_tokens IS ? AND total_tokens IS ?""",
                           (tid,p.get("turn_id") or state.get("turn_id"),at,usage["input_tokens"],
                            usage["cached_input_tokens"],usage["output_tokens"],usage["reasoning_output_tokens"],usage["total_tokens"]))
            return self.add_usage(db,state,p,usage,total,at,path,ordinal,"response",counter)
        return 0

    def _lifecycle(self,db,state,tid,p,at):
        """Archive each turn independently. Start order owns the current task."""
        turn=p.get('turn_id') or state.get('turn_id')
        if not turn:return
        starting=p['type']=='task_started'
        first_start=starting and db.execute(
            'SELECT 1 FROM turns WHERE thread_id=? AND id=?',(tid,turn)).fetchone() is None
        if starting:
            db.execute("""INSERT INTO turns(id,thread_id,started_at,status) VALUES (?,?,?,?)
                ON CONFLICT(thread_id,id) DO UPDATE SET started_at=COALESCE(turns.started_at,excluded.started_at),
                status=CASE WHEN turns.status IN ('completed','interrupted') THEN turns.status ELSE 'active' END""",
                (turn,tid,at,'active'))
        else:
            db.execute("""INSERT INTO turns(id,thread_id,completed_at,status) VALUES (?,?,?,?)
                ON CONFLICT(thread_id,id) DO UPDATE SET completed_at=excluded.completed_at,status=excluded.status
                WHERE turns.completed_at IS NULL OR excluded.completed_at>=turns.completed_at""",
                (turn,tid,at,'completed' if p['type']=='task_complete' else 'interrupted'))
        row=db.execute('SELECT status,started_at,completed_at FROM turns WHERE thread_id=? AND id=?',
                       (tid,turn)).fetchone()
        start=row['started_at']
        previous=self.store.state('thread_activity:'+tid)
        latest=previous and previous['turn_id']
        def supersedes(other):
            if not other or other==turn:return True
            if start is None:return False
            prior=db.execute('SELECT started_at FROM turns WHERE thread_id=? AND id=?',(tid,other)).fetchone()
            if not prior or prior['started_at'] is None:return True
            # A fresh start can break a tie. A copied log can follow the
            # winner already recorded, but cannot crown a replayed old start.
            return start>prior['started_at'] or (start==prior['started_at'] and (first_start or turn==latest))

        # Each file has its own implicit turn for subsequent unlabelled
        # usage. An unrelated terminal must not consume pending evidence.
        cursor=state.get('turn_id')
        if not cursor or cursor==turn or (starting and supersedes(cursor)):
            state['turn_id']=turn
            state.pop('billing_pending',None)
            state.pop('peer_pending',None)
            if starting:state.pop('observed_model',None)
        activity_at=row['completed_at'] if row['status']!='active' else start
        if activity_at is not None and supersedes(latest):
            self.store.set_state('thread_activity:'+tid,{'turn_id':turn,'status':row['status'],'at':activity_at})

    def add_usage(self,db,state,p,usage,total,at,path,ordinal,kind,counter):
        root=state["root"]
        rid=p.get("response_id") if kind=="response" else None
        key="response:"+digest([root["account"],root["provider"],rid]) if rid else "legacy:"+digest([root["account"],root["id"],at,counter])
        turn=p.get("turn_id") or state.get("turn_id")
        old=db.execute("SELECT * FROM usage WHERE id=?",(key,)).fetchone()
        if old and any(old[k] is not None and usage[k] is not None and old[k]!=usage[k] for k in FIELDS):
            self.store.issue(path,ordinal,"conflicting_usage","Same response identity has different counts; keeping first observation")
            return 0
        if old:
            additions={k:usage[k] for k in FIELDS if old[k] is None and usage[k] is not None}
            if additions:
                usage=normalize_usage({**dict(old),**additions})
                db.execute('UPDATE usage SET '+','.join(k+'=?' for k in additions)+' WHERE id=?',(*additions.values(),key))
        inserted=0
        observed=p.get('model') if kind=='response' else None
        if old and observed and old['model_basis']=='response_model' and old['observed_model']!=observed:
            self.store.issue(path,ordinal,'conflicting_model','Different model on replay; first response retained')
            observed=old['observed_model']
        if old and observed and old['model_basis']!='response_model':
            db.execute("UPDATE usage SET observed_model=?,model_basis='response_model',source_path=?,source_ordinal=? WHERE id=?",(observed,path,ordinal,key))
        if not old:
            values=(key,rid,root["id"],turn,at,
                    state.get("model"),observed,"response_model" if observed else "configured",
                    p.get("service_tier") or state.get("service_tier"),kind,counter,
                    *(usage[k] for k in FIELDS),path,ordinal)
            db.execute("INSERT INTO usage VALUES ("+",".join("?" for _ in values)+")",values)
            inserted=1
        # Copied responses keep their first ledger owner. A later copy in
        # another task cannot supply that owner's subscription evidence.
        owner={'thread_id':root['id'],'turn_id':turn}
        same_owner=same_scope(owner,p) and (not old or (old['thread_id']==root['id'] and old['turn_id']==turn))
        if kind=='response' and same_owner and turn and state.get('turn_id') in (None,turn):
            state['billing_pending']={'id':key,'at':at,**owner,**usage}
        mode=p.get('billing_mode')
        if mode not in ('api','credits','included'):
            mode=funding(p.get('rate_limits')) if kind=='legacy' else None
        if mode and same_owner:billing_record(db,key,mode)
        if rid:observed=apply_to_usage(db,rid) or observed
        self._notice_model(state,at,observed,p.get('service_tier'))
        if total and at is not None:
            prev=db.execute("""SELECT s.at,u.kind FROM counter_snapshots s LEFT JOIN usage u
                              ON s.usage_id=u.id WHERE s.thread_id=?""",(root["id"],)).fetchone()
            if not prev or (kind=="response" and prev["kind"]!="response") or (
                at>=prev["at"] and (kind=="response" or prev["kind"]!="response")):
                db.execute("INSERT OR REPLACE INTO counter_snapshots VALUES (?,?,?,?,?)",
                           (root["id"],at,json.dumps(total),key,path))
        db.execute("""UPDATE threads SET configured_model=CASE WHEN updated_at IS NULL OR ?>=updated_at
                   THEN COALESCE(?,configured_model) ELSE configured_model END,
                   updated_at=MAX(COALESCE(updated_at,0),COALESCE(?,0)) WHERE id=?""",
                   (at,state.get("model"),at,root["id"]))
        return inserted
