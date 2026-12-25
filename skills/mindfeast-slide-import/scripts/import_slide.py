#!/usr/bin/env python3
"""Import one MindFeast slide over LAN HTTP using per-student students.yaml settings.

Posts multipart/form-data to <remote_url>/api/slides/import. Sends the slide
file unchanged and never prints the bearer token.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
import yaml
from PIL import Image


MARKDOWN_LIMIT = 64 * 1024
IMAGE_LIMIT = 10 * 1024 * 1024
PIXEL_LIMIT = 80_000_000
REJECTED_TYPES = {"narration", "conversation"}
EXTERNAL_REF_FIELDS = ("audio", "script", "passage", "context")
# Pillow reports JPEGs that carry extra frames, such as phone photos, as MPO.
IMAGE_CONTENT_TYPES = {
    "JPEG": "image/jpeg",
    "MPO": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}

# image_content_type() reads only the header and applies PIXEL_LIMIT itself.
Image.MAX_IMAGE_PIXELS = None


def load_students(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except OSError as exc:
        raise SystemExit(f"Could not read {path}: {exc.strerror}") from exc
    except yaml.YAMLError as exc:
        # The parser's message can quote the file, which holds tokens.
        raise SystemExit(f"{path} is not valid YAML") from exc
    students = data.get("students") if isinstance(data, dict) else None
    if not isinstance(students, dict):
        raise SystemExit(f"No students mapping found in {path}")
    return students


def norm(value: Any) -> str:
    return str(value or "").strip().lower()


def resolve_student(students: dict[str, Any], query: str) -> tuple[str, dict[str, Any]]:
    q = norm(query)
    matches = []
    for slug, student in students.items():
        if not isinstance(student, dict):
            continue
        candidates = {norm(slug), norm(student.get("display_name"))}
        aliases = student.get("aliases") or []
        if isinstance(aliases, list):
            candidates.update(norm(alias) for alias in aliases)
        if q and q in candidates:
            matches.append((slug, student))
    if not matches:
        raise SystemExit(f"No student matched {query!r}")
    if len(matches) > 1:
        raise SystemExit(f"Student query {query!r} is ambiguous")
    return matches[0]


def remote_config(student: dict[str, Any]) -> tuple[str, str]:
    mindfeast = student.get("mindfeast") or {}
    remote_url = str(mindfeast.get("remote_url") or "").strip().rstrip("/")
    token = str(mindfeast.get("remote_token") or "").strip()
    return remote_url, token


def configured_students(students: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    configured = [
        (slug, student)
        for slug, student in students.items()
        if isinstance(student, dict) and all(remote_config(student))
    ]
    if not configured:
        raise SystemExit("No students have complete MindFeast remote config")
    return configured


def scrub(text: str, token: str) -> str:
    return text.replace(token, "[redacted]")


def read_frontmatter(text: str) -> dict[str, Any] | None:
    """Return the slide's frontmatter, or None for plain Markdown.

    Lock Screen ends the frontmatter at the next "---", even inside a value, so
    a "---" anywhere before the closing line is an error here.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip()
    if not text.startswith("---"):
        return None
    raw, closer, _body = text[3:].partition("---")
    if not closer or not raw.endswith("\n"):
        raise ValueError(
            "slide frontmatter must end with a '---' line and contain no earlier '---'"
        )
    try:
        # BaseLoader keeps scalars as written, so an id such as 007 is not converted.
        parsed = yaml.load(raw, Loader=yaml.BaseLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f"slide frontmatter is not valid YAML: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("slide frontmatter must be a mapping")
    return parsed


def field(frontmatter: dict[str, Any], key: str) -> str:
    """Return a frontmatter value as text, or "" when it is missing, blank, or null."""
    value = str(frontmatter.get(key) or "").strip()
    return "" if value in {"null", "~"} else value


def image_content_type(data: bytes) -> str:
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
            width, height = image.size
            content_type = IMAGE_CONTENT_TYPES[image.format]
    except OSError as exc:
        raise ValueError("image must be a readable JPEG, PNG, or WebP file") from exc
    if width * height > PIXEL_LIMIT:
        raise ValueError(f"image is {width}x{height}; limit is {PIXEL_LIMIT} pixels")
    return content_type


def locate_slide(path: Path) -> tuple[Path, Path | None]:
    """Return the Markdown file and, when it is a package, the package directory."""
    if path.is_dir():
        if not (path / "slide.md").is_file():
            raise ValueError(f"{path} has no slide.md")
        path = path / "slide.md"
    elif not path.is_file():
        raise ValueError(f"{path} does not exist")
    if path.name != "slide.md":
        return path, None
    # A relative path such as "." has no name to use as the id.
    return path, Path(os.path.abspath(path)).parent


def resolve_image_path(
    package_dir: Path | None,
    frontmatter: dict[str, Any],
    image_arg: Path | None,
) -> Path | None:
    if image_arg is not None:
        if not image_arg.is_file():
            raise ValueError(f"image file not found: {image_arg}")
        return image_arg
    named = field(frontmatter, "image")
    if not named:
        return None
    if package_dir is None:
        raise ValueError(
            f"frontmatter names image {named}, but the slide is not a package; pass --image"
        )
    if Path(named).name != named:
        raise ValueError("frontmatter image must be a filename in the slide folder, not a path or URL")
    if not (package_dir / named).is_file():
        raise ValueError(f"frontmatter image {named} is missing from the slide folder")
    return package_dir / named


def prepare_slide(
    slide: Path,
    image: Path | None = None,
    slide_id: str | None = None,
    select_next: bool = False,
) -> dict[str, Any]:
    """Read and check one slide. Raises ValueError when the endpoint would reject it."""
    markdown_path, package_dir = locate_slide(slide)
    markdown = markdown_path.read_bytes()
    if len(markdown) > MARKDOWN_LIMIT:
        raise ValueError(f"markdown is {len(markdown)} bytes; limit is {MARKDOWN_LIMIT}")
    try:
        text = markdown.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{markdown_path} is not UTF-8") from exc
    if not text.strip():
        raise ValueError("markdown is blank")

    parsed = read_frontmatter(text)
    frontmatter = parsed or {}
    # Lock Screen treats a missing or unknown type as question.
    slide_type = "informational" if parsed is None else norm(field(frontmatter, "type")) or "question"
    if slide_type in REJECTED_TYPES:
        raise ValueError(f"type {slide_type} cannot be imported over HTTP; use folder sync")
    refs = [key for key in EXTERNAL_REF_FIELDS if field(frontmatter, key)]
    if refs:
        raise ValueError(f"HTTP import cannot carry {', '.join(refs)} files; use folder sync")

    image_path = resolve_image_path(package_dir, frontmatter, image)
    image_bytes = None
    content_type = None
    if image_path is not None:
        image_bytes = image_path.read_bytes()
        if len(image_bytes) > IMAGE_LIMIT:
            raise ValueError(f"image is {len(image_bytes)} bytes; limit is {IMAGE_LIMIT}")
        content_type = image_content_type(image_bytes)
    elif slide_type != "informational":
        raise ValueError(f"type {slide_type} requires an image for HTTP import")

    return {
        "markdown": markdown,
        "image_name": image_path.name if image_path else None,
        "image": image_bytes,
        "image_type": content_type,
        "id": (slide_id or "").strip()
        or field(frontmatter, "id")
        or (package_dir.name if package_dir else "")
        or None,
        "select_next": select_next,
    }


def response_fields(response: requests.Response, token: str) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        payload = {}
    # Lock Screen reports a stored slide as 200 with "ok": true. A 200 without
    # it came from something else.
    ok = response.status_code == 200 and payload.get("ok") is True
    message = scrub(str(payload.get("message") or response.text.strip()), token)
    result: dict[str, Any] = {
        "ok": ok,
        "status": "completed" if ok else "http_error",
        "status_code": response.status_code,
        "response": message[:997] + "..." if len(message) > 1000 else message,
    }
    if payload.get("id"):
        result["imported_id"] = scrub(str(payload["id"]), token)
    if "hasImage" in payload:
        result["has_image"] = bool(payload["hasImage"])
    if "selectedNext" in payload:
        result["selected_next"] = bool(payload["selectedNext"])
    return result


def import_one(
    slug: str,
    student: dict[str, Any],
    prepared: dict[str, Any],
    timeout: float,
    dry_run: bool,
    slide_path: Path,
) -> dict[str, Any]:
    remote_url, token = remote_config(student)
    result: dict[str, Any] = {
        "student": slug,
        "display_name": str(student.get("display_name") or slug),
        "slide": str(slide_path),
        "id": prepared["id"],
        "select_next": prepared["select_next"],
        "has_image": prepared["image"] is not None,
        "image": prepared["image_name"],
        "markdown_bytes": len(prepared["markdown"]),
        "ok": False,
    }
    if not remote_url:
        result.update(status="missing_config", error="mindfeast.remote_url is missing")
        return result
    if not token:
        result.update(status="missing_config", error="mindfeast.remote_token is missing")
        return result
    # The tablet displays its URL with a "#token=" suffix, which must not be pasted here.
    parsed = urlparse(remote_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        result.update(
            status="invalid_config",
            error="mindfeast.remote_url must be http://host:port with no path or token fragment",
        )
        return result

    endpoint = f"{remote_url}/api/slides/import"
    result["endpoint"] = f"{parsed.netloc}/api/slides/import"
    if dry_run:
        result.update(ok=True, status="dry_run")
        return result

    files = {"markdown": ("slide.md", prepared["markdown"], "text/markdown; charset=utf-8")}
    if prepared["image"] is not None:
        files["image"] = (prepared["image_name"], prepared["image"], prepared["image_type"])
    data = {"selectNext": "true" if prepared["select_next"] else "false"}
    if prepared["id"]:
        data["id"] = prepared["id"]

    try:
        response = requests.post(
            endpoint,
            headers={"Authorization": f"Bearer {token}"},
            files=files,
            data=data,
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        result.update(status="request_error", error=scrub(str(exc), token))
        return result

    result.update(response_fields(response, token))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("student_arg", nargs="?", help="Student slug, display name, or alias")
    parser.add_argument("--student", dest="student_opt", help="Student slug, display name, or alias")
    parser.add_argument("--all", action="store_true", help="Import to every configured tablet")
    parser.add_argument("--slide", required=True, type=Path, help="Slide directory or Markdown file")
    parser.add_argument("--image", type=Path, help="Image to send instead of the package image")
    parser.add_argument("--id", dest="slide_id", help="Slide id to send instead of the package id")
    parser.add_argument("--select-next", action="store_true", help="Queue the slide as next")
    parser.add_argument("--dry-run", action="store_true", help="Check the slide and config without POSTing")
    parser.add_argument("--students-file", default="students.yaml", type=Path, help="Path to students.yaml")
    parser.add_argument("--timeout", type=float, default=60.0, help="Request timeout in seconds")
    args = parser.parse_args()

    student = args.student_opt or args.student_arg
    if args.student_opt and args.student_arg:
        parser.error("pass the student either positionally or with --student, not both")
    if student and args.all:
        parser.error("use either a student or --all, not both")
    if not student and not args.all:
        parser.error("pass a student or --all")

    try:
        prepared = prepare_slide(args.slide, args.image, args.slide_id, args.select_next)
    except (OSError, ValueError) as exc:
        rejection = {
            "ok": False,
            "status": "rejected",
            "error": str(exc),
            "slide": str(args.slide),
        }
        print(json.dumps(rejection, indent=2))
        return 1

    students = load_students(args.students_file)
    selected = configured_students(students) if args.all else [resolve_student(students, student)]
    results = [
        import_one(slug, record, prepared, args.timeout, args.dry_run, args.slide)
        for slug, record in selected
    ]
    print(json.dumps({"results": results}, indent=2))
    return 0 if all(result["ok"] for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
