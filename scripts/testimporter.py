import os
from pathlib import Path
from dotenv import load_dotenv
import requests
import base64
import hashlib
import urllib.parse


# script to walk through whole directory and subdirectories to import all files to booru

# Find the repository-root .env regardless of the shell's current directory.
env_path = Path(__file__).resolve().parents[1] / ".env"
load_dotenv(dotenv_path=env_path)
# --- SETTINGS ---
API_URL = os.getenv("SZURU_API_URL", "").rstrip("/")
USERNAME = os.getenv("SZURU_USER")
TOKEN = os.getenv("SZURU_TOKEN")
ROOT_DIR = os.getenv("ROOT_DIR")

ALLOWED_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webm", ".mp4", ".webp", ".pdf")

#Cache Session Data
# --- SESSION & CACHES ---
session = requests.Session()
verified_tags = set()

# --- API HELPERS ---
def ensure_tag(tag, category):
    """Create a missing tag or update an existing tag's category."""
    cache_key = (tag, category)
    if cache_key in verified_tags:
        return

    safe_tag = urllib.parse.quote(tag, safe="")
    # Szurubooru uses /tag/<name> for individual tags and /tags for creation.
    url = f"{API_URL}/tag/{safe_tag}"
    response = session.get(url)

    if response.status_code == 404:
        data = {"names": [tag], "category": category}
        response = session.post(f"{API_URL}/tags", json=data)
        if (
            response.status_code not in (200, 201)
            and "TagAlreadyExistsError" not in response.text
        ):
            print(f"[!] Failed creating tag {tag}: {response.text}")
            return
    elif response.status_code == 200:
        data = response.json()
        if data.get("category") != category:
            update_data = {"version": data.get("version"), "category": category}
            response = session.put(url, json=update_data)
            if response.status_code != 200:
                print(f"[!] Failed updating tag {tag}: {response.text}")
                return
    else:
        print(f"[!] Failed looking up tag {tag}: {response.text}")
        return

    verified_tags.add(cache_key)


def get_file_sha1(filepath):
    sha1 = hashlib.sha1()
    with open(filepath, "rb") as file:
        while chunk := file.read(65536):
            sha1.update(chunk)
    return sha1.hexdigest()


def scan_files(root_dir):
    file_map = {}
    print("--- Step 1: Scanning files ---")

    for root, dirs, files in os.walk(root_dir):
        for filename in files:
            if not filename.lower().endswith(ALLOWED_EXTENSIONS):
                continue

            filepath = os.path.join(root, filename)
            relative_path = os.path.relpath(root, root_dir)
            folder_tags = []
            if relative_path != ".":
                folder_tags = [
                    tag.lower().replace(" ", "_")
                    for tag in relative_path.split(os.sep)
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

            file_map[filepath] = {
                "filename": filename,
                "normal_tags": set(folder_tags),
                "artist_tags": set(artist_tags),
            }

    print(f"Found {len(file_map)} files to process.")
    return file_map


def process_file(filepath, info):
    filename = info["filename"]
    normal_tags = list(info["normal_tags"])
    artist_tags = list(info["artist_tags"])

    for tag in normal_tags:
        ensure_tag(tag, "default")
    for tag in artist_tags:
        ensure_tag(tag, "artist")

    final_tags = normal_tags + artist_tags
    print(f"\nProcessing: {filename}")
    print(f"Tags to apply: {final_tags}")

    # Cache only successful work so a later event can retry failed requests.
    try:
        file_sha1 = get_file_sha1(filepath)

        with open(filepath, "rb") as file:
            files = {"content": (filename, file)}
            response = session.post(f"{API_URL}/uploads", files=files)

            if response.status_code != 200:
                print(f"[!] Upload endpoint failed: {response.text}")
                return

            content_token = response.json()["token"]

            # 2. Try creating post
            post_data = {
                "contentToken": content_token,
                "safety": "safe",
                "tags": final_tags,
                "source": filename,
            }
            response = session.post(f"{API_URL}/posts", json=post_data)

            if response.status_code in (200, 201):
                post_id = response.json().get("id")
                print(f"  [+] Created new post #{post_id} successfully!")
            
            # 3. Handle Duplicate Post Conflict
            # This is the duplicate-upload error name returned by Szurubooru.
            elif "PostAlreadyUploadedError" in response.text:
                print("  [*] Post already exists on Szurubooru. Merging tags...")
                search_url = f"{API_URL}/posts?query=content-checksum:{file_sha1}"
                lookup_response = session.get(search_url)

                if lookup_response.status_code != 200:
                    print(f"  [!] Search failed for SHA-1: {lookup_response.text}")
                    return

                results = lookup_response.json().get("results", [])
                if not results:
                    print(
                        f"  [!] No post found matching "
                        f"content-checksum:{file_sha1}"
                    )
                    return

                current_post = results[0]
                post_id = current_post["id"]
                existing_tags = [
                    tag["names"][0]
                    for tag in current_post.get("tags", [])
                    if tag.get("names")
                ]
                merged_tags = list(set(existing_tags).union(set(final_tags)))
                update_payload = {
                    "version": current_post["version"],
                    "tags": merged_tags,
                }

                update_response = session.put(
                    f"{API_URL}/post/{post_id}", json=update_payload
                )
                if update_response.status_code == 200:
                    print(f"  [+] Merged tags into existing post #{post_id}!")
                    print(f"      Updated Tags: {merged_tags}")
                else:
                    print(
                        f"  [!] Failed to update tags on post #{post_id}: "
                        f"{update_response.text}"
                    )
            else:
                print(f"  [!] Post error: {response.text}")

    except Exception as error:
        print(f"[!] Error processing {filepath}: {error}")


# --- MAIN WATCH LOOP ---
def main():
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
    root_dir = str(root_path.resolve())

    #required 
    auth_str = f"{USERNAME}:{TOKEN}"
    auth_b64 = base64.b64encode(auth_str.encode()).decode()
    session.headers.update(
        {
            "Authorization": f"Token {auth_b64}",
            "Accept": "application/json",
        }
    )

    print(f"--- Monitoring folder: {root_dir} ---")
    file_map = scan_files(root_dir)
    print("--- Step 2: Uploading & Tagging ---")

    for filepath, info in file_map.items():
        process_file(filepath, info)

    print("\n--- Done ---")


if __name__ == "__main__":
    main()
