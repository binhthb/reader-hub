"""
Site Parsers â€” Per-site scraping and search logic (Scrapling branch)

Each parser handles the HTML structure of a specific source website.
"""

import re
import unicodedata
from abc import ABC, abstractmethod
from urllib.parse import quote, urljoin, urlparse
from bs4 import BeautifulSoup
from scrapling import Adaptor as Selector
from scrapling.parser import Adaptors
from scrapling.core.custom_types import TextHandlers

# Patch Adaptors (element list selector) to behave like Scrapy's SelectorList
Adaptors.attrib = property(lambda self: self[0].attrib if self else {})
Adaptors.getall = lambda self: [str(el) for el in self]

# Patch TextHandlers (text list selector) to have .get() and .getall()
TextHandlers.get = lambda self, default=None: self[0] if self else default
TextHandlers.getall = lambda self: list(self)

from sites_config import SITES, SiteConfig, get_site_by_url


def get_text(el) -> str:
    """Get full text content from a Scrapling Adaptor or Adaptors element.

    Uses lxml's text_content() which concatenates all descendant text nodes,
    unlike css('::text').get() which only returns the first direct text node.
    Works reliably with Scrapling's __slots__-based Adaptor class.
    """
    if el is None:
        return ""
    # Adaptors (list of elements) - get text from first element
    if isinstance(el, Adaptors):
        if not el:
            return ""
        return el[0]._root.text_content() or ""
    # Single Adaptor element
    if hasattr(el, '_root'):
        return el._root.text_content() or ""
    return str(el)


class BaseSiteParser(ABC):
    """Base class for site-specific parsers."""

    name: str = "base"
    config: SiteConfig = None

    def __init__(self, config: SiteConfig = None):
        if config:
            self.config = config
        elif self.name in SITES:
            self.config = SITES[self.name]

    @property
    def base_url(self) -> str:
        return self.config.base_url if self.config else ""

    # â”€â”€â”€ Abstract Methods â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    @abstractmethod
    def get_search_url(self, query: str) -> str:
        """Build the search URL for a query string."""
        ...

    @abstractmethod
    def parse_search_results(self, html: str) -> list[dict]:
        """
        Parse search results page.
        Returns: [{ title, slug, author, cover_url, source_url, source_name, genres }]
        """
        ...

    @abstractmethod
    def get_chapter_list_url(self, story_url: str, page: int = 1) -> str:
        ...

    @abstractmethod
    def parse_story_info(self, html: str, url: str) -> dict:
        ...

    @abstractmethod
    def parse_chapter_list(self, html: str) -> list[dict]:
        ...

    @abstractmethod
    def parse_chapter_content(self, html: str) -> dict:
        ...

    @abstractmethod
    def parse_max_pages(self, html: str) -> int:
        """Parse the total number of chapter list pages."""
        ...

    # â”€â”€â”€ Utility Methods â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    @staticmethod
    def clean_text(text: str) -> str:
        if not text:
            return ""
        text = unicodedata.normalize("NFC", text)
        text = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", text)
        text = re.sub(r"\s+", " ", text).strip()
        return text

    @staticmethod
    def canonical_source_key(url: str) -> str:
        """Generate a canonical key from an absolute URL to identify the chapter."""
        if not url:
            return ""
        # Remove scheme, trailing slash, queries, hash
        cleaned = url.split('#')[0].split('?')[0].rstrip('/')
        cleaned = re.sub(r'^https?://(www\.)?', '', cleaned)
        return cleaned.lower()

    @staticmethod
    def slugify(text: str) -> str:
        text = text.lower().strip()
        text = unicodedata.normalize("NFD", text)
        text = re.sub(r"[\u0300-\u036f]", "", text)
        text = text.replace("\u0111", "d").replace("\u0110", "d")
        text = re.sub(r"[^a-z0-9]+", "-", text)
        return text.strip("-")

    @staticmethod
    def count_words(paragraphs: list[str]) -> int:
        return sum(len(p.split()) for p in paragraphs)

    def make_absolute(self, url: str) -> str:
        """Convert relative URL to absolute using the site's base_url."""
        if url.startswith("http"):
            return url
        return urljoin(self.base_url, url)

    BASE_BLOCK_MARKERS = (
        "just a moment...",
        "cf-browser-verification",
        "checking your browser before accessing",
        "enable javascript and cookies to continue",
        "attention required! | cloudflare",
        "ddos protection by cloudflare",
    )

    def is_blocked(self, raw: str) -> bool:
        """Detect empty/truncated pages or common Cloudflare/anti-bot interstitials."""
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        if not raw or len(raw.strip()) < 200:
            return True
        low = raw.lower()
        return any(marker in low for marker in self.BASE_BLOCK_MARKERS)

    def extract_slug(self, url: str) -> str:
        """Fallback slug extraction from the last non-empty URL path segment."""
        path = urlparse(url).path.strip("/")
        if not path:
            return self.slugify(self.name)
        last = path.split("/")[-1]
        last = re.sub(r"\.(html?|php|aspx)$", "", last, flags=re.IGNORECASE)
        return self.slugify(last) or self.slugify(self.name)


# â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•
# TruyenFull Parser (truyenfull.vision)
# â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•

