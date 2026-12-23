"""KLMR extras rotation: swap a few extras per run with videos from the DJKLMR Drive library.

- The 72 `yt-*` tracks of KLMR OFFICIAL CHANNEL HD are fixed and never rotate.
- Each run, the SWAP extras that have been on air longest leave, and SWAP new ones from
  catalog/library.json come in (only scanned videos with real motion). Nothing is deleted:
  leavers go to the back of the queue and return later; media stays on Drive and R2.
- New media is copied Drive -> R2 (H.264/AAC MP4 with faststart, transcoded only if needed).
- catalog/schedule.json gets anchor = now, so Web and Roku start the new list at track 1.

    uv run --no-project --with google-api-python-client --with google-auth-oauthlib --with boto3 \
        python scripts/rotate_extras.py [--dry-run] [--no-push]

R2 keys come from env R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY (never from files in the repo).
Without them the run is a dry run.
"""
import argparse
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, r"C:\Ruta")

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "catalog"
ACTIVE, LIBRARY, STATE, SCHEDULE = (CATALOG / n for n in ("active.json", "library.json", "rotation.json", "schedule.json"))
PAUSE = CATALOG / "rotation.paused"  # while this file exists only --dry-run works (owner reviews first)
FFMPEG_DIR =Path(r"C:\Users\Arkaios\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0.2-full_build\bin")
R2_ACCOUNT = os.environ.get("R2_ACCOUNT_ID", "6537ec0e12dbf4fca196ff3e1128326e")
R2_BUCKET = os.environ.get("R2_BUCKET", "klmr-vault-hd")
R2_PUBLIC = os.environ.get("R2_PUBLIC_URL", "https://pub-00ab8b5a231a4f97a7c0cfc929a33773.r2.dev").rstrip("/")
R2_PREFIX = "videos-rotacion"
SWAP = int(os.environ.get("KLMR_ROTATION_SWAP", "24"))  # weekly change since 2026-11-17 (Mondays 5 a.m.)
STATIC_MOTION = 8.5
LOCAL_VIDEOS = Path(r"C:\DJKLMR\Videos")  # exact copy of the Drive folder; only ever read, never written
OTHER_PRIORITY = 9  # library entries carry "priority" 1-4 for the owner's folders (see drive_library.py)
# Owner's favourites: always in the base programme, never rotated out, whatever folder they sit in.
PINNED = {"drive-1g7xSPgSYbQW"}  # DJ Snake - Middle ft. Bipolar Sunshine (Dj Goust) — 2026-11-17
BLOCKED_FOLDER = re.compile(r"tech house comercial", re.I)  # another DJ's material, owner asked never to air it


def is_hd(item):
    """Roku HD floor: the encoded frame must be at least 720 pixels on its short side."""
    return min(item.get("width") or 0, item.get("height") or 0) >= 720


def title_key(text):
    """Comparable form of a file name or on-air title: no extension, underscores or punctuation."""
    stem = re.sub(r"\.(mp4|m4v|mov|mkv|webm|avi)$", "", text.strip(), flags=re.I).replace("_", " ")
    return re.sub(r"[^a-z0-9]+", "", stem.lower())


def airable(entry):
    """Scanned with real motion, HD, and not a copy of an official-channel track."""
    return (entry.get("motion") or 0) > STATIC_MOTION and is_hd(entry) and not entry.get("duplicateOf")


