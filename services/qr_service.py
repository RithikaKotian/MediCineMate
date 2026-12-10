"""QR code generation and URL helpers for elderly device onboarding."""

import base64
import io
import socket
import qrcode


def is_localhost_url(url: str) -> bool:
    """Return True if URL points to localhost or loopback."""
    lower = (url or "").strip().lower()
    return (
        not lower
        or "://localhost" in lower
        or "://127.0.0.1" in lower
        or "://0.0.0.0" in lower
    )


def detect_lan_ip() -> str | None:
    """Best-effort detection of the host machine's local Wi-Fi/LAN IPv4 address."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        return None
    finally:
        sock.close()
    return None


def generate_qr_png_data_uri(url: str) -> str:
    """Generate a crisp QR code PNG and return it as a base64 data URI."""
    qr = qrcode.QRCode(border=2, box_size=8)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0f172a", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def resolve_public_base_url(request_host_url: str, base_url: str) -> tuple[str, str | None, bool]:
    """Pick a base URL that a phone can actually reach.

    Returns ``(base_url, lan_ip, reachable)``. ``reachable`` is False when only a
    localhost address is available (a phone cannot open that).

    Order: a real BASE_URL from .env, then the address the page itself was opened
    on (if not localhost), then this machine's Wi-Fi/LAN IP on the same port.
    """
    base = (base_url or "").rstrip("/")
    if base and not is_localhost_url(base):
        return base, None, True

    host_url = (request_host_url or "").rstrip("/")
    if host_url and not is_localhost_url(host_url):
        return host_url, None, True

    port = "5000"
    if ":" in host_url.rsplit("/", 1)[-1]:
        port = host_url.rsplit(":", 1)[-1]
    lan_ip = detect_lan_ip()
    if lan_ip:
        return f"http://{lan_ip}:{port}", lan_ip, True
    return host_url or base or "http://127.0.0.1:5000", None, False
