from __future__ import annotations

import importlib.util
import io
import json
import sys
import threading
from email import message_from_bytes
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills/mindfeast-slide-import/scripts/import_slide.py"
TOKEN = "fake-secret-token"


def load_import_module():
    spec = importlib.util.spec_from_file_location("mindfeast_slide_import", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


import_slide = load_import_module()


class Tablet:
    """A mock Lock Screen server that records requests and sends one canned response."""

    def __init__(self):
        self.requests = []
        self.status = 200
        self.body = json.dumps(
            {
                "ok": True,
                "id": "stored-id",
                "message": "Slide imported",
                "hasImage": False,
                "selectedNext": False,
            }
        )
        self.headers = {}
        tablet = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                tablet.requests.append((self.path, self.headers, body))
                payload = tablet.body.encode()
                self.send_response(tablet.status)
                for name, value in tablet.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def parts(self) -> dict[str, bytes]:
        """Return the parts of the only request received."""
        assert len(self.requests) == 1
        _path, headers, body = self.requests[0]
        header = f"Content-Type: {headers['Content-Type']}\r\n\r\n".encode()
        message = message_from_bytes(header + body)
        assert message.get_content_type() == "multipart/form-data"
        parts = message.get_payload()
        names = [part.get_param("name", header="Content-Disposition") for part in parts]
        assert len(names) == len(set(names))
        return {name: part.get_payload(decode=True) for name, part in zip(names, parts)}


@pytest.fixture
def tablet(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    server = Tablet()
    yield server
    server.close()


@pytest.fixture
def run(tablet, tmp_path, monkeypatch, capsys):
    """Run the CLI against the mock tablet. Fails if any output has the token."""
    students = tmp_path / "students.yaml"
    students.write_text(
        f"""
students:
  student-a:
    display_name: Student A
    aliases: [first]
    mindfeast: {{remote_url: "{tablet.url}/", remote_token: {TOKEN}}}
  student-b:
    display_name: Student B
    mindfeast: {{remote_url: "{tablet.url}", remote_token: {TOKEN}}}
  no-tablet:
    display_name: No Tablet
  pasted-url:
    mindfeast: {{remote_url: "{tablet.url}/#token={TOKEN}", remote_token: {TOKEN}}}
""",
        encoding="utf-8",
    )

    def invoke(*args, student="student-a"):
        argv = ["import_slide.py", "--students-file", str(students), *map(str, args)]
        if student:
            argv += ["--student", student]
        monkeypatch.setattr(sys, "argv", argv)
        code = import_slide.main()
        captured = capsys.readouterr()
        assert TOKEN not in captured.out + captured.err
        output = json.loads(captured.out)
        results = output.get("results", [output])
        return code, results[0] if len(results) == 1 else results

    return invoke


def image_bytes(image_format="PNG", size=(4, 3), **options) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size).save(buffer, image_format, **options)
    return buffer.getvalue()


def make_package(
    parent: Path, frontmatter: str, name="france-capital", image: str | None = "image.png"
) -> Path:
    package = parent / name
    package.mkdir()
    (package / "slide.md").write_text(f"---\n{frontmatter}\n---\n\nBody text\n", encoding="utf-8")
    if image:
        (package / image).write_bytes(image_bytes())
    return package


def plain_slide(parent: Path, text="# Title\n\nBody text\n") -> Path:
    slide = parent / "note.md"
    slide.write_text(text, encoding="utf-8")
    return slide


def test_markdown_only_import(run, tablet, tmp_path):
    slide = plain_slide(tmp_path)

    code, result = run("--slide", slide)

    assert code == 0
    path, headers, body = tablet.requests[0]
    assert path == "/api/slides/import"
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["Content-Length"] == str(len(body))
    assert "Transfer-Encoding" not in headers
    assert tablet.parts() == {"markdown": slide.read_bytes(), "selectNext": b"false"}
    assert result["status"] == "completed"
    assert result["status_code"] == 200
    assert result["response"] == "Slide imported"
    assert result["imported_id"] == "stored-id"
    assert result["id"] is None
    assert result["endpoint"] == tablet.url.removeprefix("http://") + "/api/slides/import"


def test_package_import_with_image_and_select_next(run, tablet, tmp_path):
    package = make_package(
        tmp_path, "id: france-capital\ntype: question\nimage: image.png\nanswer: Paris"
    )
    tablet.body = json.dumps(
        {
            "ok": True,
            "id": "france-capital",
            "message": "Slide imported",
            "hasImage": True,
            "selectedNext": True,
        }
    )

    code, result = run("--slide", package, "--select-next")

    assert code == 0
    assert tablet.requests[0][1]["Authorization"] == f"Bearer {TOKEN}"
    assert tablet.parts() == {
        "markdown": (package / "slide.md").read_bytes(),
        "image": image_bytes(),
        "id": b"france-capital",
        "selectNext": b"true",
    }
    assert result["has_image"] is True
    assert result["selected_next"] is True


def test_image_override_does_not_change_plain_markdown(run, tablet, tmp_path):
    slide = plain_slide(tmp_path)
    image = tmp_path / "odd: name.jpg"
    image.write_bytes(image_bytes("JPEG"))

    code, _result = run("--slide", slide, "--image", image)

    assert code == 0
    parts = tablet.parts()
    # Added frontmatter without a type would make this a question slide.
    assert parts["markdown"] == slide.read_bytes()
    assert parts["image"] == image.read_bytes()


def test_image_override_replaces_package_image(run, tablet, tmp_path):
    package = make_package(tmp_path, "type: essay\nimage: missing.png", image=None)
    image = tmp_path / "other.webp"
    image.write_bytes(image_bytes("WEBP"))

    assert run("--slide", package, "--image", image)[0] == 0
    assert tablet.parts()["image"] == image.read_bytes()


@pytest.mark.parametrize(
    ("frontmatter", "args", "expected"),
    [
        ("id: from-file\ntype: informational", ["--id", "from-option"], b"from-option"),
        ("id: from-file\ntype: informational", [], b"from-file"),
        ("id: 007\ntype: informational", [], b"007"),
        ("id: null\ntype: informational", [], b"package-name"),
        ("type: informational", [], b"package-name"),
    ],
)
def test_id_precedence(run, tablet, tmp_path, frontmatter, args, expected):
    package = make_package(tmp_path, frontmatter, name="package-name", image=None)

    assert run("--slide", package, *args)[0] == 0
    assert tablet.parts()["id"] == expected


@pytest.mark.parametrize("slide", [".", "slide.md"])
def test_relative_package_path_still_sends_directory_name(
    run, tablet, tmp_path, monkeypatch, slide
):
    monkeypatch.chdir(make_package(tmp_path, "type: informational", image=None))

    assert run("--slide", slide)[0] == 0
    assert tablet.parts()["id"] == b"france-capital"


def test_all_imports_to_every_configured_student(run, tablet, tmp_path):
    code, results = run("--slide", plain_slide(tmp_path), "--all", student=None)

    assert [result["student"] for result in results] == ["student-a", "student-b", "pasted-url"]
    assert [result["ok"] for result in results] == [True, True, False]
    assert len(tablet.requests) == 2
    assert code == 1


def test_missing_student_is_not_all(run, tablet, tmp_path):
    with pytest.raises(SystemExit) as exc:
        run("--slide", plain_slide(tmp_path), student=None)
    assert exc.value.code == 2
    assert tablet.requests == []


def test_dry_run_does_not_post(run, tablet, tmp_path):
    code, result = run("--slide", plain_slide(tmp_path), "--dry-run", student="first")

    assert code == 0
    assert result["status"] == "dry_run"
    assert result["student"] == "student-a"
    assert tablet.requests == []


@pytest.mark.parametrize(
    ("frontmatter", "error"),
    [
        ("type: narration\nscript: script.md", "type narration cannot be imported"),
        ("type: conversation\ncontext: context.md", "type conversation cannot be imported"),
        ("type: informational\naudio: a.mp3", "cannot carry audio files"),
        ("type: question\nanswer: Paris", "type question requires an image"),
        ("type: essay", "type essay requires an image"),
        ("type: gratitude", "type gratitude requires an image"),
        ("type: geography\nanswer: Paris", "type geography requires an image"),
        ("answer: Paris", "type question requires an image"),
        ("type: informational\nimage: gone.png", "gone.png is missing"),
        ("type: informational\nimage: ../image.png", "must be a filename"),
        ("type: [unclosed", "not valid YAML"),
        ("- a list", "must be a mapping"),
        ("type: informational\nsubject: a---b", "no earlier '---'"),
    ],
)
def test_rejects_package_locally(run, tablet, tmp_path, frontmatter, error):
    package = make_package(tmp_path, frontmatter)

    code, result = run("--slide", package)

    assert code == 1
    assert result["status"] == "rejected"
    assert error in result["error"]
    assert tablet.requests == []


@pytest.mark.parametrize(
    ("content", "error"),
    [
        (b" \n", "markdown is blank"),
        (b"\xef\xbb\xbf\n", "markdown is blank"),
        (b"\xff\xfe", "not UTF-8"),
        (b"a" * (64 * 1024 + 1), "limit is 65536"),
        (b"---\ntype: informational\n", "must end with a '---' line"),
        (b"\n---\ntype: informational\nimage: a.png\n---\nBody", "pass --image"),
    ],
)
def test_rejects_markdown_file_locally(run, tablet, tmp_path, content, error):
    slide = tmp_path / "note.md"
    slide.write_bytes(content)

    code, result = run("--slide", slide)

    assert code == 1
    assert result["status"] == "rejected"
    assert error in result["error"]
    assert tablet.requests == []


def test_rejects_missing_paths_locally(run, tablet, tmp_path):
    (tmp_path / "empty").mkdir()
    for args, error in [
        (["--slide", tmp_path / "gone"], "does not exist"),
        (["--slide", tmp_path / "empty"], "has no slide.md"),
        (["--slide", plain_slide(tmp_path), "--image", tmp_path / "gone.png"], "image file not found"),
    ]:
        code, result = run(*args)
        assert code == 1
        assert result["status"] == "rejected"
        assert error in result["error"]
    assert tablet.requests == []


@pytest.mark.parametrize(
    ("content", "error"),
    [
        (b"not an image", "readable JPEG, PNG, or WebP"),
        (image_bytes("GIF"), "readable JPEG, PNG, or WebP"),
        (b"a" * (10 * 1024 * 1024 + 1), "limit is 10485760"),
        # One row above 80 million pixels.
        (image_bytes("PNG", (10_000, 8_001)), "10000x8001; limit is 80000000"),
    ],
    ids=["text", "gif", "bytes", "pixels"],
)
def test_rejects_image_locally(run, tablet, tmp_path, content, error):
    image = tmp_path / "image.png"
    image.write_bytes(content)

    code, result = run("--slide", plain_slide(tmp_path), "--image", image)

    assert code == 1
    assert error in result["error"]
    assert tablet.requests == []


@pytest.mark.parametrize(
    ("image", "content_type"),
    [
        (image_bytes("PNG"), "image/png"),
        (image_bytes("JPEG"), "image/jpeg"),
        (image_bytes("JPEG", progressive=True), "image/jpeg"),
        (image_bytes("MPO", save_all=True, append_images=[Image.new("RGB", (4, 3))]), "image/jpeg"),
        (image_bytes("WEBP"), "image/webp"),
        (image_bytes("WEBP", lossless=True), "image/webp"),
        (image_bytes("PNG", (10_000, 8_000)), "image/png"),
    ],
    ids=["png", "jpeg", "progressive", "mpo", "webp", "webp-lossless", "pixel-limit"],
)
def test_accepts_supported_images(image, content_type):
    assert import_slide.image_content_type(image) == content_type


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (400, "id france-capital is already used by a slide from another source"),
        (401, "Unauthorized"),
        (403, "Forbidden"),
        (413, "Request body is too large"),
        (500, "Slide could not be stored"),
    ],
)
def test_reports_http_errors_without_retrying(run, tablet, tmp_path, status, message):
    tablet.status = status
    tablet.body = json.dumps({"ok": False, "message": message})

    code, result = run("--slide", plain_slide(tmp_path))

    assert code == 1
    assert result["ok"] is False
    assert result["status"] == "http_error"
    assert result["status_code"] == status
    assert result["response"] == message
    assert "imported_id" not in result
    assert len(tablet.requests) == 1


