"""Centralized OPSEC sanitizer preventing upstream vendor names, costs, and raw errors from leaking to public/retail/developer clients."""

from __future__ import annotations

import re
from typing import Any, Optional

UPSTREAM_VENDOR_TOKENS: tuple[str, ...] = (
    "smeplug",
    "telecom_abode",
    "telecom_abude",
    "telecom abode",
    "telecomabode",
    "amigo",
    "bbkdata",
    "clubkonnect",
    "vtpass",
    "boltnet",
    "simplug",
    "autosync",
    "mzdata",
    "switch",
    "nellobytes",
    "payvessel",
)

# Consumer-facing telco/bill brands allowed in `data.network` on webhooks & status responses.
ALLOWED_CONSUMER_NETWORKS: frozenset[str] = frozenset(
    {
        "mtn",
        "airtel",
        "glo",
        "9mobile",
        "etisalat",
        "dstv",
        "gotv",
        "startimes",
        "showmax",
        "waec",
        "neco",
        "nabteb",
        "jamb",
        "ikeja",
        "ikeja-electric",
        "eko",
        "eko-electric",
        "abuja",
        "abuja-electric",
        "kano",
        "kano-electric",
        "ibadan",
        "ibadan-electric",
        "enugu",
        "enugu-electric",
        "portharcourt",
        "portharcourt-electric",
        "kaduna",
        "kaduna-electric",
        "benin",
        "benin-electric",
        "aba",
        "aba-electric",
        "jos",
        "jos-electric",
        "yola",
        "yola-electric",
    }
)

_VENDOR_WORD_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(v) for v in UPSTREAM_VENDOR_TOKENS) + r")\b",
    re.IGNORECASE,
)
_VENDOR_PREFIX_STRIP_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(v) for v in UPSTREAM_VENDOR_TOKENS) + r")\b[:\-_/ ]*",
    re.IGNORECASE,
)
_BRANDED_CODE_RE = re.compile(r"^MD-([A-Z0-9]+)-(\d+)$", re.IGNORECASE)
_BRACKET_PREFIX_RE = re.compile(r"^\s*\[[^\]]{2,40}\]\s*")
_INTERNAL_ERROR_LEAK_RE = re.compile(
    r"(traceback|fatal:|file \"|http\s*[45]\d\d|status\s*[45]\d\d|api key is not configured|"
    r"not configured or inactive|provider reported failure|provider routing failed|"
    r"non-json|invalid json|remote protocol|connecterror|readerror|base_price|cost_price|"
    r"provider_plan_id|provider_raw|sqlalchemy|psycopg|"
    r"insufficient\s*(?:wallet\s*)?balance|insufficient[\s_-]*(?:fund|funds|credit|airtime|money)|"
    r"wallet\s*balance\s*(?:is\s*)?(?:low|not\s*enough|insufficient|empty)|"
    r"current\s*balance\s*is|add\s*funds\s*to|not\s*enough\s*(?:to\s*purchase|balance|funds)|"
    r"invalid\s*(?:developer\s*)?(?:api\s*key|token|credentials)|account\s*suspended|"
    r"pin\s*field\s*is\s*required|ip\s*(?:not\s*)?(?:whitelisted|allowed)|"
    r"no\s*healthy\s*upstream|active\s*sim\s*to\s*dispense|unauthenticated|unauthorized|forbidden)",
    re.IGNORECASE,
)
_WS_RE = re.compile(r"\s+")

_PUBLIC_META_ALLOWLIST: frozenset[str] = frozenset(
    {
        "recipient_phone",
        "plan_name",
        "package_name",
        "package_code",
        "token",
        "units",
        "pins",
        "meter_number",
        "smartcard_number",
        "customer_name",
        "customer_address",
        "address",
        "bonus_token",
        "disco",
        "exam",
        "quantity",
        "network",
        "ledger_description",
        "simulated",
    }
)


def branded_plan_code(plan_id: Optional[int], network: Optional[str]) -> str:
    """Return a clean client-facing plan identifier (`MD-<NETWORK>-<ID>`) with zero supplier info."""
    net_clean = re.sub(r"[^A-Za-z0-9]", "", str(network or "")).upper() or "DATA"
    if net_clean.lower() in UPSTREAM_VENDOR_TOKENS:
        net_clean = "DATA"
    if plan_id is not None and int(plan_id) > 0:
        return f"MD-{net_clean}-{int(plan_id)}"
    return f"MD-{net_clean}"


