
import os
import re
import socket
import ipaddress
import tempfile
from urllib.parse import urlparse, unquote

import requests
from flask import Flask, request, jsonify, send_from_directory, Response, send_file
from werkzeug.exceptions import RequestEntityTooLarge

app = Flask(__name__, static_folder=None)

# ==========================================
# CONFIGURATION
# ==========================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

MAX_DOWNLOAD_MB = int(os.environ.get("MAX_DOWNLOAD_MB", "500"))
MAX_DOWNLOAD_BYTES = MAX_DOWNLOAD_MB * 1024 * 1024

ALLOWED_HOSTS = [
    host.strip().lower()
    for host in os.environ.get("ALLOWED_MEDIA_HOSTS", "").split(",")
    if host.strip()
]

app.config["MAX_CONTENT_LENGTH"] = 20 * 1024


# ==========================================
# FRONTEND ROUTE
# ==========================================

@app.route("/")
def home():
    return send_from_directory(BASE_DIR, "index.html")


# ==========================================
# SECURITY FUNCTIONS
# ==========================================

def is_safe_ip(ip):
    try:
        address = ipaddress.ip_address(ip)
        return address.is_global
    except ValueError:
        return False


def validate_url(raw_url):

    if not raw_url or len(raw_url) > 4096:
        raise ValueError("Please enter a valid media URL.")

    try:
        parsed = urlparse(raw_url)
    except Exception:
        raise ValueError("Invalid URL.")

    if parsed.scheme != "https":
        raise ValueError("Only HTTPS links are allowed.")

    if not parsed.hostname:
        raise ValueError("Invalid hostname.")

    if parsed.username or parsed.password:
        raise ValueError("URLs containing login credentials are not allowed.")

    hostname = parsed.hostname.lower().rstrip(".")

    # Block YouTube URLs
    youtube_domains = [
        "youtube.com",
        "youtu.be",
        "youtube-nocookie.com",
    ]

    if any(
        hostname == domain or hostname.endswith("." + domain)
        for domain in youtube_domains
    ):
        raise ValueError(
            "YouTube page links are not supported. "
            "Use official YouTube download features or YouTube Studio."
        )

    # Only allow explicitly configured media hosts
    if not ALLOWED_HOSTS:
        raise ValueError(
            "The server administrator must configure ALLOWED_MEDIA_HOSTS."
        )

    allowed = any(
        hostname == domain or hostname.endswith("." + domain)
        for domain in ALLOWED_HOSTS
    )

    if not allowed:
        raise ValueError(
            "This media host is not enabled by the website administrator."
        )

    # Check DNS addresses
    try:
        addresses = socket.getaddrinfo(
            hostname,
            None,
            type=socket.SOCK_STREAM
        )
    except socket.gaierror:
        raise ValueError("Unable to resolve the media host.")

    if not addresses:
        raise ValueError("The media host could not be verified.")

    for item in addresses:
        ip = item[4][0]

        if not is_safe_ip(ip):
            raise ValueError("This host is not allowed for security reasons.")

    return parsed


# ==========================================
# FILENAME CLEANING
# ==========================================

def safe_filename(name):

    name = unquote(name or "galaxy-download")

    name = name.replace("\\", "/")
    name = name.split("/")[-1]

    name = re.sub(
        r'[^a-zA-Z0-9._ -]',
        "_",
        name
    )

    name = name.replace("..", "_")

    return name[:120] or "galaxy-download"


# ==========================================
# DOWNLOAD API
# ==========================================

