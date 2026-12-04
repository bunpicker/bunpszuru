import os
from pathlib import Path
from dotenv import load_dotenv
import time
import requests
import base64
import hashlib
import urllib.parse
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler


#have image / file repo - automatically detect changes in the directories and auto upload / tag to szurubooru

# Find the repository-root .env regardless of the shell's current directory.
env_path = Path(__file__).resolve().parents[1] / ".env"
load_dotenv(dotenv_path=env_path)
# --- SETTINGS ---
API_URL = os.getenv("SZURU_API_URL", "").rstrip("/") #uses localhost
USERNAME = os.getenv("SZURU_USER")
TOKEN = os.getenv("SZURU_TOKEN")
ROOT_DIR = os.getenv("ROOT_DIR") 

ALLOWED_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.gif', '.webm', '.mp4', '.webp', '.pdf')

#Cache Session Data
# --- SESSION & CACHES ---
session = requests.Session()

verified_tags = set()
# File path -> (size, nanosecond mtime) for successfully processed files.
# This cache is intentionally in-memory and resets when the watcher restarts.
processed_files = {}


# --- API HELPERS ---
def ensure_tag(tag, category):
    """Create a missing tag or update an existing tag's category."""
    cache_key = (tag, category)
    if cache_key in verified_tags:
        return

    safe_tag = urllib.parse.quote(tag, safe="")
    # Szurubooru uses /tag/<name> for individual tags and /tags for creation.
    url = f"{API_URL}/tag/{safe_tag}"
    r = session.get(url)

    if r.status_code == 404:
        data = {"names": [tag], "category": category}
        r = session.post(f"{API_URL}/tags", json=data)
        if r.status_code not in (200, 201) and "TagAlreadyExistsError" not in r.text:
            print(f"[!] Failed creating tag {tag}: {r.text}")
            return
    elif r.status_code == 200:
        data = r.json()
        if data.get("category") != category:
            update_data = {"version": data.get("version"), "category": category}
            r = session.put(url, json=update_data)
            if r.status_code != 200:
                print(f"[!] Failed updating tag {tag}: {r.text}")
                return
    else:
        print(f"[!] Failed looking up tag {tag}: {r.text}")
        return

    verified_tags.add(cache_key)


def get_file_sha1(filepath):
    sha1 = hashlib.sha1()
    with open(filepath, "rb") as f:
        while chunk := f.read(65536):
            sha1.update(chunk)
    return sha1.hexdigest()


