"""
Google Drive Sync Engine — Synchronize stories & chapters from Google Drive to Supabase and Cloudflare R2.

Features:
- Dynamic discovery of story folders from Google Drive root directory.
- Filters out incomplete / in-progress uploads automatically.
- Smart incremental sync: only uploads new or missing chapters.
- On-demand chapter file listing (only queries chapter files for the active story).
- Concurrent downloads from Google Drive CDN and uploads to Cloudflare R2.
- Direct REST bulk upsert to Supabase PostgreSQL (stories & chapters).
"""

import os
import sys
import re
import json
import time
import argparse
import urllib.request
import urllib.error
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from dotenv import load_dotenv
import boto3
from botocore.config import Config

# Fix Windows console UTF-8 output & ensure unbuffered output
if sys.platform == "win32":
    import io
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    else:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace", line_buffering=True)

# Load environment variables
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ENV_PATH = os.path.join(REPO_ROOT, ".env")
load_dotenv(ENV_PATH)

from supabase_client import (
    _rest,
    upsert_story,
    upsert_chapter,
    get_story_by_slug,
    get_story_chapters_index,
    update_story_total_chapters,
    update_story_scrape_progress,
    resolve_story_slug,
)
from r2_uploader import upload_cover, get_public_url

CF_ACCOUNT_ID = os.environ["CF_ACCOUNT_ID"]
R2_ACCESS_KEY_ID = os.environ["R2_ACCESS_KEY_ID"]
R2_SECRET_ACCESS_KEY = os.environ["R2_SECRET_ACCESS_KEY"]
R2_BUCKET_NAME = os.environ.get("R2_BUCKET_NAME", "reader-hub-data")
R2_PUBLIC_DOMAIN = os.environ["R2_PUBLIC_DOMAIN"]

GDRIVE_API_KEY = os.environ.get("GDRIVE_API_KEY", "").strip()
DEFAULT_GDRIVE_FOLDER_ID = os.environ.get("GDRIVE_FOLDER_ID", "1uPJa3foQzfWY5froj7EqAZC_M7CY5hfp")


def get_r2_client():
    """Create S3 client for Cloudflare R2."""
    return boto3.client(
        "s3",
        endpoint_url=f"https://{CF_ACCOUNT_ID}.r2.cloudflarestorage.com",
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        region_name="auto",
        config=Config(
            retries={"max_attempts": 3, "mode": "adaptive"},
            s3={"addressing_style": "path"},
            max_pool_connections=50,
        ),
    )


def download_file_bytes(file_id: str, max_retries: int = 3) -> bytes:
    """Download binary/text content of a file from Google Drive direct CDN."""
    url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    req = urllib.request.Request(url, headers=headers)
    
    for attempt in range(max_retries):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                delay = (attempt + 1) * 3
                time.sleep(delay)
                continue
            raise
        except Exception:
            if attempt < max_retries - 1:
                time.sleep((attempt + 1) * 2)
                continue
            raise


def parse_chapter_number(filename: str) -> int | None:
    """Extract chapter number from filename (e.g. 0001_chuong-1-title.txt -> 1)."""
    # 1. Leading digits
    m = re.match(r"^(\d+)", filename)
    if m:
        return int(m.group(1))
    # 2. Pattern: chuong-123 or chuong_123
    m = re.search(r"(?i)chuong[-_\s]*(\d+)", filename)
    if m:
        return int(m.group(1))
    # 3. Trailing digits before .txt
    m = re.search(r"(\d+)(?:\.txt)?$", filename, flags=re.IGNORECASE)
    if m:
        return int(m.group(1))
    return None