@app.route("/api/download", methods=["POST"])
def download():

    temp_file = None

    try:

        data = request.get_json(silent=True) or {}

        raw_url = data.get("url", "").strip()

        # Validate URL
        validate_url(raw_url)

        # Request media without following redirects
        with requests.get(
            raw_url,
            stream=True,
            allow_redirects=False,
            timeout=(10, 30),
            headers={
                "User-Agent": "GalaxyMediaDownloader/1.0"
            }
        ) as upstream:

            if 300 <= upstream.status_code < 400:
                return jsonify({
                    "error": "Redirected URLs are not supported. Use the final direct media URL."
                }), 400

            if not upstream.ok:
                return jsonify({
                    "error": f"Media host returned HTTP {upstream.status_code}."
                }), 400

            # Check content type
            content_type = (
                upstream.headers.get("Content-Type", "")
                .split(";")[0]
                .lower()
            )

            allowed_types = (
                content_type.startswith("video/")
                or content_type.startswith("audio/")
                or content_type == "application/octet-stream"
            )

            if not allowed_types:
                return jsonify({
                    "error": "The URL does not contain a supported audio or video file."
                }), 415

            # Check file size
            content_length = upstream.headers.get("Content-Length")

            if content_length:
                try:
                    size = int(content_length)
                except ValueError:
                    size = 0

                if size > MAX_DOWNLOAD_BYTES:
                    return jsonify({
                        "error": f"File exceeds the {MAX_DOWNLOAD_MB} MB limit."
                    }), 413

            # Create temporary storage.
            # Files larger than 8 MB automatically spill to disk.
            temp_file = tempfile.SpooledTemporaryFile(
                max_size=8 * 1024 * 1024,
                mode="w+b"
            )

            downloaded = 0

            # Stream media into temporary storage
            for chunk in upstream.iter_content(chunk_size=64 * 1024):

                if not chunk:
                    continue

                downloaded += len(chunk)

                if downloaded > MAX_DOWNLOAD_BYTES:
                    temp_file.close()
                    temp_file = None

                    return jsonify({
                        "error": f"File exceeds the {MAX_DOWNLOAD_MB} MB limit."
                    }), 413

                temp_file.write(chunk)

            if downloaded == 0:
                temp_file.close()
                temp_file = None

                return jsonify({
                    "error": "The media file is empty."
                }), 400

            temp_file.seek(0)

            # Determine filename
            disposition = upstream.headers.get(
                "Content-Disposition", ""
            )

            match = re.search(
                r'filename="?([^";]+)"?',
                disposition,
                re.IGNORECASE
            )

            if match:
                filename = safe_filename(match.group(1))
            else:
                filename = safe_filename(
                    os.path.basename(urlparse(raw_url).path)
                )

            if "." not in filename:
                extension = {
                    "video/mp4": ".mp4",
                    "video/webm": ".webm",
                    "video/quicktime": ".mov",
                    "audio/mpeg": ".mp3",
                    "audio/mp4": ".m4a",
                    "audio/wav": ".wav",
                    "audio/ogg": ".ogg",
                    "audio/webm": ".webm",
                }.get(content_type, ".media")

                filename += extension

            # Send the completed file
            response = send_file(
                temp_file,
                mimetype=content_type,
                as_attachment=True,
                download_name=filename,
                conditional=False
            )

            # Clean temporary storage after response
            response.call_on_close(temp_file.close)

            return response

    except ValueError as error:

        if temp_file:
            temp_file.close()

        return jsonify({
            "error": str(error)
        }), 400

    except requests.RequestException:

        if temp_file:
            temp_file.close()

        return jsonify({
            "error": "Unable to connect to the media server. Please try again."
        }), 502

    except Exception:

        if temp_file:
            temp_file.close()

        app.logger.exception("Download error")

        return jsonify({
            "error": "An unexpected server error occurred."
        }), 500


# ==========================================
# HEALTH CHECK
# ==========================================

@app.route("/api/health")
def health():

    return jsonify({
        "status": "online",
        "application": "Galaxy Video Downloader",
        "backend": "Python Flask",
        "max_download_mb": MAX_DOWNLOAD_MB
    })


# ==========================================
# RUN SERVER
# ==========================================

if __name__ == "__main__":

    port = int(os.environ.get("PORT", 3000))

    app.run(
        host="0.0.0.0",
        port=port,
        debug=False
    )