def load(path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def track_id(drive_id):
    return f"drive-{drive_id[:12]}"


def describe(entry):
    stem = re.sub(r"\.(mp4|m4v|mov|mkv|webm|avi|mpg|mpeg|wmv)$", "", entry["name"], flags=re.I).replace("_", " ").strip()
    artist = stem.split(" - ", 1)[0].strip() if " - " in stem else "KLMR Vault"
    genre = entry["folder"].split("/")[0].upper()
    stem = re.sub(r"^\d+\.\s*", "", stem)  # drop playlist numbering like "36. "
    if re.fullmatch(r"(video[ _-]?\d+|facebook undefined.*)", stem, flags=re.I):  # export names carry no title
        stem = f"{genre.title()} · KLMR VJ Mix"
    return {"id": track_id(entry["driveId"]), "title": stem, "artist": artist, "genre": f"{genre} / KLMR HD",
            "badge": "CLOUDFLARE R2 VAULT HD", "youtubeId": None, "source": "drive",
            "duration": entry["duration"], "format": "mp4", "width": entry.get("width"), "height": entry.get("height")}


def init_state(active, library):
    """First run: today's extras are the on-air set (oldest first); the eligible library is the queue."""
    on_air = [t["id"] for t in active if not t["id"].startswith("yt-")]
    eligible = [e for e in library if (e.get("motion") or 0) > STATIC_MOTION and track_id(e["driveId"]) not in on_air]
    random.Random(2026).shuffle(eligible)
    return {"onAir": on_air, "queue": [e["driveId"] for e in eligible], "parked": {}, "hosted": [], "history": []}


def pick_incoming(state, library_by_id, retired_ids, count):
    """Next SWAP items from the queue: ("parked", track) already hosted, or ("library", entry) to copy."""
    incoming, skipped = [], []
    while state["queue"] and len(incoming) < count:
        item = state["queue"].pop(0)
        if item in state["parked"]:
            if item not in retired_ids and item not in state["onAir"] and is_hd(state["parked"][item]):
                incoming.append(("parked", state["parked"][item]))
            continue
        entry = library_by_id.get(item)
        if not entry or track_id(item) in retired_ids or track_id(item) in state["onAir"]:
            continue
        if entry.get("motion") is None:
            skipped.append(item)  # not scanned yet: keep it for a later run
            continue
        if airable(entry):
            incoming.append(("library", entry))
    state["queue"].extend(skipped)
    return incoming


def local_copy(entry):
    """The same file on the owner's disk (read only), when it is there with the size Drive reports."""
    path = LOCAL_VIDEOS / entry["folder"] / entry["name"]
    try:
        same = round(path.stat().st_size / 1e6, 1) == entry.get("sizeMB")
    except OSError:
        return None
    return path if same else None


def ensure_on_r2(entry, s3, dry_run, hosted):
    key = f"{R2_PREFIX}/{track_id(entry['driveId'])}.mp4"
    url = f"{R2_PUBLIC}/{key}"
    if dry_run or entry["driveId"] in hosted:
        return url
    with tempfile.TemporaryDirectory() as tmp:
        src, out = local_copy(entry), Path(tmp) / "out.mp4"
        if src is None:
            import boveda_drive
            from googleapiclient.http import MediaIoBaseDownload
            svc = boveda_drive.servicio()
            src = Path(tmp) / "src"
            with open(src, "wb") as fh:
                file_id = entry.get("fileId", entry["driveId"])  # driveId is the track identity, fileId the current file
                dl = MediaIoBaseDownload(fh, svc.files().get_media(fileId=file_id), chunksize=32 * 1024 * 1024)
                done = False
                while not done:
                    _, done = dl.next_chunk()
        codecs = subprocess.run([str(FFMPEG_DIR / "ffprobe.exe"), "-v", "error", "-show_entries", "stream=codec_name",
                                 "-of", "csv=p=0", str(src)], capture_output=True, text=True).stdout.split()
        copy_ok = "h264" in codecs and ("aac" in codecs or len(codecs) == 1)
        video = ["-c", "copy"] if copy_ok else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                                                "-vf", "scale='min(1920,iw)':-2", "-c:a", "aac", "-b:a", "192k"]
        subprocess.run([str(FFMPEG_DIR / "ffmpeg.exe"), "-v", "error", "-y", "-i", str(src), *video,
                        "-movflags", "+faststart", str(out)], check=True)
        s3.upload_file(str(out), R2_BUCKET, key, ExtraArgs={"ContentType": "video/mp4"})
    return url


