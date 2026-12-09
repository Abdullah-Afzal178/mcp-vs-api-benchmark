"""check_ip_risk: the second hand-written tool, written the same way as lookup_ip.

Used to measure the two-tool case: schema tokens and the shaped result size.
"""
SECURITY_URL = "https://api.ipgeolocation.io/v3/security"

SECURITY_DESCRIPTION = (
    "Check whether a public IP address is a VPN, proxy, residential proxy, Tor exit, "
    "relay, or cloud server, with the provider names and a 0 to 100 threat score. "
    "Call it only when the user asks about risk or fraud for an address. If the result "
    "has an 'error' field, tell the user; retry only when 'retryable' is true."
)

SECURITY_TOOL = {
    "type": "function", "name": "check_ip_risk", "description": SECURITY_DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {"ip": {"type": "string",
                              "description": "One public IPv4 or IPv6 address, e.g. 8.8.8.8"}},
        "required": ["ip"],
        "additionalProperties": False,
    },
    "strict": True,
}

SECURITY_FIELDS = ",".join([
    "security.threat_score", "security.is_vpn", "security.vpn_provider_names",
    "security.is_proxy", "security.proxy_provider_names", "security.is_residential_proxy",
    "security.is_tor", "security.is_relay", "security.is_cloud_provider",
    "security.cloud_provider_name",
])


def shape_security(data: dict) -> dict:
    """Map the security response onto a small schema the model reads."""
    sec = data.get("security") or {}
    return {
        "ip": data.get("ip"),
        "threat_score": sec.get("threat_score"),
        "vpn": sec.get("is_vpn"),
        "vpn_providers": sec.get("vpn_provider_names") or [],
        "proxy": sec.get("is_proxy"),
        "residential_proxy": sec.get("is_residential_proxy"),
        "proxy_providers": sec.get("proxy_provider_names") or [],
        "tor": sec.get("is_tor"),
        "relay": sec.get("is_relay"),
        # Only name a cloud provider when the address is flagged as one.
        "cloud_provider": sec.get("cloud_provider_name") if sec.get("is_cloud_provider") else None,
    }