class TruyenFullParser(BaseSiteParser):
    name = "truyenfull"

    def get_search_url(self, query: str) -> str:
        template = (
            self.config.search_url_template
            if self.config and self.config.search_url_template
            else f"{self.base_url}/tim-kiem/?tukhoa={{query}}"
        )
        return template.replace("{query}", quote(query))

    def parse_search_results(self, html: str) -> list[dict]:
        page = Selector(html)
        results = []

        # Find truyen items using CSS selector
        for row in page.css(".list-truyen .row"):
            title_el = row.css(".truyen-title a")
            if not title_el:
                continue

            title = self.clean_text(get_text(title_el) or "")
            href = title_el.attrib.get("href", "")

            author_el = row.css(".author")
            author = self.clean_text(get_text(author_el) or "") if author_el else None

            cover_el = row.css("img")
            cover_url = cover_el.attrib.get("src") if cover_el else None

            results.append({
                "title": title,
                "slug": self.slugify(title),
                "author": author,
                "cover_url": cover_url,
                "source_url": self.make_absolute(href),
                "source_name": self.name,
                "source_display": self.config.display_name if self.config else "TruyenFull",
            })

        return results

    def get_chapter_list_url(self, story_url: str, page: int = 1) -> str:
        base = story_url.split('#')[0].rstrip('/')
        if page > 1:
            return f"{base}/trang-{page}/"
        return f"{base}/"

    def parse_story_info(self, html: str, url: str) -> dict:
        page = Selector(html)

        title_el = page.css("h3.title")
        title = self.clean_text(get_text(title_el) or "Unknown")

        author_el = page.css('a[itemprop="author"], .info a[itemprop="author"]')
        author = self.clean_text(get_text(author_el) or "") if author_el else None

        desc_el = page.css('.desc-text, div[itemprop="description"]')
        description = self.clean_text(get_text(desc_el) or "") if desc_el else None

        cover_el = page.css('div.book img, .info-holder img')
        cover_url = cover_el.attrib.get("src") if cover_el else None

        genres = [self.clean_text(get_text(g) or "") for g in page.css('a[itemprop="genre"], .info a[itemprop="genre"]')]

        info_el = page.css("span.text-success, span.text-primary, .info span.label")
        status_text = self.clean_text(get_text(info_el) or "") if info_el else ""
        status = "completed" if "HoÃ n" in status_text else "ongoing"

        return {
            "title": title, "slug": self.slugify(title), "author": author,
            "description": description, "cover_img_url": cover_url, "genres": genres,
            "status": status, "source_url": url, "source_name": self.name,
        }

    def parse_chapter_list(self, html: str) -> list[dict]:
        page = Selector(html)
        chapters = []
        seen = set()

        for link in page.css("#list-chapter a, ul.list-chapter li a"):
            href = link.attrib.get("href", "")
            text = self.clean_text(get_text(link) or "")

            match = re.search(r"[Cc]hương\s+(\d+)", text)
            if match:
                num = int(match.group(1))
                if num in seen:
                    continue
                seen.add(num)
                t_match = re.search(r"[Cc]hương\s+\d+\s*[:\-]\s*(.+)", text)
                title = t_match.group(1).strip() if t_match else text
                chapters.append({
                    "chapter_number": num,
                    "title": title,
                    "source_url": self.make_absolute(href),
                })

        return chapters

    def parse_max_pages(self, html: str) -> int:
        page = Selector(html)
        pagination = page.css(".pagination")
        if not pagination:
            return 1
        
        links = pagination.css("li a")
        max_page = 1
        for link in links:
            text = (get_text(link) or "").strip()
            if text.isdigit():
                max_page = max(max_page, int(text))
            elif "Cuá»‘i" in text or "Last" in text:
                href = link.attrib.get("href", "")
                match = re.search(r"trang-(\d+)", href)
                if match:
                    max_page = max(max_page, int(match.group(1)))
        
        return max_page

    def parse_chapter_content(self, html: str) -> dict:
        page = Selector(html)

        title_el = page.css("a.chapter-title, h2 span.chapter-text, .chapter-title")
        title = self.clean_text(get_text(title_el) or "")

        # For content manipulation, BeautifulSoup remains easier and safer
        soup = BeautifulSoup(html, "lxml")
        content_el = soup.select_one(".chapter-c, #chapter-c")
        if not content_el:
            return {"title": title, "paragraphs": [], "word_count": 0}

        # Remove unwanted elements
        for tag in content_el.find_all(["script", "style", "ins", "iframe", "div", "noscript"]):
            tag.decompose()

        paragraphs = []
        for br in content_el.find_all("br"):
            br.replace_with("\n")
        for line in content_el.get_text(separator="\n").split("\n"):
            text = self.clean_text(line)
            if text and len(text) > 1:
                paragraphs.append(text)

        return {"title": title, "paragraphs": paragraphs, "word_count": self.count_words(paragraphs)}


# â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•
# MeTruyenChu Parser (metruyenchuvn.com)
# â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•

