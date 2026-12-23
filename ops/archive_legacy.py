"""Explicit one-time archive of the frozen V1 message payloads. Never called at startup."""

import argparse
import gzip
import json
import sys

from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url

from app.v2 import tables as t
from app.v2.config import get_settings
from app.v2.migration import digest

MARKER = "storage:legacy"


def archive(conn, mode, stream):
    conn.execute(text("SET LOCAL timezone='UTC'"))
    if mode == "apply":
        conn.execute(text("SET LOCAL lock_timeout='2s'"))
        conn.execute(
            text("LOCK TABLE messages,legacy_message_links IN SHARE ROW EXCLUSIVE MODE")
        )
    if conn.scalar(select(t.system.c.value).where(t.system.c.key == MARKER)):
        raise ValueError("Legacy archive already applied")
    report = conn.execute(
        select(t.migrations.c.report).where(t.migrations.c.state == "verified")
    ).scalar_one()
    rows = [
        dict(r)
        for r in conn.execute(
            select(t.legacy_messages).order_by(t.legacy_messages.c.id)
        ).mappings()
    ]
    links = dict(
        conn.execute(
            text("""
        SELECT l.legacy_message_id,l.source_hash FROM legacy_message_links l
        JOIN messages s ON s.id=l.legacy_message_id AND s.chat_id=l.chat_id
        JOIN message_items m ON m.id=l.item_id AND m.chat_id=l.chat_id
          AND m.telegram_message_id=s.telegram_message_id
        JOIN message_revisions r ON r.id=l.revision_id AND r.item_id=m.id AND r.chat_id=m.chat_id
        JOIN incidents i ON i.id=l.incident_id AND i.chat_id=m.chat_id AND i.incident_key=m.incident_key
        JOIN checks c ON c.revision_id=r.id AND c.incident_id=i.id
                      AND c.source='legacy_provider_response'
    """)
        ).all()
    )
    checksum = digest(rows)
    if (
        not rows
        or len(rows) != len(links)
        or checksum != report["source_hashes"]["messages"]
        or any(links.get(r["id"]) != digest(r) for r in rows)
    ):
        raise ValueError("Incomplete migration or source mismatch")
    result = {"rows": len(rows), "source_sha256": checksum}
    if mode == "export":
        with gzip.GzipFile(fileobj=stream, mode="wb", mtime=0) as file:
            file.write(
                json.dumps(
                    rows, ensure_ascii=False, default=str, separators=(",", ":")
                ).encode()
            )
    elif mode in ("verify", "apply"):
        with gzip.GzipFile(fileobj=stream, mode="rb") as file:
            restored = json.load(file)
        if digest(restored) != checksum:
            raise ValueError("Archive mismatch")
        if mode == "apply":
            # Preserve V1 primary keys, foreign keys and moderation decisions.
            conn.execute(
                text(
                    "UPDATE messages SET text='',model_raw_json=NULL,model_reason=NULL"
                )
            )
            conn.execute(t.system.insert().values(key=MARKER, value=result))
    else:
        raise ValueError("Invalid archive mode")
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("export", "verify", "apply"))
    mode = parser.parse_args().mode
    url = make_url(get_settings().db_url.get_secret_value()).set(
        drivername="postgresql+psycopg"
    )
    engine = create_engine(url, hide_parameters=True)
    if mode == "export" and sys.stdout.isatty():
        parser.error("Redirect output to a private archive file")
    with engine.begin() as conn:
        if mode != "apply":
            conn.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            )
        result = archive(
            conn, mode, sys.stdout.buffer if mode == "export" else sys.stdin.buffer
        )
    if mode != "export":
        print(json.dumps(result))


if __name__ == "__main__":
    main()
