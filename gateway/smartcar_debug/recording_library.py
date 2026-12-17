"""Read-only inventory and explicit, additive MCAP index repair."""
import json
from pathlib import Path
import time

from .history import read_mcap
from .recording_storage import SEGMENT


def inventory(history, recorder, device_id):
    with history._lock:
        rows = history._conn().execute("""
            SELECT g.name,s.device_id FROM history_segments g
            JOIN history_sessions s USING(session_id)""")
        owners = dict(rows)
    current = other = 0
    pending = []
    for path in sorted(Path(recorder.folder).glob("*.mcap*")):
        match = SEGMENT.fullmatch(path.name)
        if not match or path.is_symlink() or not path.is_file():
            continue
        if path.name in owners:
            if owners[path.name] == device_id:
                current += 1
            else:
                other += 1
        else:
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            pending.append(dict(name=path.name, size_bytes=stat.st_size,
                                mtime=str(stat.st_mtime_ns),
                                active=recorder.active and recorder.session == match[1]))
    return dict(current=current, other=other, unindexed=pending)


def recover(history, recorder, body):
    name = body.get("name")
    match = SEGMENT.fullmatch(name) if isinstance(name, str) else None
    if not match or Path(recorder.folder).resolve() != history.recordings_dir:
        raise ValueError("分片名称或目录无效")
    sid, ordinal = match[1], int(match[2])
    path = history.recordings_dir / name

    def check():
        if path.is_symlink() or not path.is_file() or (recorder.active and recorder.session == sid):
            raise ValueError("分片不可用或正在录制")
        stat = path.stat()
        if (str(stat.st_mtime_ns), stat.st_size) != (body.get("mtime"), body.get("size_bytes")):
            raise ValueError("文件已变化，请重新扫描")

    check()
    data = read_mcap(path)
    src = data["source"]
    if (data["corrupt"] or data["bad_records"] or not data["sample_count"]
            or src.get("recording_session_id") != sid or int(src.get("ordinal", -1)) != ordinal
            or not src.get("device") or not src.get("build_id")):
        raise ValueError("分片损坏、无样本或缺少可信的录制标识")
    identity = (src["device"], src["build_id"], src.get("index", ""))
    start = int(src["started_at_ms"])
    first = int(src.get("segment_started_at_ms", start))
    last = int(data["end"].get("ended_at_ms", first + (data["last_us"]-data["first_us"])//1000))
    variables = history._normalize_variables([
        {**v, "encoding": v["metadata"].get("encoding"), "size": int(v["metadata"]["size"]) if v["metadata"].get("size") else None}
        for v in data["channels"].values()])
    now = int(time.time()*1000)
    db = history._conn()
    with history._lock, db:
        db.execute("BEGIN IMMEDIATE")
        check()
        old = db.execute("""SELECT device_id,build_id,index_digest,stopped_at FROM history_sessions
                            WHERE session_id=?""", (sid,)).fetchone()
        if old and (tuple(old[:3]) != identity or old[3] is None):
            raise ValueError("已有会话与文件不匹配或尚未停止")
        if db.execute("SELECT 1 FROM history_segments WHERE session_id=? AND ordinal=?",
                      (sid, ordinal)).fetchone():
            raise ValueError("分片已索引或序号冲突")
        if not old:
            db.execute("""INSERT INTO history_sessions
                (session_id,device_id,build_id,index_digest,started_at,folder,origin,variables_json,
                 reason,updated_at,source_anchor_us,epoch_anchor_ms)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid,*identity,start,str(path.parent),"recovered",json.dumps(variables),
                 "从 MCAP 恢复，事件和参数历史可能不完整",now,data["first_us"],first))
            for i, var in enumerate(variables):
                history._insert_variable(db, sid, var, i)
        db.execute("""INSERT INTO history_segments
            (session_id,ordinal,name,started_at,ended_at,started_us,ended_us,size_bytes,
             samples,complete,close_reason,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sid,ordinal,name,first,last,data["first_us"],data["last_us"],data["size_bytes"],
             data["sample_count"],int(data["complete"]),"recovered",now))
        db.execute("""UPDATE history_sessions SET status='incomplete',incomplete=1,
            stopped_at=max(coalesce(stopped_at,0),?),updated_at=?,
            (segments,samples)=(SELECT count(*),sum(samples) FROM history_segments WHERE session_id=?)
            WHERE session_id=?""", (last,now,sid,sid))
    return dict(recovered=name, session_id=sid, samples=data["sample_count"])