class MeTruyenChuParser(BaseSiteParser):
    name = "metruyenchu"

    def get_search_url(self, query: str) -> str:
        template = (
            self.config.search_url_template
            if self.config and self.config.search_url_template
            else f"{self.base_url}/search?q={{query}}"
        )
        return template.replace("{query}", quote(query))

    def parse_search_results(self, html: str) -> list[dict]:
        page = Selector(html)
        results = []

        for row in page.css(".list-search .row, .search-result .row, .list .row, .truyen-list .item"):
            title_el = row.css("h3.title a, .truyen-title a, h3 a")
            if not title_el:
                continue

            title = self.clean_text(get_text(title_el) or "")
            href = title_el.attrib.get("href", "")

            author_el = row.css("a[href*='/tac-gia/'], .author a, .author, span.author")
            author = self.clean_text(get_text(author_el) or "") if author_el else None

            cover_el = row.css("img, a.cover img")
            cover_url = cover_el.attrib.get("src") if cover_el else None

            genre_els = row.css(".genre a, .tag a, a[href*='/the-loai/']")
            genres = [self.clean_text(get_text(g) or "") for g in genre_els]

            results.append({
                "title": title,
                "slug": self.slugify(title),
                "author": author,
                "cover_url": cover_url,
                "source_url": self.make_absolute(href),
                "source_name": self.name,
                "source_display": self.config.display_name if self.config else "MeTruyenChu",
                "genres": genres,
            })

        return results

    def get_chapter_list_url(self, story_url: str, page: int = 1) -> str:
        base = story_url.rstrip("/")
        if page == 1:
            return base
        # MeTruyenChu uses JS pagination API: /get/listchap/{id}?page={n}
        # scraper.py resolves the full URL using extract_story_id()
        # Return a placeholder; the actual API URL is constructed in scraper.py
        return f"{base}?page_api={page}"

    def parse_story_info(self, html: str, url: str) -> dict:
        page = Selector(html)

        title_el = page.css("h1.title, h1, h3.title")
        title = self.clean_text(get_text(title_el) or "Unknown")

        author_el = page.css("a[href*='/tac-gia/'], .author a")
        author = self.clean_text(get_text(author_el) or "") if author_el else None

        desc_el = page.css("#gioithieu, .intro, .scrolltext, .desc, .desc-text, .content")
        description = self.clean_text(get_text(desc_el) or "") if desc_el else None

        cover_el = page.css(".book-info-pic img, img[itemprop='image'], .media img, .book img, img.cover")
        cover_url = self.make_absolute(cover_el.attrib.get("src")) if cover_el and cover_el.attrib.get("src") else None

        genres = [self.clean_text(get_text(g) or "") for g in page.css("a.category, .genre a, a[href*='/the-loai/']")]

        return {
            "title": title, "slug": self.slugify(title), "author": author,
            "description": description, "cover_img_url": cover_url, "genres": genres,
            "status": "ongoing", "source_url": url, "source_name": self.name,
        }

    def parse_chapter_list(self, html: str) -> list[dict]:
        page = Selector(html)
        chapters = []
        seen_keys = set()

        for sequence_index, link in enumerate(page.css(
            "#chapter-list a, .list-chapter a, ul.list-chapters a, .chapters a, "
            "a[href*='/chuong-']"
        ), start=1):
            text = self.clean_text(get_text(link) or "")
            href = link.attrib.get("href", "")
            if not href:
                continue

            source_url = self.make_absolute(href)
            if "/chuong-" not in source_url:
                continue
            source_key = self.canonical_source_key(source_url)
            if not source_key or source_key in seen_keys:
                continue
            seen_keys.add(source_key)

            # Prefer URL-based number because MeTruyenChu titles can be malformed,
            # duplicated, or missing the "Chương N" text entirely.
            match = re.search(r"/chuong-(\d+)(?:\D|$)", source_url, re.IGNORECASE)
            if not match:
                match = re.search(r"[Cc]hương\s+(\d+)", text)
            num = int(match.group(1)) if match else None

            if num is not None:
                t_match = re.search(r"[Cc]hương\s+\d+\s*[:\-]\s*(.+)", text)
                title = t_match.group(1).strip() if t_match else text
            else:
                title = text or f"Chapter link {sequence_index}"

            chapters.append({
                "chapter_number": num,
                "sequence_index": sequence_index,
                "title": title,
                "source_url": source_url,
                "source_key": source_key,
            })

        return chapters

    def parse_chapter_content(self, html: str) -> dict:
        page = Selector(html)

        title_el = page.css("h2.current-chapter, .chapter-title h2, h2, .chapter-title, h1, .title-chapter")
        title = self.clean_text(get_text(title_el) or "")

        soup = BeautifulSoup(html, "lxml")
        content_el = soup.select_one(".truyen, #chapter-c, .chapter-c, .chapter-content, #article, .content, .content-inner")
        if not content_el:
            return {"title": title, "paragraphs": [], "word_count": 0}

        # Remove ads and unwanted elements
        for tag in content_el.find_all(["script", "style", "ins", "iframe", "noscript", "div", "center"]):
            if tag.name == "div" and not tag.get("class") and not tag.get("id"):
                continue
            tag.decompose()

        paragraphs = []
        for br in content_el.find_all("br"):
            br.replace_with("\n")
        for line in content_el.get_text(separator="\n").split("\n"):
            text = self.clean_text(line)
            if text and len(text) > 1:
                paragraphs.append(text)

        return {"title": title, "paragraphs": paragraphs, "word_count": self.count_words(paragraphs)}

    def parse_max_pages(self, html: str) -> int:
        page = Selector(html)
        pagination = page.css(".pagination, .paging, .page-nav")
        if not pagination:
            return 1
        
        links = pagination.css("a")
        max_page = 1
        for link in links:
            text = (get_text(link) or "").strip()
            if text.isdigit():
                max_page = max(max_page, int(text))
            
            onclick = link.attrib.get("onclick", "")
            if "page(" in onclick:
                match = re.search(r"page\(\d+,(\d+)\)", onclick)
                if match:
                    max_page = max(max_page, int(match.group(1)))
        
        return max_page
    
    def extract_story_id(self, html: str) -> str | None:
        """Extract story ID from MeTruyenChu page for pagination.

        Iterates links manually instead of using a CSS attribute selector
        containing parentheses, which can fail in some CSS parsers.
        Also tries to find story_id from script tags / data attributes as fallback.
        """
        page = Selector(html)
        pagination = page.css(".pagination, .paging")
        if pagination:
            for link in pagination.css("a"):
                onclick = link.attrib.get("onclick", "")
                if "page(" in onclick:
                    match = re.search(r"page\((\d+),", onclick)
                    if match:
                        story_id = match.group(1)
                        self._story_id = story_id
                        return story_id

        # Fallback: search for story_id in script tags or data attributes
        # Match patterns like: "story_id":60321 or "id":60321 or data-id="60321"
        match = re.search(r'(?:story_id|storyId|data-id|data-story)[=:]\s*["\'"]?(\d+)["\'"]?', html)
        if match:
            story_id = match.group(1)
            self._story_id = story_id
            return story_id
        # Match something like: /get/listchap/(\d+)
        match = re.search(r'/get/listchap/(\d+)', html)
        if match:
            story_id = match.group(1)
            self._story_id = story_id
            return story_id

        return None

    @staticmethod
    def extract_html_from_api_response(response_body: str) -> str:
        """Extract HTML from JSON API response for pagination.
        API at /get/listchap/{id}?page={n} returns {"data": "<html>"}"""
        import json
        import re
        import html
        
        body_cleaned = response_body.strip()
        # If it's wrapped in HTML/pre tags, extract the text inside the pre tag
        if "<pre" in body_cleaned.lower():
            match = re.search(r"<pre[^>]*>(.*?)</pre>", body_cleaned, re.DOTALL | re.IGNORECASE)
            if match:
                body_cleaned = match.group(1).strip()
        
        try:
            data = json.loads(body_cleaned)
            html_content = data.get("data", "")
            if html_content:
                return html_content
        except (json.JSONDecodeError, TypeError):
            pass
        return response_body