class GoogleDriveClient:
    """Headless Playwright wrapper for querying Google Drive Internal API."""

    def __init__(self, root_folder_id: str):
        self.root_folder_id = root_folder_id
        self._pw = None
        self._browser = None
        self._page = None
        self._api_key = GDRIVE_API_KEY

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        self._page = self._browser.new_page()

        def _capture_key(request):
            if self._api_key:
                return
            if "drivefrontend-pa.clients6.google.com" in request.url:
                qs = parse_qs(urlparse(request.url).query)
                if qs.get("key"):
                    self._api_key = qs["key"][0].strip()

        self._page.on("request", _capture_key)
        self._page.goto(f"https://drive.google.com/drive/folders/{self.root_folder_id}", timeout=30000)
        self._page.wait_for_timeout(3000)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._browser:
            self._browser.close()
        if self._pw:
            self._pw.stop()

    def list_folder_items(self, folder_id: str) -> list[dict]:
        """Fetch all items inside a Google Drive folder using internal API."""
        if not self._api_key:
            raise RuntimeError(
                "Missing Google Drive API key: set GDRIVE_API_KEY in .env or allow Drive frontend requests to load."
            )
        list_items_js = """
        async ([targetFolderId, apiKey]) => {
            let allItems = [];
            let pageToken = "";
            do {
                const payload = [
                    [null,null,null,null,0,null,null,null,null,null,null,null,null,null,null,null,null,null,null,null,null,0,null,null,[4,1,1],null,null,null,null,null,null,null,null,null,null,[[1]],null,null,null,null,null,null,null,[[targetFolderId,0]]],
                    [100, pageToken, [2,5]]
                ];
                const res = await fetch(`https://drivefrontend-pa.clients6.google.com/v1/items:list?key=${encodeURIComponent(apiKey)}`, {
                    method: "POST",
                    headers: {
                        "Content-Type": "application/json+protobuf",
                        "x-goog-drive-client-version": "drive.web-frontend_20260910.12_p2",
                        "x-goog-fieldmask": "items(id,title,mime_type,file_size),continuation_token"
                    },
                    body: JSON.stringify(payload)
                });
                const data = await res.json();
                if (data && data[0]) {
                    for (const it of data[0]) {
                        allItems.push({
                            id: it[0],
                            title: it[2],
                            mimeType: it[3],
                            fileSize: it[13] || 0
                        });
                    }
                }
                pageToken = (data && data[1]) ? data[1] : "";
            } while (pageToken);
            return allItems;
        }
        """
        return self._page.evaluate(list_items_js, [folder_id, self._api_key])

    def discover_stories(self) -> list[dict]:
        """
        Quick scan: lists subfolders in root and inspects their direct contents
        to check if info.json, cover, and chapters folder exist.
        Does NOT fetch chapter files upfront (keeps discovery under 5 seconds).
        """
        print(f"📡 [GDrive] Kết nối Google Drive để quét thư mục: {self.root_folder_id}...", flush=True)
        root_items = self.list_folder_items(self.root_folder_id)
        subfolders = [
            it for it in root_items
            if it["mimeType"] == "application/vnd.google-apps.folder" and it["title"] != "_test_probe"
        ]
        print(f"  🔍 Phát hiện {len(subfolders)} thư mục con trên Drive. Đang kiểm tra cấu trúc...", flush=True)

        stories = []
        for sf in subfolders:
            sub_items = self.list_folder_items(sf["id"])
            info_file = next((it for it in sub_items if it["title"] == "info.json"), None)
            cover_file = next((it for it in sub_items if "cover" in it["title"].lower()), None)
            chapters_folder = next(
                (it for it in sub_items if it["title"] == "chapters" and it["mimeType"] == "application/vnd.google-apps.folder"),
                None
            )

            is_complete = bool(info_file and cover_file and chapters_folder)
            stories.append({
                "folder_name": sf["title"],
                "folder_id": sf["id"],
                "info_file_id": info_file["id"] if info_file else None,
                "cover_file_id": cover_file["id"] if cover_file else None,
                "cover_filename": cover_file["title"] if cover_file else None,
                "chapters_folder_id": chapters_folder["id"] if chapters_folder else None,
                "is_complete": is_complete,
            })

        return stories


