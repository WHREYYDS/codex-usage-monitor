import json, time
from .common import digest
def indexed_scopes(db, *, apply=False):
    """Recover blanks left by state-first imports, without reopening a single rollout."""
    unknown=digest("local-unknown-account")[:24]
    # A disabled, broken, or archived duplicate can veto a conflicting match
    # but cannot supply a new identity. Avoid fetching titles or cursor bodies.
    rows=db.execute("""
        WITH evidence AS (
            SELECT json_extract(state,'$.root.id') AS tid,
                   json_extract(state,'$.root.account') AS account,
                   json_extract(state,'$.root.provider') AS provider,
                   available=1 AND error IS NULL AS usable
            FROM sources WHERE json_valid(state)
        )
        SELECT tid, min(CASE WHEN usable AND e.provider=t.provider THEN e.account END) AS account,
               count(DISTINCT e.account) AS accounts, count(DISTINCT e.provider) AS providers,
               t.provider AS provider
        FROM evidence e JOIN threads t ON t.id=e.tid
        WHERE (t.account_scope IS NULL OR t.account_scope='' OR t.account_scope=?)
          AND t.metadata_source IN ('state_db','rollout') AND account<>?
        GROUP BY tid, t.provider HAVING max(usable)=1
    """,(unknown,unknown)).fetchall()
    report={'eligible':0,'conflict':0,'filled':0}
    for row in rows:
        account=row['account']
        if (row['accounts']!=1 or row['providers']!=1 or
                row['provider'] in (None,'','unknown') or not isinstance(account,str) or
                len(account)!=24 or any(c not in '0123456789abcdef' for c in account)):
            report['conflict']+=1
            continue
        report['eligible']+=1
        if apply:
            report['filled']+=db.execute("""UPDATE threads SET account_scope=?
                WHERE id=? AND provider=? AND (account_scope IS NULL OR account_scope='' OR account_scope=?)""",
                (account,row['tid'],row['provider'],unknown)).rowcount
    return report

def assign_project(store, thread_id, project_id, mode, effective_from=None, change_id=None):
    if mode not in ("all_history","from_time"):
        raise ValueError("mode must be all_history or from_time")
    if not store.one("SELECT id FROM threads WHERE id=?",(thread_id,)):
        raise KeyError("thread not found")
    if project_id is not None and not store.one("SELECT id FROM projects WHERE id=?",(project_id,)):
        raise ValueError("unknown project_id")
    if mode=="from_time" and effective_from is None:
        raise ValueError("from_time requires an explicit effective_from")
    if effective_from is not None and effective_from<0:
        raise ValueError("effective_from must be nonnegative")
    with store.transaction() as db:
        if mode=="all_history":
            db.execute("DELETE FROM assignments WHERE thread_id=?",(thread_id,))
            effective_from=0
        else:
            # The new decision replaces later accounting decisions, keeping history
            # before the chosen instant. No Codex project state is changed.
            db.execute("DELETE FROM assignments WHERE thread_id=? AND effective_from>=?",(thread_id,effective_from))
        db.execute("INSERT INTO assignments VALUES (?,?,?,?)",(thread_id,effective_from,project_id,"user_"+mode))
        if change_id is not None:
            change=db.execute("SELECT * FROM project_changes WHERE id=? AND thread_id=?",(change_id,thread_id)).fetchone()
            if not change or change["new_project_id"]!=project_id:
                raise ValueError("project change does not match this decision")
            db.execute("UPDATE project_changes SET resolved_at=?,resolution=? WHERE id=?",
                       (time.time(),mode,change_id))
    return {"thread_id":thread_id,"project_id":project_id,"mode":mode,"effective_from":effective_from,
            "applies_to":"thread and descendants without their own accounting assignment"}