# â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•
# TruyenDich.AI Parser (truyendich.ai)
# â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•

class TruyenDichParser(BaseSiteParser):
    name = "truyendich"

    def get_search_url(self, query: str) -> str:
        template = (
            self.config.search_url_template
            if self.config and self.config.search_url_template
            else f"{self.base_url}/tim-kiem?q={{query}}"
        )
        return template.replace("{query}", quote(query))

    def parse_search_results(self, html: str) -> list[dict]:
        page = Selector(html)
        results = []

        for link in page.css("a[href*='/doc-truyen/']"):
            href = link.attrib.get("href", "")
            if not href or "/chuong-" in href:
                continue

            title_text = self.clean_text(get_text(link) or "")
            if not title_text:
                continue

            title = title_text
            author = None
            cover_url = None

            # Fallback for parent node search using BS4 since Scrapling DOM tree navigation is simple
            soup = BeautifulSoup(html, "lxml")
            link_soup = soup.find("a", href=href)
            if link_soup:
                parent = link_soup.find_parent(["div", "article"])
                if parent:
                    author_el = parent.select_one(".author, [class*='author']")
                    if author_el:
                        author = self.clean_text(author_el.get_text())

                    cover_el = parent.select_one("img")
                    if cover_el:
                        cover_url = cover_el.get("src")

            results.append({
                "title": title,
                "slug": self.slugify(title),
                "author": author,
                "cover_url": self.make_absolute(cover_url) if cover_url else None,
                "source_url": self.make_absolute(href),
                "source_name": self.name,
                "source_display": self.config.display_name if self.config else "TruyenDich.AI",
            })

        return results

    def get_chapter_list_url(self, story_url: str, page: int = 1) -> str:
        base = re.sub(r'/trang-\d+/?$', '', story_url.split('#')[0]).rstrip('/')
        if page > 1:
            return f"{base}/trang-{page}"
        return f"{base}/"

    def parse_story_info(self, html: str, url: str) -> dict:
        page = Selector(html)

        # Detect Convert version (/doc-truyen/cv/) if available
        effective_source_url = url
        if "/doc-truyen/cv/" not in url:
            cv_link = page.css("a[href*='/doc-truyen/cv/']")
            if cv_link:
                cv_href = cv_link[0].attrib.get("href")
                if cv_href:
                    effective_source_url = self.make_absolute(cv_href)
            else:
                soup = BeautifulSoup(html, "lxml")
                cv_a = soup.find("a", href=re.compile(r"/doc-truyen/cv/"))
                if cv_a and cv_a.get("href"):
                    effective_source_url = self.make_absolute(cv_a.get("href"))

        # Try JSON-LD first
        json_ld = page.css('script[type="application/ld+json"]')
        if json_ld:
            try:
                import json
                data = json.loads(get_text(json_ld) or "")
                if data.get("@type") == "Book":
                    title = data.get("name", "Unknown")
                    author = data.get("author", {}).get("name") if isinstance(data.get("author"), dict) else None
                    description = data.get("description", "")
                    cover_url = data.get("image", "")
                    genres = [data.get("genre")] if data.get("genre") else []
                    
                    return {
                        "title": title,
                        "slug": self.slugify(title),
                        "author": author,
                        "description": description,
                        "cover_img_url": self.make_absolute(cover_url) if cover_url else None,
                        "genres": genres,
                        "status": "ongoing",
                        "source_url": effective_source_url,
                        "source_name": self.name,
                    }
            except:
                pass

        if self.is_blocked(html) or self.is_trust_challenge(html):
            return {
                "title": "",
                "slug": self.extract_slug(url),
                "author": None,
                "description": None,
                "cover_img_url": None,
                "genres": [],
                "status": "ongoing",
                "source_url": effective_source_url,
                "source_name": self.name,
                "blocked": True,
            }

        title_el = page.css("h1, h1.title")
        raw_title = get_text(title_el) or ""
        title = self.clean_text(raw_title)
        if title in ("[]", "None", ""):
            title = "Unknown"

        author_el = page.css(".author, [class*='author']")
        author = self.clean_text(get_text(author_el) or "") if author_el else None

        desc_el = page.css(".prose, .description, [class*='description']")
        description = self.clean_text(get_text(desc_el) or "") if desc_el else None

        cover_el = page.css("img[alt*='bìa'], img[alt*='cover'], .cover img, img")
        cover_url = cover_el.attrib.get("src") if cover_el else None

        genres = [self.clean_text(get_text(g) or "") for g in page.css("a[href*='/the-loai/']")]

        slug = self.extract_slug(url)
        if title and title != "Unknown":
            computed_slug = self.slugify(title)
            if computed_slug:
                slug = computed_slug

        return {
            "title": title,
            "slug": slug,
            "author": author,
            "description": description,
            "cover_img_url": self.make_absolute(cover_url) if cover_url else None,
            "genres": genres,
            "status": "ongoing",
            "source_url": effective_source_url,
            "source_name": self.name,
        }

    def extract_slug(self, url: str) -> str:
        clean_url = url.split("?")[0].split("#")[0].rstrip("/")
        match = re.search(r"/(?:doc-truyen/(?:cv/)?|api/novels/)([^/]+)", clean_url)
        if match:
            return match.group(1)
        return clean_url.split("/")[-1]

    def get_chapter_api_url(self, story_url: str, chapter_number: int, edition_type: str = None) -> str:
        from urllib.parse import urlparse
        parsed = urlparse(story_url)
        base = f"{parsed.scheme}://{parsed.netloc}" if (parsed.scheme and parsed.netloc) else (self.base_url or "https://truyendich.space")
        slug = self.extract_slug(story_url)
        api_url = f"{base}/api/novels/{slug}/chapters/{chapter_number}"
        if edition_type:
            api_url += f"?edition_type={edition_type}"
        return api_url

    def get_chapter_list_api_url(self, story_url: str, size: int = 200, edition_type: str = None) -> str:
        from urllib.parse import urlparse
        parsed = urlparse(story_url)
        base = f"{parsed.scheme}://{parsed.netloc}" if (parsed.scheme and parsed.netloc) else (self.base_url or "https://truyendich.space")
        slug = self.extract_slug(story_url)
        api_url = f"{base}/api/novels/{slug}/chapters?size={size}"
        if edition_type:
            api_url += f"&edition_type={edition_type}"
        return api_url

    def parse_chapter_list(self, html: str) -> list[dict]:
        # 1. Try JSON list response
        try:
            import json
            data = json.loads(html.strip())
            if isinstance(data, dict) and "items" in data:
                chapters = []
                for item in data.get("items", []):
                    ch_num = item.get("chapter_number")
                    title = self.clean_text(item.get("title") or f"Chương {ch_num}")
                    if ch_num is not None:
                        chapters.append({
                            "chapter_number": ch_num,
                            "title": title,
                            "source_url": self.make_absolute(f"/doc-truyen/chuong-{ch_num}"),
                        })
                if chapters:
                    return chapters
        except (json.JSONDecodeError, TypeError):
            pass

        # 2. Fallback to HTML
        page = Selector(html)
        chapters = []

        for link in page.css("a[href*='/chuong-']"):
            href = link.attrib.get("href", "")
            text = self.clean_text(get_text(link) or "")

            match = re.search(r"/chuong-(\d+)", href)
            if match:
                num = int(match.group(1))
                t_match = re.search(r"[Cc]hương\s+(\d+)\s*[:\-]\s*(.+)", text)
                title = t_match.group(2).strip() if t_match else text
                chapters.append({
                    "chapter_number": num,
                    "title": title,
                    "source_url": self.make_absolute(href),
                })

        return chapters

    def parse_max_pages(self, html: str) -> int:
        page = Selector(html)
        max_chapter = 50
        found_range = False
        
        # 1. Search for range buttons (e.g. "1 - 200", "201 - 400", "401 - 517")
        for btn in page.css("button"):
            text = self.clean_text(get_text(btn) or "")
            match = re.search(r"(\d+)\s*-\s*(\d+)", text)
            if match:
                end_ch = int(match.group(2))
                max_chapter = max(max_chapter, end_ch)
                found_range = True
                
        # 2. Search for "XXX chương" text in any element (BeautifulSoup fallback is safer)
        soup = BeautifulSoup(html, "lxml")
        string_targets = []
        try:
            string_targets.extend(soup.find_all(string=re.compile(r"\d+\s*chương", re.IGNORECASE)))
        except:
            pass
        try:
            string_targets.extend(soup.find_all(text=re.compile(r"\d+\s*chương", re.IGNORECASE)))
        except:
            pass
            
        for t in string_targets:
            match = re.search(r"(\d+)\s*chương", str(t), re.IGNORECASE)
            if match:
                max_chapter = max(max_chapter, int(match.group(1)))
                found_range = True
                
        if found_range:
            return (max_chapter + 49) // 50
            
        # 3. Fallback: Parse from existing chapters on page 1
        chapters = self.parse_chapter_list(html)
        if chapters:
            max_ch_num = max(ch["chapter_number"] for ch in chapters)
            return (max_ch_num + 49) // 50
            
        return 1

    # ── Block / trust-challenge detection ────────────────────────────────
    BLOCK_MARKERS = [
        "đang kiểm tra linh căn", "quá trình này diễn ra tự động",
        "verify-human", "xác minh bạn là con người", "kiểm tra trình duyệt",
        "request_method", "http_user-agent", "http_sec-", "http_host",
        "request_uri", "server_software", "document_root", "remote_addr",
        "gateway_interface", "http_pragma", "cloudflare ray id", "attention required",
        "just a moment...", "403 forbidden", "enable javascript and cookies to continue",
        "ddos protection by cloudflare",
    ]

    @staticmethod
    def is_hiero_char(ch: str) -> bool:
        c = ord(ch)
        return 0x13000 <= c <= 0x1342F

    @classmethod
    def is_blocked(cls, raw: str) -> bool:
        if not raw:
            return True
        low = raw.lower()
        if any(m in low for m in cls.BLOCK_MARKERS):
            return True
        if sum(1 for ch in raw if cls.is_hiero_char(ch)) > 500:
            return True
        if re.search(r"(?m)^(HTTP_|REQUEST_|SERVER_|REMOTE_)[A-Z0-9_-]+\s*=", raw):
            return True
        return False

    @classmethod
    def is_trust_challenge(cls, raw: str) -> bool:
        return ('"trust_challenge"' in raw) or ('trust_challenge:' in raw)

    def parse_chapter_content(self, html: str) -> dict:
        """
        Extract clean Vietnamese paragraphs by filtering out Egyptian Hieroglyph
        decoys (U+13000..U+1342F) across JSON API and HTML pages.

        Returns a dict with an extra ``blocked``/``reason`` key when the page is
        a verify-human block page (Loai B), trust_challenge state (Loai C),
        or a server variable dump page, so caller can rotate proxy / retry.
        """
        raw_text_or_html = html
        title = ""

        # 1. Check if input is a JSON string from API response
        try:
            import json
            data = json.loads(html.strip())
            if isinstance(data, dict):
                title = self.clean_text(data.get("title") or "")
                raw_content = data.get("content", "") or ""
                if raw_content:
                    raw_text_or_html = raw_content
        except (json.JSONDecodeError, TypeError):
            pass

        # 2. Reject verify-human block pages, trust_challenge, and server header dumps
        if self.is_blocked(html) or self.is_trust_challenge(html):
            reason = "trust_challenge" if self.is_trust_challenge(html) else "block_or_dump"
            return {
                "title": title,
                "paragraphs": [],
                "word_count": 0,
                "blocked": True,
                "reason": reason,
            }

        soup = BeautifulSoup(raw_text_or_html, "lxml")

        # If title not extracted from JSON, find in HTML elements
        if not title:
            title_el = soup.select_one("h1, h2, .chapter-title")
            if title_el:
                title = self.clean_text(title_el.get_text())

        # Decompose non-content elements
        for tag in soup.find_all(["script", "style", "ins", "iframe", "noscript"]):
            tag.decompose()

        def is_hiero_char(ch: str) -> bool:
            c = ord(ch)
            return 0x13000 <= c <= 0x1342F

        viet_chars = set("àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ"
                         "ÀÁẢÃẠĂẰẮẲẴẶÂẦẤẨẪẬÈÉẺẼẸÊỀẾỂỄỆÌÍỈĨỊÒÓỎÕỌÔỒỐỔỖỘƠỜỚỞỠỢÙÚỦŨỤƯỪỨỬỮỰỲÝỶỸỴĐ")

        paragraphs = []

        # Strategy A: Extract from <p> tags (real display tab)
        p_tags = soup.find_all("p")
        for p in p_tags:
            text = self.clean_text(p.get_text(separator=" "))
            if len(text) < 10:
                continue
            if re.match(r"^(HTTP_|REQUEST_|SERVER_|REMOTE_)[A-Z0-9_-]+\s*=", text):
                continue
            hiero_count = sum(1 for ch in text if is_hiero_char(ch))
            has_viet = any(c in viet_chars for c in text)
            if hiero_count == 0 and has_viet:
                if "kiểm tra linh căn" in text.lower() or "quá trình này diễn ra tự động" in text.lower():
                    continue
                paragraphs.append(text)

        # Strategy B: Fallback to <br/>-separated lines
        if not paragraphs:
            for br in soup.find_all("br"):
                br.replace_with("\n")
            for line in soup.get_text(separator="\n").split("\n"):
                text = self.clean_text(line)
                if len(text) < 10:
                    continue
                if re.match(r"^(HTTP_|REQUEST_|SERVER_|REMOTE_)[A-Z0-9_-]+\s*=", text):
                    continue
                hiero_count = sum(1 for ch in text if is_hiero_char(ch))
                has_viet = any(c in viet_chars for c in text)
                if hiero_count == 0 and has_viet:
                    if "kiểm tra linh căn" in text.lower() or "quá trình này diễn ra tự động" in text.lower():
                        continue
                    paragraphs.append(text)

        word_count = sum(len(p.split()) for p in paragraphs)

        if word_count < 50 or len(paragraphs) == 0:
            return {
                "title": title,
                "paragraphs": [],
                "word_count": 0,
                "blocked": True,
                "reason": "empty_or_too_short",
            }

        return {"title": title, "paragraphs": paragraphs, "word_count": word_count, "blocked": False}


