"""Secret-protected data export (for migrating to your own MongoDB).

Call on the DEPLOYED domain so it returns the real production data, e.g.:
    https://<your-app>/api/export/players?key=<EXPORT_TOKEN>

Protected by a shared secret (EXPORT_TOKEN env var) because the payload
contains password hashes. The response is a JSON array that `mongoimport`
can read directly (--jsonArray).
"""
import io
import json
import os
import zipfile

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response

from db import db

router = APIRouter(prefix="/export")

EXPORT_TOKEN = os.environ.get("EXPORT_TOKEN", "")


def _check(key: str):
    if not EXPORT_TOKEN or key != EXPORT_TOKEN:
        raise HTTPException(status_code=403, detail="Invalid or missing export key.")


async def _dump(collection: str, filename: str, key: str) -> Response:
    _check(key)
    docs = await db[collection].find({}).to_list(length=None)
    for d in docs:
        d.pop("_id", None)  # let MongoDB assign fresh _id on import (upsert on `id`)
    body = json.dumps(docs, ensure_ascii=False, indent=2, default=str)
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/players")
async def export_players(key: str = Query(...)):
    """All players incl. jersey_number, birthdate, spieler_id, email and password_hash."""
    return await _dump("players", "players_export.json", key)


@router.get("/all")
async def export_all(key: str = Query(...)):
    """Everything in ONE JSON file: {collection_name: [docs...]}."""
    _check(key)
    collections = [
        "players", "events", "attendance", "cashbox_payments",
        "carpools", "messages", "cashboxes", "settings", "reads",
    ]
    out = {}
    for col in collections:
        docs = await db[col].find({}).to_list(length=None)
        for d in docs:
            d.pop("_id", None)
        out[col] = docs

    # Integrated statistics (computed live from attendance + events + players).
    # Both the full history ("all") and the current calendar year ("season").
    from routers.stats import compute_stats
    players = out["players"]
    events = out["events"]
    attendance = out["attendance"]
    out["statistics"] = {
        "all": compute_stats(players, events, attendance, "all"),
        "season": compute_stats(players, events, attendance, "season"),
    }

    body = json.dumps(out, ensure_ascii=False, indent=2, default=str)
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="tus_backup.json"'},
    )


@router.get("/avatars")
async def export_avatars(key: str = Query(...)):
    """All player avatar images bundled into one ZIP (named by player id)."""
    import base64

    _check(key)
    ext_map = {
        "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
        "image/gif": "gif", "image/heic": "heic",
    }
    buf = io.BytesIO()
    count = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        players = await db.players.find({"avatar_file_id": {"$ne": None}}).to_list(length=None)
        for p in players:
            fid = p.get("avatar_file_id")
            if not fid:
                continue
            f = await db.files.find_one({"id": fid})
            if not f or not f.get("data_b64"):
                continue
            raw = base64.b64decode(f["data_b64"])
            ext = ext_map.get(f.get("mime"), "jpg")
            z.writestr(f"{p['id']}.{ext}", raw)
            count += 1
    if count == 0:
        raise HTTPException(status_code=404, detail="No avatars found.")
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="spieler_avatare.zip"'},
    )


@router.get("/{collection}")
async def export_collection(collection: str, key: str = Query(...)):
    """Generic export of any collection (events, rsvps, cashbox_payments, carpools, messages)."""
    allowed = {"events", "attendance", "rsvps", "cashbox_payments", "carpools", "messages", "cashboxes", "settings", "reads"}
    if collection not in allowed:
        raise HTTPException(status_code=404, detail="Unknown collection.")
    return await _dump(collection, f"{collection}_export.json", key)