def r2_client():
    key, secret = os.environ.get("R2_ACCESS_KEY_ID"), os.environ.get("R2_SECRET_ACCESS_KEY")
    if not key or not secret:
        return None
    import boto3
    return boto3.client("s3", endpoint_url=f"https://{R2_ACCOUNT}.r2.cloudflarestorage.com",
                        aws_access_key_id=key, aws_secret_access_key=secret, region_name="auto")


def git_publish(message):
    subprocess.run(["npm", "test"], cwd=ROOT, check=True, shell=True)
    subprocess.run(["git", "add", "catalog/active.json", "catalog/schedule.json", "app.js"], cwd=ROOT, check=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=ROOT, check=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=ROOT, check=True)


def prepare(library, active_ids, retired_ids, state, s3):
    """Copy the base programme to R2 ahead of the change. Nothing on air moves; safe to re-run."""
    todo = [e for e in library if e.get("priority", OTHER_PRIORITY) < OTHER_PRIORITY and airable(e)
            and e["driveId"] not in state["hosted"]
            and track_id(e["driveId"]) not in active_ids | retired_ids | set(state["parked"])]
    print(f"{len(todo)} videos de la base por subir a R2.", flush=True)
    for count, entry in enumerate(todo, 1):
        try:
            ensure_on_r2(entry, s3, False, state["hosted"])
        except Exception as exc:  # one bad file must not stop the batch; it is retried on the next run
            print(f"  [{count}/{len(todo)}] fallo:  {entry['name']}: {str(exc)[:160]}", flush=True)
            continue
        state["hosted"].append(entry["driveId"])
        save(STATE, state)
        print(f"  [{count}/{len(todo)}] subido: {entry['name']} ({entry['sizeMB']} MB)", flush=True)