# â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•
# UUKanShu Parser (uukanshu.cc)
# â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•

class UUKanShuParser(BaseSiteParser):
    name = "uukanshu"

    def get_search_url(self, query: str) -> str:
        template = (
            self.config.search_url_template
            if self.config and self.config.search_url_template
            else f"{self.base_url}/search.html?keyword={{query}}"
        )
        return template.replace("{query}", quote(query))

    def parse_search_results(self, html: str) -> list[dict]:
        page = Selector(html)
        results = []

        # Target layout is typically under a list of books
        for book in page.css("div.book-list-info, div.book-info, div.book-item, li.line"):
            title_el = book.css("h3 a, h4 a, a[href*='/book/']")
            if not title_el:
                continue

            title = self.clean_text(get_text(title_el) or "")
            href = title_el.attrib.get("href", "")

            author_el = book.css(".author, span.author, a[href*='/author/']")
            author = self.clean_text(get_text(author_el) or "") if author_el else "Unknown"

            cover_el = book.css("img")
            cover_url = cover_el.attrib.get("src") if cover_el else None

            results.append({
                "title": title,
                "slug": self.slugify(title),
                "author": author,
                "cover_url": self.make_absolute(cover_url) if cover_url else None,
                "source_url": self.make_absolute(href),
                "source_name": self.name,
                "source_display": "UUKanShu",
            })

        return results

    def get_chapter_list_url(self, story_url: str, page: int = 1) -> str:
        # UUKanShu loads all chapters on the story detail page directly!
        return story_url.split('#')[0].rstrip('/') + '/'

    def parse_story_info(self, html: str, url: str) -> dict:
        page = Selector(html)

        title_el = page.css("div.bookinfo h1.booktitle, h1")
        title = self.clean_text(get_text(title_el) or "Unknown")

        author_el = page.css("div.bookinfo p.booktag a.red, .bookinfo a.red")
        author = self.clean_text(get_text(author_el) or "Unknown") if author_el else "Unknown"

        desc_el = page.css("div.bookinfo p.bookintro, .bookintro")
        description = self.clean_text(get_text(desc_el) or "") if desc_el else ""

        cover_el = page.css("div.bookcover img, .bookcover img")
        cover_url = self.make_absolute(cover_el.attrib.get("src")) if cover_el and cover_el.attrib.get("src") else None

        genres = []
        genre_el = page.css("div.bookinfo p.booktag span.blue, .bookinfo span.blue")
        if genre_el:
            genres.append(self.clean_text(get_text(genre_el) or ""))

        return {
            "title": title,
            "slug": self.slugify(title),
            "author": author,
            "description": description,
            "cover_img_url": cover_url,
            "genres": genres,
            "status": "ongoing",
            "source_url": url,
            "source_name": self.name,
        }

    def parse_chapter_list(self, html: str) -> list[dict]:
        page = Selector(html)
        chapters = []

        for index, link in enumerate(page.css("div#list-chapterAll dd a, #list-chapterAll dd a")):
            href = link.attrib.get("href", "")
            text = self.clean_text(get_text(link) or "")

            # Match chapter numbers in Chinese or English
            # e.g., ç¬¬123ç« , ç¬¬ 123 ç« , 123. Title, Chương 123
            match = re.search(r"(?:[Cc]hương|ç¬¬)\s*(\d+)\s*[ç« .]?", text)
            if match:
                num = int(match.group(1))
            else:
                num = index + 1  # Fallback to list order if not parseable

            # Extract title clean of chapter number prefix if possible
            title = text
            chapters.append({
                "chapter_number": num,
                "title": title,
                "source_url": self.make_absolute(href),
            })

        return chapters

    def parse_max_pages(self, html: str) -> int:
        # All chapters are statically listed in uukanshu story page
        return 1

    def parse_chapter_content(self, html: str) -> dict:
        page = Selector(html)

        title_el = page.css("h1.readTitle, h1, h2")
        title = self.clean_text(get_text(title_el) or "")

        soup = BeautifulSoup(html, "lxml")
        content_el = soup.select_one("div.readcotent, .readcotent")
        if not content_el:
            return {"title": title, "paragraphs": [], "word_count": 0}

        # Decompose scripts and ads
        for tag in content_el.find_all(["script", "style", "ins", "iframe", "noscript", "div"]):
            tag.decompose()

        paragraphs = []
        for br in content_el.find_all("br"):
            br.replace_with("\n")
        for line in content_el.get_text(separator="\n").split("\n"):
            text = self.clean_text(line)
            if text and len(text) > 1:
                paragraphs.append(text)

        return {"title": title, "paragraphs": paragraphs, "word_count": self.count_words(paragraphs)}