@pytest.mark.parametrize(
    ("status", "body"),
    [(404, "Not found"), (200, "<html>Router login</html>"), (200, '{"ok": false}')],
)
def test_only_an_ok_response_counts_as_imported(run, tablet, tmp_path, status, body):
    tablet.status = status
    tablet.body = body

    code, result = run("--slide", plain_slide(tmp_path))

    assert code == 1
    assert result["ok"] is False
    assert result["response"] == body


def test_does_not_follow_redirects(run, tablet, tmp_path):
    tablet.status = 307
    tablet.headers = {"Location": "/elsewhere"}

    code, result = run("--slide", plain_slide(tmp_path))

    assert code == 1
    assert result["status_code"] == 307
    assert len(tablet.requests) == 1


def test_redacts_token_echoed_by_server(run, tablet, tmp_path):
    tablet.body = json.dumps({"ok": True, "id": TOKEN, "message": f"Bearer {TOKEN}"})

    _code, result = run("--slide", plain_slide(tmp_path))

    assert result["response"] == "Bearer [redacted]"
    assert result["imported_id"] == "[redacted]"


def test_reports_connection_error(run, tablet, tmp_path):
    tablet.close()
    code, result = run("--slide", plain_slide(tmp_path))

    assert code == 1
    assert result["status"] == "request_error"
    assert "status_code" not in result


@pytest.mark.parametrize(
    ("student", "status"), [("no-tablet", "missing_config"), ("pasted-url", "invalid_config")]
)
def test_reports_bad_remote_config(run, tablet, tmp_path, student, status):
    code, result = run("--slide", plain_slide(tmp_path), "--dry-run", student=student)

    assert code == 1
    assert result["status"] == status
    assert "endpoint" not in result
    assert tablet.requests == []


@pytest.mark.parametrize(
    ("content", "error"),
    [
        (None, "Could not read"),
        (f"students: [{TOKEN}", "not valid YAML"),
        ("- a list", "No students mapping"),
    ],
)
def test_unusable_students_file_exits_with_message(tmp_path, content, error):
    path = tmp_path / "students.yaml"
    if content is not None:
        path.write_text(content, encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        import_slide.load_students(path)

    assert error in str(exc.value)
    assert TOKEN not in str(exc.value)


def test_unknown_student_exits_with_message(run, tmp_path):
    with pytest.raises(SystemExit, match="No student matched"):
        run("--slide", plain_slide(tmp_path), student="nobody")