def sync_single_story(
    story_meta: dict,
    gdrive_client: GoogleDriveClient,
    force: bool = False,
    workers: int = 20
) -> dict:
    """
    Sync a single complete story:
    1. Read info.json & upsert story in Supabase
    2. Upload cover to R2
    3. Fetch chapter files from Drive (on-demand)
    4. Diff check chapters against Supabase & R2
    5. Download text, format JSON, upload to R2 (concurrently)
    6. Bulk insert new chapters to Supabase
    7. Update story stats
    """
    folder_name = story_meta["folder_name"]
    print(f"\n" + "=" * 70, flush=True)
    print(f"📖 ĐỒNG BỘ TRUYỆN: {folder_name}", flush=True)
    print("=" * 70, flush=True)

    # 1. Đọc info.json
    try:
        raw_info = download_file_bytes(story_meta["info_file_id"])
        info = json.loads(raw_info.decode("utf-8"))
    except Exception as e:
        print(f"  ❌ Không đọc được info.json: {e}", flush=True)
        return {"slug": folder_name, "status": "failed", "error": str(e)}

    title = info.get("title", folder_name)
    slug = info.get("slug", folder_name)
    author = info.get("author", "Unknown")
    description = info.get("synopsis", "")
    
    raw_genres = info.get("genres")
    if isinstance(raw_genres, list):
        genres = [str(g).strip() for g in raw_genres if str(g).strip()]
    elif isinstance(raw_genres, str) and raw_genres.strip():
        genres = [g.strip() for g in re.split(r"[,/|;]+", raw_genres) if g.strip()]
    else:
        genres = ["Khác"]
    if not genres:
        genres = ["Khác"]

    status = info.get("status", "ongoing")
    source_url = f"https://drive.google.com/drive/folders/{story_meta['folder_id']}"
    slug = resolve_story_slug(base_slug=slug, source_name="gdrive", source_url=source_url)

    print(f"  Tiêu đề: {title}", flush=True)
    print(f"  Slug: {slug} | Tác giả: {author} | Nguồn: gdrive", flush=True)

    # 2. Xử lý ảnh bìa
    cover_url = None
    if story_meta.get("cover_file_id"):
        try:
            cover_data = download_file_bytes(story_meta["cover_file_id"])
            cover_ext = story_meta["cover_filename"].split(".")[-1].lower() if story_meta.get("cover_filename") else "jpg"
            if cover_ext not in ("jpg", "jpeg", "png", "webp"):
                cover_ext = "jpg"
            mime_type = f"image/{cover_ext}" if cover_ext != "jpg" else "image/jpeg"
            
            cover_url = upload_cover(slug, cover_data, mime_type)
            print(f"  🖼️  Ảnh bìa R2: {cover_url}", flush=True)
        except Exception as e:
            print(f"  ⚠️ Lỗi upload ảnh bìa: {e}", flush=True)

    # 3. Upsert Story vào Supabase
    story_db = upsert_story(
        title=title,
        slug=slug,
        author=author,
        description=description,
        cover_url=cover_url,
        source_url=source_url,
        source_name="gdrive",
        genres=genres,
        status=status,
    )
    story_id = story_db["id"] if isinstance(story_db, dict) and "id" in story_db else story_db
    print(f"  🗄️  Supabase Story ID: {story_id}", flush=True)

    # 4. Kiểm tra các chương đã có trong Supabase (Diff Check)
    existing_chapters = get_story_chapters_index(story_id)
    print(f"  Số chương hiện có trong Supabase: {len(existing_chapters)}", flush=True)

    # 5. Lấy danh sách chương trên Google Drive (on-demand)
    print(f"  📂 Đang lấy danh sách file chương từ Google Drive...", flush=True)
    gdrive_files = gdrive_client.list_folder_items(story_meta["chapters_folder_id"])
    
    # Deduplicate by chapter_number (tránh lỗi Postgres 21000)
    chapters_by_num = {}
    for f in gdrive_files:
        ch_num = parse_chapter_number(f["title"])
        if ch_num is not None:
            if ch_num not in chapters_by_num or f.get("fileSize", 0) > chapters_by_num[ch_num].get("file_size", 0):
                chapters_by_num[ch_num] = {
                    "chapter_number": ch_num,
                    "file_id": f["id"],
                    "filename": f["title"],
                    "file_size": f.get("fileSize", 0)
                }

    valid_chapters = list(chapters_by_num.values())
    valid_chapters.sort(key=lambda x: x["chapter_number"])
    total_drive_chapters = len(valid_chapters)
    print(f"  Số chương hợp lệ trên Google Drive: {total_drive_chapters}", flush=True)

    # Lọc ra danh sách chương cần đồng bộ
    chapters_to_sync = []
    for ch in valid_chapters:
        ch_num = ch["chapter_number"]
        if force or ch_num not in existing_chapters or not existing_chapters[ch_num].get("is_scraped"):
            chapters_to_sync.append(ch)

    if not chapters_to_sync:
        print(f"  ✅ Truyện đã ở trạng thái mới nhất! Không có chương mới nào cần nạp.", flush=True)
        update_story_total_chapters(story_id, total_drive_chapters)
        update_story_scrape_progress(story_id, total_drive_chapters)
        return {"slug": slug, "status": "up_to_date", "synced": 0, "total": total_drive_chapters}

    print(f"  🚀 Bắt đầu đồng bộ {len(chapters_to_sync)} chương mới/còn thiếu...", flush=True)

    # 6. Tải và xử lý từng chương (Đa luồng R2)
    r2 = get_r2_client()
    now_iso = datetime.now(timezone.utc).isoformat()

    def process_and_upload_chapter(ch_item):
        ch_num = ch_item["chapter_number"]
        file_id = ch_item["file_id"]
        
        # Tải text từ CDN
        raw_bytes = download_file_bytes(file_id)
        raw_text = raw_bytes.decode("utf-8", errors="ignore").replace("\r\n", "\n").replace("\r", "\n")
        
        lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
        if not lines:
            raise ValueError(f"File rỗng: {ch_item['filename']}")
            
        first_line = lines[0]
        if re.match(r"(?i)^chương\s+\d+", first_line):
            ch_title = first_line
            paragraphs = lines[1:]
        else:
            ch_title = f"Chương {ch_num}: {first_line}"
            paragraphs = lines[1:] if len(lines) > 1 else lines
            
        word_count = sum(len(p.split()) for p in paragraphs)
        
        # Upload JSON lên Cloudflare R2
        r2_key = f"stories/{slug}/chapters/{ch_num}.json"
        json_body = json.dumps({
            "story_slug": slug,
            "chapter_number": ch_num,
            "title": ch_title,
            "paragraphs": paragraphs,
            "word_count": word_count,
            "scraped_at": now_iso
        }, ensure_ascii=False).encode("utf-8")
        
        r2.put_object(
            Bucket=R2_BUCKET_NAME,
            Key=r2_key,
            Body=json_body,
            ContentType="application/json; charset=utf-8",
            CacheControl="public, max-age=86400"
        )
        
        return {
            "story_id": story_id,
            "chapter_number": ch_num,
            "title": ch_title,
            "text_r2_url": get_public_url(r2_key),
            "word_count": word_count,
            "source_url": f"https://drive.google.com/file/d/{file_id}/view",
            "is_scraped": True,
            "scraped_at": now_iso
        }

    synced_rows = []
    completed_count = 0
    total_to_sync = len(chapters_to_sync)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(process_and_upload_chapter, item): item for item in chapters_to_sync}
        for future in as_completed(futures):
            item = futures[future]
            try:
                row = future.result()
                synced_rows.append(row)
                completed_count += 1
                if completed_count % 100 == 0 or completed_count == total_to_sync:
                    pct = (completed_count / total_to_sync) * 100
                    print(f"    ☁️  Đã tải lên R2: {completed_count}/{total_to_sync} chương ({pct:.1f}%)", flush=True)
            except Exception as e:
                print(f"    ❌ Lỗi xử lý chương {item['chapter_number']} ({item['filename']}): {e}", flush=True)

    # Sắp xếp lại trước khi chèn vào Supabase
    synced_rows.sort(key=lambda x: x["chapter_number"])

    # 7. Bulk insert vào Supabase theo lô 200 bản ghi
    print(f"  🗄️  Nạp {len(synced_rows)} chương vào Supabase...", flush=True)
    batch_size = 200
    for i in range(0, len(synced_rows), batch_size):
        batch = synced_rows[i:i + batch_size]
        _rest(
            "POST",
            "chapters",
            params="?on_conflict=story_id,chapter_number",
            body=batch
        )
        time.sleep(0.05)

    # 8. Cập nhật thống kê truyện
    max_num = max([ch["chapter_number"] for ch in valid_chapters], default=0)
    update_story_total_chapters(story_id, max_num)
    update_story_scrape_progress(story_id, max_num)

    print(f"  🎉 Hoàn tất đồng bộ truyện: {title} (+{len(synced_rows)} chương mới / Tổng {max_num} chương)", flush=True)
    return {"slug": slug, "status": "synced", "synced": len(synced_rows), "total": max_num}