# â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•
# Parser Registry
# â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•â•

class KhoTruyenChuParser(BaseSiteParser):
    """Flagship parser for KhoTruyenChu (TLD-agnostic via sites_config)."""

    name = "khotruyenchu"

    def get_search_url(self, query: str) -> str:
        template = (
            self.config.search_url_template
            if self.config and self.config.search_url_template
            else f"{self.base_url}/?s={{query}}"
        )
        return template.replace("{query}", quote(query))

    def parse_search_results(self, html: str) -> list[dict]:
        from bs4 import BeautifulSoup
        from urllib.parse import urljoin

        soup = BeautifulSoup(html, "lxml")
        results: list[dict] = []
        seen_urls: set[str] = set()

        for link in soup.select("a[href*='/truyen/']"):
            href = (link.get("href") or "").strip()
            if not href or href.startswith("#"):
                continue
            abs_url = urljoin(self.base_url + "/", href)
            if abs_url in seen_urls:
                continue
            title = self.clean_text(link.get_text(" ", strip=True))
            if not title or len(title) < 2:
                continue
            seen_urls.add(abs_url)
            results.append({
                "title": title,
                "slug": self.slugify(title),
                "author": "Đang cập nhật",
                "cover_url": "",
                "source_url": abs_url,
                "source_name": self.name,
                "genres": [],
            })
        return results

    def parse_story_info(self, html: str, url: str) -> dict:
        from bs4 import BeautifulSoup
        from urllib.parse import urljoin

        soup = BeautifulSoup(html, "lxml")
        title_el = soup.select_one("h1.truyen-title") or soup.select_one("h1")
        title = self.clean_text(title_el.get_text(" ", strip=True)) if title_el else ""

        author = "Đang cập nhật"
        status = "ongoing"
        for span in soup.select("div.truyen-info span"):
            txt = self.clean_text(span.get_text(" ", strip=True))
            lower = txt.lower()
            if "tác giả" in lower:
                cleaned = re.sub(r"^.*?tác\s*giả\s*[:：\-]?\s*", "", txt, flags=re.IGNORECASE).strip()
                if cleaned:
                    author = cleaned
            elif "tình trạng" in lower:
                if any(k in lower for k in ("hoàn", "full", "complete")):
                    status = "completed"

        genres: list[str] = []
        for g_el in soup.select("div.truyen-info a[href*='the-loai']"):
            g_txt = self.clean_text(g_el.get_text(" ", strip=True))
            if g_txt and g_txt not in genres:
                genres.append(g_txt)

        cover_img_url = None
        img_el = soup.select_one("div.truyen-cover img")
        if img_el:
            src = img_el.get("src") or img_el.get("data-src") or img_el.get("data-original")
            if src:
                cover_img_url = urljoin(url, str(src).strip())

        desc_el = soup.select_one("div.truyen-desc")
        description = self.clean_text(desc_el.get_text(" ", strip=True)) if desc_el else ""

        return {
            "title": title,
            "slug": self.slugify(title) if title else self.slugify(url.rstrip("/").split("/")[-1]),
            "author": author,
            "description": description,
            "cover_img_url": cover_img_url,
            "source_url": url,
            "source_name": self.name,
            "genres": genres,
            "status": status,
        }

    def get_chapter_list_url(self, story_url: str, page: int = 1) -> str:
        if page <= 1:
            return story_url
        return f"{story_url.rstrip('/')}/page/{page}/"

    def parse_max_pages(self, html: str) -> int:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "lxml")
        max_page = 1
        nav = soup.select_one("nav.ct-pagination")
        if nav and nav.get("data-max") and str(nav.get("data-max")).isdigit():
            max_page = max(max_page, int(str(nav.get("data-max"))))
        for el in soup.select("nav.ct-pagination a.page-numbers"):
            for candidate in (el.get_text(" ", strip=True), str(el.get("href") or "")):
                for m in re.finditer(r"(\d+)", candidate):
                    val = int(m.group(1))
                    if 1 <= val <= 5000 and val > max_page:
                        max_page = val
        return max_page

    def parse_chapter_list(self, html: str) -> list[dict]:
        from bs4 import BeautifulSoup
        from urllib.parse import urljoin
        from dynamic_parser import CHAPTER_NUM_RE, LEADING_NUM_RE, _parse_formatted_int

        soup = BeautifulSoup(html, "lxml")
        chapters: list[dict] = []
        seen_urls: set[str] = set()

        for idx, link_el in enumerate(soup.select("ul.chapter-list li.chapter-item a")):
            href = (link_el.get("href") or "").strip()
            if not href or href.startswith("#") or href.lower().startswith("javascript:"):
                continue
            abs_url = urljoin(self.base_url + "/", href)
            if abs_url in seen_urls:
                continue
            seen_urls.add(abs_url)

            title = self.clean_text(link_el.get_text(" ", strip=True))
            num: int | None = None
            m = CHAPTER_NUM_RE.search(title)
            if m:
                num = _parse_formatted_int(m.group(1))
            else:
                m_lead = LEADING_NUM_RE.match(title)
                if m_lead:
                    num = _parse_formatted_int(m_lead.group(1))
            if num is None or num <= 0:
                num = idx + 1

            chapters.append({
                "chapter_number": num,
                "title": title or f"Chương {num}",
                "source_url": abs_url,
            })

        return chapters

    def parse_chapter_content(self, html: str) -> dict:
        from bs4 import BeautifulSoup
        from dynamic_parser import _HIDDEN_STYLE_RE, _WATERMARK_PARA_RE

        soup = BeautifulSoup(html, "lxml")
        title_el = soup.select_one("h1.entry-title") or soup.select_one("h1")
        title = self.clean_text(title_el.get_text(" ", strip=True)) if title_el else ""

        content_el = soup.select_one("div.entry-content")
        if not content_el:
            return {"title": title, "paragraphs": [], "word_count": 0}

        for sel in (
            "script",
            "style",
            "iframe",
            "ins",
            "noscript",
            "strong.vlxnpyih",
            "div.story-navigation",
            "div.reading-tools-bar",
            "div.chapter-end",
            "div.ktc-rec-block",
            "section.ktc-comments",
        ):
            for tag in content_el.select(sel):
                tag.decompose()

        for tag in list(content_el.find_all(True)):
            if tag.has_attr("hidden") or _HIDDEN_STYLE_RE.search(str(tag.get("style") or "")):
                tag.decompose()

        for br in content_el.find_all("br"):
            br.replace_with("\n")

        paragraphs: list[str] = []
        p_tags = content_el.find_all("p")
        if len(p_tags) >= 2:
            for p in p_tags:
                txt = self.clean_text(p.get_text(" ", strip=True))
                if txt and len(txt) > 1 and not (len(txt) < 140 and _WATERMARK_PARA_RE.search(txt)):
                    paragraphs.append(txt)
        else:
            for line in content_el.get_text(separator="\n").split("\n"):
                txt = self.clean_text(line)
                if txt and len(txt) > 1 and not (len(txt) < 140 and _WATERMARK_PARA_RE.search(txt)):
                    paragraphs.append(txt)

        return {"title": title, "paragraphs": paragraphs, "word_count": self.count_words(paragraphs)}