def main():
    args = argparse.ArgumentParser()
    args.add_argument("--dry-run", action="store_true")
    args.add_argument("--no-push", action="store_true")
    args.add_argument("--prepare", action="store_true", help="only copy the base programme to R2")
    args.add_argument("--solo-base", action="store_true", help="add missing base videos without rotating extras")
    opts = args.parse_args()
    if PAUSE.exists() and not (opts.dry_run or opts.prepare):
        print(f"Rotación en pausa: borra {PAUSE.name} para reanudar.")
        return

    s3 = None if opts.dry_run else r2_client()
    dry_run = opts.dry_run or s3 is None
    active = load(ACTIVE)
    library = [e for e in load(LIBRARY, []) if not BLOCKED_FOLDER.search(e.get("folder", ""))]
    library_by_id = {e["driveId"]: e for e in library}
    retired_list = load(CATALOG / "retired.json", [])
    retired_ids = {r["track"]["id"] for r in retired_list}
    # A re-index can give a retired clip a new id; its title still matches, so it stays out of the programme.
    retired_titles = {title_key(r["track"]["title"]) for r in retired_list}
    library = [e for e in library if title_key(e["name"]) not in retired_titles]
    state = load(STATE) or init_state(active, library)
    active_ids = {t["id"] for t in active}
    if opts.prepare:
        if s3 is None:
            print("Sin llaves R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY: no se puede subir.")
            return
        prepare(library, active_ids, retired_ids, state, s3)
        return
    state["onAir"] = [tid for tid in state["onAir"] if tid in active_ids]  # drop tracks retired by hand
    # Base programme: every airable video of the owner's folders, always on air, in folder order.
    base = sorted((e for e in library if (e.get("priority", OTHER_PRIORITY) < OTHER_PRIORITY
                                          or track_id(e["driveId"]) in PINNED) and airable(e)
                   and track_id(e["driveId"]) not in retired_ids), key=lambda e: e["priority"])
    base_ids = [track_id(e["driveId"]) for e in base]
    base_set = set(base_ids) | {e["driveId"] for e in base}
    state["queue"] = [item for item in state["queue"] if item not in base_set]  # base never waits in the rotating queue
    known = set(state["queue"]) | set(state["parked"]) | {d for d in library_by_id if track_id(d) in state["onAir"]}
    fresh = [d for d, e in library_by_id.items() if d not in known and d not in base_set and airable(e)
             and track_id(d) not in active_ids]
    random.Random(len(state["queue"]) + len(fresh)).shuffle(fresh)
    state["queue"].extend(fresh)  # videos scanned after the queue was built join it here
    by_id = {t["id"]: t for t in active}

    # Rotating block: SWAP videos from the other electronic folders, replaced on every run.
    rotating = [tid for tid in state["onAir"] if tid not in base_set]
    # --solo-base publishes new base videos without touching the rotating block (no weekly swap).
    incoming = [] if opts.solo_base else pick_incoming(state, library_by_id, retired_ids, SWAP)
    missing_base = [e for e in base if track_id(e["driveId"]) not in by_id]
    if not incoming and not missing_base:
        print("Nada nuevo que rotar (biblioteca sin escanear o agotada).")
        return
    leaving = [] if opts.solo_base else rotating[:max(0, len(rotating) + len(incoming) - SWAP)]

    new_tracks = []
    for entry in missing_base:
        tid = track_id(entry["driveId"])
        if tid in state["parked"]:
            new_tracks.append(state["parked"][tid])
            continue
        url = ensure_on_r2(entry, s3, dry_run, state["hosted"])
        if not dry_run and entry["driveId"] not in state["hosted"]:
            state["hosted"].append(entry["driveId"])
        new_tracks.append({**describe(entry), "url": url, "mp4Url": url})
        print(f"  base:    {entry['name']} ({entry['folder']})")
    for kind, item in incoming:
        if kind == "parked":
            new_tracks.append(item)
            print(f"  regresa: {item['title']}")
            continue
        url = ensure_on_r2(item, s3, dry_run, state["hosted"])
        if not dry_run and item["driveId"] not in state["hosted"]:
            state["hosted"].append(item["driveId"])
        new_tracks.append({**describe(item), "url": url, "mp4Url": url})
        print(f"  entra:   {item['name']} ({item['folder']})")
    for tid in leaving:
        print(f"  sale:    {by_id[tid]['title'] if tid in by_id else tid}")

    for tid in leaving:  # leavers keep their metadata (already hosted on R2) and return from the queue later
        if tid in by_id:
            state["parked"][tid] = by_id[tid]
            state["queue"].append(tid)
    staying = [tid for tid in rotating if tid not in leaving]
    incoming_ids = [t["id"] for t in new_tracks if t["id"] not in base_set]
    state["onAir"] = list(dict.fromkeys(base_ids + staying + incoming_ids))
    state["history"] = (state["history"] + [{"at": int(time.time()), "in": [t["id"] for t in new_tracks], "out": leaving}])[-60:]

    fixed = [t for t in active if t["id"].startswith("yt-")]
    extras = {t["id"]: t for t in active if not t["id"].startswith("yt-")}
    extras.update({t["id"]: t for t in new_tracks})
    extras.update({tid: t for tid, t in state["parked"].items() if tid in state["onAir"]})
    new_active = list({t["id"]: t for t in (fixed + [extras[tid] for tid in state["onAir"] if tid in extras])}.values())
    for tid in state["onAir"]:
        state["parked"].pop(tid, None)

    if dry_run:
        print(f"[simulación] {len(new_active)} al aire ({len(fixed)} fijos + {len(new_active) - len(fixed)} extras). "
              "Nada se escribió: faltan R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY o se pidió --dry-run.")
        return
    save(ACTIVE, new_active)
    save(STATE, state)
    save(SCHEDULE, {"anchor": int(time.time())})
    subprocess.run(["node", "scripts/catalog.js", "check"], cwd=ROOT, check=True, shell=True)
    if not opts.no_push:
        git_publish(f"chore(rotacion): entran {len(new_tracks)} extras, salen {len(leaving)}")
    print("Rotación publicada." if not opts.no_push else "Rotación preparada (sin publicar).")


if __name__ == "__main__":
    main()