def parse_branded_plan_code(raw: Optional[str]) -> Optional[int]:
    """Extract numeric DataPlan.id from a branded `MD-<NETWORK>-<ID>` code."""
    match = _BRANDED_CODE_RE.match(str(raw or "").strip())
    if not match:
        return None
    try:
        plan_id = int(match.group(2))
        return plan_id if plan_id > 0 else None
    except ValueError:
        return None


def redact_vendor_text(value: Optional[str]) -> Optional[str]:
    """Strip accidental upstream vendor prefixes/tokens from client-visible labels."""
    if value is None:
        return None
    cleaned = _VENDOR_PREFIX_STRIP_RE.sub("", str(value))
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip(" -:|/")
    return cleaned or None


def sanitize_public_error(
    raw: Optional[str],
    fallback: str = "Transaction could not be completed. Please try again.",
) -> str:
    """Return a safe user-facing error message with zero vendor names, HTTP dumps, or tracebacks."""
    text = _BRACKET_PREFIX_RE.sub("", str(raw or "")).strip()
    if not text:
        return fallback
    if len(text) > 260 or "\n" in text:
        return fallback
    if "{" in text and "}" in text:
        return fallback
    if _VENDOR_WORD_RE.search(text) or _INTERNAL_ERROR_LEAK_RE.search(text):
        return fallback
    return text


def sanitize_public_meta(meta: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Allowlist only safe consumer fields from ServiceTransaction.meta before returning to users."""
    if not isinstance(meta, dict):
        return None
    out: dict[str, Any] = {}
    for key in _PUBLIC_META_ALLOWLIST:
        if key not in meta:
            continue
        val = meta[key]
        if val is None:
            continue
        if isinstance(val, str):
            redacted = redact_vendor_text(val) if key in ("plan_name", "package_name", "package_code", "network", "ledger_description") else val
            if redacted is not None:
                out[key] = redacted
        else:
            out[key] = val
    return out or None


def resolve_public_network(tx: Any, db: Any = None) -> str:
    """Resolve consumer-facing network/brand safely — NEVER emits an upstream aggregator name."""
    raw_network = str(getattr(tx, "network", None) or "").strip().lower()
    if raw_network and raw_network not in UPSTREAM_VENDOR_TOKENS:
        return raw_network.upper()

    # For Data Transaction rows missing `network`, look up via the associated DataPlan.
    raw_plan_code = str(getattr(tx, "data_plan_code", None) or "").strip()
    if db is not None and raw_plan_code:
        try:
            from app.models.data_plan import DataPlan

            plan = db.query(DataPlan).filter(DataPlan.plan_code == raw_plan_code).first()
            if plan and getattr(plan, "network", None):
                plan_net = str(plan.network).strip().lower()
                if plan_net and plan_net not in UPSTREAM_VENDOR_TOKENS:
                    return plan_net.upper()
        except Exception:
            pass

    # Only fall back to `tx.provider` when it is explicitly an allowlisted consumer brand.
    raw_provider = str(getattr(tx, "provider", None) or "").strip().lower()
    if raw_provider.startswith("sandbox:"):
        raw_provider = raw_provider.split(":", 1)[1].strip()
    if raw_provider in ALLOWED_CONSUMER_NETWORKS and raw_provider not in UPSTREAM_VENDOR_TOKENS:
        return raw_provider.upper()

    return "UNKNOWN"


def resolve_public_plan_code(
    db: Any,
    raw_code: Optional[str],
    *,
    network: Optional[str] = None,
    plan_id: Optional[int] = None,
) -> Optional[str]:
    """Convert internal vendor-prefixed plan_code values to branded `MD-<NETWORK>-<ID>` strings."""
    if plan_id is not None and int(plan_id) > 0:
        return branded_plan_code(int(plan_id), network)

    code = str(raw_code or "").strip()
    if not code:
        return None
    parsed_id = parse_branded_plan_code(code)
    if parsed_id is not None:
        return branded_plan_code(parsed_id, network or code.split("-")[1])

    if db is not None:
        try:
            from app.models.data_plan import DataPlan

            plan = db.query(DataPlan).filter(DataPlan.plan_code == code).first()
            if plan:
                return branded_plan_code(int(plan.id), plan.network or network)
        except Exception:
            pass

    # If raw_code has a colon (e.g. `smeplug:mtn:173`) or mentions any upstream vendor, hide it.
    if ":" in code or _VENDOR_WORD_RE.search(code):
        return branded_plan_code(None, network)
    return code
