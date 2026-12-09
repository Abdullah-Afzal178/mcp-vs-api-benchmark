"""lookup_ip: one IP lookup tool, shared by the OpenAI and Claude loops."""
import ipaddress
import logging
import os
import time
 
import requests
 
log = logging.getLogger("ip_tool")
 
DESCRIPTION = (
    "Look up the approximate network location of a public IPv4 or IPv6 address: "
    "country, region, city, coordinates, ASN and network owner, and IANA time zone. "
    "This is where the IP's network is located, not the position of a person or "
    "device, and city-level results can be wrong. Do not call it for private, "
    "loopback, or reserved addresses (10.x, 192.168.x, 127.0.0.1). If the result "
    "has an 'error' field, tell the user what went wrong; retry only when "
    "'retryable' is true."
)
 
PARAMETERS = {
    "type": "object",
    "properties": {
        "ip": {
            "type": "string",
            "description": "One public IPv4 or IPv6 address, e.g. 8.8.8.8",
        }
    },
    "required": ["ip"],
    "additionalProperties": False,
}
 
# Same schema, two envelopes.
OPENAI_TOOL = {"type": "function", "name": "lookup_ip", "description": DESCRIPTION,
               "parameters": PARAMETERS, "strict": True}
CLAUDE_TOOL = {"name": "lookup_ip", "description": DESCRIPTION,
               "input_schema": PARAMETERS, "strict": True}


def _public_ip(raw: str) -> str | None:
    """Normalize the model's argument; None if it isn't a public address."""
    try:
        ip = ipaddress.ip_address(str(raw).strip())
    except ValueError:
        return None
    # is_global is True for multicast (224.0.0.0/4), so exclude it explicitly.
    if not ip.is_global or ip.is_multicast:
        return None
    return str(ip)


IPGEO_URL = "https://api.ipgeolocation.io/v3/ipgeo"
# Ask the API for these paths only. `fields` works on the free plan too.
FIELDS = ",".join([
    "location.country_name", "location.country_code2", "location.state_prov",
    "location.city", "location.latitude", "location.longitude",
    "asn.as_number", "asn.organization", "time_zone.name",
])
 
 
def _to_float(value) -> float | None:
    # The API returns coordinates as strings, e.g. "37.42240".
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
 
 
def _shape(data: dict) -> dict:
    """Map the vendor's response onto our own small, stable schema."""
    loc = data.get("location") or {}
    asn = data.get("asn") or {}
    tz = data.get("time_zone") or {}
    return {
        "ip": data.get("ip"),
        "country": loc.get("country_name"),
        "country_code": loc.get("country_code2"),
        "region": loc.get("state_prov"),
        "city": loc.get("city"),
        "latitude": _to_float(loc.get("latitude")),
        "longitude": _to_float(loc.get("longitude")),
        "asn": asn.get("as_number"),
        "network_owner": asn.get("organization"),
        "time_zone": tz.get("name"),
    }


# Fixed messages only. Never forward exception text: requests puts the full
# request URL in it, and this URL carries apiKey.
HTTP_ERRORS = {
    401: ("rejected", "The IP data API rejected the key or this plan lacks the data.", False),
    403: ("forbidden", "This server's IP is not allowed to use the API key.", False),
    423: ("not_public", "That address is private or reserved and has no location.", False),
    429: ("out_of_credits", "The IP lookup quota is used up. Try again later.", False),
}
 
CACHE_TTL = 300  # seconds
_cache: dict[str, tuple[float, dict]] = {}
 
 
def tool_error(code: str, message: str, retryable: bool) -> dict:
    return {"error": code, "message": message, "retryable": retryable}


def lookup_ip(ip: str) -> dict:
    """Run the tool. Always returns a dict; never raises into the agent loop."""
    clean = _public_ip(ip)
    if clean is None:
        # Echo at most 45 chars (the longest IPv6 text form) back to the model.
        return tool_error("not_public", f"{str(ip)[:45]!r} is not a public IP address.", False)
 
    hit = _cache.get(clean)
    if hit and time.monotonic() - hit[0] < CACHE_TTL:
        return hit[1]
 
    api_key = os.environ.get("IPGEO_API_KEY")
    if not api_key:
        return tool_error("not_configured", "The IP lookup tool has no API key.", False)
 
    try:
        resp = requests.get(
            IPGEO_URL,
            params={"apiKey": api_key, "ip": clean, "fields": FIELDS},
            timeout=(1.0, 3.0),  # connect, read
        )
    except requests.Timeout:
        log.warning("ipgeo timeout for %s", clean)
        return tool_error("timeout", "The IP lookup timed out.", True)
    except requests.RequestException as exc:
        # Log the type, not str(exc): the message contains the URL and the key.
        log.warning("ipgeo request failed: %s", type(exc).__name__)
        return tool_error("network", "The IP lookup service could not be reached.", True)
 
    if resp.status_code != 200:
        code, message, retryable = HTTP_ERRORS.get(
            resp.status_code,
            ("upstream", f"The IP lookup failed with HTTP {resp.status_code}.",
             resp.status_code >= 500),
        )
        return tool_error(code, message, retryable)
 
    try:
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Unexpected response shape")

        if any(
            key in data and not isinstance(data[key], (dict, type(None)))
            for key in ("location", "asn", "time_zone")
        ):
            raise ValueError("Unexpected nested response shape")

        result = _shape(data)
    except (ValueError, TypeError, AttributeError):
        return tool_error(
            "upstream",
            "The IP lookup returned an unreadable response.",
            True,
        )
 
    if len(_cache) > 1000:  # crude bound; use Redis if you run several workers
        _cache.clear()
    _cache[clean] = (time.monotonic(), result)
    return result
