"""Read-only demo tool to inspect the last 10 stored DM messages in the database.

Used in the demo to prove to a teacher that E2EE Direct Messages are stored
as ciphertext only (text=NULL, envelope holds the AES-256-GCM payload).

Usage:
    python tools/show_db_messages.py [conversation_id]
"""

from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import db


def main() -> None:
    db.init_db()
    conv_id = int(sys.argv[1]) if len(sys.argv) > 1 else None
    if conv_id is not None:
        rows = db._run_query(
            """
            SELECT m.id, m.conversation_id, m.sender_id, COALESCE(u.username, 'system') AS sender,
                   m.e2ee, m.text, m.envelope, m.key_id, m.ts
            FROM messages m
            LEFT JOIN users u ON u.id = m.sender_id
            WHERE m.conversation_id = ?
            ORDER BY m.id DESC
            LIMIT 10
            """,
            (conv_id,),
            fetch="all",
        )
    else:
        rows = db._run_query(
            """
            SELECT m.id, m.conversation_id, m.sender_id, COALESCE(u.username, 'system') AS sender,
                   m.e2ee, m.text, m.envelope, m.key_id, m.ts
            FROM messages m
            JOIN conversations c ON c.id = m.conversation_id
            LEFT JOIN users u ON u.id = m.sender_id
            WHERE c.type = 'dm'
            ORDER BY m.id DESC
            LIMIT 10
            """,
            fetch="all",
        )

    if not rows:
        print("No DM messages found in database.")
        return

    print(f"Showing last {len(rows)} stored DM message(s) (read-only):")
    print("-" * 88)
    for r in rows:
        env = r.get("envelope") or ""
        env_preview = (env[:76] + "...") if len(env) > 76 else env
        print(
            f"id={r['id']} conv={r['conversation_id']} sender={r['sender']} "
            f"e2ee={bool(r.get('e2ee'))} key_id={r.get('key_id') or '-'}"
        )
        print(f"  text    : {r.get('text')!r}")
        print(f"  envelope: {env_preview or None} ({len(env)} bytes)")
    print("-" * 88)


if __name__ == "__main__":
    main()