# --- PROCESS A SINGLE FILE ---
def process_single_file(filepath):
    """Upload supported files once per unchanged file version."""
    filename = os.path.basename(filepath)
    if not filename.lower().endswith(ALLOWED_EXTENSIONS):
        return

    # Watchdog can emit multiple events for one copy; compare its file version.
    file_key = os.path.normcase(os.path.abspath(filepath))
    try:
        file_stat = os.stat(filepath)
    except OSError as e:
        print(f"  [!] Could not access {filepath}: {e}")
        return

    # Size and high-resolution mtime distinguish changed files at the same path.
    file_version = (file_stat.st_size, file_stat.st_mtime_ns)
    if processed_files.get(file_key) == file_version:
        print(f"[*] Ignoring repeat event for unchanged file: {filepath}")
        return

    print(f"\n[+] New file detected: {filepath}")
    time.sleep(1)

    try:
        file_stat = os.stat(filepath)
    except OSError as e:
        print(f"  [!] Could not access {filepath}: {e}")
        return
    file_version = (file_stat.st_size, file_stat.st_mtime_ns)

    # --- Extract folder tags ---
    parent_dir = os.path.dirname(filepath)
    rel_path = os.path.relpath(parent_dir, ROOT_DIR)
    folder_tags = []
    if rel_path != ".":
        folder_tags = [
            t.lower().replace(" ", "_")
            for t in rel_path.split(os.sep)
        ]

    # --- Extract artist tags ---
    artist_tags = []
    if " - " in filename:
        name = filename.split(" - ")[0].strip().lower().replace(" ", "_")
        artist_tags.append(name)
    elif " 0 " in filename:
        name = filename.split(" 0 ")[0].strip().lower().replace(" ", "_")
        artist_tags.append(name)
    elif "- " in filename:
        name = filename.split("- ")[0].strip().lower().replace(" ", "_")
        artist_tags.append(name)
    elif " -" in filename:
        name = filename.split(" -")[0].strip().lower().replace(" ", "_")
        artist_tags.append(name)

    normal_tags = list(set(folder_tags))
    artist_tags = list(set(artist_tags))

    for t in normal_tags:
        ensure_tag(t, "default")
    for t in artist_tags:
        ensure_tag(t, "artist")

    final_tags = normal_tags + artist_tags
    print(f"    Tags to apply: {final_tags}")

    # Cache only successful work so a later event can retry failed requests.
    try:
        file_sha1 = get_file_sha1(filepath)

        with open(filepath, "rb") as f:
            files = {"content": (filename, f)}
            r = session.post(f"{API_URL}/uploads", files=files)

            if r.status_code != 200:
                print(f"  [!] Upload failed: {r.text}")
                return

            token = r.json()["token"]

            # 2. Try creating post
            post_data = {
                "contentToken": token,
                "safety": "safe",
                "tags": final_tags,
                "source": filename
            }

            r = session.post(f"{API_URL}/posts", json=post_data)

            if r.status_code in (200, 201):
                post_id = r.json().get("id")
                print(f"  [+] Created new post #{post_id} successfully!")
                processed_files[file_key] = file_version

            # 3. Handle Duplicate Post Conflict
            # This is the duplicate-upload error name returned by Szurubooru.
            elif "PostAlreadyUploadedError" in r.text:
                print("  [*] Post already exists on Szurubooru. Merging tags...")
                search_url = f"{API_URL}/posts?query=content-checksum:{file_sha1}"
                lookup_res = session.get(search_url)

                if lookup_res.status_code != 200:
                    print(f"  [!] Search failed for SHA-1: {lookup_res.text}")
                    return

                results = lookup_res.json().get("results", [])
                if not results:
                    print(f"  [!] No post found matching content-checksum:{file_sha1}")
                    return

                curr_post = results[0]
                post_id = curr_post["id"]

                existing_tags = [
                    t["names"][0] for t in curr_post.get("tags", []) if t.get("names")
                ]

                merged_tags = list(set(existing_tags).union(set(final_tags)))

                update_payload = {
                    "version": curr_post["version"],
                    "tags": merged_tags
                }

                put_res = session.put(
                    f"{API_URL}/post/{post_id}", json=update_payload
                )

                if put_res.status_code == 200:
                    print(f"  [+] Merged tags into existing post #{post_id}!")
                    print(f"      Updated Tags: {merged_tags}")
                    processed_files[file_key] = file_version
                else:
                    print(f"  [!] Failed to update post #{post_id}: {put_res.text}")

            else:
                print(f"  [!] Post error: {r.text}")

    except Exception as e:
        print(f"  [!] Error processing {filepath}: {e}")


# --- WATCHDOG EVENT HANDLER ---
class FolderWatchHandler(FileSystemEventHandler):
    def on_created(self, event):
        if not event.is_directory:
            process_single_file(event.src_path)

    def on_moved(self, event):
        # Triggers when a file is moved/pasted into the directory
        if not event.is_directory:
            process_single_file(event.dest_path)


# --- MAIN WATCH LOOP ---
if __name__ == "__main__":
    required_settings = {
        "SZURU_API_URL": API_URL,
        "SZURU_USER": USERNAME,
        "SZURU_TOKEN": TOKEN,
        "ROOT_DIR": ROOT_DIR,
    }
    missing_settings = [
        name for name, value in required_settings.items() if not value
    ]
    if missing_settings:
        raise SystemExit(
            "Missing required settings in the environment or repository "
            f".env: {', '.join(missing_settings)}"
        )

    root_path = Path(ROOT_DIR).expanduser()
    if not root_path.is_dir():
        raise SystemExit(f"ROOT_DIR is not an existing directory: {root_path}")
    ROOT_DIR = str(root_path.resolve())

    #required 
    auth_str = f"{USERNAME}:{TOKEN}"
    auth_b64 = base64.b64encode(auth_str.encode()).decode()
    session.headers.update(
        {
            "Authorization": f"Token {auth_b64}",
            "Accept": "application/json",
        }
    )

    print(f"--- Monitoring folder: {ROOT_DIR} ---")
    print("Press Ctrl+C to stop.")

    event_handler = FolderWatchHandler()
    observer = Observer()
    # recursive=True means it watches ALL subdirectories automatically
    observer.schedule(event_handler, str(root_path), recursive=True)
    observer.start()

    try:
        while True:
            time.sleep(1)  # Keeps main thread alive with near 0% CPU usage
    except KeyboardInterrupt:
        observer.stop()

    observer.join()