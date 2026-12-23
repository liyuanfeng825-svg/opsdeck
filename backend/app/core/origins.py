from urllib.parse import urlsplit


def normalize_origin(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return None
    return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")


def request_origin(request) -> str | None:
    origin = normalize_origin(request.headers.get("origin"))
    if origin:
        return origin
    referer = normalize_origin(request.headers.get("referer"))
    if referer:
        return referer
    forwarded_proto = (
        request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip()
    )
    scheme = forwarded_proto or request.url.scheme
    forwarded_host = (
        request.headers.get("x-forwarded-host", "").split(",", 1)[0].strip()
    )
    host = forwarded_host or request.headers.get("host") or request.url.netloc
    return normalize_origin(f"{scheme}://{host}")


def _url_host(host: str) -> str:
    visible_host = host.strip()
    if ":" in visible_host and not visible_host.startswith("["):
        visible_host = f"[{visible_host}]"
    return visible_host


def http_origin_for_host(host: str, port: int | None = None) -> str:
    origin = f"http://{_url_host(host)}"
    if port is not None:
        origin = f"{origin}:{port}"
    return origin


def default_agent_origins(host: str) -> set[str]:
    return {
        http_origin_for_host(host),
        "http://127.0.0.1:5173",
        "http://localhost:5173",
    }


def required_agent_origins(page_origin: str, main_host: str) -> set[str]:
    normalized = normalize_origin(page_origin)
    if normalized is None:
        raise ValueError("无效的页面来源")
    origins = {
        normalized,
        "http://127.0.0.1:5173",
        "http://localhost:5173",
    }
    if urlsplit(normalized).scheme == "http":
        origins.add(http_origin_for_host(main_host))
    return origins