PARSERS: dict[str, BaseSiteParser] = {
    "truyenfull": TruyenFullParser(),
    "metruyenchu": MeTruyenChuParser(),
    "truyendich": TruyenDichParser(),
    "uukanshu": UUKanShuParser(),
    "khotruyenchu": KhoTruyenChuParser(),
}


def get_parser(name: str) -> BaseSiteParser:
    """Get parser by site name."""
    if name not in PARSERS:
        raise ValueError(f"No parser for site: {name}. Available: {list(PARSERS.keys())}")
    return PARSERS[name]


def detect_parser(url: str, allow_dynamic: bool = True) -> BaseSiteParser | None:
    """Auto-detect the appropriate parser based on the URL domain.

    Priority:
    1. Built-in hardcoded site parsers (truyenfull, metruyenchu, truyendich, uukanshu).
    2. Dynamic selector config cached in Supabase `scrape_sources` (if allow_dynamic=True).
    3. Returns None if unknown (allowing caller to run AI auto-selector discovery).
    """
    site = get_site_by_url(url)
    if site and site.name in PARSERS:
        parser = PARSERS[site.name]
        parser.config = site
        return parser

    if allow_dynamic:
        from urllib.parse import urlparse
        from ai_selector import normalize_domain
        from dynamic_parser import DynamicConfigParser
        from supabase_client import get_scrape_source

        domain = normalize_domain(url)
        if domain:
            row = get_scrape_source(domain)
            if row and isinstance(row.get("selectors"), dict):
                parsed = urlparse(url)
                base_url = row.get("base_url") or f"{parsed.scheme}://{parsed.netloc}"
                return DynamicConfigParser(
                    domain=domain,
                    base_url=base_url,
                    selectors=row["selectors"],
                    display_name=row.get("display_name"),
                )

    return None


def get_all_parsers() -> list[BaseSiteParser]:
    """Get all enabled parsers."""
    from sites_config import get_enabled_sites
    enabled_names = {s.name for s in get_enabled_sites()}
    return [p for name, p in PARSERS.items() if name in enabled_names]

