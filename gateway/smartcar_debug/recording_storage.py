"""Manual recording storage operations. Caller serializes against retention."""
import re
import shutil
from pathlib import Path

SEGMENT = re.compile(r"([0-9a-f]{32})-([0-9]+)\.mcap(?:\.incomplete)?")
TABLES = ("history_param_changes", "history_events", "history_variables",
          "history_segments", "history_sessions")


def storage(recorder):
    folder = Path(recorder.folder)
    disk = shutil.disk_usage(folder if folder.exists() else folder.parent)
    sizes = []
    for path in folder.glob("*.mcap*"):
        if SEGMENT.fullmatch(path.name) and not path.is_symlink() and path.is_file():
            try:
                sizes.append(path.stat().st_size)
            except FileNotFoundError:
                continue
    return dict(total=disk.total, free=disk.free, minimum=recorder.minimum,
                quota=recorder.quota, used=sum(sizes), count=len(sizes))


def remove_segment(history, recorder, device_id, name, expected_size):
    match = SEGMENT.fullmatch(name) if isinstance(name, str) else None
    if not match or type(expected_size) is not int or expected_size < 0:
        raise ValueError("无效的分片名称或大小")
    sid, ordinal = match[1], int(match[2])
    root = Path(recorder.folder).resolve()
    if root != history.recordings_dir:
        raise ValueError("录制目录不一致")
    path = root / name
    staged = root / (".deleting-" + name)
    with history._lock:
        db = history._conn()
        session = history.get_session(sid, include_segments=False)
        if (session["device_id"] != device_id or recorder.active and recorder.session == sid
                or session["status"] not in {"completed", "incomplete"}
                or session["stopped_at"] is None):
            raise ValueError("设备不匹配或录制尚未停止")
        if (path.is_symlink() or not path.is_file() or path.stat().st_size != expected_size
                or staged.is_symlink() or staged.exists()):
            raise ValueError("分片已变化或不存在，请刷新")
        rows = db.execute("SELECT ordinal,name FROM history_segments WHERE session_id=?", (sid,)).fetchall()
        if (ordinal, name) not in rows:
            raise ValueError("文件与录制索引不匹配")
        last = len(rows) == 1
        if last and any(p != path for p in history._segment_files(sid, root)):
            raise ValueError("录制包含未索引的分片，请先核对")
        path.rename(staged)
        try:
            with db:
                if last:
                    for table in TABLES:
                        db.execute(f"DELETE FROM {table} WHERE session_id=?", (sid,))
                else:
                    db.execute("DELETE FROM history_segments WHERE session_id=? AND ordinal=?", (sid, ordinal))
                    db.execute("""UPDATE history_sessions SET segments=?, incomplete=1,
                        status='incomplete', samples=(SELECT COALESCE(SUM(samples),0)
                        FROM history_segments WHERE session_id=?) WHERE session_id=?""",
                               (len(rows)-1, sid, sid))
        except BaseException:
            staged.rename(path)
            raise
        staged.unlink()
        return dict(deleted=name, session_removed=last, bytes=expected_size)


def recover_deletions(history, recorder):
    """Reconcile a crash between staging, the SQLite commit and unlink."""
    root = Path(recorder.folder).resolve()
    if root != history.recordings_dir:
        return
    for staged in root.glob(".deleting-*"):
        name = staged.name[len(".deleting-"):]
        match = SEGMENT.fullmatch(name)
        if not match or staged.is_symlink() or not staged.is_file():
            continue
        target = root / name
        if target.is_symlink() or target.exists():
            continue
        row = history._conn().execute(
            "SELECT 1 FROM history_segments WHERE session_id=? AND name=?", (match[1], name)
        ).fetchone()
        if row:
            staged.rename(target)
        else:
            staged.unlink()