def run_sync(folder_id: str = DEFAULT_GDRIVE_FOLDER_ID, slug_filter: str = None, force: bool = False, limit: int = None, workers: int = 20):
    """Orchestrate Google Drive dynamic synchronization."""
    print("=" * 70, flush=True)
    print("🚀 GOOGLE DRIVE DYNAMIC SYNC ENGINE", flush=True)
    print(f"Thư mục nguồn: https://drive.google.com/drive/folders/{folder_id}", flush=True)
    print("=" * 70, flush=True)

    with GoogleDriveClient(folder_id) as gdrive:
        # Bước 1: Quét thời gian thực toàn bộ thư mục Google Drive
        all_discovered = gdrive.discover_stories()
        
        # Phân loại truyện hoàn chỉnh và truyện chưa đầy đủ
        complete_stories = [s for s in all_discovered if s["is_complete"]]
        incomplete_stories = [s for s in all_discovered if not s["is_complete"]]

        print(f"\n📊 KẾT QUẢ QUÉT:", flush=True)
        print(f"  - Truyện hoàn chỉnh đủ điều kiện đồng bộ: {len(complete_stories)}", flush=True)
        print(f"  - Truyện chưa đủ cấu trúc (đang upload dở): {len(incomplete_stories)}", flush=True)
        for inc in incomplete_stories:
            missing = []
            if not inc["info_file_id"]: missing.append("info.json")
            if not inc["cover_file_id"]: missing.append("cover")
            if not inc["chapters_folder_id"]: missing.append("chapters/")
            print(f"    [SKIP - Upload dở] {inc['folder_name']}: thiếu {', '.join(missing)}", flush=True)

        # Lọc theo slug nếu có yêu cầu
        if slug_filter:
            complete_stories = [s for s in complete_stories if slug_filter.lower() in s["folder_name"].lower()]
            print(f"  - Áp dụng bộ lọc slug '{slug_filter}': còn {len(complete_stories)} truyện", flush=True)

        # Giới hạn số truyện nếu có
        if limit and limit > 0:
            complete_stories = complete_stories[:limit]
            print(f"  - Giới hạn xử lý: {limit} truyện đầu tiên", flush=True)

        # Bước 2: Đồng bộ từng truyện
        results = []
        start_all = time.time()

        for idx, story in enumerate(complete_stories, start=1):
            print(f"\n▶️ [{idx}/{len(complete_stories)}] Đang xử lý: {story['folder_name']}", flush=True)
            try:
                res = sync_single_story(story, gdrive_client=gdrive, force=force, workers=workers)
                results.append(res)
            except Exception as e:
                print(f"  ❌ Lỗi khi đồng bộ truyện {story['folder_name']}: {e}", flush=True)
                results.append({"slug": story["folder_name"], "status": "failed", "error": str(e)})

        duration = time.time() - start_all
        print("\n" + "=" * 70, flush=True)
        print(f"🏁 TỔNG KẾT ĐỒNG BỘ GOOGLE DRIVE (Thời gian: {duration:.1f}s)", flush=True)
        print("=" * 70, flush=True)
        total_new_chapters = sum(r.get("synced", 0) for r in results)
        for r in results:
            status_text = "Mới cập nhật" if r["status"] == "synced" else ("Đã mới nhất" if r["status"] == "up_to_date" else "Lỗi")
            print(f"  - {r['slug']:<45}: {status_text} (+{r.get('synced', 0)} chương / Tổng: {r.get('total', 0)})", flush=True)
        print(f"\nTổng số chương mới đã nạp thành công: {total_new_chapters} chương.", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Reader Hub — Google Drive Sync Engine")
    parser.add_argument("--folder-id", type=str, default=DEFAULT_GDRIVE_FOLDER_ID, help="Google Drive root folder ID")
    parser.add_argument("--slug", type=str, default=None, help="Sync only a specific story by slug/folder name")
    parser.add_argument("--force", action="store_true", help="Force re-sync chapters even if already scraped")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of stories to sync")
    parser.add_argument("--workers", type=int, default=20, help="Number of concurrent threads for R2 uploads")
    args = parser.parse_args()

    run_sync(
        folder_id=args.folder_id,
        slug_filter=args.slug,
        force=args.force,
        limit=args.limit,
        workers=args.workers
    )


if __name__ == "__main__":
    main()
