"""Prepare private, offline evaluation inputs. No API, .env, or source writes."""

import argparse
from collections import Counter
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3

from app.v2.content import normalize


def prepare(dataset, annotations):
    records = json.loads(Path(dataset).read_text(encoding="utf-8"))["records"]
    by_id = {r["id"]: r for r in records}
    connection = sqlite3.connect(
        Path(annotations).resolve().as_uri() + "?mode=ro", uri=True
    )
    connection.row_factory = sqlite3.Row
    try:
        labels = [
            dict(r)
            for r in connection.execute(
                "SELECT * FROM labels WHERE label IN ('SCAM','NOT_SCAM')"
            )
        ]
    finally:
        connection.close()
    result = []
    for label in labels:
        r = by_id[label["id"]]
        c = r["content"]
        text = normalize(r["text"] + "\n" + r["ocr_text"])
        moment = datetime.fromisoformat(r["telegram_date"])
        previous = []
        for candidate in records:
            stamp = datetime.fromisoformat(candidate["telegram_date"])
            body = normalize(candidate["text"] + "\n" + candidate["ocr_text"])
            cc = candidate["content"]
            if (
                r.get("user_id")
                and candidate["user_id"] == r["user_id"]
                and candidate["chat_id"] == r["chat_id"]
                and int(candidate["telegram_message_id"])
                < int(r["telegram_message_id"])
                and 0 <= (moment - stamp).total_seconds() <= 60
                and int(candidate["revision"]) == 1
                and 0 < len(body.strip()) <= 600
                and not cc.get("reply_context")
                and not cc.get("forwarded")
                and not cc.get("unsupported")
                and not (cc.get("image_file_id") and not candidate["ocr_text"])
                and not any(
                    e.get("type") == "custom_emoji" for e in cc.get("entities", [])
                )
            ):
                previous.append(
                    {
                        "message_id": int(candidate["telegram_message_id"]),
                        "text": body.strip(),
                        "publication_date": stamp.isoformat(),
                    }
                )
        previous = sorted(previous, key=lambda x: x["message_id"])[-3:]
        partial = []
        if c.get("unsupported"):
            partial.append("unsupported_media")
        if c.get("image_file_id") and not r["ocr_text"]:
            partial.append("image_unread")
        if (c.get("reply_context") or {}).get("incomplete"):
            partial.append("reply_context_incomplete")
        # Offline preparation does not pretend to resolve Telegram artwork.
        if any(e.get("type") == "custom_emoji" for e in c.get("entities", [])):
            partial.append("custom_emoji_unread")
        publication_context = [
            {
                "publication_index": 0,
                "forwarded": c.get("forwarded", False),
                "forward_source": c.get("forward_source"),
                "reply": c.get("reply_context"),
            }
        ]
        payload = {
            "moderation_profile": "ua_ch_refugees",
            "own_publication": [text],
            "links": c.get("links", []),
            "quoted_context": [],
            "publication_context": publication_context,
            "community_context": "",
            "publication_date": moment.isoformat(),
            "timezone": "Europe/Zurich",
            "incomplete_evidence": partial,
            "recent_author_messages": previous,
        }
        fingerprint = json.dumps(
            [text, publication_context], sort_keys=True, ensure_ascii=False
        )
        result.append(
            {
                "id": r["id"],
                "message_id": int(r["telegram_message_id"]),
                "label": label["label"],
                "note": label["note"],
                "split": "tuning",
                "review_source": "manual_local_ui",
                "near_duplicate_group": hashlib.sha256(
                    fingerprint.encode()
                ).hexdigest(),
                "payload": payload,
            }
        )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("annotations", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    rows = prepare(args.dataset, args.annotations)
    # Refuse to overwrite labels or a previous evaluation artifact.
    with args.output.open("x", encoding="utf-8") as output:
        for row in rows:
            output.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(
        json.dumps(
            {
                "labels": dict(Counter(r["label"] for r in rows)),
                "exact_groups": len({r["near_duplicate_group"] for r in rows}),
                "warning": "Tuning set; not a representative holdout or a model-quality result.",
            }
        )
    )


if __name__ == "__main__":
    main()
